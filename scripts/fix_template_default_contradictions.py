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
    # 2026-12-09 follow-up to the W331P293305 title fix (Bookcases 3199, Type SINGLE).
    "d": [
        (MAIN, "W331P293305", "Type", ["Bar Shelf"], ["Corner Shelf"],
         'supplier title "5 Tier Corner Bookshelf Bookcase ... L Shaped Display Shelf"'),
    ],
    # 2026-12-09 main-store Type scan: wrong Type, category right (values from each leaf's allowed list).
    "e": [
        (MAIN, "N767P379702C", "Type", ["Circular Saw"], ["Kitchen Cart"], 'title "Farmhouse Rolling Outdoor Kitchen Cart"'),
        (MAIN, "W6018P506376", "Type", ["Bar Table"], ["Console Table"], 'title "60 Inch Narrow Console Table"'),
        (MAIN, "N711P475187O", "Type", ["Bar Table"], ["Console Table"], 'source "Modern Stylish Console Table with 3 Drawers"'),
        (MAIN, "N711P475187B", "Type", ["Bar Table"], ["Console Table"], 'source "Modern Stylish Console Table with 3 Drawers"'),
        (MAIN, "W3081P440608", "Type", ["Side Table"], ["Coffee Table"], 'title "Round Accent Coffee Table"'),
        (MAIN, "W331P497833", "Type", ["Bar Shelf"], ["Corner Shelf"], 'title "4-Tier Corner Bookshelf Bookcase"'),
        (MAIN, "W84090996", "Type", ["Bed Frame"], ["Raised Bed"], 'title "Raised Garden Bed Kit"'),
        (MAIN, "W84091002", "Type", ["Bed Frame"], ["Raised Bed"], 'title "Raised Garden Bed Outdoor"'),
        (MAIN, "W2530P419005", "Type", ["Dining Chair"], ["Armchair"], 'title "Mid Century Modern Accent Chair, rocking chair"'),
        (MAIN, "N733P180011D", "Type", ["Combo Dresser"], ["Vanity Set"], 'title "Makeup Vanity Set with Mirror"'),
        (MAIN, "W3192P412959", "Type", ["Back To Wall"], ["One Piece Toilet"], 'title "Dual-Flush One-Piece Toilet"'),
        (MAIN, "W1333P488910", "Type", ["Accent Chair"], ["Office Chair"], 'title "Office Executive Side Chair"'),
        (MAIN, "W465P146666", "Type", ["5th Wheel Hitch"], None, "steel drum lifter; leaf 26224 has no Type aspect"),
    ],
}


# Category moves (batch "c"): products listed in a wrong category, carrying that
# category's template aspects.  Per SKU: target leaf, aspects to drop, aspects to set.
# 183124 (Crafts meta) was tried 2026-12-08: offer PUT 400, buyer category stayed 38204.
# 260165 is the Home & Garden > Power Tools > Glue Guns leaf (same meta as the move that worked).
_GLUE = {"category": ("260165", "Glue Guns"), "drop": ["Set Includes", "Shape"],
         "set": {}, "evidence": "hot glue gun listed in Coffee Tables (offer already 183124, never republished)"}
_BED_DROP = ["Size", "Compatible Mattress Size", "Mattress Included", "Product Line"]
_BED = {"category": ("20518", "Baskets, Pots, Window Boxes & Saucers"), "drop": _BED_DROP,
        "set": {"Type": ["Raised Bed"]}, "features_drop": ["No Box Spring Needed"],
        "evidence": "raised garden bed listed in Beds & Bed Frames"}
_LIFT = {"category": ("260922", "Lawn Mower Accessories"), "drop": ["Cutting Width"], "set": {},
         "evidence": "mower lift jack listed in Lawn Mowers"}
_PKG_OLD = "1 x Bed Frame, 1 x Hardware Kit, 1 x Assembly Instructions"
_BED_SENTENCE = ("so the Bed Frame feels stable", "so the garden bed feels stable")


def _with_desc(move: dict, *pairs) -> dict:
    """Exact description replacements (old, new); each old text must be live."""
    return {**move, "desc_replace": list(pairs)}


