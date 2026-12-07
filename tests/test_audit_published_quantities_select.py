"""--only-qty-one must select listings stuck at live qty 1 (it used to select nothing)."""
from scripts.audit_published_quantities import _select_apply_candidates
from src.utils.ebay_quantity import assess_quantity_alignment


def _entry(sku, live, supplier):
    d = assess_quantity_alignment(live, supplier, max_quantity=2)
    return {"sku": sku, "live_quantity": d.live_quantity, "supplier_quantity": supplier,
            "desired_quantity": d.desired_quantity, "status": d.status,
            "should_update": d.should_update}


ENTRIES = [
    _entry("UP", 1, 55),      # 1 -> 2: stale qty one
    _entry("DOWN", 2, 1),     # 2 -> 1: trim
    _entry("OK", 2, 30),      # aligned
    _entry("ONE_OK", 1, 1),   # 1 is already the target
    _entry("OOS", 2, 0),      # -> 0
]


def _skus(rows):
    return sorted(r["sku"] for r in rows)


def test_only_qty_one_selects_stuck_top_ups():
    assert _skus(_select_apply_candidates(ENTRIES, only_qty_one=True,
                                          include_out_of_stock=True)) == ["UP"]


def test_default_selects_all_positive_mismatches():
    assert _skus(_select_apply_candidates(ENTRIES, only_qty_one=False,
                                          include_out_of_stock=False)) == ["DOWN", "UP"]


def test_include_out_of_stock_adds_zero_targets():
    assert _skus(_select_apply_candidates(ENTRIES, only_qty_one=False,
                                          include_out_of_stock=True)) == ["DOWN", "OOS", "UP"]
