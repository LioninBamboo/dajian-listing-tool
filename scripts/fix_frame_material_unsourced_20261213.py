"""Clear soft Frame Material values on live listings whose source fields name
no rigid frame material — `frame_material_soft_unsourced` hits of
scripts/scan_source_spec_consistency.py (2026-12-13).

Per SKU:
- the source title/description says "<material> frame" ("solid wood frame",
  "metal chrome frame") with one unambiguous material -> set Frame Material
  to it (SET);
- no such phrase, and the category does not require Frame Material -> remove
  the aspect (REMOVE): no value beats a wrong one;
- conflicting phrases, or the category requires the aspect / cannot be looked
  up -> left alone for a human (MANUAL).

Sofas (38208), chairs (54235) and bar stools (103431) have no "Material"
aspect: eBay shows the inventory "Material" value as "Frame Material".  So on
those leaves a REMOVE also moves Material out of the way — fabric to
"Upholstery Fabric" (when empty or just "Fabric"), foam/spring to "Fill
Material" (when empty) — and drops "Material".  Success is checked on the
buyer-facing listing (Trading GetItem), not only the inventory read-back.

Flow per SKU (same as fix_frame_material_soft_20261213.py):
  live read -> backup -> inventory PUT -> publish_offer -> read back -> DB sync.
Any failure after the write restores the backup.

Default is dry-run.  --apply writes.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TS = datetime.now().strftime("%Y%m%d_%H%M%S")
BACKUP_DIR = ROOT / "logs" / "repair_backups" / f"frame_material_unsourced_{TS}"
DB_PATH = ROOT / "ebay_collection.db"
DEFAULT_SCAN = ROOT / "reports" / "source_spec_scan_20261213_after_fm_fix.csv"

# (pattern, value), most specific first; group 1 of _FRAME_PHRASE_RE is matched against these.
_FRAME_WORDS: tuple[tuple[str, str], ...] = (
    (r"solid\s+(?:hard)?wood", "Solid Wood"),
    (r"hardwood", "Hardwood"),
    (r"bentwood", "Wood"),
    (r"rubber\s*wood", "Rubberwood"),
    (r"plywood", "Plywood"),
    (r"pine", "Pine"),
    (r"oak", "Oak"),
    (r"acacia", "Acacia"),
    (r"bamboo", "Bamboo"),
    (r"eucalyptus", "Eucalyptus"),
    (r"wood(?:en)?", "Wood"),
    (r"stainless\s+steel", "Stainless Steel"),
    (r"steel", "Steel"),
    (r"iron", "Iron"),
    (r"alumin(?:i)?um", "Aluminum"),
    (r"metal", "Metal"),
)
_RIGID = "|".join(p for p, _ in _FRAME_WORDS)
_FRAME_PHRASE_RES = (
    # "solid wood frame", "metal chrome frame", "wooden structure"
    re.compile(rf"\b({_RIGID})[\s-]+(?:\w+[\s-]+)?(?:frame|structure)\b", re.IGNORECASE),
    # "the frame and legs are made of solid wood"
    re.compile(rf"\bframe\b[\w\s,]{{0,25}}?\b(?:is|are)\s+(?:\w+\s+)?(?:made\s+(?:of|from)|crafted\s+from|constructed\s+(?:of|from))\s+(?:\w+\s+)??({_RIGID})\b", re.IGNORECASE),
)
_GENERIC_OF = {"Wood": {"Solid Wood", "Hardwood", "Rubberwood", "Pine", "Oak", "Acacia", "Bamboo", "Eucalyptus"},
               "Metal": {"Steel", "Stainless Steel", "Iron", "Aluminum"},
               "Steel": {"Stainless Steel"}}


def _plain(html_text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html_text or ""))


def frame_evidence(source_title: str, source_description: str) -> tuple[list[str], list[str]]:
    """(distinct frame materials the source states for the frame, context snippets)."""
    text = f"{source_title or ''} . {_plain(source_description)}"
    values: list[str] = []
    snippets: list[str] = []
    for match in (m for rx in _FRAME_PHRASE_RES for m in rx.finditer(text)):
        word = match.group(1)
        value = next(v for p, v in _FRAME_WORDS if re.fullmatch(p, word, re.IGNORECASE))
        if value not in values:
            values.append(value)
        snippets.append(text[max(0, match.start() - 50): match.end() + 30].strip())
    # A generic name adds nothing beside a specific one ("wooden frame" + "solid wood frame").
    values = [v for v in values if not (_GENERIC_OF.get(v, set()) & set(values))]
    return values, snippets[:4]


def _trading_client():
    from scripts.cro_title_rewrite import _get_trading_client

    return _get_trading_client()


def _json(value):
    try:
        return json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}


def decide(values: list[str], required: list[str] | None) -> tuple[str, str | None]:
    if len(values) == 1:
        return "SET", values[0]
    if len(values) > 1:
        return "MANUAL", None
    if required is None or "Frame Material" in required:
        return "MANUAL", None
    return "REMOVE", None


_NS = "{urn:ebay:apis:eBLBaseComponents}"
_FILL_RE = re.compile(r"foam|sponge|spring", re.IGNORECASE)


def relocate_soft_material(aspects: dict) -> dict:
    """Drop "Material" and move its soft values to Upholstery Fabric / Fill Material."""
    out = dict(aspects)
    material = out.pop("Material", None) or []
    if isinstance(material, str):
        material = [material]
    parts = [p.strip() for v in material for p in re.split(r"[,+/]", str(v)) if p.strip()]
    fill = [p for p in parts if _FILL_RE.search(p)]
    fabric = [p for p in parts if p not in fill]
    current_fabric = [str(v).strip().lower() for v in (out.get("Upholstery Fabric") or [])]
    if fabric and current_fabric in ([], ["fabric"]):
        out["Upholstery Fabric"] = [", ".join(fabric)]
    if fill and not out.get("Fill Material"):
        out["Fill Material"] = [", ".join(fill)]
    return out


def category_aspect_names(category_id: str) -> set[str] | None:
    """All aspect names of a leaf (Taxonomy API, application token, read-only)."""
    import base64
    import os

    import requests

    try:
        cred = base64.b64encode(f"{os.getenv('EBAY_APP_ID')}:{os.getenv('EBAY_CERT_ID')}".encode()).decode()
        tok = requests.post(
            "https://api.ebay.com/identity/v1/oauth2/token",
            headers={"Authorization": f"Basic {cred}", "Content-Type": "application/x-www-form-urlencoded"},
            data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"},
            timeout=30,
        ).json()["access_token"]
        r = requests.get(
            "https://api.ebay.com/commerce/taxonomy/v1/category_tree/0/get_item_aspects_for_category"
            f"?category_id={category_id}",
            headers={"Authorization": f"Bearer {tok}"},
            timeout=60,
        )
        r.raise_for_status()
        return {a["localizedAspectName"] for a in r.json().get("aspects", [])}
    except Exception:
        return None


def page_specific(trading, listing_id: str, name: str):
    """Values of one item specific on the buyer-facing listing (None when absent)."""
    import xml.etree.ElementTree as ET

    raw = trading.call("GetItem", f"<ItemID>{listing_id}</ItemID><IncludeItemSpecifics>true</IncludeItemSpecifics>")
    item = ET.fromstring(raw).find(f"{_NS}Item")
    if item is None:
        raise RuntimeError("GetItem returned no Item")
    for nvl in item.iter(f"{_NS}NameValueList"):
        if nvl.findtext(f"{_NS}Name") == name:
            return [v.text for v in nvl.findall(f"{_NS}Value")]
    return None


def wait_page_specific(trading, listing_id: str, name: str, expected, timeout: float = 90.0):
    import time

    deadline = time.time() + timeout
    while True:
        got = page_specific(trading, listing_id, name)
        if got == expected or time.time() >= deadline:
            return got
        time.sleep(10)


def transform(aspects: dict, action: str, value: str | None, no_material_leaf: bool) -> dict:
    out = dict(aspects)
    if action == "SET":
        out["Frame Material"] = [value]
        return out
    out.pop("Frame Material", None)
    return relocate_soft_material(out) if no_material_leaf else out


def run_one(conn, ebay, sku: str, listing_id: str, apply: bool, required_cache: dict,
            override: str | None = None) -> dict:
    from scripts.backfill_vanity_qc_fixes import sanitize_inventory_payload
    from src.services.live_listing_writes import (
        _claim_strip_required_aspect_names,
        _fetch_live_listing_context,
        _publish_offer_checked,
        _put_inventory_snapshot,
    )
    from src.utils import claim_strip as cs
    from src.utils.source_spec_consistency import find_soft_frame_material, parse_source_spec_table

    rec: dict = {"sku": sku, "listing_id": listing_id}
    row = conn.execute(
        "SELECT title, description, attributes, optimization, logs FROM collected_products WHERE sku=?", (sku,)
    ).fetchone()
    if row is None:
        return {**rec, "result": "NO_DB_ROW"}
    src_title, src_desc, attrs_json, opt_json, logs_json = row
    opt = _json(opt_json)

    inventory, offer = _fetch_live_listing_context(ebay, sku, expected_listing_id=listing_id)
    if not inventory or not offer:
        return {**rec, "result": "NO_LIVE"}
    live_lid = str((offer.get("listing") or {}).get("listingId") or "")
    if listing_id and live_lid and live_lid != listing_id:
        return {**rec, "result": "LISTING_MISMATCH", "live_listing_id": live_lid}
    aspects = dict((inventory.get("product") or {}).get("aspects") or {})
    trading = required_cache.setdefault("_trading", _trading_client())
    page_fm = page_specific(trading, listing_id, "Frame Material")
    rec["before"] = aspects.get("Frame Material")
    rec["page_before"] = page_fm
    spec_table = parse_source_spec_table(src_desc or "")
    attrs = _json(attrs_json)
    soft_inv = find_soft_frame_material(aspects, spec_table=spec_table, attributes=attrs) is not None
    soft_page = page_fm is not None and find_soft_frame_material(
        {"Frame Material": page_fm}, spec_table=spec_table, attributes=attrs
    ) is not None
    if not (soft_inv or soft_page):
        return {**rec, "result": "NOOP"}

    cat = str(offer.get("categoryId") or opt.get("categoryId") or "")
    if cat not in required_cache:
        required_cache[cat] = _claim_strip_required_aspect_names(cat)
    names_key = f"_names_{cat}"
    if names_key not in required_cache:
        required_cache[names_key] = category_aspect_names(cat)
    names = required_cache[names_key]
    if names is None:
        return {**rec, "result": "MANUAL", "category": cat, "problems": ["taxonomy lookup failed"]}
    no_material_leaf = "Material" not in names
    values, snippets = frame_evidence(src_title, src_desc)
    action, value = decide(values, required_cache[cat])
    if override:  # hand-checked value (e.g. frame metal in a mislabelled source field)
        action, value = "SET", override
        snippets = [f"override: {override}"] + snippets
    rec.update(category=cat, action=action, target=value, evidence=snippets)
    if action == "MANUAL":
        return {**rec, "result": "MANUAL", "candidates": values,
                "required": None if required_cache[cat] is None else "Frame Material" in required_cache[cat]}
    new_aspects = transform(aspects, action, value, no_material_leaf)
    rec["changed_aspects"] = {k: new_aspects.get(k) for k in set(aspects) | set(new_aspects)
                              if aspects.get(k) != new_aspects.get(k)}
    if not apply:
        return {**rec, "result": "DRY_OK"}

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    (BACKUP_DIR / f"{sku}.live.json").write_text(
        json.dumps({"inventory": inventory, "offer": offer}, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    (BACKUP_DIR / f"{sku}.db.json").write_text(opt_json or "", encoding="utf-8")
    offer_id = offer.get("offerId")
    wrote = False
    try:
        payload = sanitize_inventory_payload(cs.replace_inventory_product_fields(inventory, aspects=new_aspects))
        resp = _put_inventory_snapshot(ebay, sku, payload)
        if getattr(resp, "status_code", 200) not in (200, 204):
            raise RuntimeError(f"inventory PUT {resp.status_code}: {getattr(resp, 'text', '')[:300]}")
        wrote = True
        _publish_offer_checked(ebay, offer_id)
        inv2, _ = _fetch_live_listing_context(ebay, sku, expected_listing_id=listing_id)
        live_aspects = ((inv2 or {}).get("product") or {}).get("aspects") or {}
        rec["after"] = live_aspects.get("Frame Material")
        if rec["after"] != new_aspects.get("Frame Material"):
            raise RuntimeError(f"read back Frame Material={rec['after']}")
        rec["page_after"] = wait_page_specific(trading, listing_id, "Frame Material", new_aspects.get("Frame Material"))
        if rec["page_after"] != new_aspects.get("Frame Material"):
            raise RuntimeError(f"buyer page still shows Frame Material={rec['page_after']}")
    except Exception as exc:
        rec["error"] = str(exc)[:300]
        if wrote:
            try:
                _put_inventory_snapshot(ebay, sku, inventory)
                _publish_offer_checked(ebay, offer_id)
                rec["result"] = "ROLLED_BACK"
            except Exception as rexc:
                rec["result"] = "ROLLBACK_FAILED"
                rec["rollback_error"] = str(rexc)[:300]
        else:
            rec["result"] = "WRITE_FAILED"
        return rec

    opt_aspects = dict(opt.get("aspects") or {}) if isinstance(opt.get("aspects"), dict) else {}
    opt["aspects"] = transform(opt_aspects, action, value, no_material_leaf)
    logs = _json(logs_json) or []
    if not isinstance(logs, list):
        logs = []
    logs.append({"event": "frame_material_unsourced_fix", "sku": sku, "action": action, "before": rec["before"],
                 "page_before": rec["page_before"], "changed": rec["changed_aspects"],
                 "at": datetime.now().isoformat()})
    conn.execute(
        "UPDATE collected_products SET optimization=?, logs=?, updated_at=CURRENT_TIMESTAMP WHERE sku=?",
        (json.dumps(opt, ensure_ascii=False), json.dumps(logs, ensure_ascii=False), sku),
    )
    conn.commit()
    return {**rec, "result": "DONE"}


def load_targets(scan_csv: Path) -> list[tuple[str, str]]:
    seen: dict[str, str] = {}
    with scan_csv.open(encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            if r["code"] == "frame_material_soft_unsourced" and r["status"] == "PUBLISHED":
                seen.setdefault(r["sku"], r["listing_id"])
    return list(seen.items())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--scan", default=str(DEFAULT_SCAN))
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--skip", nargs="*", default=[])
    parser.add_argument("--set", nargs="*", default=[], metavar="SKU=VALUE",
                        help="hand-checked Frame Material for these SKUs")
    parser.add_argument("--out", default=str(ROOT / "reports" / "frame_material_unsourced_fix_20261213.json"))
    args = parser.parse_args()

    import os
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=True)
    if (os.getenv("EBAY_ENVIRONMENT") or "PRODUCTION").strip().upper() != "PRODUCTION":
        print("ABORT: EBAY_ENVIRONMENT != PRODUCTION", file=sys.stderr)
        return 2
    from src.clients.real_ebay_client import create_real_ebay_client

    ebay = create_real_ebay_client("PRODUCTION")
    conn = sqlite3.connect(str(DB_PATH))
    required_cache: dict = {}
    overrides = dict(item.split("=", 1) for item in args.set)
    targets = [(s, l) for s, l in load_targets(Path(args.scan)) if (not args.only or s in args.only) and s not in args.skip]
    results = []
    for sku, listing_id in targets:
        rec = run_one(conn, ebay, sku, listing_id, args.apply, required_cache, overrides.get(sku))
        print(f"{rec['result']:<14} {rec.get('action', ''):<7} {sku} {rec.get('before')} -> {rec.get('target')} "
              f"{rec.get('candidates') or ''} {rec.get('error') or ''}")
        results.append(rec)
    conn.close()
    Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    counts: dict[str, int] = {}
    for r in results:
        key = f"{r['result']}:{r.get('action', '-')}"
        counts[key] = counts.get(key, 0) + 1
    print(json.dumps(counts), "| report:", args.out, "| backups:", BACKUP_DIR if args.apply else "-")
    return 1 if any(r["result"] in {"ROLLBACK_FAILED", "ROLLED_BACK", "WRITE_FAILED"} for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
