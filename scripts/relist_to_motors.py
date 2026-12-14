"""Move a main-store listing into an eBay Motors category (category tree 100).

An offer's marketplace cannot change, and Motors categories only accept
Motors-marketplace offers, so this is a relist: a new EBAY_MOTORS offer for the
same SKU is published (new listing ID) and the old EBAY_US offer is withdrawn.

Default is a read-only dry run. --apply (only after user approval), per SKU:
backup -> inventory PUT with the Motors aspects -> create + publish the
EBAY_MOTORS offer -> GetItem the new listing -> withdraw and delete the old
EBAY_US offer (a leftover unpublished US offer could be republished later and
duplicate the item) -> GetItem the old listing -> DB update. A failure before
the old offer is withdrawn rolls back: the new offer is withdrawn/deleted and
the inventory snapshot restored.

    python scripts/relist_to_motors.py --root <store checkout>
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sqlite3
import sys
import time
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import requests

# Inventory API MarketplaceEnum spells it EBAY_MOTORS (Taxonomy/Account use EBAY_MOTORS_US).
MOTORS_MARKETPLACE = "EBAY_MOTORS"
_MOTORS_NAMES = {"EBAY_MOTORS", "EBAY_MOTORS_US"}
UPC_UNAVAILABLE = "Does not apply"

# sku -> plan. Aspects are set/dropped on the shared inventory item.
MOVES = {
    "W465P288452": {
        "category": "179661",
        "category_name": "Service Ramps",  # eBay Motors > Automotive Tools & Supplies > Shop Equipment & Supplies > Service Ramps
        "set": {"Type": ["Flatstoppers"]},
        # Values that describe the wrong product or the old Crafts leaf.
        "drop": ["Room", "Indoor/Outdoor", "Department", "Age Group", "Suitable For", "Style"],
        "evidence": "4-pack tire saver ramps (flat-spot cradles) listed in Crafts > Other Art Supplies 16508",
    },
}


def _app_token() -> str:
    cred = base64.b64encode(f"{os.getenv('EBAY_APP_ID')}:{os.getenv('EBAY_CERT_ID')}".encode()).decode()
    r = requests.post(
        "https://api.ebay.com/identity/v1/oauth2/token",
        headers={"Authorization": f"Basic {cred}", "Content-Type": "application/x-www-form-urlencoded"},
        data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"},
        timeout=30,
    )
    return r.json()["access_token"]


def motors_aspect_rules(category: str) -> dict:
    h = {"Authorization": f"Bearer {_app_token()}"}
    base = "https://api.ebay.com/commerce/taxonomy/v1/category_tree/100"
    node = requests.get(f"{base}/get_category_subtree?category_id={category}", headers=h, timeout=60).json()
    leaf = bool(node.get("categorySubtreeNode", {}).get("leafCategoryTreeNode"))
    asp = requests.get(f"{base}/get_item_aspects_for_category?category_id={category}", headers=h, timeout=60).json()
    rules = {}
    for a in asp.get("aspects", []):
        c = a.get("aspectConstraint") or {}
        rules[a["localizedAspectName"]] = {
            "required": bool(c.get("aspectRequired")),
            "mode": c.get("aspectMode"),
            "card": c.get("itemToAspectCardinality"),
            "values": [v["localizedValue"] for v in a.get("aspectValues", [])],
        }
    return {"leaf": leaf, "aspects": rules}


def plan_move(sku: str, move: dict, inv: dict, offers: list, rules: dict, sold: int) -> dict:
    """Pure: build the dry-run plan and its problems from what was read."""
    problems = []
    us = [o for o in offers if o.get("marketplaceId") == "EBAY_US"]
    motors = [o for o in offers if o.get("marketplaceId") in _MOTORS_NAMES]
    if len(us) != 1 or us[0].get("status") != "PUBLISHED":
        problems.append(f"expected one PUBLISHED EBAY_US offer, found {[(o.get('offerId'), o.get('status')) for o in us]}")
    if motors:
        problems.append(f"a Motors offer already exists: {[o.get('offerId') for o in motors]}")
    if not rules["leaf"]:
        problems.append(f"{move['category']} is not a leaf in the Motors tree")

    before = dict((inv.get("product") or {}).get("aspects") or {})
    after = {k: v for k, v in before.items() if k not in move["drop"]}
    after.update(move["set"])
    # Motors names the part number "Manufacturer Part Number"; carry the item's MPN over.
    mpn = (inv.get("product") or {}).get("mpn") or (before.get("MPN") or [None])[0]
    if mpn and not after.get("Manufacturer Part Number"):
        after["Manufacturer Part Number"] = [mpn]
    for name, r in rules["aspects"].items():
        if r["required"] and not after.get(name):
            problems.append(f"required Motors aspect missing: {name}")
        vals = after.get(name) or []
        if r["card"] == "SINGLE" and len(vals) > 1:
            problems.append(f"{name} takes one value, has {vals}")
        if r["mode"] == "SELECTION_ONLY" and vals and not set(vals) <= set(r["values"]):
            problems.append(f"{name} values {vals} not in the Motors list")

    # Motors publish demands a UPC (eBay error "The UPC field is missing");
    # without a real one, eBay's own "Does not apply" is the accepted value.
    product = inv.get("product") or {}
    product_upc = None if (product.get("upc") or product.get("ean")) else [UPC_UNAVAILABLE]

    old = us[0] if us else {}
    new_offer = {
        "sku": sku,
        "marketplaceId": MOTORS_MARKETPLACE,
        "categoryId": move["category"],
        "price": ((old.get("pricingSummary") or {}).get("price") or {}).get("value"),
        "availableQuantity": old.get("availableQuantity"),
        "listingPolicies": old.get("listingPolicies"),
        "merchantLocationKey": old.get("merchantLocationKey"),
        "listingDescription_chars": len(old.get("listingDescription") or ""),
    }
    return {
        "sku": sku,
        "evidence": move["evidence"],
        "old_offer": old.get("offerId"),
        "old_listing": (old.get("listing") or {}).get("listingId"),
        "old_category": old.get("categoryId"),
        "sold_lines": sold,
        "aspects_dropped": {k: before[k] for k in move["drop"] if k in before},
        "aspects_set": {k: v for k, v in after.items() if before.get(k) != v},
        "product_upc_set": product_upc,
        "aspects_after": after,
        "new_offer": new_offer,
        "steps": [
            "back up the offer, inventory item and DB row",
            "PUT inventory item with the new aspects (the live EBAY_US listing also gets them)",
            f"POST offer on {MOTORS_MARKETPLACE}, category {move['category']}, same price/quantity/policies/description",
            "publish it -> new listing ID; GetItem the new listing",
            "withdraw the old EBAY_US offer (ends the old listing), then delete it so nothing republishes it",
            "GetItem the old listing: must be ended",
            "DB: listing_id, categoryId/liveCategoryId/categoryName, aspects",
        ],
        "problems": problems,
        "result": "DRY_OK" if not problems else "BLOCKED",
    }


def new_offer_payload(sku: str, move: dict, old: dict) -> dict:
    """The EBAY_MOTORS offer: the old offer's commercial terms, new marketplace and leaf."""
    payload = {
        "sku": sku,
        "marketplaceId": MOTORS_MARKETPLACE,
        "format": "FIXED_PRICE",
        "categoryId": move["category"],
        "availableQuantity": old.get("availableQuantity"),
        "pricingSummary": old.get("pricingSummary"),
        "listingPolicies": old.get("listingPolicies"),
        "merchantLocationKey": old.get("merchantLocationKey"),
        "listingDescription": old.get("listingDescription"),
    }
    for key in ("listingDuration", "includeCatalogProductDetails", "tax"):
        if old.get(key) is not None:
            payload[key] = old[key]
    return {k: v for k, v in payload.items() if v is not None}