CATEGORY_MOVES = [
    *[(MAIN, s, _GLUE) for s in ["W465P386355", "W465P386388", "W465P386389", "W465P386390"]],
    (MAIN, "W465P386394", _with_desc(_GLUE, (
        "Ideal for craft room where a compact glue gun adds practical seating and everyday comfort.",
        "Ideal for craft room projects."))),
    # Package lines from the supplier source (bed-frame template text before).
    (MAIN, "W84090998", _with_desc(_BED, (_PKG_OLD, "1 x Raised Garden Bed"))),
    (MAIN, "W84090999", _with_desc(_BED, _BED_SENTENCE, (_PKG_OLD, "1 x Raised Garden Bed, 1 x Instruction Manual"))),
    (MAIN, "W84091000", _with_desc(_BED, _BED_SENTENCE, (_PKG_OLD, "1 x Raised Garden Bed, 1 x Instruction Manual"))),
    (MAIN, "W2505P420064", _with_desc(_BED, _BED_SENTENCE,
                                      (_PKG_OLD, "1 x Raised Garden Bed, 1 x Gloves, 1 x Instructions"))),
    (MAIN, "W465P386331", {"category": ("122828", "Nail & Staple Guns"), "drop": ["Capacity"],
                           "set": {"Type": ["Brad Nailer"]}, "evidence": "brad nailer listed in Coolers"}),
    (GP, "W46566976", _LIFT),
    (GP, "W46566977", _LIFT),
    (GP, "W46541460", {"category": ("84204", "Sweepers"), "drop": ["Cutting Width"], "set": {},
                       "evidence": "gas snow sweeper listed in Lawn Mowers"}),
]


# Batch "f" (2026-12-09): right product, wrong identity. Both descriptions describe
# the supplier product; title/category/aspects named another piece of furniture.
# "title" replaces the title; "rebuild_description" rebuilds the description from
# the supplier snapshot (repair_broken_listings builder, no LLM) under that title.
IDENTITY_MOVES = [
    (MAIN, "W808P475147", {
        "category": ("114397", "Dressers & Chests of Drawers"),
        "title": "Kids 3 Drawer Dresser with Recessed Handle, White Nightstand Storage Cabinet",
        "rebuild_description": True,
        "drop": ["Age Group"],
        "set": {"Type": ["Dresser"], "Number of Drawers": ["3"], "Department": ["Kids"],
                "Room": ["Bedroom"], "Mounting": ["Free Standing"]},
        # GIGA's own copy has words cut out of it; restore only the missing word.
        "desc_fixes": [("fine- wood", "fine wood"), ("dresser is ed to hold", "dresser is designed to hold"),
                       ("the timeless of this dresser", "the timeless look of this dresser"),
                       ("use it confidence", "use it with confidence")],
        "evidence": 'supplier "Kids 3 Drawer Dresser with Recessed Handle, Baby Nightstand for Bedroom"; '
                    'listed as "Compact White Wood TV Stand" in TV Stands',
    }),
    (MAIN, "W1972P552390", {
        "category": ("115625", "Vanities"),
        "title": '22" Wall-Mounted Bathroom Vanity with Ceramic Sink, Soft Closed Single Door',
        "rebuild_description": True,
        "drop": ["Set Includes", "Age Group"],
        "set": {"Type": ["Single Sink Vanity"], "Room": ["Bathroom"], "Mounting": ["Wall Mounted"]},
        "evidence": 'supplier "22in Wall-Mounted Bathroom Vanity with Ceramic Sink, Soft Closed Single Door"; '
                    'listed as "Modern Wooden Side Table" in Tables',
    }),
]
# Batch "h" (2026-12-09, from the main-store Type scan): wrong leaf, all moves stay inside
# Home & Garden (cross-meta moves failed for buyers).  Not here: W5108P421389 (already in
# 57275 Trampolines; only the DB categoryName says Tables) and W465P288452 tire ramps
# (the right leaf, 179661 Service Ramps, is in the eBay Motors tree).
# The template "PACKAGE INCLUDES 1 x <Type>" line named the wrong Type too; desc_replace fixes it.
# W3732P435536 / W5368P515524 stay in 22656 (right leaf): a same-leaf "move" so the description is fixed too.
_ISLAND = _with_desc({"category": ("115753", "Kitchen Carts"), "drop": ["Voltage"], "set": {"Type": ["Kitchen Cart"]},
                      "evidence": 'title "54\" Mobile Kitchen Island"; listed in 177000 Power Tool Sets as Type Circular Saw'},
                     ("1 x Circular Saw,", "1 x Kitchen Island,"))
