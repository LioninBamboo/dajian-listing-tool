#!/usr/bin/env python3
"""Fix live item specifics that carry a wrong category template default
(found by scan_template_default_aspects.py, 2026-12-08).

DRY RUN by default: reads live inventory + offer, checks each live value still
equals the expected wrong value, and prints the exact change plus any place the
stale value also appears in the live descriptions.

``--apply`` (only after user approval), per listing: backup -> inventory
snapshot PUT with only the listed aspects changed -> publish_offer -> read back
(rollback to the snapshot if the read-back is wrong) -> update the DB
optimization aspects so later audits do not push the old values back.

Run with the store's own venv python::

    <store>/.venv/Scripts/python.exe scripts/fix_template_default_contradictions.py --root <store> --batch b
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime
from pathlib import Path

MAIN, GP = "Dajian_Listing_Tool", "GrovePop_Listing_Tool"

# (store folder, sku, aspect, expected live values, new values or None = remove, evidence)
BATCHES = {
    # Applied 2026-12-08 17:14/17:15 (backups template_default_fix_20261208_1714*/1715*).
    "a": [
        (MAIN, "W5008P588812", "Number of Lights", ["6"], ["30"], 'title/description "30-Light"'),
        (MAIN, "W311S00068", "Compatible Mattress Size", ["Queen"], ["Twin"], 'title "Twin Metal Loft Bed"'),
        (MAIN, "W1162P549521", "Color", ["Black"], ["Green"], 'title "Queen size, Green"; Main Color "Black,Green"'),
        (MAIN, "W1162P549498", "Color", ["Black"], ["White"], 'title "Queen size, White"; Main Color "Black,White"'),
        (GP, "W465P241323", "Cutting Width", ["14 in"], ["16 in"], 'title "16in"; description "16\\" Cutting width"'),
    ],
    # Review of UNSUPPORTED template values, 2026-12-08.
    "b": [
        (GP, "W465142931", "Cutting Width", ["14 in"], ["16 in"], 'title "16-Inch 5-Blade Push Reel Lawn Mower"'),
        (GP, "W465142933", "Cutting Width", ["14 in"], ["16 in"], 'title "16-Inch 5-Blade Push Reel Lawn Mower"'),
        (GP, "W465142936", "Cutting Width", ["14 in"], ["16 in"], 'title "16-Inch 5-Blade Push Reel Lawn Mower"'),
        (MAIN, "W708P588175", "Shape", ["Rectangular"], ["Octagon"], 'title "Octagonal Geometric Mirror"'),
        (MAIN, "W1162P551685", "Set Includes", ["Dining Table & Chairs"], ["Dining Table", "Bench"],
         'title "L-Shaped Bench, Rectangular Table & Straight Bench"'),
        (MAIN, "W1162P551685", "Number of Pieces", ["5"], ["3"], 'title: table + L-shaped bench + straight bench'),
        (MAIN, "W1162P551817", "Set Includes", ["Dining Table & Chairs"], ["Dining Table", "Bench"],
         'title "L-Shaped Bench, Rectangular Table & Straight Bench"'),
        (MAIN, "W1162P551813", "Set Includes", ["Dining Table & Chairs"], ["Dining Table", "Bench"],
         'title "L-Shaped Bench, Rectangular Table & Straight Bench"'),
        (MAIN, "D163170157", "Door Type", ["Pivot"], ["Sliding"], 'title "Sliding Corner Shower Door"'),
        (MAIN, "W1675P484271", "Door Type", ["Pivot"], ["Sliding"], 'title "Double Sliding Shower Door"'),
        (MAIN, "W3131P380454", "Fuel Type", ["Propane"], ["Wood"], 'title "Wood-burning stove"'),
        (GP, "W3131P380454", "Fuel Type", ["Propane"], ["Wood"], 'title "Wood-burning stove"'),
        (GP, "W465P216801", "Fuel Type", ["Propane"], ["Charcoal"], 'title "Steel Charcoal Smoker"'),
        (GP, "W465P236467", "Fuel Type", ["Propane"], None, "cast iron griddle: no fuel of its own; optional aspect"),
        (GP, "W465P481875", "Fuel Type", ["Propane"], None, "foil broiler pans: no fuel; optional aspect"),
        (MAIN, "W3166P506394", "Type", ["Hutch"], ["Chicken Coop"], 'title "Wooden Chicken Coop"'),
        (MAIN, "W773P506125", "Type", ["Hutch"], ["Chicken Coop"], 'title "Wooden Chicken Coop with Outdoor Run"'),
        (MAIN, "B2766P488714", "Type", ["Task Chair"], ["Recliner"], 'title "Power Swivel Rocker Recliner Chair"'),
    ],
}


def _norm(v) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip().lower()


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def stale_mentions(aspect: str, old: str, html: str) -> list[str]:
    """Spec-table / sentence snippets in a description that state aspect=old."""
    text = _text(html)
    out = []
    label = re.escape(aspect)
    for m in re.finditer(rf"{label}\s*[:\-]?\s*{re.escape(old)}\b", text, re.I):
        out.append(text[max(0, m.start() - 30): m.end() + 30])
    return out


def sanitize_weight(inventory: dict) -> dict:
    pkg = inventory.get("packageWeightAndSize")
    if isinstance(pkg, dict) and isinstance(pkg.get("weight"), dict):
        try:
            value = float(pkg["weight"].get("value", 0))
        except (TypeError, ValueError):
            value = 0.0
        if value <= 0 or value > 2000:
            pkg.pop("weight", None)
        else:
            pkg["weight"] = {"value": round(value, 2), "unit": pkg["weight"].get("unit", "POUND")}
    return inventory


def build_client(root: Path, apply: bool):
    sys.path.insert(0, str(root))
    os.chdir(root)
    from dotenv import load_dotenv

    load_dotenv(root / ".env", override=True)
    from src.clients.real_ebay_client import RealEbayClient

    env = os.getenv("EBAY_ENVIRONMENT", "PRODUCTION")
    if apply:
        from src.services.ebay_auth import EbayOAuthService

        return RealEbayClient(EbayOAuthService(env), policy_manager=None)
    import importlib.util

    spec = importlib.util.spec_from_file_location("_fix_cro", root / "scripts" / "cro_daily_improve.py")
    cro = importlib.util.module_from_spec(spec)
    sys.modules["_fix_cro"] = cro
    spec.loader.exec_module(cro)
    oauth = cro.build_readonly_oauth(environment=env, token_db_path=root / "ebay_tokens.db")
    oauth.require_tokens()
    return cro.ReadOnlyEbayClient(RealEbayClient(oauth, policy_manager=None))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--batch", default="b", choices=sorted(BATCHES))
    ap.add_argument("--sku", action="append", help="limit to these SKUs")
    ap.add_argument("--apply", action="store_true", help="WRITE to eBay (needs user approval)")
    args = ap.parse_args()

    root = Path(args.root).resolve()
    todo: "OrderedDict[str, list]" = OrderedDict()
    for store, sku, aspect, old, new, evidence in BATCHES[args.batch]:
        if store == root.name and (not args.sku or sku in args.sku):
            todo.setdefault(sku, []).append({"aspect": aspect, "old": old, "new": new, "evidence": evidence})
    if not todo:
        print("no fixes for this store")
        return 0
    ebay = build_client(root, args.apply)
    from src.services.live_listing_writes import (
        _fetch_live_listing_context,
        _publish_offer_checked,
        _put_inventory_snapshot,
    )

    db_path = root / "ebay_collection.db"
    ro = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = root / "logs" / "repair_backups" / f"template_default_fix_{stamp}"
    report = []

    for sku, changes in todo.items():
        row = ro.execute("select listing_id, optimization from collected_products where sku=?", (sku,)).fetchone()
        rec = {"sku": sku, "changes": changes, "problems": []}
        report.append(rec)
        if row is None:
            rec["result"] = "NO_DB_ROW"
            continue
        inventory, offer = _fetch_live_listing_context(ebay, sku, expected_listing_id=row["listing_id"])
        if not inventory or not offer:
            rec["result"] = "NO_LIVE"
            continue
        rec["listing_id"] = (offer.get("listing") or {}).get("listingId")
        rec["offer_status"] = offer.get("status")
        if str(rec["listing_id"]) != str(row["listing_id"]):
            rec["problems"].append(f"listing id db {row['listing_id']} vs live {rec['listing_id']}")
        aspects = (inventory.get("product") or {}).get("aspects") or {}
        opt = json.loads(row["optimization"] or "{}")
        inv_desc = (inventory.get("product") or {}).get("description") or ""
        off_desc = offer.get("listingDescription") or ""
        for ch in changes:
            aspect, old = ch["aspect"], ch["old"]
            live_vals = aspects.get(aspect) or []
            ch["live_before"] = live_vals
            ch["db_before"] = (opt.get("aspects") or {}).get(aspect)
            if [_norm(v) for v in live_vals] != [_norm(v) for v in old]:
                rec["problems"].append(f"live {aspect}={live_vals!r}, expected {old!r}; not touching")
            ch["stale_in_inventory_description"] = [m for o in old for m in stale_mentions(aspect, o, inv_desc)]
            ch["stale_in_offer_description"] = [m for o in old for m in stale_mentions(aspect, o, off_desc)]

        if rec["problems"]:
            rec["result"] = "BLOCKED"
            continue
        if not args.apply:
            rec["result"] = "DRY_OK"
            continue

        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / f"{sku}.live.json").write_text(
            json.dumps({"inventory": inventory, "offer": offer}, ensure_ascii=False, indent=1), encoding="utf-8")
        (backup_dir / f"{sku}.db.json").write_text(row["optimization"] or "", encoding="utf-8")
        new_inv = sanitize_weight(deepcopy(inventory))
        expected = deepcopy(aspects)
        for ch in changes:
            if ch["new"] is None:
                new_inv["product"]["aspects"].pop(ch["aspect"], None)
                expected.pop(ch["aspect"], None)
            else:
                new_inv["product"]["aspects"][ch["aspect"]] = list(ch["new"])
                expected[ch["aspect"]] = list(ch["new"])
        resp = _put_inventory_snapshot(ebay, sku, new_inv)
        if getattr(resp, "status_code", 0) not in (200, 204):
            rec["result"] = f"PUT_FAILED {resp.status_code}: {resp.text[:200]}"
            continue
        try:
            _publish_offer_checked(ebay, offer["offerId"])
            inv2, _off2 = _fetch_live_listing_context(ebay, sku, expected_listing_id=row["listing_id"])
            after = ((inv2 or {}).get("product") or {}).get("aspects") or {}
            rec["live_after"] = {ch["aspect"]: after.get(ch["aspect"]) for ch in changes}
            diff = sorted(k for k in set(after) | set(expected) if after.get(k) != expected.get(k))
            if diff:
                raise RuntimeError(f"read back differs from expected on: {diff}")
        except Exception as exc:  # roll back to the snapshot
            _put_inventory_snapshot(ebay, sku, sanitize_weight(deepcopy(inventory)))
            try:
                _publish_offer_checked(ebay, offer["offerId"])
            except Exception:
                pass
            rec["result"] = f"ROLLED_BACK: {exc}"
            continue
        rw = sqlite3.connect(str(db_path))
        db_aspects = opt.setdefault("aspects", {})
        for ch in changes:
            if ch["new"] is None:
                db_aspects.pop(ch["aspect"], None)
            else:
                db_aspects[ch["aspect"]] = list(ch["new"])
        logs = json.loads(rw.execute("select logs from collected_products where sku=?", (sku,)).fetchone()[0] or "[]")
        if not isinstance(logs, list):
            logs = []
        for ch in changes:
            logs.append(f"template-default fix: {ch['aspect']} {ch['old']} -> {ch['new']} ({ch['evidence']}) "
                        f"at {datetime.now().isoformat()}")
        rw.execute("UPDATE collected_products SET optimization=?, logs=?, updated_at=CURRENT_TIMESTAMP WHERE sku=?",
                   (json.dumps(opt, ensure_ascii=False), json.dumps(logs, ensure_ascii=False), sku))
        rw.commit()
        rw.close()
        rec["result"] = "DONE"

    print(json.dumps(report, ensure_ascii=False, indent=1))
    if args.apply:
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
