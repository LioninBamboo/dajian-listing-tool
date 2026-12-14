"""Remove raw attribute rows ("Assembled Length (in.): 93.70") from the KEY
FEATURES bullets of live listings — the `raw_attribute_row_in_bullets` hits of
scripts/scan_source_spec_consistency.py (2026-12-13).

Only the matching ``<li>`` elements are deleted, from the offer
listingDescription (what buyers see) and from the inventory product
description when it has them.  Titles, aspects, prices and other bullets are
untouched.  A SKU is BLOCKED (left alone) when removal would leave a bullet
list empty.

Flow per SKU (same as backfill_vanity_qc_fixes.py):
  live read -> backup -> inventory PUT (only if its description changes) ->
  offer description PUT -> publish_offer -> read back -> DB sync.
Any failure after the first write restores the backup.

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

from src.utils.source_spec_consistency import RAW_ATTRIBUTE_ROW_RE, find_raw_attribute_bullets  # noqa: E402

TS = datetime.now().strftime("%Y%m%d_%H%M%S")
BACKUP_DIR = ROOT / "logs" / "repair_backups" / f"raw_attribute_bullets_{TS}"
DB_PATH = ROOT / "ebay_collection.db"
DEFAULT_SCAN = ROOT / "reports" / "source_spec_scan_20261213_after_fm_fix.csv"

_LI_RE = re.compile(r"<li\b[^>]*>(.*?)</li>\s*", re.IGNORECASE | re.DOTALL)
_UL_RE = re.compile(r"<ul\b[^>]*>(.*?)</ul>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


def _plain(fragment: str) -> str:
    import html

    return re.sub(r"\s+", " ", html.unescape(_TAG_RE.sub(" ", fragment or ""))).strip()


# --supplier-dump (2026-12-14): also drop bullets carrying the GIGA spec dump,
# i.e. Chinese labels ("产品规格 基础信息 Item Code: ...") or runs of
# "Assembled Length (in.): 34.65 Assembled Width (in.): ..." in one bullet.
# The 2026-12-13 21:19 source-parameter write-back shipped these on 6 chairs.
SUPPLIER_DUMP = False
_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_RAW_RUN_RE = re.compile(r"\((?:in|inch|inches|lbs?|cm|mm|kg|ft|g|oz)\.?\)\s*:\s*[\d.,]+", re.IGNORECASE)


def _is_bad_bullet(text: str) -> bool:
    if RAW_ATTRIBUTE_ROW_RE.match(text):
        return True
    return SUPPLIER_DUMP and bool(_CJK_RE.search(text) or _RAW_RUN_RE.search(text))


def _bad_bullets(description: str) -> list[str]:
    return [t for t in (_plain(m.group(1)) for m in _LI_RE.finditer(description or "")) if _is_bad_bullet(t)]


def strip_raw_attribute_bullets(description: str) -> tuple[str, list[str]]:
    """Return (new description, removed bullet texts)."""
    removed: list[str] = []

    def _drop(match: re.Match[str]) -> str:
        text = _plain(match.group(1))
        if _is_bad_bullet(text):
            removed.append(text)
            return ""
        return match.group(0)

    return _LI_RE.sub(_drop, description or ""), removed


def empty_bullet_lists(description: str) -> int:
    return sum(1 for body in _UL_RE.findall(description or "") if not re.search(r"<li\b", body, re.IGNORECASE))


def _json(value):
    try:
        return json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}


def plan(descriptions: dict[str, str]) -> dict:
    new: dict[str, str] = {}
    removed: list[str] = []
    problems: list[str] = []
    for field, text in descriptions.items():
        out, gone = strip_raw_attribute_bullets(text)
        if gone:
            new[field] = out
            removed += gone
            if empty_bullet_lists(out) > empty_bullet_lists(text):
                problems.append(f"{field}: a bullet list would become empty")
            if find_raw_attribute_bullets(out) or _bad_bullets(out):
                problems.append(f"{field}: raw rows remain after strip")
    return {"new": new, "removed": removed, "problems": problems}


def run_one(conn, ebay, sku: str, listing_id: str, apply: bool) -> dict:
    from scripts.backfill_vanity_qc_fixes import sanitize_inventory_payload
    from src.services.live_listing_writes import (
        _fetch_live_listing_context,
        _publish_offer_checked,
        _put_inventory_snapshot,
        _update_offer_description_only,
    )
    from src.utils import claim_strip as cs

    rec: dict = {"sku": sku, "listing_id": listing_id}
    inventory, offer = _fetch_live_listing_context(ebay, sku, expected_listing_id=listing_id)
    if not inventory or not offer:
        return {**rec, "result": "NO_LIVE"}
    live_lid = str((offer.get("listing") or {}).get("listingId") or "")
    if listing_id and live_lid and live_lid != listing_id:
        return {**rec, "result": "LISTING_MISMATCH", "live_listing_id": live_lid}
    rec["offer_status_before"] = offer.get("status")

    product = inventory.get("product") or {}
    descs = {}
    if product.get("description"):
        descs["inventory"] = str(product["description"])
    if offer.get("listingDescription"):
        descs["offer"] = str(offer["listingDescription"])
    p = plan(descs)
    rec["removed"] = p["removed"]
    rec["fields"] = sorted(p["new"])
    if p["problems"]:
        return {**rec, "result": "BLOCKED", "problems": p["problems"]}
    if not p["new"]:
        return {**rec, "result": "NOOP"}
    if not apply:
        return {**rec, "result": "DRY_OK"}

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    (BACKUP_DIR / f"{sku}.live.json").write_text(
        json.dumps({"inventory": inventory, "offer": offer}, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    offer_id = offer.get("offerId")
    wrote_inv = wrote_offer = False
    try:
        if "inventory" in p["new"]:
            payload = sanitize_inventory_payload(
                cs.replace_inventory_product_fields(inventory, description=p["new"]["inventory"])
            )
            resp = _put_inventory_snapshot(ebay, sku, payload)
            if getattr(resp, "status_code", 200) not in (200, 204):
                raise RuntimeError(f"inventory PUT {resp.status_code}: {getattr(resp, 'text', '')[:300]}")
            wrote_inv = True
        if "offer" in p["new"]:
            wrote_offer = True  # a failed PUT may still have partially applied; restore either way
            _update_offer_description_only(ebay, offer_id, p["new"]["offer"])
        _publish_offer_checked(ebay, offer_id)

        inv2, off2 = _fetch_live_listing_context(ebay, sku, expected_listing_id=listing_id)
        live_texts = [
            str(((inv2 or {}).get("product") or {}).get("description") or ""),
            str((off2 or {}).get("listingDescription") or ""),
        ]
        left = [row for t in live_texts for row in find_raw_attribute_bullets(t) + _bad_bullets(t)]
        if left:
            raise RuntimeError(f"read back still has raw rows: {left[:3]}")
        if "offer" in p["new"] and not live_texts[1]:
            raise RuntimeError("read back offer description is empty")
        rec["offer_status_after"] = (off2 or {}).get("status")
    except Exception as exc:
        rec["error"] = str(exc)[:300]
        if wrote_inv or wrote_offer:
            try:
                if wrote_inv:
                    _put_inventory_snapshot(ebay, sku, inventory)
                if wrote_offer:
                    _update_offer_description_only(ebay, offer_id, descs["offer"])
                _publish_offer_checked(ebay, offer_id)
                rec["result"] = "ROLLED_BACK"
            except Exception as rexc:
                rec["result"] = "ROLLBACK_FAILED"
                rec["rollback_error"] = str(rexc)[:300]
        else:
            rec["result"] = "WRITE_FAILED"
        return rec

    row = conn.execute("SELECT optimization, logs FROM collected_products WHERE sku=?", (sku,)).fetchone()
    if row:
        opt = _json(row[0])
        (BACKUP_DIR / f"{sku}.db.json").write_text(row[0] or "", encoding="utf-8")
        new_db_desc, db_removed = strip_raw_attribute_bullets(str(opt.get("description") or ""))
        if db_removed:
            opt["description"] = new_db_desc
        logs = _json(row[1]) or []
        if not isinstance(logs, list):
            logs = []
        logs.append({"event": "raw_attribute_bullets_fix", "sku": sku, "removed": p["removed"],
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
            if r["code"] == "raw_attribute_row_in_bullets" and r["status"] == "PUBLISHED":
                seen.setdefault(r["sku"], r["listing_id"])
    return list(seen.items())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--scan", default=str(DEFAULT_SCAN))
    parser.add_argument("--only", nargs="*", help="limit to these SKUs")
    parser.add_argument("--skip", nargs="*", default=[], help="skip these SKUs")
    parser.add_argument("--supplier-dump", action="store_true", help="also drop CJK / raw-run spec-dump bullets")
    parser.add_argument("--targets", nargs="*", default=[], metavar="SKU=LISTING_ID",
                        help="explicit targets instead of the scan CSV")
    parser.add_argument("--out", default=str(ROOT / "reports" / "raw_attribute_bullets_fix_20261213.json"))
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
    global SUPPLIER_DUMP
    SUPPLIER_DUMP = args.supplier_dump
    base = [tuple(t.split("=", 1)) for t in args.targets] if args.targets else load_targets(Path(args.scan))
    targets = [(s, l) for s, l in base if (not args.only or s in args.only) and s not in args.skip]
    results = []
    for sku, listing_id in targets:
        rec = run_one(conn, ebay, sku, listing_id, args.apply)
        print(f"{rec['result']:<16} {sku} fields={rec.get('fields')} removed={len(rec.get('removed') or [])} "
              f"{rec.get('problems') or rec.get('error') or ''}")
        results.append(rec)
    conn.close()
    Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    counts: dict[str, int] = {}
    for r in results:
        counts[r["result"]] = counts.get(r["result"], 0) + 1
    print(json.dumps(counts), "| report:", args.out, "| backups:", BACKUP_DIR if args.apply else "-")
    return 1 if any(r["result"] in {"ROLLBACK_FAILED", "ROLLED_BACK", "WRITE_FAILED"} for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
