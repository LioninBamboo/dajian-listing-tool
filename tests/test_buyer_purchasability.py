"""Offline tests for src.services.buyer_purchasability."""
import pytest

from src.services.buyer_purchasability import (
    PurchasabilityResult,
    is_buyer_purchasable,
    is_stale_out_of_stock_flag,
)


def _browse(status, qty):
    return lambda _lid: {
        "estimatedAvailabilities": [
            {"estimatedAvailabilityStatus": status, "estimatedAvailableQuantity": qty}
        ]
    }


def _trading_xml(status="Active", quantity=2, sold=0, hidden=False, reason=None, ack="Success"):
    hide = f"<HideFromSearch>{'true' if hidden else 'false'}</HideFromSearch>"
    if reason:
        hide += f"<ReasonHideFromSearch>{reason}</ReasonHideFromSearch>"
    return (
        '<?xml version="1.0"?><GetItemResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        f"<Ack>{ack}</Ack><Item><ItemID>1</ItemID><Quantity>{quantity}</Quantity>"
        f"<SellingStatus><ListingStatus>{status}</ListingStatus>"
        f"<QuantitySold>{sold}</QuantitySold></SellingStatus>{hide}</Item></GetItemResponse>"
    )


def _boom(_lid):
    raise RuntimeError("network down")


def _must_not_call(_lid):
    pytest.fail("fallback should not be called")


# --- stale flag signature -------------------------------------------------

def test_stale_flag_detects_oos_with_positive_inventory():
    offer = {"listing": {"listingStatus": "OUT_OF_STOCK"}}
    inv = {"availability": {"shipToLocationAvailability": {"quantity": 2}}}
    assert is_stale_out_of_stock_flag(offer, inv) is True


@pytest.mark.parametrize(
    "status,qty",
    [("OUT_OF_STOCK", 0), ("OUT_OF_STOCK", None), ("ACTIVE", 2)],
)
def test_stale_flag_false_otherwise(status, qty):
    offer = {"listing": {"listingStatus": status}}
    inv = {"availability": {"shipToLocationAvailability": {"quantity": qty}}}
    assert is_stale_out_of_stock_flag(offer, inv) is False


def test_stale_flag_handles_missing_payloads():
    assert is_stale_out_of_stock_flag(None, None) is False


# --- Browse decides -------------------------------------------------------

def test_browse_in_stock_is_purchasable_without_trading():
    r = is_buyer_purchasable("366738757588", browse_fetch=_browse("IN_STOCK", 2),
                             trading_fetch=_must_not_call)
    assert r == PurchasabilityResult(True, "browse", "IN_STOCK", 2)


def test_browse_limited_stock_is_purchasable():
    assert is_buyer_purchasable("1", browse_fetch=_browse("LIMITED_STOCK", 1),
                                trading_fetch=_must_not_call).purchasable is True


def test_browse_out_of_stock_is_not_purchasable():
    r = is_buyer_purchasable("1", browse_fetch=_browse("OUT_OF_STOCK", 0),
                             trading_fetch=_must_not_call)
    assert r.purchasable is False and r.source == "browse"


def test_browse_in_stock_with_zero_quantity_is_not_purchasable():
    assert is_buyer_purchasable("1", browse_fetch=_browse("IN_STOCK", 0),
                                trading_fetch=_must_not_call).purchasable is False


# --- Trading fallback -----------------------------------------------------

def test_browse_error_falls_back_to_trading_active():
    r = is_buyer_purchasable("1", browse_fetch=_boom, trading_fetch=lambda _l: _trading_xml())
    assert r.purchasable is True and r.source == "trading" and r.quantity == 2


def test_browse_without_availability_falls_back_to_trading():
    r = is_buyer_purchasable("1", browse_fetch=lambda _l: {},
                             trading_fetch=lambda _l: _trading_xml(quantity=3, sold=3))
    assert r.purchasable is False and r.quantity == 0


def test_trading_hidden_out_of_stock_is_not_purchasable():
    r = is_buyer_purchasable(
        "1", browse_fetch=_boom,
        trading_fetch=lambda _l: _trading_xml(hidden=True, reason="OutOfStock"),
    )
    assert r.purchasable is False and "OutOfStock" in r.detail


def test_trading_completed_is_not_purchasable():
    assert is_buyer_purchasable("1", browse_fetch=_boom,
                                trading_fetch=lambda _l: _trading_xml(status="Completed")
                                ).purchasable is False


def test_trading_ack_failure_is_undetermined_not_unbuyable():
    r = is_buyer_purchasable("1", browse_fetch=_boom,
                             trading_fetch=lambda _l: "<GetItemResponse><Ack>Failure</Ack></GetItemResponse>")
    assert r.purchasable is None and r.source == "none"


def test_both_sources_fail_is_undetermined_and_never_raises():
    r = is_buyer_purchasable("1", browse_fetch=_boom, trading_fetch=_boom)
    assert r.purchasable is None
    assert "browse error" in r.detail and "trading error" in r.detail


def test_trading_fallback_can_be_disabled():
    r = is_buyer_purchasable("1", browse_fetch=_boom, trading_fetch=_must_not_call,
                             use_trading_fallback=False)
    assert r.purchasable is None


def test_missing_listing_id():
    r = is_buyer_purchasable("", browse_fetch=_must_not_call, trading_fetch=_must_not_call)
    assert r.purchasable is None and r.detail == "missing listing_id"
