import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "relist_to_motors.py"
spec = importlib.util.spec_from_file_location("relist_to_motors", SCRIPT)
mod = importlib.util.module_from_spec(spec)
sys.modules["relist_to_motors"] = mod
spec.loader.exec_module(mod)

MOVE = mod.MOVES["W465P288452"]
RULES = {
    "leaf": True,
    "aspects": {
        "Brand": {"required": True, "mode": "FREE_TEXT", "card": "SINGLE", "values": []},
        "Manufacturer Part Number": {"required": True, "mode": "FREE_TEXT", "card": "SINGLE", "values": []},
        "Type": {"required": False, "mode": "FREE_TEXT", "card": "SINGLE", "values": ["Flatstoppers"]},
    },
}
US_OFFER = {
    "offerId": "1", "marketplaceId": "EBAY_US", "status": "PUBLISHED", "categoryId": "16508",
    "availableQuantity": 2, "pricingSummary": {"price": {"value": "56.31", "currency": "USD"}},
    "listingPolicies": {"paymentPolicyId": "p"}, "merchantLocationKey": "LOC",
    "listingDescription": "<p>desc</p>", "listing": {"listingId": "366694783183"},
}


def _inv(**aspects):
    base = {"Brand": ["AquaVerve"], "MPN": ["04000936-20"], "Room": ["Garage"], "Type": ["Tire Rest"]}
    base.update(aspects)
    return {"product": {"mpn": "04000936-20", "aspects": base}}


def test_plan_sets_type_and_motors_part_number_and_drops_wrong_aspects():
    plan = mod.plan_move("W465P288452", MOVE, _inv(), [US_OFFER], RULES, 0)
    assert plan["result"] == "DRY_OK", plan["problems"]
    after = plan["aspects_after"]
    assert after["Type"] == ["Flatstoppers"]
    assert after["Manufacturer Part Number"] == ["04000936-20"]
    assert "Room" not in after
    assert plan["aspects_dropped"] == {"Room": ["Garage"]}


def test_plan_blocks_when_part_number_unknown():
    inv = {"product": {"aspects": {"Brand": ["AquaVerve"]}}}
    plan = mod.plan_move("W465P288452", MOVE, inv, [US_OFFER], RULES, 0)
    assert plan["result"] == "BLOCKED"
    assert any("Manufacturer Part Number" in p for p in plan["problems"])


def test_plan_blocks_when_motors_offer_already_exists():
    for name in ("EBAY_MOTORS", "EBAY_MOTORS_US"):
        motors = dict(US_OFFER, offerId="2", marketplaceId=name)
        plan = mod.plan_move("W465P288452", MOVE, _inv(), [US_OFFER, motors], RULES, 0)
        assert plan["result"] == "BLOCKED"


def test_plan_blocks_without_published_us_offer():
    plan = mod.plan_move("W465P288452", MOVE, _inv(), [dict(US_OFFER, status="UNPUBLISHED")], RULES, 0)
    assert plan["result"] == "BLOCKED"


def test_new_offer_keeps_terms_and_switches_marketplace():
    p = mod.new_offer_payload("W465P288452", MOVE, US_OFFER)
    assert p["marketplaceId"] == "EBAY_MOTORS"  # Inventory API enum; EBAY_MOTORS_US is rejected
    assert p["categoryId"] == "179661"
    for key in ("availableQuantity", "pricingSummary", "listingPolicies", "merchantLocationKey", "listingDescription"):
        assert p[key] == US_OFFER[key]
    assert "offerId" not in p and "listing" not in p


def test_plan_fills_upc_only_when_item_has_no_identifier():
    plan = mod.plan_move("W465P288452", MOVE, _inv(), [US_OFFER], RULES, 0)
    assert plan["product_upc_set"] == ["Does not apply"]  # Motors publish rejects a missing UPC
    inv = _inv()
    inv["product"]["upc"] = ["012345678905"]
    assert mod.plan_move("W465P288452", MOVE, inv, [US_OFFER], RULES, 0)["product_upc_set"] is None
