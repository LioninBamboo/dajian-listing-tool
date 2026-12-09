#!/usr/bin/env python3
"""READ-ONLY scan: live listings whose item specifics equal a category template
default from ``EbayPublisher.CATEGORY_REQUIRED_ASPECTS`` while the source
contradicts it (e.g. "Number of Lights: 6" on a "5-Light" chandelier).

Background: those per-category defaults used to be written whenever a required
aspect was missing, inventing product facts (see
``src/utils/category_default_policy.py``).  This script only reads:

* the store DB (``ebay_collection.db``, opened ``mode=ro``) for PUBLISHED rows
  and their *source* title / attributes / specs / description;
* eBay Trading ``GetItem`` (read-only) for the live title, category and item
  specifics.  GetItem sees both Inventory-API and Trading listings.

Tokens are read from the store's ``ebay_tokens.db`` read-only; a refreshed
access token is kept in memory only.  Nothing is written to eBay or any DB.

Usage (run with the store's own venv python so its .env / tokens are used)::

    <store>/.venv/Scripts/python.exe scripts/scan_template_default_aspects.py \
        --root C:/Users/poonx/GrovePop_Listing_Tool --out report.json

``--db-only`` skips eBay and scans the DB's stored optimization aspects.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

THIS_REPO = Path(__file__).resolve().parents[1]


def _load_by_path(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# The policy module lives in this repo (sub-stores may not have it yet).
policy = _load_by_path(
    "_scan_category_default_policy", THIS_REPO / "src" / "utils" / "category_default_policy.py"
)

COLOR_WORDS = [
    "black", "white", "gray", "grey", "brown", "beige", "gold", "silver", "blue", "green",
    "red", "pink", "yellow", "orange", "purple", "navy", "cream", "ivory", "khaki", "teal",
    "walnut", "oak", "espresso", "natural", "bronze", "chrome", "nickel", "clear", "multicolor",
    "mahogany", "cherry", "teak", "chestnut", "tan",
]
# Shade / finish names -> the colour group eBay buyers filter on.
COLOR_GROUP = {
    "grey": "gray", "walnut": "brown", "oak": "brown", "espresso": "brown", "natural": "brown",
    "mahogany": "brown", "cherry": "brown", "teak": "brown", "chestnut": "brown", "tan": "brown",
    "khaki": "beige", "cream": "white", "ivory": "white", "chrome": "silver", "nickel": "silver",
    "navy": "blue", "teal": "blue",
}
# A colour word just before one of these names a part, not the product colour
# ("black metal base", "gold veining").
_PART_AFTER_RE = re.compile(
    r"(?:\s+[a-z]+){0,2}?\s+(?:metal|base|legs?|frame|pedestal|handles?|hardware|accents?"
    r"|veining|trim|knobs?|stand)\b"
)
# "Calacatta Gold" etc. are stone pattern names.
_PATTERN_BEFORE = ("calacatta", "carrara", "statuario")
SOURCE_COLOR_KEYS = ("color", "colour", "main color", "main colour")
SIZE_WORDS = ["twin xl", "twin", "full", "queen", "king", "california king"]
POWER_WORDS = [
    (re.compile(r"\b(cordless|battery|\d{2}\s?v\b.*\bbattery)", re.I), "battery"),
    (re.compile(r"\b(gas|gasoline|petrol|2-cycle|4-cycle|\d{2,3}\s?cc)\b", re.I), "gas"),
    (re.compile(r"\b(propane)\b", re.I), "propane"),
    (re.compile(r"\b(corded|electric)\b", re.I), "electric"),
    (re.compile(r"\b(manual|reel|push)\b", re.I), "manual"),
]
PIECE_RE = re.compile(r"\b(\d{1,2})\s*[- ]?\s*(?:pcs?|pieces?)\b", re.I)
INCH_RE = re.compile(r"\b(\d{1,2}(?:\.\d)?)\s*(?:-?\s*inch(?:es)?|in\b|\")", re.I)


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _words(text: str) -> set:
    return set(re.findall(r"[a-z]+", text.lower()))


def _color_set(text: str, *, skip_parts: bool = False) -> set:
    """Colour groups named in ``text``; ``skip_parts`` ignores part / pattern colours."""
    found = set()
    low = f" {text.lower()} "
    for word in COLOR_WORDS:
        for m in re.finditer(rf"\b{word}\b", low):
            if skip_parts:
                if _PART_AFTER_RE.match(low, m.end()):
                    continue
                before = low[: m.start()].split()
                if before and before[-1] in _PATTERN_BEFORE:
                    continue
            found.add(COLOR_GROUP.get(word, word))
    return found


def source_colors(attrs: Optional[dict]) -> set:
    """Colour groups from the supplier's own Color / Main Color fields."""
    found = set()
    for key, value in (attrs or {}).items():
        if str(key).strip().lower() in SOURCE_COLOR_KEYS and value:
            found |= _color_set(str(value))
    return found


