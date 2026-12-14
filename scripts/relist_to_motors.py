"""Move a main-store listing into an eBay Motors category (category tree 100).

An offer's marketplace cannot change, and Motors categories only accept
EBAY_MOTORS_US offers, so this is a relist: a new EBAY_MOTORS_US offer for the
same SKU is published (new listing ID) and the old EBAY_US offer is withdrawn.

Default is a read-only dry run. --apply performs the writes (not implemented
until the dry run has been reviewed).

    python scripts/relist_to_motors.py --root <store checkout>
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sqlite3
import sys
from pathlib import Path

import requests

MOTORS_MARKETPLACE = "EBAY_MOTORS_US"

# sku -> plan. Aspects are set/dropped on the shared inventory item.
MOVES = {
    "W465P288452": {
        "category": "179661",  # eBay Motors > Automotive Tools & Supplies > Shop Equipment & Supplies > Service Ramps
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
    motors = [o for o in offers if o.get("marketplaceId") == MOTORS_MARKETPLACE]
    if len(us) != 1 or us[0].get("status") != "PUBLISHED":
        problems.append(f"expected one PUBLISHED EBAY_US offer, found {[(o.get('offerId'), o.get('status')) for o in us]}")
    if motors:
        problems.append(f"an EBAY_MOTORS_US offer already exists: {[o.get('offerId') for o in motors]}")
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
        "new_offer": new_offer,
        "steps": [
            "back up the offer, inventory item and DB row",
            "PUT inventory item with the new aspects (the live EBAY_US listing also gets them)",
            f"POST offer on {MOTORS_MARKETPLACE}, category {move['category']}, same price/quantity/policies/description",
            "publish it -> new listing ID; GetItem the new listing",
            "withdraw the old EBAY_US offer (ends the old listing)",
            "DB: listing_id, categoryId/liveCategoryId/categoryName, aspects",
        ],
        "problems": problems,
        "result": "DRY_OK" if not problems else "BLOCKED",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    if args.apply:
        print("--apply is not implemented yet; review the dry run first.")
        return 2
    root = Path(args.root).resolve()
    sys.path.insert(0, str(root))
    os.chdir(root)
    from dotenv import load_dotenv

    load_dotenv(root / ".env", override=True)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from scan_template_default_aspects import ReadOnlyTrading

    token = ReadOnlyTrading(root).oauth.get_valid_token()
    h = {"Authorization": f"Bearer {token}", "Content-Language": "en-US"}
    db = sqlite3.connect(f"file:{root / 'ebay_collection.db'}?mode=ro", uri=True)
    out = []
    for sku, move in MOVES.items():
        inv = requests.get(f"https://api.ebay.com/sell/inventory/v1/inventory_item/{sku}", headers=h, timeout=60).json()
        offers = requests.get("https://api.ebay.com/sell/inventory/v1/offer", params={"sku": sku}, headers=h, timeout=60).json().get("offers", [])
        sold = db.execute("select count(*) from finance_order_lines where sku=?", (sku,)).fetchone()[0]
        out.append(plan_move(sku, move, inv, offers, motors_aspect_rules(move["category"]), sold))
    print(json.dumps(out, indent=1, ensure_ascii=False))
    return 0 if all(p["result"] == "DRY_OK" for p in out) else 1


if __name__ == "__main__":
    sys.exit(main())