WRONG_LEAF_MOVES = [
    *[(MAIN, s, _ISLAND) for s in ["N767P417396E", "N767P417396W", "N767P417396B"]],
    (MAIN, "W5368P497702", _with_desc({"category": ("20580", "Mirrors"), "drop": [],
                                       "set": {"Type": ["Full-length Mirror"], "Mounting": ["Freestanding"]},
                                       "evidence": 'title "Rotating Full Length Mirror with Clothes Rack, Freestanding"; '
                                                   'listed in 175755 Fuel & Firewood as Type Battery'},
                                      ("1 x Battery", "1 x Full Length Mirror with Clothes Rack"))),
    (MAIN, "72986.00", _with_desc({"category": ("260928", "Benches"), "drop": [], "set": {"Type": ["Garden"]},
                                   "evidence": 'title "MGO DOG BENCH, Outdoor Bench"; listed in 79683 Patio Furniture Cushions & Pads'},
                                  ("so the Figurine feels stable", "so the bench feels stable"),
                                  ("1 x Figurine", "1 x Dog Bench"))),
    (MAIN, "W5398P520230", {"category": ("117413", "Holiday & Seasonal Decor Figurines"), "drop": [],
                            "set": {"Type": ["Figurine"]},
                            "evidence": 'title "Light Up Jack O Lantern Candy Bowl, Halloween Decor"; listed in 88057 Home Office Desks'}),
    (MAIN, "W509P493621", _with_desc({"category": ("115625", "Vanities"), "drop": [],
                                      "set": {"Type": ["Bathroom Vanity"], "Room": ["Bathroom"]},
                                      "evidence": 'title "42 Inch Modern Bathroom Vanity"; listed in 32878 Vanities & Makeup Tables as Combo Dresser'},
                                     ("1 x Combo Dresser,", "1 x Bathroom Vanity,"))),
    (MAIN, "W2615P506442", {"category": ("71283", "Bathroom Sinks"), "drop": [],
                            "set": {"Type": ["Undermount"], "Mounting": ["Undermount"]},
                            "evidence": 'title "Sintered Stone Countertop & Undermount Ceramic Basin"; listed in 20487 Cabinets & Cupboards'}),
    (MAIN, "W3732P435536", _with_desc({"category": ("22656", "Coat & Hat Racks"), "drop": [],
                                       "set": {"Type": ["Entryway Bench Rack"]},
                                       "evidence": 'title "Hall Tree with Bench and Shoe Storage, Entryway Bench with Coat Rack"; Type Book Stand'},
                                      ("1 x Book Stand", "1 x Hall Tree"))),
    (MAIN, "W5368P515524", _with_desc({"category": ("22656", "Coat & Hat Racks"), "drop": [],
                                       "set": {"Type": ["Coat & Hat Racks"]},
                                       "evidence": 'title "Solid Wood Rolling Coat Rack with Storage Basket"; Type Armoire'},
                                      ("1 x Armoire,", "1 x Coat Rack,"))),
]
# Batch "i" (2026-12-09): listings whose Type was fixed by the aspect-only batches b/d/e.
# Their template description still names the old Type ("PACKAGE INCLUDES 1 x Hutch",
# "so the Bed Frame feels stable").  Same-leaf "moves": category unchanged, description only.
def _desc_only(cat: tuple, old_type: str, *pairs) -> dict:
    return _with_desc({"category": cat, "drop": [], "set": {},
                       "evidence": f"template description still names the old Type {old_type!r}"}, *pairs)


