"""Fix the live `bed_size_mismatch` BLOCKER the buyer-page rescan found (2026-12-13).

W5316S00040: Compatible Mattress Size shows "Twin" while the source (title, Size,
Bed Size, dimensions) and the live title all say Twin XL.  Only that aspect changes.

Flow: live read -> backup -> inventory PUT -> publish_offer -> buyer page check
(GetItem item specifics) -> DB sync; any failure after the write restores the backup.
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
BACKUP_DIR = ROOT / "logs" / "repair_backups" / f"bed_size_live_{TS}"
DB_PATH = ROOT / "ebay_collection.db"
ASPECT = "Compatible Mattress Size"

# sku -> (listing_id, new value, source evidence)
TARGETS = {
    "W5316S00040": ("366417759056", ["Twin XL"], "source title 'Twin XL size Loft Bed'; attr Bed Size: Twin XL"),
}


def _json(value):
    try:
        return json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}


def run_one(conn, ebay, trading, sku: str, apply: bool) -> dict:
    from scripts.backfill_vanity_qc_fixes import sanitize_inventory_payload
    from scripts.fix_frame_material_unsourced_20261213 import page_specific, wait_page_specific
    from src.services.live_listing_writes import (
        _fetch_live_listing_context,
        _publish_offer_checked,
        _put_inventory_snapshot,
    )
    from src.utils import claim_strip as cs

    listing_id, value, evidence = TARGETS[sku]
    rec = {"sku": sku, "listing_id": listing_id, "target": value, "evidence": evidence}
    row = conn.execute("SELECT optimization, logs FROM collected_products WHERE sku=?", (sku,)).fetchone()
    if row is None:
        return {**rec, "result": "NO_DB_ROW"}
    opt_json, logs_json = row
    inventory, offer = _fetch_live_listing_context(ebay, sku, expected_listing_id=listing_id)
    if not inventory or not offer:
        return {**rec, "result": "NO_LIVE"}
    live_lid = str((offer.get("listing") or {}).get("listingId") or "")
    if live_lid and live_lid != listing_id:
        return {**rec, "result": "LISTING_MISMATCH", "live_listing_id": live_lid}
    aspects = dict((inventory.get("product") or {}).get("aspects") or {})
    rec["before"] = aspects.get(ASPECT)
    rec["page_before"] = page_specific(trading, listing_id, ASPECT)
    if rec["before"] == value and rec["page_before"] == value:
        return {**rec, "result": "NOOP"}
    new_aspects = {**aspects, ASPECT: value}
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
        rec["page_after"] = wait_page_specific(trading, listing_id, ASPECT, value, timeout=120.0)
        if rec["page_after"] != value:
            raise RuntimeError(f"buyer page shows {ASPECT}={rec['page_after']}")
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

    opt = _json(opt_json)
    if isinstance(opt.get("aspects"), dict):
        opt["aspects"][ASPECT] = value
    logs = _json(logs_json) or []
    if not isinstance(logs, list):
        logs = []
    logs.append({"event": "bed_size_live_fix", "sku": sku, "before": rec["before"], "after": value,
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
    parser.add_argument("--out", default=str(ROOT / "reports" / "bed_size_live_fix_20261213.json"))
    args = parser.parse_args()

    import os
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=True)
    if (os.getenv("EBAY_ENVIRONMENT") or "PRODUCTION").strip().upper() != "PRODUCTION":
        print("ABORT: EBAY_ENVIRONMENT != PRODUCTION", file=sys.stderr)
        return 2
    from scripts.fix_frame_material_unsourced_20261213 import _trading_client
    from src.clients.real_ebay_client import create_real_ebay_client

    ebay = create_real_ebay_client("PRODUCTION")
    trading = _trading_client()
    conn = sqlite3.connect(str(DB_PATH))
    results = [run_one(conn, ebay, trading, sku, args.apply) for sku in TARGETS]
    conn.close()
    for r in results:
        print(f"{r['result']:<14} {r['sku']} {r.get('before')} / page {r.get('page_before')} -> {r['target']} "
              f"{r.get('error') or ''}")
    Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    return 1 if any(r["result"] in {"ROLLBACK_FAILED", "ROLLED_BACK", "WRITE_FAILED"} for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
