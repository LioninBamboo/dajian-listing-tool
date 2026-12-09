#!/usr/bin/env python3
"""Fix live item specifics that carry a category template default the source
contradicts (found by scan_template_default_aspects.py, 2026-12-08).

DRY RUN by default: reads live inventory + offer, checks the live value still
equals the expected wrong value, and prints the exact aspect change plus any
place the stale value also appears in the live descriptions.

``--apply`` (only after user approval): backup -> inventory snapshot PUT with
only that one aspect changed -> publish_offer -> read back (rollback to the
snapshot if the read-back is wrong) -> update the DB optimization aspect so
later audits do not push the old value back.

Run with the store's own venv python::

    <store>/.venv/Scripts/python.exe scripts/fix_template_default_contradictions.py --root <store>
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from copy import deepcopy
from datetime import datetime
from pathlib import Path

# sku -> (store folder name, aspect, expected live value, new value, evidence)
FIXES = {
    "W5008P588812": ("Dajian_Listing_Tool", "Number of Lights", "6", "30",
                     'source title/description: "30-Light"'),
    "W311S00068": ("Dajian_Listing_Tool", "Compatible Mattress Size", "Queen", "Twin",
                   'source title: "Multi-function Twin Metal Loft Bed"'),
    "W1162P549521": ("Dajian_Listing_Tool", "Color", "Black", "Green",
                     'source title "... Queen size, Green"; source Main Color "Black,Green"'),
    "W1162P549498": ("Dajian_Listing_Tool", "Color", "Black", "White",
                     'source title "... Queen size, White"; source Main Color "Black,White"'),
    "W465P241323": ("GrovePop_Listing_Tool", "Cutting Width", "14 in", "16 in",
                    'source title "16in Push Lawn Mower"; description "16\\" Cutting width"'),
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
    ap.add_argument("--sku", action="append", help="limit to these SKUs")
    ap.add_argument("--apply", action="store_true", help="WRITE to eBay (needs user approval)")
    args = ap.parse_args()

    root = Path(args.root).resolve()
    todo = {s: f for s, f in FIXES.items() if f[0] == root.name and (not args.sku or s in args.sku)}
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

    for sku, (_store, aspect, old, new, evidence) in todo.items():
        row = ro.execute("select listing_id, optimization from collected_products where sku=?", (sku,)).fetchone()
        rec = {"sku": sku, "aspect": aspect, "old": old, "new": new, "evidence": evidence, "problems": []}
        report.append(rec)
        inventory, offer = _fetch_live_listing_context(ebay, sku, expected_listing_id=row["listing_id"])
        if not inventory or not offer:
            rec["result"] = "NO_LIVE"
            continue
        rec["listing_id"] = (offer.get("listing") or {}).get("listingId")
        rec["offer_status"] = offer.get("status")
        if str(rec["listing_id"]) != str(row["listing_id"]):
            rec["problems"].append(f"listing id db {row['listing_id']} vs live {rec['listing_id']}")
        aspects = (inventory.get("product") or {}).get("aspects") or {}
        live_vals = aspects.get(aspect) or []
        rec["live_before"] = live_vals
        if [_norm(v) for v in live_vals] != [_norm(old)]:
            rec["problems"].append(f"live {aspect}={live_vals!r}, expected [{old!r}]; not touching")
        # Other aspects that also say the old value (shown, not changed).
        rec["other_aspects_with_old_value"] = {
            k: v for k, v in aspects.items() if k != aspect and any(_norm(x) == _norm(old) for x in v)
        }
        rec["stale_in_inventory_description"] = stale_mentions(
            aspect, old, (inventory.get("product") or {}).get("description") or "")
        rec["stale_in_offer_description"] = stale_mentions(aspect, old, offer.get("listingDescription") or "")
        opt = json.loads(row["optimization"] or "{}")
        rec["db_before"] = (opt.get("aspects") or {}).get(aspect)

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
        new_inv["product"]["aspects"][aspect] = [new]
        resp = _put_inventory_snapshot(ebay, sku, new_inv)
        if getattr(resp, "status_code", 0) not in (200, 204):
            rec["result"] = f"PUT_FAILED {resp.status_code}: {resp.text[:200]}"
            continue
        try:
            _publish_offer_checked(ebay, offer["offerId"])
            inv2, _off2 = _fetch_live_listing_context(ebay, sku, expected_listing_id=row["listing_id"])
            after = ((inv2 or {}).get("product") or {}).get("aspects") or {}
            rec["live_after"] = after.get(aspect)
            if after.get(aspect) != [new]:
                raise RuntimeError(f"read back {aspect}={after.get(aspect)!r}")
            changed = {k for k in set(after) | set(aspects) if k != aspect and after.get(k) != aspects.get(k)}
            if changed:
                raise RuntimeError(f"read back changed other aspects: {sorted(changed)}")
        except Exception as exc:  # roll back to the snapshot
            _put_inventory_snapshot(ebay, sku, sanitize_weight(deepcopy(inventory)))
            try:
                _publish_offer_checked(ebay, offer["offerId"])
            except Exception:
                pass
            rec["result"] = f"ROLLED_BACK: {exc}"
            continue
        rw = sqlite3.connect(str(db_path))
        opt.setdefault("aspects", {})[aspect] = [new]
        logs = json.loads(rw.execute("select logs from collected_products where sku=?", (sku,)).fetchone()[0] or "[]")
        if not isinstance(logs, list):
            logs = []
        logs.append(f"template-default fix: {aspect} {old} -> {new} ({evidence}) at {datetime.now().isoformat()}")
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