_COOPS = ("63108", "Cages, Hutches & Enclosures")
_TABLES = ("38204", "Tables")
STALE_TYPE_DESC = [
    (MAIN, "W3166P506394", _desc_only(_COOPS, "Hutch", ("so the Hutch feels stable", "so the chicken coop feels stable"),
                                      ("1 x Hutch", "1 x Chicken Coop"))),
    (MAIN, "W773P506125", _desc_only(_COOPS, "Hutch", ("1 x Hutch", "1 x Chicken Coop"))),
    (MAIN, "B2766P488714", _desc_only(("54235", "Chairs"), "Task Chair", ("1 x Task Chair,", "1 x Recliner,"))),
    (MAIN, "W331P293305", _desc_only(("3199", "Bookcases"), "Bar Shelf", ("1 x Bar Shelf", "1 x Corner Shelf"))),
    (MAIN, "N767P379702C", _desc_only(("115753", "Kitchen Carts"), "Circular Saw",
                                      ("so the Circular Saw feels stable", "so the kitchen cart feels stable"),
                                      ("1 x Circular Saw", "1 x Kitchen Cart"))),
    (MAIN, "W6018P506376", _desc_only(_TABLES, "Bar Table", ("1 x Bar Table,", "1 x Console Table,"))),
    (MAIN, "N711P475187O", _desc_only(_TABLES, "Bar Table", ("1 x Bar Table", "1 x Console Table"))),
    (MAIN, "N711P475187B", _desc_only(_TABLES, "Bar Table", ("1 x Bar Table", "1 x Console Table"))),
    (MAIN, "W3081P440608", _desc_only(_TABLES, "Side Table", ("1 x Side Table", "1 x Coffee Table"))),
    (MAIN, "W84091002", _desc_only(("20518", "Baskets, Pots, Window Boxes & Saucers"), "Bed Frame",
                                   ("so the Bed Frame feels stable", "so the garden bed feels stable"),
                                   ("1 x Bed Frame,", "1 x Raised Garden Bed,"))),
    (MAIN, "W2530P419005", _desc_only(("38208", "Sofas, Armchairs & Couches"), "Dining Chair",
                                      ("1 x Dining Chair,", "1 x Armchair,"))),
    (MAIN, "N733P180011D", _desc_only(("32878", "Vanities & Makeup Tables"), "Combo Dresser",
                                      ("1 x Combo Dresser,", "1 x Vanity Set,"))),
    (MAIN, "W3192P412959", _desc_only(("71284", "Toilets"), "Back To Wall", ("1 x Back To Wall,", "1 x One-Piece Toilet,"))),
    (MAIN, "W1333P488910", _desc_only(("54235", "Chairs"), "Accent Chair", ("1 x Accent Chair", "1 x Office Chair"))),
]
MOVE_BATCHES = {"c": None, "f": IDENTITY_MOVES, "h": WRONG_LEAF_MOVES, "i": STALE_TYPE_DESC}  # "c" -> CATEGORY_MOVES


_WORD_GAP_RES = (
    re.compile(r"[a-z]- (?!(?:and|or|to)\b|&)[a-z]"),  # "fine- wood", not "scratch- and heat-resistant"
    re.compile(r"\b(?:is|are|was|were|be|been) ed\b", re.I),  # "is ed to hold"
)


def _supplier_word_gaps(html: str) -> list:
    """Spots where GIGA's copy had a word cut out, e.g. "fine- wood", "is ed to hold"."""
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or ""))
    return [m.group(0) for rx in _WORD_GAP_RES for m in rx.finditer(text)]