def source_contradiction(
    aspect: str, live_value: str, title: str, source_text: str, source_attrs: Optional[dict] = None
) -> Optional[str]:
    """What the source states instead of ``live_value``, or None if not contradicted."""
    name = aspect.lower()
    value = _norm(live_value)
    if name in {"number of lights", "voltage"}:
        return policy.contradicts_source(aspect, live_value, f"{title}\n{source_text}")
    if name == "color":
        live = _color_set(value)
        if not live:
            return None
        # The supplier's own colour field wins; the title is only a fallback,
        # and there part colours ("black metal base") do not count.
        stated = source_colors(source_attrs) or _color_set(title, skip_parts=True)
        if stated and not (live & stated):
            return "/".join(sorted(stated))
        return None
    if name in {"compatible mattress size", "size"}:
        low = title.lower()
        stated = [w for w in SIZE_WORDS if re.search(rf"\b{w}\b", low)]
        if stated and value in SIZE_WORDS and value not in stated:
            return "/".join(stated)
        return None
    if name in {"number of pieces", "number of items in set"}:
        stated = {m for m in PIECE_RE.findall(title)}
        if len(stated) == 1 and value not in stated:
            return stated.pop()
        return None
    if name == "power source":
        stated = {label for rx, label in POWER_WORDS if rx.search(title)}
        live_label = next((label for rx, label in POWER_WORDS if rx.search(value)), value)
        if stated and live_label not in stated:
            return "/".join(sorted(stated))
        return None
    if name == "cutting width":
        stated = {m for m in INCH_RE.findall(title)}
        live_num = re.findall(r"\d+(?:\.\d)?", value)
        if len(stated) == 1 and live_num and live_num[0] not in stated and "cut" in title.lower():
            return f"{stated.pop()} in"
        return None
    if name in {"type", "style", "material"}:
        # Textual templates: only an explicit, different value in the title counts.
        return None
    return None


def template_table() -> Dict[str, Dict[str, Any]]:
    # Import from THIS repo, before the store root is put on sys.path.
    sys.path.insert(0, str(THIS_REPO))
    from src.services.ebay_publisher import EbayPublisher

    table = {k: dict(v) for k, v in EbayPublisher.CATEGORY_REQUIRED_ASPECTS.items()}
    sys.path.remove(str(THIS_REPO))
    for name in [m for m in sys.modules if m == "src" or m.startswith("src.")]:
        del sys.modules[name]
    return table


def parse_json(value) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        out = json.loads(value or "{}")
        return out if isinstance(out, dict) else {}
    except Exception:
        return {}


def strip_html(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


class ReadOnlyTrading:
    """Minimal Trading GetItem caller; read-only by construction."""

    URL = "https://api.ebay.com/ws/api.dll"
    NS = {"e": "urn:ebay:apis:eBLBaseComponents"}

    def __init__(self, root: Path):
        import requests

        cro = _load_by_path("_scan_store_cro", root / "scripts" / "cro_daily_improve.py")
        self.oauth = cro.build_readonly_oauth(
            environment=os.getenv("EBAY_ENVIRONMENT", "PRODUCTION"),
            token_db_path=root / "ebay_tokens.db",
        )
        self.oauth.require_tokens()
        self.session = requests.Session()
        self.cert = f"{os.getenv('EBAY_APP_ID')};{os.getenv('EBAY_DEV_ID')};{os.getenv('EBAY_CERT_ID')}"

    def get_item(self, item_id: str) -> Optional[Dict[str, Any]]:
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<GetItemRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
            f"<ItemID>{int(item_id)}</ItemID><DetailLevel>ReturnAll</DetailLevel>"
            "<IncludeItemSpecifics>true</IncludeItemSpecifics></GetItemRequest>"
        )
        headers = {
            "X-EBAY-API-SESSION-CERTIFICATE": self.cert,
            "X-EBAY-API-COMPATIBILITY-LEVEL": "967",
            "X-EBAY-API-CALL-NAME": "GetItem",
            "X-EBAY-API-SITEID": "0",
            "X-EBAY-API-IAF-TOKEN": self.oauth.get_valid_token(),
            "Content-Type": "text/xml",
        }
        try:  # the scanned store's checkout may predate the meter
            from src.utils.trading_call_meter import record_trading_call
        except ImportError:  # pragma: no cover
            def record_trading_call(_call):
                return None

        for _ in range(3):
            try:
                record_trading_call("GetItem")
                resp = self.session.post(self.URL, data=body.encode(), headers=headers, timeout=40)
                break
            except Exception:
                continue
        else:
            return None
        try:
            root = ET.fromstring(resp.content)
        except ET.ParseError:
            return None
        item = root.find("e:Item", self.NS)
        if item is None:
            return None
        aspects: Dict[str, List[str]] = {}
        for nvl in item.findall("e:ItemSpecifics/e:NameValueList", self.NS):
            name = (nvl.findtext("e:Name", "", self.NS) or "").strip()
            values = [v.text.strip() for v in nvl.findall("e:Value", self.NS) if v.text]
            if name:
                aspects[name] = values
        return {
            "title": item.findtext("e:Title", "", self.NS),
            "category_id": item.findtext("e:PrimaryCategory/e:CategoryID", "", self.NS),
            "status": item.findtext("e:SellingStatus/e:ListingStatus", "", self.NS),
            "aspects": aspects,
        }


