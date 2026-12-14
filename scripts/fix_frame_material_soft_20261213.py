"""Fix the 24 live listings whose Frame Material holds a soft material while the
source names the real (rigid) frame material — `frame_material_soft` BLOCKERs
from scripts/scan_source_spec_consistency.py (2026-12-13).

Each target value is hand-checked against the source (explicit Frame Material
fields first, then "... Frame" in the source title, then the rigid Main
Material).  Only the Frame Material aspect changes.

Flow per SKU (same as backfill_vanity_qc_fixes.py):
  live read -> backup -> inventory PUT -> publish_offer -> read back ->
  rule re-check -> DB sync; any failure after the write restores the backup.

Default is dry-run.  --apply writes.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TS = datetime.now().strftime("%Y%m%d_%H%M%S")
BACKUP_DIR = ROOT / "logs" / "repair_backups" / f"frame_material_soft_{TS}"
DB_PATH = ROOT / "ebay_collection.db"

REMOVE = None  # drop the aspect (only when the category does not require it)

# sku -> (listing_id, new Frame Material, source evidence)
TARGETS: dict[str, tuple[str, str | None, str]] = {
    "N759P307029F": ("366401692206", "Rubberwood", "title: 'with Rubberwood Frame'"),
    "W2530P419005": ("366408748266", "Solid Wood", "title: 'with Solid Wood Frame'"),
    "W3244P487860": ("366472120283", "Rubberwood", "Main Material: Fabric,Foam,Rubber Wood; title 'Wooden Dining Chairs'"),
    "W3244P392827": ("366472105974", "Rubberwood", "Main Material: Fabric,Foam,Rubber Wood; title 'Wooden Dining Chairs'"),
    "W1803P508580": ("366523388460", "Metal", "attr Frame Material: Metal"),
    "N767P263678G": ("366523356779", "Solid Wood", "Main Material: Fabric,Solid Wood"),
    "N767P366257E": ("366513150572", "Solid Wood", "title: 'with Natural Solid Wood Frame'"),
    "N767P366257W": ("366513156254", "Solid Wood", "title: 'with Black Solid Wood Frame'"),
    "W3163P269205": ("366518098896", "Plywood, Iron", "spec table Frame Material: 'Plywood+lron Frame'"),
    "W2530P419012": ("366523395493", "Solid Wood", "title: 'with Solid Wood Frame'"),
    "N752P271804C": ("366738798763", "Rubberwood", "Main Material / Material: Rubber Wood"),
    "N752P331360B": ("366738801860", "Plywood, Rubberwood", "spec table: 'Chairtop: fabric+plywood+foam Chair Legs: Rubber wood'"),
    "W808P541541": ("366739166451", REMOVE, "Main Material: Particle Board (the top) — frame material not stated"),
    "W210P537524": ("366738837474", "Metal", "attr 'Chair Upholstery Material': Metal (mislabelled frame field)"),
    "N842P491825B": ("366738811563", "Rubberwood", "spec table Material: Foam + Rubberwood"),
    "N752P368504P": ("366738805186", "Solid Wood", "title: 'Solid Wood Frame'"),
    "W3916P500049": ("366738891599", "Solid Wood", "Main Material: Solid Wood"),
    "N701P229016B": ("366738746836", "Metal", "attr Bed Frame Material: Metal"),
    "W3590P453803": ("366738876853", "Metal", "Main Material: Metal,PE Rattan,Teddy"),
    "N842S000825B": ("366738815065", "Rubberwood", "spec table Material: Foam + Rubberwood"),
    "N752P317335A": ("366738799907", "Rubberwood", "spec table Material: Rubber wood"),
    "W636P566621": ("366739109531", "Metal", "attr Bed Frame Material: Metal; title 'with Metal Frame'"),
    "N752P494101P": ("366738708883", "Rubberwood", "spec table Material: Rubber Wood + Foam"),
    "W39550123": ("366736193198", "Solid Wood, Plywood", "spec table Frame Material: 'Solid +PlyWood'"),
}


def _json(value):
    try:
        return json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}


def _new_aspects(aspects: dict, value: str | None) -> dict:
    out = dict(aspects)
    if value is None:
        out.pop("Frame Material", None)
    else:
        out["Frame Material"] = [value]
    return out


def run_one(conn, ebay, sku: str, apply: bool) -> dict:
    from scripts.backfill_vanity_qc_fixes import sanitize_inventory_payload
    from src.services.live_listing_writes import (
        _claim_strip_required_aspect_names,
        _fetch_live_listing_context,
        _publish_offer_checked,
        _put_inventory_snapshot,
    )
    from src.utils import claim_strip as cs
    from src.utils.source_spec_consistency import find_soft_frame_material, parse_source_spec_table

    listing_id, value, evidence = TARGETS[sku]
    rec = {"sku": sku, "listing_id": listing_id, "target": value, "evidence": evidence}
    row = conn.execute(
        "SELECT description, attributes, optimization FROM collected_products WHERE sku=?", (sku,)
    ).fetchone()
    if row is None:
        return {**rec, "result": "NO_DB_ROW"}
    source_desc, attrs_json, opt_json = row
    opt = _json(opt_json)

    inventory, offer = _fetch_live_listing_context(ebay, sku, expected_listing_id=listing_id)
    if not inventory or not offer:
        return {**rec, "result": "NO_LIVE"}
    live_lid = str((offer.get("listing") or {}).get("listingId") or "")
    if live_lid and live_lid != listing_id:
        return {**rec, "result": "LISTING_MISMATCH", "live_listing_id": live_lid}

    product = inventory.get("product") or {}
    aspects = dict(product.get("aspects") or {})
    rec["before"] = aspects.get("Frame Material")
    if value is None:
        required = _claim_strip_required_aspect_names(str(offer.get("categoryId") or opt.get("categoryId") or ""))
        if required is None or "Frame Material" in required:
            return {**rec, "result": "SKIP_REQUIRED_OR_UNKNOWN", "required": required}
    new_aspects = _new_aspects(aspects, value)
    if new_aspects == aspects:
        return {**rec, "result": "NOOP"}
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
        recheck = find_soft_frame_material(
            live_aspects, spec_table=parse_source_spec_table(source_desc or ""), attributes=_json(attrs_json)
        )
        if recheck is not None:
            raise RuntimeError(f"rule still fires: {recheck.message}")
    except Exception as exc:
        rec["error"] = str(exc)[:300]
        if wrote:
            try:
                r = _put_inventory_snapshot(ebay, sku, inventory)
                _publish_offer_checked(ebay, offer_id)
                rec["result"] = "ROLLED_BACK" if getattr(r, "status_code", 200) in (200, 204) else "ROLLBACK_FAILED"
            except Exception as rexc:
                rec["result"] = "ROLLBACK_FAILED"
                rec["rollback_error"] = str(rexc)[:300]
        else:
            rec["result"] = "WRITE_FAILED"
        return rec

    opt_aspects = opt.get("aspects") if isinstance(opt.get("aspects"), dict) else {}
    opt["aspects"] = _new_aspects(opt_aspects, value)
    opt.setdefault("_manual_qc_fix_20261213", {})["frame_material"] = {
        "before": rec["before"], "after": value, "evidence": evidence,
    }
    logs = _json(conn.execute("SELECT logs FROM collected_products WHERE sku=?", (sku,)).fetchone()[0]) or []
    if not isinstance(logs, list):
        logs = []
    logs.append({"event": "frame_material_soft_fix", "sku": sku, "before": rec["before"], "after": value,
                 "at": datetime.now().isoformat()})
    conn.execute(
        "UPDATE collected_products SET optimization=?, logs=?, updated_at=CURRENT_TIMESTAMP WHERE sku=?",
        (json.dumps(opt, ensure_ascii=False), json.dumps(logs, ensure_ascii=False), sku),
    )
    conn.commit()
    return {**rec, "result": "DONE"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--only", nargs="*", help="limit to these SKUs")
    parser.add_argument("--out", default=str(ROOT / "reports" / "frame_material_soft_fix_20261213.json"))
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
    skus = args.only or list(TARGETS)
    results = []
    for sku in skus:
        rec = run_one(conn, ebay, sku, args.apply)
        print(f"{rec['result']:<24} {sku} {rec.get('before')} -> {rec.get('target')} {rec.get('error', '')}")
        results.append(rec)
    conn.close()
    Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    counts: dict[str, int] = {}
    for r in results:
        counts[r["result"]] = counts.get(r["result"], 0) + 1
    print(json.dumps(counts), "| report:", args.out, "| backups:", BACKUP_DIR if args.apply else "-")
    bad = {"ROLLBACK_FAILED", "ROLLED_BACK", "WRITE_FAILED"}
    return 1 if any(r["result"] in bad for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