def _rebuilt_description(root: Path, sku: str, title: str, aspects: dict):
    """(html, problem) from the supplier snapshot, same builder as repair_broken_listings."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("_rbl", root / "scripts" / "repair_broken_listings.py")
    rbl = importlib.util.module_from_spec(spec)
    sys.modules["_rbl"] = rbl
    spec.loader.exec_module(rbl)
    dj = rbl._dajian()
    detail = dj.get_product_detail_by_sku(sku) if dj else None
    snap = rbl.build_source_snapshot(detail) if detail else None
    if snap is None or not snap.characteristics:
        return None, "no supplier snapshot to rebuild the description from"
    conn = sqlite3.connect((root / "ebay_collection.db").resolve().as_uri() + "?mode=ro", uri=True)
    try:
        stored = json.loads(conn.execute("select attributes from collected_products where sku=?", (sku,)).fetchone()[0] or "{}")
    finally:
        conn.close()
    snap = rbl._merge_missing_source_measurements(snap, stored if isinstance(stored, dict) else {})
    html = rbl.build_description_from_snapshot(title, snap, aspects)
    check = rbl.verify(title, html or "", aspects, snap)
    if not html or not check["passed"]:
        return None, f"rebuilt description failed checks: {check}"
    return rbl.compress_html(html), None


def target_required_aspects(category_id: str) -> list[str]:
    """Required aspect names for a leaf (Taxonomy API, application token, read-only)."""
    import base64

    import requests

    cred = base64.b64encode(f"{os.getenv('EBAY_APP_ID')}:{os.getenv('EBAY_CERT_ID')}".encode()).decode()
    tok = requests.post(
        "https://api.ebay.com/identity/v1/oauth2/token",
        headers={"Authorization": f"Basic {cred}", "Content-Type": "application/x-www-form-urlencoded"},
        data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"},
        timeout=30,
    ).json()["access_token"]
    import time

    for attempt in range(4):
        try:
            r = requests.get(
                "https://api.ebay.com/commerce/taxonomy/v1/category_tree/0/get_item_aspects_for_category"
                f"?category_id={category_id}",
                headers={"Authorization": f"Bearer {tok}"},
                timeout=60,
            )
            r.raise_for_status()
            break
        except requests.RequestException:
            if attempt == 3:
                raise
            time.sleep(5 * (attempt + 1))
    return [a["localizedAspectName"] for a in r.json().get("aspects", [])
            if (a.get("aspectConstraint") or {}).get("aspectRequired")]


def moved_aspects(aspects: dict, move: dict) -> dict:
    out = deepcopy(aspects)
    for name in move["drop"]:
        out.pop(name, None)
    for name in move.get("features_drop", []):
        if out.get("Features"):
            out["Features"] = [v for v in out["Features"] if v != name]
            if not out["Features"]:
                out.pop("Features")
    for name, values in move["set"].items():
        out[name] = list(values)
    return out


def run_category_moves(root: Path, args) -> int:
    moves = MOVE_BATCHES.get(args.batch) or CATEGORY_MOVES
    todo = [(sku, move) for store, sku, move in moves
            if store == root.name and (not args.sku or sku in args.sku)]
    if not todo:
        print("no category moves for this store")
        return 0
    ebay = build_client(root, args.apply)
    from src.services.live_listing_writes import (
        _fetch_live_listing_context,
        _publish_offer_checked,
        _put_inventory_snapshot,
    )

    import importlib.util
    import time

    spec = importlib.util.spec_from_file_location(
        "_scan_tda", Path(__file__).resolve().parent / "scan_template_default_aspects.py")
    scan_mod = importlib.util.module_from_spec(spec)
    sys.modules["_scan_tda"] = scan_mod
    spec.loader.exec_module(scan_mod)
    trading = scan_mod.ReadOnlyTrading(root)

    db_path = root / "ebay_collection.db"
    ro = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = root / "logs" / "repair_backups" / f"category_move_{stamp}"
    required_cache: dict = {}
    report = []
    for sku, move in todo:
        cat_id, cat_name = move["category"]
        rec = {"sku": sku, "target": f"{cat_id} {cat_name}", "evidence": move["evidence"], "problems": []}
        report.append(rec)
        row = ro.execute("select listing_id, optimization from collected_products where sku=?", (sku,)).fetchone()
        inventory, offer = _fetch_live_listing_context(ebay, sku, expected_listing_id=row["listing_id"])
        if not inventory or not offer:
            rec["result"] = "NO_LIVE"
            continue
        rec["listing_id"] = (offer.get("listing") or {}).get("listingId")
        rec["offer_category_before"] = offer.get("categoryId")
        if str(rec["listing_id"]) != str(row["listing_id"]):
            rec["problems"].append(f"listing id db {row['listing_id']} vs live {rec['listing_id']}")
        opt = json.loads(row["optimization"] or "{}")
        rec["db_category_before"] = opt.get("categoryId")
        rec["db_lock_before"] = {k: opt.get(k) for k in ("categoryApproved", "categoryApprovedId")}
        aspects = (inventory.get("product") or {}).get("aspects") or {}
        new_aspects = moved_aspects(aspects, move)
        rec["aspects_dropped"] = {k: aspects[k] for k in aspects if k not in new_aspects}
        rec["aspects_set"] = {k: (aspects.get(k), new_aspects[k]) for k in new_aspects if aspects.get(k) != new_aspects[k]}
        if cat_id not in required_cache:
            required_cache[cat_id] = target_required_aspects(cat_id)
        missing = [a for a in required_cache[cat_id] if not new_aspects.get(a)]
        rec["target_required"] = required_cache[cat_id]
        if missing:
            rec["problems"].append(f"target requires {missing}, not set")
        offer_desc = offer.get("listingDescription") or ""
        inv_desc = (inventory.get("product") or {}).get("description") or ""
        new_offer_desc, new_inv_desc = offer_desc, inv_desc
        rec["desc_replace"] = []
        for old_txt, new_txt in move.get("desc_replace", []):
            if old_txt not in offer_desc:
                if new_txt in offer_desc:
                    rec.setdefault("desc_already_done", []).append(new_txt)
                else:
                    rec["problems"].append(f"offer description lacks {old_txt[:50]!r}")
                continue
            rec["desc_replace"].append({"old": old_txt, "new": new_txt, "offer_hits": offer_desc.count(old_txt),
                                        "inventory_hits": inv_desc.count(old_txt)})
            new_offer_desc = new_offer_desc.replace(old_txt, new_txt)
            new_inv_desc = new_inv_desc.replace(old_txt, new_txt)
        new_title = None
        if move.get("title"):
            from src.utils.title_sanitizer import normalize_listing_title_for_ebay

            new_title, _ = normalize_listing_title_for_ebay(move["title"], source_title=move["title"])
            rec["title"] = {"old": (inventory.get("product") or {}).get("title"), "new": new_title}
            if new_title != move["title"] or len(new_title) > 80:
                rec["problems"].append(f"title not usable as written: {new_title!r} ({len(new_title)} chars)")
        if move.get("rebuild_description"):
            rebuilt, problem = _rebuilt_description(
                root, sku, new_title or (inventory.get("product") or {}).get("title"), new_aspects)
            if problem:
                rec["problems"].append(problem)
            else:
                for gap, fix in move.get("desc_fixes", []):
                    if rebuilt.count(gap) != 1:
                        rec["problems"].append(f"description fix {gap!r} found {rebuilt.count(gap)} times, expected 1")
                    rebuilt = rebuilt.replace(gap, fix)
                gaps = _supplier_word_gaps(rebuilt)
                if gaps:
                    rec["problems"].append(f"supplier text has missing words: {gaps}")
                new_offer_desc = new_inv_desc = rebuilt
                rec["description"] = {"old_len": len(offer_desc), "new_len": len(rebuilt),
                                      "new_text_start": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", rebuilt))[:400]}
                if len(rebuilt) > 4000:
                    rec["problems"].append(f"rebuilt description {len(rebuilt)} chars > 4000 Inventory cap")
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
        new_inv["product"]["aspects"] = new_aspects
        if (inv_desc or move.get("rebuild_description")) and new_inv_desc != inv_desc:
            new_inv["product"]["description"] = new_inv_desc
        if new_title:
            new_inv["product"]["title"] = new_title
        old_offer_cat = offer.get("categoryId")
        try:
            # Offer category first: eBay validates the inventory PUT against the
            # offer's current category (Bed Frames demanded Compatible Mattress Size).
            if not ebay.update_offer_category(offer["offerId"], cat_id, listing_description=new_offer_desc):
                raise RuntimeError("offer category update failed")
            resp = _put_inventory_snapshot(ebay, sku, new_inv)
            if getattr(resp, "status_code", 0) not in (200, 204):
                raise RuntimeError(f"inventory PUT {resp.status_code}: {resp.text[:300]}")
            _publish_offer_checked(ebay, offer["offerId"])
            inv2, off2 = _fetch_live_listing_context(ebay, sku, expected_listing_id=row["listing_id"])
            after = ((inv2 or {}).get("product") or {}).get("aspects") or {}
            diff = sorted(k for k in set(after) | set(new_aspects) if after.get(k) != new_aspects.get(k))
            if diff:
                raise RuntimeError(f"read back aspects differ on {diff}")
            if str((off2 or {}).get("categoryId")) != cat_id:
                raise RuntimeError(f"read back offer category {(off2 or {}).get('categoryId')}")
            # Buyer view: the offer can say the new leaf while the listing stays put.
            buyer_cat = None
            for _ in range(4):
                buyer_cat = (trading.get_item(str(row["listing_id"])) or {}).get("category_id")
                if str(buyer_cat) == cat_id:
                    break
                time.sleep(10)
            rec["buyer_category_after"] = buyer_cat
            if str(buyer_cat) != cat_id:
                raise RuntimeError(f"buyer-facing category still {buyer_cat} after publish")
            live_desc = (off2 or {}).get("listingDescription") or ""
            if new_title:
                buyer_title = (trading.get_item(str(row["listing_id"])) or {}).get("title")
                rec["buyer_title_after"] = buyer_title
                if buyer_title != new_title:
                    raise RuntimeError(f"buyer-facing title still {buyer_title!r}")
            if move.get("rebuild_description") and live_desc != new_offer_desc:
                raise RuntimeError("read back offer description is not the rebuilt one")
            for item in rec["desc_replace"]:
                if item["old"] in live_desc or item["new"] not in live_desc:
                    raise RuntimeError(f"read back description not updated for {item['old'][:40]!r}")
        except Exception as exc:
            _put_inventory_snapshot(ebay, sku, sanitize_weight(deepcopy(inventory)))
            try:
                if old_offer_cat:
                    ebay.update_offer_category(offer["offerId"], old_offer_cat, listing_description=offer_desc)
                _publish_offer_checked(ebay, offer["offerId"])
            except Exception:
                pass
            rec["result"] = f"ROLLED_BACK: {exc}"
            print(f"[{sku}] {rec['result']}", file=sys.stderr, flush=True)
            continue
        rw = sqlite3.connect(str(db_path))
        opt["categoryId"] = cat_id
        opt["categoryName"] = cat_name
        # User-approved move: pin the lock to the new leaf so audits keep it.
        opt["categoryApproved"] = True
        opt["categoryApprovedId"] = cat_id
        opt["aspects"] = moved_aspects(opt.get("aspects") or {}, move)
        if new_title:
            opt["title"] = new_title
        if move.get("rebuild_description"):
            opt["description"] = new_offer_desc
        logs = json.loads(rw.execute("select logs from collected_products where sku=?", (sku,)).fetchone()[0] or "[]")
        if not isinstance(logs, list):
            logs = []
        logs.append(f"category move -> {cat_id} {cat_name} ({move['evidence']}); dropped {sorted(rec['aspects_dropped'])}"
                    f" at {datetime.now().isoformat()}")
        rw.execute("UPDATE collected_products SET optimization=?, logs=?, updated_at=CURRENT_TIMESTAMP WHERE sku=?",
                   (json.dumps(opt, ensure_ascii=False), json.dumps(logs, ensure_ascii=False), sku))
        rw.commit()
        rw.close()
        rec["result"] = "DONE"

    if args.apply:
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    # ASCII-safe: a GBK console must not crash the run after live writes.
    print(json.dumps(report, ensure_ascii=True, indent=1))
    return 0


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
    ap.add_argument("--batch", default="b", choices=sorted(BATCHES) + sorted(MOVE_BATCHES),
                    help="a/b = aspect fixes, c = category moves")
    ap.add_argument("--sku", action="append", help="limit to these SKUs")
    ap.add_argument("--apply", action="store_true", help="WRITE to eBay (needs user approval)")
    args = ap.parse_args()

    root = Path(args.root).resolve()
    if args.batch in MOVE_BATCHES:
        return run_category_moves(root, args)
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
            print(f"[{sku}] {rec['result']}", file=sys.stderr, flush=True)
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

    if args.apply:
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    # ASCII-safe: a GBK console must not crash the run after live writes.
    print(json.dumps(report, ensure_ascii=True, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
