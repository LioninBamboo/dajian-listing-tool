"""sales_health_check must not 'restore' listings buyers can already purchase."""
from scripts import sales_health_check as shc
from src.services.buyer_purchasability import PurchasabilityResult


def _checker(result):
    calls = []

    def check(listing_id):
        calls.append(listing_id)
        return result

    check.calls = calls
    return check


def test_skip_when_buyer_can_purchase():
    check = _checker(PurchasabilityResult(True, "browse", "IN_STOCK", 2))
    reason = shc.buyer_purchasable_skip_reason("366738757588", checker=check)
    assert reason and "browse" in reason and "qty=2" in reason
    assert check.calls == ["366738757588"]


def test_no_skip_when_not_purchasable():
    check = _checker(PurchasabilityResult(False, "browse", "OUT_OF_STOCK", 0))
    assert shc.buyer_purchasable_skip_reason("1", checker=check) is None


def test_no_skip_when_undetermined():
    check = _checker(PurchasabilityResult(None, "none", detail="both failed"))
    assert shc.buyer_purchasable_skip_reason("1", checker=check) is None


def test_no_skip_and_no_lookup_without_listing_id():
    check = _checker(PurchasabilityResult(True, "browse", "IN_STOCK", 2))
    assert shc.buyer_purchasable_skip_reason(None, checker=check) is None
    assert check.calls == []


def test_checker_exception_does_not_skip():
    def boom(_lid):
        raise RuntimeError("down")

    assert shc.buyer_purchasable_skip_reason("1", checker=boom) is None
