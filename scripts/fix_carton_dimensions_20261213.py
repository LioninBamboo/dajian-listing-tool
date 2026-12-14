"""Replace carton sizes shown as product sizes on 8 furniture listings
(2026-12-13).

All 8 have supplier "Assembled" L/W/H equal to the package L/W/H, i.e. the
supplier copied the carton.  The listings carried those numbers in the Item
L/W/H aspects, in the description's Overall Dimensions row and in sales copy
("Compact folded dimensions (18.5" x 9.4" x 17.7")", a 39.6"-tall dining
chair listed as 11" tall).  The true sizes come from the source text or from
the supplier's own dimension diagram among the listing photos:

  W640P443558  papasan chair   source "Dia.36.22" x 26.38"H"
  W1143P533624 dining chair    diagram 22.4 W, 27.2 D, 39.6 H
  W3189P538192 accent chair    diagram 31.3 W, 27.95 D, 30.31 H, 43.43 lb
  W2200P575430 sofa bed        diagram folded 34.7 x 34.7 x 30.0 (open 68.5 x 34.7)
  W3819P552816 chaise sofa     diagram 68.9 x 35.4 x 23.6
  W3819P552817 chaise sofa     diagram 68.9 x 35.4 x 23.6 (mirror version)
  W3204P581186 closet system   source title 72.8 x 17.7 D x 76.77 H
  W834P514621  curved sofa     diagram 88 x 33 x 29

The audit / order-recheck guard (suspect_source_dimensions) now treats
assembled == package as untrustworthy, so the source's carton numbers will
not be "fixed" back onto these listings.

Flow per SKU: live read -> every old string must be present -> backup ->
inventory PUT (title, aspects, description) -> offer description PUT ->
publish -> buyer page (GetItem) must show the new L/W/H and none of the old
dimension strings, else roll back -> DB sync.  Default dry-run; --apply
writes; --only limits SKUs.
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
BACKUP_DIR = ROOT / "logs" / "repair_backups" / f"carton_dimensions_{datetime.now():%Y%m%d_%H%M%S}"


def _dims(length, width, height):
    return {"Item Length": [f"{length} in"], "Item Width": [f"{width} in"], "Item Height": [f"{height} in"]}


TARGETS = {
    "W640P443558": {
        "aspects": _dims("36.2", "36.2", "26.4"),
        "remove": ["Seat Height"],
        "text": [("26.0 × 24.8 × 16.9 inches", "36.2 × 36.2 × 26.4 inches")],
        "gone": ["26.0 × 24.8", "16.9"],
    },
    "W1143P533624": {
        "aspects": _dims("27.2", "22.4", "39.6"),
        "text": [("23.6 × 23.2 × 11.0 inches", "27.2 × 22.4 × 39.6 inches")],
        "gone": ["23.6 × 23.2", "11.0 inches"],
    },
    "W3189P538192": {
        "aspects": {**_dims("27.95", "31.3", "30.31"), "Item Weight": ["43.43 lbs"]},
        "text": [("30.7 × 26.2 × 18.9 inches", "27.95 × 31.3 × 30.31 inches")],
        "gone": ["30.7 × 26.2", "18.9 inches"],
    },
    "W2200P575430": {
        "aspects": _dims("34.7", "34.7", "30.0"),
        "text": [
            ('Compact folded dimensions (18.5" × 9.4" × 17.7")',
             'Folded dimensions (34.7" × 34.7" × 30.0"; opens to 68.5" × 34.7")'),
            ("18.5 × 9.4 × 17.7 inches", "34.7 × 34.7 × 30.0 inches"),
        ],
        "gone": ["18.5", "9.4"],
    },
    "W3819P552816": {
        "aspects": _dims("68.9", "35.4", "23.6"),
        "title": ("38.6 in", "68.9 in"),
        "text": [
            ("Chaise Lounge 38.6 in White", "Chaise Lounge 68.9 in White"),
            ('At just 38.6" L × 14.6" W × 14.6" H', 'At 68.9" L × 35.4" W × 23.6" H'),
            ("38.6 × 14.6 × 14.6 inches", "68.9 × 35.4 × 23.6 inches"),
        ],
        "gone": ["38.6", "14.6"],
    },
    "W3819P552817": {
        "aspects": _dims("68.9", "35.4", "23.6"),
        "title": ("38.6 Inch", "68.9 Inch"),
        "text": [
            ("Chaise Lounge 38.6 Inch White", "Chaise Lounge 68.9 Inch White"),
            ('At just 38.6" L × 14.6" W × 14.6" H', 'At 68.9" L × 35.4" W × 23.6" H'),
            ("38.6 × 14.6 × 14.6 inches", "68.9 × 35.4 × 23.6 inches"),
        ],
        "gone": ["38.6", "14.6"],
    },
    "W3204P581186": {
        "aspects": {**_dims("72.8", "17.7", "76.8"), "Item Depth": ["17.7 in"]},
        "text": [
            ("Clothing Rack 31.5x17.7x6.5 in Black", "Clothing Rack 72.8x17.7x76.8 in Black"),
            ('Compact footprint (31.5"L × 17.7"W × 6.5"H) fits tight spaces like',
             'Overall size 72.8"L × 17.7"W × 76.8"H; suits spaces like'),
            ("31.5 × 17.7 × 6.5 inches", "72.8 × 17.7 × 76.8 inches"),
        ],
        "gone": ["31.5", "6.5"],
    },
    "W834P514621": {
        "aspects": _dims("88.0", "33.0", "29.0"),
        "text": [("15.0 × 15.0 × 43.0 inches", "88.0 × 33.0 × 29.0 inches")],
        "gone": ["15.0 × 15.0", "43.0"],
    },
}

# 2026-12-14: the daily source-parameter write-back (2026-12-13 21:19) rebuilt
# these descriptions from source and printed the carton again; the aspects
# stayed correct.  Only the Overall Dimensions row needs re-fixing.  Run with
# --retry.  The job itself was fixed in f2517dd so it will not recur.
RETRY_20261214: dict[str, dict] = {
    "W834P514621": {
        "aspects": _dims("88.0", "33.0", "29.0"),
        "text": [("15.0 × 15.0 × 43.0 inches", "88.0 × 33.0 × 29.0 inches")],
        "gone": ["15.0 × 15.0", "43.0"],
    },
    "W1143P533624": {
        "aspects": _dims("27.2", "22.4", "39.6"),
        "text": [("23.6 × 23.2 × 11.0 inches", "27.2 × 22.4 × 39.6 inches")],
        "gone": ["23.6 × 23.2", "11.0 inches"],
    },
    "W3819P552816": {
        "aspects": _dims("68.9", "35.4", "23.6"),
        "text": [("38.6 × 14.6 × 14.6 inches", "68.9 × 35.4 × 23.6 inches")],
        "gone": ["38.6 × 14.6", "14.6 × 14.6"],
    },
    "W3819P552817": {
        "aspects": _dims("68.9", "35.4", "23.6"),
        "text": [("38.6 × 14.6 × 14.6 inches", "68.9 × 35.4 × 23.6 inches")],
        "gone": ["38.6 × 14.6", "14.6 × 14.6"],
    },
}


def rewrite_text(text: str, pairs) -> tuple[str, list[str]]:
    """Apply replacements; report the old strings that were not found."""
    missing = []
    for old, new in pairs:
        if old in text:
            text = text.replace(old, new)
        else:
            missing.append(old)
    return text, missing


def leftovers(text: str, gone) -> list[str]:
    return [g for g in gone if g in text]


def transform_aspects(aspects: dict, spec: dict) -> dict:
    out = {k: v for k, v in aspects.items() if k not in spec.get("remove", [])}
    out.update(spec["aspects"])
    return out


def plan(sku: str, title: str, aspects: dict, offer_desc: str, inv_desc: str) -> dict:
    spec = TARGETS[sku]
    problems: list[str] = []
    new_title = title
    if spec.get("title"):
        old, new = spec["title"]
        if old not in title:
            problems.append(f"title lacks {old!r}")
        new_title = title.replace(old, new)
        if len(new_title) > 80:
            problems.append(f"title {len(new_title)} chars")
    new_offer, miss_offer = rewrite_text(offer_desc, spec["text"])
    if miss_offer:
        problems.append(f"offer description lacks {miss_offer}")
    new_inv = inv_desc
    if inv_desc:
        new_inv, _ = rewrite_text(inv_desc, spec["text"])
    for label, text in (("offer", new_offer), ("inventory", new_inv)):
        left = leftovers(text, spec["gone"])
        if left:
            problems.append(f"{label} description still has {left}")
    return {
        "title": new_title,
        "aspects": transform_aspects(aspects, spec),
        "offer_desc": new_offer,
        "inv_desc": new_inv,
        "problems": problems,
    }


def page_mismatch(page: dict, spec: dict, new_title: str) -> list[str]:
    bad = []
    for name, value in spec["aspects"].items():
        if page["aspects"].get(name) != value:
            bad.append(f"{name}={page['aspects'].get(name)}")
    bad += [f"{name} still shown" for name in spec.get("remove", []) if name in page["aspects"]]
    bad += [f"description has {g!r}" for g in leftovers(page["description"], spec["gone"])]
    if page["title"] != new_title:
        bad.append(f"title={page['title']!r}")
    return bad


def run_one(conn, ebay, trading, recheck, sku: str, apply: bool) -> dict:
    from scripts.backfill_vanity_qc_fixes import sanitize_inventory_payload
    from src.services.live_listing_writes import (
        _fetch_live_listing_context,
        _publish_offer_checked,
        _put_inventory_snapshot,
        _update_offer_description_only,
    )
    from src.utils import claim_strip as cs

    spec = TARGETS[sku]
    listing_id, opt_json, logs_json = conn.execute(
        "SELECT listing_id, optimization, logs FROM collected_products WHERE sku=?", (sku,)
    ).fetchone()
    rec: dict = {"sku": sku, "listing_id": listing_id}
    inventory, offer = _fetch_live_listing_context(ebay, sku, expected_listing_id=listing_id)
    if not inventory or not offer:
        return {**rec, "result": "NO_LIVE"}
    product = inventory.get("product") or {}
    aspects = dict(product.get("aspects") or {})
    offer_desc = str(offer.get("listingDescription") or "")
    inv_desc = str(product.get("description") or "")
    p = plan(sku, str(product.get("title") or ""), aspects, offer_desc, inv_desc)
    rec["changed"] = {k: [aspects.get(k), p["aspects"].get(k)] for k in set(aspects) | set(p["aspects"])
                      if aspects.get(k) != p["aspects"].get(k)}
    if p["title"] != product.get("title"):
        rec["title"] = [product.get("title"), p["title"]]
    if p["problems"]:
        return {**rec, "result": "BLOCKED", "problems": p["problems"]}
    if not apply:
        return {**rec, "result": "DRY_OK"}

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    (BACKUP_DIR / f"{sku}.live.json").write_text(
        json.dumps({"inventory": inventory, "offer": offer}, ensure_ascii=False, indent=1), encoding="utf-8")
    (BACKUP_DIR / f"{sku}.db.json").write_text(opt_json or "", encoding="utf-8")
    offer_id = offer.get("offerId")
    wrote_inv = wrote_offer = False
    try:
        payload = cs.replace_inventory_product_fields(
            inventory, aspects=p["aspects"], description=p["inv_desc"] if inv_desc else None)
        payload["product"]["title"] = p["title"]
        resp = _put_inventory_snapshot(ebay, sku, sanitize_inventory_payload(payload))
        if getattr(resp, "status_code", 200) not in (200, 204):
            raise RuntimeError(f"inventory PUT {resp.status_code}: {getattr(resp, 'text', '')[:300]}")
        wrote_inv = True
        wrote_offer = True
        _update_offer_description_only(ebay, offer_id, p["offer_desc"])
        _publish_offer_checked(ebay, offer_id)
        deadline = time.time() + 120
        while True:
            page = recheck._fetch_page_content(trading, listing_id)
            rec["page_after"] = ["page fetch failed"] if page is None else page_mismatch(page, spec, p["title"])
            if rec["page_after"] == [] or time.time() >= deadline:
                break
            time.sleep(10)
        if rec["page_after"] != []:
            raise RuntimeError(f"buyer page mismatch: {rec['page_after']}")
    except Exception as exc:
        rec["error"] = str(exc)[:300]
        if wrote_inv or wrote_offer:
            try:
                if wrote_inv:
                    _put_inventory_snapshot(ebay, sku, inventory)
                if wrote_offer:
                    _update_offer_description_only(ebay, offer_id, offer_desc)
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
        opt["aspects"] = transform_aspects(opt["aspects"], spec)
    if isinstance(opt.get("description"), str) and opt["description"]:
        opt["description"], _ = rewrite_text(opt["description"], spec["text"])
    if spec.get("title") and isinstance(opt.get("title"), str):
        opt["title"] = opt["title"].replace(*spec["title"])
    logs = json.loads(logs_json or "[]")
    if not isinstance(logs, list):
        logs = []
    logs.append({"event": "carton_dimensions_fix", "sku": sku, "changed": rec["changed"],
                 "title": rec.get("title"), "at": datetime.now().isoformat()})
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
    parser.add_argument("--retry", action="store_true", help="2026-12-14 targets (RETRY_20261214)")
    args = parser.parse_args()
    if args.retry:
        TARGETS.clear()
        TARGETS.update(RETRY_20261214)

    load_dotenv(ROOT / ".env", override=True)
    from src.clients.real_ebay_client import create_real_ebay_client

    spec = importlib.util.spec_from_file_location("order_source_recheck", ROOT / "scripts" / "order_source_recheck.py")
    recheck = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(recheck)
    ebay = create_real_ebay_client("PRODUCTION")
    trading = recheck._make_trading_client()
    conn = sqlite3.connect(str(DB_PATH))
    results = []
    for sku in TARGETS:
        if args.only and sku not in args.only:
            continue
        rec = run_one(conn, ebay, trading, recheck, sku, args.apply)
        results.append(rec)
        print(json.dumps(rec, ensure_ascii=False))
    conn.close()
    out = ROOT / "reports" / (
        f"carton_dimensions_fix_{'20261214_retry' if args.retry else '20261213'}{'_apply' if args.apply else ''}.json"
    )
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    return 1 if any(r["result"] not in ("DONE", "DRY_OK") for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
