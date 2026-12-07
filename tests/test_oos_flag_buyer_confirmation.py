"""Live checks must confirm Sell OUT_OF_STOCK with the buyer view before flagging."""
import pytest

from scripts.verify_vanity_qc_live import status_transition
from scripts.w714_spot_check_live import classify_listing_status
from src.services.buyer_purchasability import PurchasabilityResult

BUYABLE = PurchasabilityResult(True, "browse", "IN_STOCK", 2)
UNBUYABLE = PurchasabilityResult(False, "browse", "OUT_OF_STOCK", 0)
UNKNOWN = PurchasabilityResult(None, "none", detail="both failed")


def _const(result):
    return lambda _lid: result


def _must_not_call(_lid):
    pytest.fail("buyer view should not be queried")


# --- w714_spot_check_live ---------------------------------------------------

@pytest.mark.parametrize("status", ["ACTIVE", None, "ENDED"])
def test_w714_non_oos_status_skips_lookup(status):
    assert classify_listing_status(status, "1", checker=_must_not_call) == (None, None)


def test_w714_stale_oos_is_note_not_issue():
    issue, note = classify_listing_status("OUT_OF_STOCK", "1", checker=_const(BUYABLE))
    assert issue is None and note.startswith("stale_oos_flag")


def test_w714_confirmed_oos_is_issue():
    assert classify_listing_status("OUT_OF_STOCK", "1", checker=_const(UNBUYABLE)) == (
        "listing_out_of_stock", None)


def test_w714_undetermined_oos_stays_flagged():
    assert classify_listing_status("OUT_OF_STOCK", "1", checker=_const(UNKNOWN)) == (
        "listing_out_of_stock_unconfirmed", None)


# --- verify_vanity_qc_live --------------------------------------------------

def test_vanity_unchanged_active_is_clean():
    assert status_transition("ACTIVE", "ACTIVE", "1", 2, checker=_must_not_call) == ([], [])


def test_vanity_active_to_stale_oos_is_note():
    issues, notes = status_transition("ACTIVE", "OUT_OF_STOCK", "1", 2, checker=_const(BUYABLE))
    assert issues == [] and "purchasable" in notes[0]


@pytest.mark.parametrize("result", [UNBUYABLE, UNKNOWN])
def test_vanity_active_to_oos_unconfirmed_is_issue(result):
    issues, notes = status_transition("ACTIVE", "OUT_OF_STOCK", "1", 0, checker=_const(result))
    assert issues == ["status ACTIVE -> OUT_OF_STOCK"] and notes == []


def test_vanity_active_to_ended_is_issue_without_lookup():
    assert status_transition("ACTIVE", "ENDED", "1", 0, checker=_must_not_call) == (
        ["status ACTIVE -> ENDED"], [])


def test_vanity_oos_refreshed_to_active_is_note():
    issues, notes = status_transition("OUT_OF_STOCK", "ACTIVE", "1", 2, checker=_must_not_call)
    assert issues == [] and notes == ["status OUT_OF_STOCK -> ACTIVE (qty 2)"]
