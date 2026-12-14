"""Strip furniture-template item specifics from three caster listings
(category 257894 Casters, 2026-12-13).

They were the MANUAL leftovers of fix_frame_material_unsourced_20261213.py:
Casters has no required aspects, so that script's required-aspect lookup
returned None and it would not decide.  Checked by hand against the source:

- Frame Material Pu / Foam: the source only says the rig is "Zinc Plated" and
  never names its metal, so nothing sourced can replace it -> remove.
- Upholstery Material Pu / Foam: a caster has no upholstery -> remove.
- W465P453622 also carries untranslated specifics (颜色, 材质), an Item Code
  of another SKU (Y31-W465P453634) and Brand Name "Unbranded" against Brand
  AquaVerve -> remove.  W465P453639 lists Features "With Cushion" -> drop it.
- Material (PU, from the source attributes) stays.

Flow per SKU: live read -> backup -> inventory PUT -> publish_offer -> buyer
page (GetItem) must no longer show the removed specifics, else roll back ->
DB sync.  Default dry-run; --apply writes; --only limits SKUs.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB_PATH = ROOT / "ebay_collection.db"
BACKUP_DIR = ROOT / "logs" / "repair_backups" / f"caster_aspects_{datetime.now():%Y%m%d_%H%M%S}"

TARGETS = {
    "W465P453640": {"remove": ["Frame Material", "Upholstery Material"], "drop_values": {}},
    "W465P453639": {"remove": ["Frame Material", "Upholstery Material"], "drop_values": {"Features": ["With Cushion"]}},
    "W465P453622": {
        "remove": ["Frame Material", "Upholstery Material", "颜色", "材质", "Item Code", "Brand Name"],
        "drop_values": {},
    },
}


def transform(aspects: dict, spec: dict) -> dict:
    out = {k: list(v) if isinstance(v, list) else v for k, v in aspects.items() if k not in spec["remove"]}
    for name, drop in spec["drop_values"].items():
        if isinstance(out.get(name), list):
            kept = [v for v in out[name] if v not in drop]
            if kept:
                out[name] = kept
            else:
                out.pop(name)
    return out


def page_problems(page_aspects: dict, spec: dict) -> list[str]:
    bad = [n for n in spec["remove"] if n in page_aspects]
    for name, drop in spec["drop_values"].items():
        bad += [f"{name}={v}" for v in page_aspects.get(name, []) if v in drop]
    return bad


def run_one(conn, ebay, trading, recheck, sku: str, spec: dict, apply: bool) -> dict:
    from scripts.backfill_vanity_qc_fixes import sanitize_inventory_payload
    from src.services.live_listing_writes import (
        _fetch_live_listing_context,
        _publish_offer_checked,
        _put_inventory_snapshot,
    )
    from src.utils import claim_strip as cs

    listing_id, opt_json, logs_json = conn.execute(
        "SELECT listing_id, optimization, logs FROM collected_products WHERE sku=?", (sku,)
    ).fetchone()
    rec: dict = {"sku": sku, "listing_id": listing_id}
    inventory, offer = _fetch_live_listing_context(ebay, sku, expected_listing_id=listing_id)
    if not inventory or not offer:
        return {**rec, "result": "NO_LIVE"}
    aspects = dict((inventory.get("product") or {}).get("aspects") or {})
    page = recheck._fetch_page_content(trading, listing_id)
    if page is None:
        return {**rec, "result": "PAGE_FETCH_FAILED"}
    rec["page_before"] = page_problems(page["aspects"], spec)
    new_aspects = transform(aspects, spec)
    rec["changed"] = {k: [aspects.get(k), new_aspects.get(k)] for k in set(aspects) | set(new_aspects)
                      if aspects.get(k) != new_aspects.get(k)}
    if not rec["page_before"] and not rec["changed"]:
        return {**rec, "result": "NOOP"}
    if not apply:
        return {**rec, "result": "DRY_OK"}

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    (BACKUP_DIR / f"{sku}.live.json").write_text(
        json.dumps({"inventory": inventory, "offer": offer}, ensure_ascii=False, indent=1), encoding="utf-8")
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
        deadline = time.time() + 90
        while True:
            page = recheck._fetch_page_content(trading, listing_id)
            rec["page_after"] = None if page is None else page_problems(page["aspects"], spec)
            if rec["page_after"] == [] or time.time() >= deadline:
                break
            time.sleep(10)
        if rec["page_after"] != []:
            raise RuntimeError(f"buyer page still shows {rec['page_after']}")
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

    opt = json.loads(opt_json or "{}")
    if isinstance(opt.get("aspects"), dict):
        opt["aspects"] = transform(opt["aspects"], spec)
    logs = json.loads(logs_json or "[]")
    if not isinstance(logs, list):
        logs = []
    logs.append({"event": "caster_furniture_aspects_fix", "sku": sku, "changed": rec["changed"],
                 "at": datetime.now().isoformat()})
    conn.execute(
        "UPDATE collected_products SET optimization=?, logs=?, updated_at=CURRENT_TIMESTAMP WHERE sku=?",
        (json.dumps(opt, ensure_ascii=False), json.dumps(logs, ensure_ascii=False), sku),
    )
    conn.commit()
    return {**rec, "result": "DONE"}


def main() -> int:
    import importlib.util

    from dotenv import load_dotenv

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--only", nargs="*")
    args = parser.parse_args()

    load_dotenv(ROOT / ".env", override=True)
    from src.clients.real_ebay_client import create_real_ebay_client

    spec = importlib.util.spec_from_file_location("order_source_recheck", ROOT / "scripts" / "order_source_recheck.py")
    recheck = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(recheck)
    ebay = create_real_ebay_client("PRODUCTION")
    trading = recheck._make_trading_client()
    conn = sqlite3.connect(str(DB_PATH))
    results = []
    for sku, target in TARGETS.items():
        if args.only and sku not in args.only:
            continue
        rec = run_one(conn, ebay, trading, recheck, sku, target, args.apply)
        results.append(rec)
        print(json.dumps(rec, ensure_ascii=False))
    conn.close()
    out = ROOT / "reports" / "caster_aspects_fix_20261213.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    bad = [r for r in results if r["result"] not in ("DONE", "DRY_OK", "NOOP")]
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
