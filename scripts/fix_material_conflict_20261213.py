"""Complete the Material aspect of live listings that copied a narrow supplier
attribute while the source spec table names more materials —
`source_material_conflict` hits of scripts/scan_source_spec_consistency.py
(2026-12-13).

New value = the canonical materials of the source spec table Material row,
plus any old listed material the supplier attributes also state, with generic
names dropped when a more specific one is present ("Glass" beside "Tempered
Glass").  A generic "Wood" is never kept next to an engineered wood: listing
"Wood" for particle board is what the rule exists to catch.

The SPECIFICATIONS-table "Material" row of the descriptions is rewritten too
when it states exactly the old materials.  Nothing else changes.

Flow per SKU (same as backfill_vanity_qc_fixes.py):
  live read -> backup -> inventory PUT -> offer description PUT (if its
  Material row changes) -> publish_offer -> read back + rule re-check -> DB sync.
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

from src.utils.source_spec_consistency import (  # noqa: E402
    _MATERIAL_HYPERNYMS,
    canonical_materials,
    find_source_material_conflict,
    parse_source_spec_table,
)

TS = datetime.now().strftime("%Y%m%d_%H%M%S")
BACKUP_DIR = ROOT / "logs" / "repair_backups" / f"material_conflict_{TS}"
DB_PATH = ROOT / "ebay_collection.db"
DEFAULT_SCAN = ROOT / "reports" / "source_spec_scan_20261213_after_fm_fix.csv"
MAX_ASPECT_LEN = 65
_ENGINEERED_WOOD = {"MDF", "HDF", "Particle Board", "Plywood", "Engineered Wood", "Wood Veneer",
                    "Rubberwood Veneer", "Acacia Veneer", "Ash Veneer", "Birch Veneer", "Oak Veneer", "Walnut Veneer"}
_HYPERNYMS = {**_MATERIAL_HYPERNYMS, "Engineered Wood": frozenset({"MDF", "HDF", "Particle Board", "Plywood"})}

_MATERIAL_ROW_RE = re.compile(
    r"(<tr\b[^>]*>\s*<td\b[^>]*>\s*Material\s*</td>\s*<td\b[^>]*>)(.*?)(</td>\s*</tr>)",
    re.IGNORECASE | re.DOTALL,
)


def _json(value):
    try:
        return json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}


def _first_text(value) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value if str(v or "").strip())
    return str(value or "")


def proposed_materials(table_material: str, old_listed: str, attr_material: str) -> list[str]:
    table = canonical_materials(table_material)
    attr = set(canonical_materials(attr_material))
    out = list(table)
    for m in canonical_materials(old_listed):
        if m in attr and m not in out:
            if m == "Wood" and any(x in _ENGINEERED_WOOD for x in out):
                continue
            out.append(m)
    # Drop a generic name when a more specific one it covers is present.
    return [m for m in out if not any(other != m and other in _HYPERNYMS.get(m, ()) for other in out)]


def rewrite_material_row(description: str, old_listed: str, new_value: str) -> tuple[str, bool]:
    old_set = set(canonical_materials(old_listed))
    changed = False

    def _sub(match: re.Match[str]) -> str:
        nonlocal changed
        cell = re.sub(r"<[^>]+>", " ", match.group(2))
        if set(canonical_materials(cell)) == old_set and old_set:
            changed = True
            return match.group(1) + new_value + match.group(3)
        return match.group(0)

    return _MATERIAL_ROW_RE.sub(_sub, description or ""), changed


def run_one(conn, ebay, sku: str, listing_id: str, apply: bool, override: str | None = None) -> dict:
    from scripts.backfill_vanity_qc_fixes import sanitize_inventory_payload
    from src.services.live_listing_writes import (
        _fetch_live_listing_context,
        _publish_offer_checked,
        _put_inventory_snapshot,
        _update_offer_description_only,
    )
    from src.utils import claim_strip as cs

    rec: dict = {"sku": sku, "listing_id": listing_id}
    row = conn.execute(
        "SELECT description, attributes, optimization, logs FROM collected_products WHERE sku=?", (sku,)
    ).fetchone()
    if row is None:
        return {**rec, "result": "NO_DB_ROW"}
    source_desc, attrs_json, opt_json, logs_json = row
    attrs = _json(attrs_json)
    table = parse_source_spec_table(source_desc or "")
    table_material = table.get("material") or table.get("main material") or ""
    attr_material = str(attrs.get("Material") or attrs.get("Main Material") or "")

    inventory, offer = _fetch_live_listing_context(ebay, sku, expected_listing_id=listing_id)
    if not inventory or not offer:
        return {**rec, "result": "NO_LIVE"}
    live_lid = str((offer.get("listing") or {}).get("listingId") or "")
    if listing_id and live_lid and live_lid != listing_id:
        return {**rec, "result": "LISTING_MISMATCH", "live_listing_id": live_lid}

    product = inventory.get("product") or {}
    aspects = dict(product.get("aspects") or {})
    if find_source_material_conflict(aspects, spec_table=table, attributes=attrs) is None:
        return {**rec, "result": "NOOP", "before": aspects.get("Material")}
    old_listed = _first_text(aspects.get("Material"))
    new_value = ", ".join(proposed_materials(table_material, old_listed, attr_material))
    if override:  # hand-checked value, e.g. the exact pre-regression value (2026-12-14)
        new_value = override
    rec.update(before=aspects.get("Material"), target=new_value, source=table_material)
    if not new_value or len(new_value) > MAX_ASPECT_LEN:
        return {**rec, "result": "BLOCKED", "problems": [f"value length {len(new_value)}"]}
    new_aspects = {**aspects, "Material": [new_value]}
    if find_source_material_conflict(new_aspects, spec_table=table, attributes=attrs) is not None:
        return {**rec, "result": "BLOCKED", "problems": ["rule still fires on the proposal"]}

    new_inv_desc, inv_row = rewrite_material_row(str(product.get("description") or ""), old_listed, new_value)
    old_offer_desc = str(offer.get("listingDescription") or "")
    new_offer_desc, offer_row = rewrite_material_row(old_offer_desc, old_listed, new_value)
    rec["material_row_rewritten"] = {"inventory": inv_row, "offer": offer_row}
    if not apply:
        return {**rec, "result": "DRY_OK"}

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    (BACKUP_DIR / f"{sku}.live.json").write_text(
        json.dumps({"inventory": inventory, "offer": offer}, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    (BACKUP_DIR / f"{sku}.db.json").write_text(opt_json or "", encoding="utf-8")
    offer_id = offer.get("offerId")
    wrote_inv = wrote_offer = False
    try:
        payload = sanitize_inventory_payload(
            cs.replace_inventory_product_fields(
                inventory, description=new_inv_desc if inv_row else None, aspects=new_aspects
            )
        )
        resp = _put_inventory_snapshot(ebay, sku, payload)
        if getattr(resp, "status_code", 200) not in (200, 204):
            raise RuntimeError(f"inventory PUT {resp.status_code}: {getattr(resp, 'text', '')[:300]}")
        wrote_inv = True
        if offer_row:
            wrote_offer = True
            _update_offer_description_only(ebay, offer_id, new_offer_desc)
        _publish_offer_checked(ebay, offer_id)

        inv2, off2 = _fetch_live_listing_context(ebay, sku, expected_listing_id=listing_id)
        live_aspects = ((inv2 or {}).get("product") or {}).get("aspects") or {}
        rec["after"] = live_aspects.get("Material")
        if rec["after"] != [new_value]:
            raise RuntimeError(f"read back Material={rec['after']}")
        if find_source_material_conflict(live_aspects, spec_table=table, attributes=attrs) is not None:
            raise RuntimeError("rule still fires after write")
        if offer_row and new_value not in str((off2 or {}).get("listingDescription") or ""):
            raise RuntimeError("read back offer description lacks the new Material row")
    except Exception as exc:
        rec["error"] = str(exc)[:300]
        if wrote_inv or wrote_offer:
            try:
                _put_inventory_snapshot(ebay, sku, inventory)
                if wrote_offer:
                    _update_offer_description_only(ebay, offer_id, old_offer_desc)
                _publish_offer_checked(ebay, offer_id)
                rec["result"] = "ROLLED_BACK"
            except Exception as rexc:
                rec["result"] = "ROLLBACK_FAILED"
                rec["rollback_error"] = str(rexc)[:300]
        else:
            rec["result"] = "WRITE_FAILED"
        return rec

    opt = _json(opt_json)
    opt_aspects = opt.get("aspects") if isinstance(opt.get("aspects"), dict) else {}
    opt["aspects"] = {**opt_aspects, "Material": [new_value]}
    if opt.get("description"):
        opt["description"], _ = rewrite_material_row(str(opt["description"]), old_listed, new_value)
    logs = _json(logs_json) or []
    if not isinstance(logs, list):
        logs = []
    logs.append({"event": "material_conflict_fix", "sku": sku, "before": rec["before"], "after": new_value,
                 "source": table_material, "at": datetime.now().isoformat()})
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
            if r["code"] == "source_material_conflict" and r["status"] == "PUBLISHED":
                seen.setdefault(r["sku"], r["listing_id"])
    return list(seen.items())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--scan", default=str(DEFAULT_SCAN))
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--skip", nargs="*", default=[])
    parser.add_argument("--set", nargs="*", default=[], metavar="SKU=VALUE", help="hand-checked Material")
    parser.add_argument("--out", default=str(ROOT / "reports" / "material_conflict_fix_20261213.json"))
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
    targets = [(s, l) for s, l in load_targets(Path(args.scan)) if (not args.only or s in args.only) and s not in args.skip]
    results = []
    overrides = dict(item.split("=", 1) for item in args.set)
    for sku, listing_id in targets:
        rec = run_one(conn, ebay, sku, listing_id, args.apply, overrides.get(sku))
        print(f"{rec['result']:<16} {sku} {rec.get('before')} -> {rec.get('target')!r} "
              f"row={rec.get('material_row_rewritten')} {rec.get('problems') or rec.get('error') or ''}")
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