def _headers(ebay) -> dict:
    return {"Authorization": f"Bearer {ebay.oauth.get_valid_token()}", "Content-Type": "application/json",
            "Content-Language": "en-US", "Accept": "application/json"}


def apply_move(root: Path, ebay, trading, sku: str, move: dict, plan: dict, inv: dict, old: dict,
               opt_raw: str, backup_dir: Path) -> None:
    from fix_template_default_contradictions import sanitize_weight
    from src.services.live_listing_writes import _publish_offer_checked, _put_inventory_snapshot

    backup_dir.mkdir(parents=True, exist_ok=True)
    (backup_dir / f"{sku}.live.json").write_text(
        json.dumps({"inventory": inv, "offer": old}, ensure_ascii=False, indent=1), encoding="utf-8")
    (backup_dir / f"{sku}.db.json").write_text(opt_raw or "", encoding="utf-8")

    new_inv = sanitize_weight(deepcopy(inv))
    new_inv["product"]["aspects"] = plan["aspects_after"]
    if plan.get("product_upc_set"):
        new_inv["product"]["upc"] = plan["product_upc_set"]
    new_offer_id = new_listing = None
    try:
        resp = _put_inventory_snapshot(ebay, sku, new_inv)
        if resp.status_code not in (200, 204):
            raise RuntimeError(f"inventory PUT {resp.status_code}: {resp.text[:300]}")
        r = ebay.session.post(f"{ebay.base_url}/sell/inventory/v1/offer", headers=_headers(ebay),
                              json=new_offer_payload(sku, move, old), timeout=60)
        if r.status_code not in (200, 201):
            raise RuntimeError(f"create Motors offer {r.status_code}: {r.text[:400]}")
        new_offer_id = r.json()["offerId"]
        plan["new_offer_id"] = new_offer_id
        new_listing = _publish_offer_checked(ebay, new_offer_id)["listingId"]
        plan["new_listing_id"] = new_listing
        got = None
        for _ in range(4):
            got = trading.get_item(str(new_listing)) or {}
            if str(got.get("category_id")) == move["category"]:
                break
            time.sleep(10)
        plan["new_listing_seen"] = {k: got.get(k) for k in ("category_id", "status", "title")}
        if str(got.get("category_id")) != move["category"]:
            raise RuntimeError(f"new listing category {got.get('category_id')}, expected {move['category']}")
        missing = [k for k, v in plan["aspects_set"].items() if (got.get("aspects") or {}).get(k) != v]
        if missing:
            raise RuntimeError(f"new listing lacks aspects {missing}")
    except Exception as exc:
        if new_offer_id:
            if new_listing:
                ebay.withdraw_offer(new_offer_id)
            ebay.delete_offer(new_offer_id)
        _put_inventory_snapshot(ebay, sku, sanitize_weight(deepcopy(inv)))
        plan["result"] = f"ROLLED_BACK: {exc}"
        return

    # The Motors listing is live; from here on, failures are reported, not rolled back.
    if not ebay.withdraw_offer(old["offerId"]):
        plan["problems"].append(f"old offer {old['offerId']} NOT withdrawn: two live listings, end it by hand")
    elif not ebay.delete_offer(old["offerId"]):
        plan["problems"].append(f"old offer {old['offerId']} withdrawn but not deleted")
    old_seen = trading.get_item(str((old.get("listing") or {}).get("listingId"))) or {}
    plan["old_listing_status"] = old_seen.get("status")
    if old_seen.get("status") == "Active":
        plan["problems"].append("old listing still Active per GetItem")

    db_path = root / "ebay_collection.db"
    rw = sqlite3.connect(str(db_path), timeout=60)
    opt = json.loads(opt_raw or "{}")
    opt.update({"categoryId": move["category"], "liveCategoryId": move["category"],
                "categoryName": move["category_name"], "categoryApproved": True,
                "categoryApprovedId": move["category"], "aspects": plan["aspects_after"],
                "marketplaceId": MOTORS_MARKETPLACE})
    logs = json.loads(rw.execute("select logs from collected_products where sku=?", (sku,)).fetchone()[0] or "[]")
    if not isinstance(logs, list):
        logs = []
    logs.append(f"relisted to {MOTORS_MARKETPLACE} {move['category']} {move['category_name']}: "
                f"listing {plan['old_listing']} -> {new_listing} at {datetime.now().isoformat()}")
    rw.execute("UPDATE collected_products SET optimization=?, logs=?, listing_id=?, updated_at=CURRENT_TIMESTAMP WHERE sku=?",
               (json.dumps(opt, ensure_ascii=False), json.dumps(logs, ensure_ascii=False), str(new_listing), sku))
    rw.commit()
    rw.close()
    plan["result"] = "DONE" if not plan["problems"] else "DONE_WITH_PROBLEMS"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    root = Path(args.root).resolve()
    sys.path.insert(0, str(root))
    os.chdir(root)
    from dotenv import load_dotenv

    load_dotenv(root / ".env", override=True)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from scan_template_default_aspects import ReadOnlyTrading

    trading = ReadOnlyTrading(root)
    ebay = None
    if args.apply:
        from fix_template_default_contradictions import build_client

        ebay = build_client(root, True)
    token = trading.oauth.get_valid_token()
    backup_dir = root / "logs" / "repair_backups" / f"motors_relist_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    h = {"Authorization": f"Bearer {token}", "Content-Language": "en-US"}
    db = sqlite3.connect(f"file:{root / 'ebay_collection.db'}?mode=ro", uri=True)
    out = []
    for sku, move in MOVES.items():
        inv = requests.get(f"https://api.ebay.com/sell/inventory/v1/inventory_item/{sku}", headers=h, timeout=60).json()
        offers = requests.get("https://api.ebay.com/sell/inventory/v1/offer", params={"sku": sku}, headers=h, timeout=60).json().get("offers", [])
        sold = db.execute("select count(*) from finance_order_lines where sku=?", (sku,)).fetchone()[0]
        plan = plan_move(sku, move, inv, offers, motors_aspect_rules(move["category"]), sold)
        out.append(plan)
        if args.apply and plan["result"] == "DRY_OK":
            old = next(o for o in offers if o.get("marketplaceId") == "EBAY_US")
            opt_raw = db.execute("select optimization from collected_products where sku=?", (sku,)).fetchone()[0]
            apply_move(root, ebay, trading, sku, move, plan, inv, old, opt_raw, backup_dir)
    if args.apply:
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "report.json").write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")
    # ASCII-safe: a GBK console must not crash the run after live writes.
    print(json.dumps(out, indent=1, ensure_ascii=True))
    ok = {"DONE"} if args.apply else {"DRY_OK"}
    return 0 if all(p["result"] in ok for p in out) else 1


if __name__ == "__main__":
    sys.exit(main())