def scan_row(row, table, live) -> Dict[str, Any]:
    opt = parse_json(row["optimization"])
    attrs = parse_json(row["attributes"])
    specs = parse_json(row["specs"])
    src_title = str(row["title"] or "")
    source_text = "\n".join([
        src_title,
        json.dumps(attrs, ensure_ascii=False),
        json.dumps(specs, ensure_ascii=False),
        strip_html(str(row["description"] or "")),
    ])
    if live is not None:
        title = live["title"] or opt.get("title") or src_title
        category_id = live["category_id"] or str(opt.get("categoryId") or "")
        aspects = live["aspects"]
    else:
        title = str(opt.get("title") or src_title)
        category_id = str(opt.get("categoryId") or "")
        aspects = {k: (v if isinstance(v, list) else [v]) for k, v in (opt.get("aspects") or {}).items()}

    defaults = (table.get(category_id) or {}).get("defaults") or {}
    hits = []
    for aspect, template in defaults.items():
        if policy.is_placeholder_default(template):
            continue
        values = aspects.get(aspect) or []
        if len(values) != 1 or _norm(values[0]) != _norm(template):
            continue
        check_title = f"{title}\n{src_title}"
        contradiction = source_contradiction(aspect, values[0], check_title, source_text, attrs)
        supported = policy.value_evidenced_in_text(template, f"{check_title}\n{source_text}") or (
            policy.derive_aspect_from_text(aspect, f"{check_title}\n{source_text}") or ""
        ).lower() == _norm(template).replace(" ", "")
        hits.append({
            "aspect": aspect,
            "live_value": values[0],
            "source_states": contradiction,
            "verdict": "CONTRADICTED" if contradiction else ("SUPPORTED" if supported else "UNSUPPORTED"),
        })
    return {
        "sku": row["sku"],
        "listing_id": row["listing_id"],
        "category_id": category_id,
        "title": title,
        "hits": hits,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", required=True, help="store repo root (has ebay_collection.db)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--db-only", action="store_true")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()

    root = Path(args.root).resolve()
    out_path = Path(args.out).resolve()
    table = template_table()
    sys.path.insert(0, str(root))
    os.chdir(root)
    from dotenv import load_dotenv

    load_dotenv(root / ".env", override=True)

    conn = sqlite3.connect((root / "ebay_collection.db").as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    query = (
        "SELECT sku, listing_id, title, attributes, specs, description, optimization "
        "FROM collected_products WHERE status='PUBLISHED' AND listing_id IS NOT NULL AND listing_id != ''"
    )
    rows = conn.execute(query).fetchall()
    conn.close()
    if args.limit:
        rows = rows[: args.limit]

    trading = None if args.db_only else ReadOnlyTrading(root)

    def work(row):
        live = None
        if trading is not None:
            live = trading.get_item(str(row["listing_id"]))
            if live is None:
                return {"sku": row["sku"], "listing_id": row["listing_id"], "error": "getitem_failed"}
            if live.get("status") not in ("Active", ""):
                return {"sku": row["sku"], "listing_id": row["listing_id"], "skipped": live.get("status")}
        return scan_row(row, table, live)

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        results = list(pool.map(work, rows))

    verdicts = Counter()
    by_aspect = defaultdict(Counter)
    listings_contradicted = set()
    listings_unsupported = set()
    for res in results:
        for hit in res.get("hits") or []:
            verdicts[hit["verdict"]] += 1
            by_aspect[f"{hit['aspect']}={hit['live_value']}"][hit["verdict"]] += 1
            if hit["verdict"] == "CONTRADICTED":
                listings_contradicted.add(res["sku"])
            elif hit["verdict"] == "UNSUPPORTED":
                listings_unsupported.add(res["sku"])
    summary = {
        "store_root": str(root),
        "source": "db" if args.db_only else "live_getitem",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "published_rows": len(rows),
        "scanned_active": sum(1 for r in results if "hits" in r),
        "getitem_failed": sum(1 for r in results if r.get("error")),
        "not_active": sum(1 for r in results if r.get("skipped")),
        "hits_by_verdict": dict(verdicts),
        "listings_contradicted": len(listings_contradicted),
        "listings_unsupported_only": len(listings_unsupported - listings_contradicted),
        "by_aspect": {k: dict(v) for k, v in sorted(by_aspect.items())},
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps({"summary": summary, "results": [r for r in results if r.get("hits") or r.get("error")]},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
