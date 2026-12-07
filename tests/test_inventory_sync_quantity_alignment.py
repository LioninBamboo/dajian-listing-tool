"""Inventory sync tops up / trims in-stock listings to min(supplier, cap).

Before 2026-12-07 the sync only wrote quantity on supplier OOS (-> 0) or right
after an out_of_stock restore, so an always-in-stock listing that sold one
unit stayed at 1 forever (110 main-store listings found by the audit).
"""
from __future__ import annotations

import logging
import xml.etree.ElementTree as ET

import pytest

from src.plugins.inventory_sync.sync_service import InventorySyncService
from src.services.listing_status_sync import _active_item_available_quantity
from src.services.live_listing_coverage import LiveListing

SKU = "SKU-ALIGN-TEST"


@pytest.fixture(autouse=True)
def _cap_two(monkeypatch):
    monkeypatch.setenv("EBAY_LISTING_QUANTITY_CAP", "2")


def _service(supplier_qty, *, last_action="no_change", price_result=None, update_ok=True,
             confirmed=None):
    service = InventorySyncService.__new__(InventorySyncService)
    service.logger = logging.getLogger(__name__)
    service.check_dajian_stock = lambda sku: (True, 120.0, 25.0, supplier_qty)
    service.get_last_sync_action = lambda sku: last_action
    service._check_and_update_price = lambda *a, **k: price_result
    service.confirm_calls = []

    def fake_confirm(listing_id):
        service.confirm_calls.append(listing_id)
        return confirmed

    service._confirm_live_quantity = fake_confirm
    service.writes = []

    def fake_update(sku, quantity, known_listing_id=None):
        service.writes.append((sku, quantity, known_listing_id))
        return update_ok

    service.update_ebay_quantity = fake_update
    return service


def _run(service, live_quantity, *, dry_run=False, **extra):
    product = {"sku": SKU, "cost_breakdown": {}, "listing_id": "366000000001",
               "live_quantity": live_quantity, **extra}
    return service._sync_single_product(product, dry_run=dry_run, skip_ebay_check=True,
                                        favorites_set=set())


def test_tops_up_stuck_quantity_one():
    svc = _service(55)
    result = _run(svc, 1)
    assert svc.writes == [(SKU, 2, "366000000001")]
    assert result.action == "quantity_aligned"
    assert "1 → 2" in result.message


def test_trims_to_supplier_quantity_one():
    svc = _service(1)
    result = _run(svc, 2)
    assert svc.writes == [(SKU, 1, "366000000001")]
    assert result.action == "quantity_aligned"


def test_aligned_listing_is_no_change_without_write_or_lookup():
    svc = _service(30)
    assert _run(svc, 2).action == "no_change"
    assert svc.writes == [] and svc.confirm_calls == []


def test_stale_activelist_confirmed_by_buyer_view_skips_write():
    svc = _service(132, confirmed=2)
    assert _run(svc, 1).action == "no_change"
    assert svc.writes == [] and svc.confirm_calls == ["366000000001"]


def test_buyer_view_still_low_writes():
    svc = _service(30, confirmed=1)
    assert _run(svc, 1).action == "quantity_aligned"
    assert svc.writes == [(SKU, 2, "366000000001")]


def test_unknown_live_quantity_never_writes():
    svc = _service(30)
    assert _run(svc, None).action == "no_change"
    assert svc.writes == []


def test_unknown_supplier_quantity_never_writes():
    svc = _service(None)
    assert _run(svc, 1).action == "no_change"
    assert svc.writes == []


def test_dry_run_reports_without_writing():
    svc = _service(30)
    result = _run(svc, 1, dry_run=True)
    assert svc.writes == []
    assert result.action == "quantity_aligned" and "dry run" in result.message


def test_price_update_wins_action_and_mentions_quantity():
    svc = _service(30, price_result=199.99)
    result = _run(svc, 1)
    assert svc.writes == [(SKU, 2, "366000000001")]
    assert result.action == "price_updated"
    assert "1 → 2" in result.message


def test_failed_write_is_error():
    svc = _service(30, update_ok=False)
    result = _run(svc, 1)
    assert result.action == "error" and "失败" in result.message


def test_restore_path_unchanged_and_single_write():
    svc = _service(30, last_action="out_of_stock")
    result = _run(svc, 0)
    assert result.action == "restocked"
    assert [w[1] for w in svc.writes] == [2]


def test_zero_only_rows_are_not_topped_up():
    svc = _service(30)
    result = _run(svc, 1, sync_mode="zero_only")
    assert result.action == "skipped"
    assert svc.writes == []


# --- ActiveList parsing ---------------------------------------------------

NS = {"ebay": "urn:ebay:apis:eBLBaseComponents"}


def _item(inner: str):
    return ET.fromstring(f'<Item xmlns="urn:ebay:apis:eBLBaseComponents">{inner}</Item>')


def test_parse_quantity_available_preferred():
    item = _item("<Quantity>5</Quantity><QuantityAvailable>2</QuantityAvailable>")
    assert _active_item_available_quantity(item, NS) == 2


def test_parse_quantity_minus_sold_fallback():
    item = _item("<Quantity>3</Quantity><SellingStatus><QuantitySold>2</QuantitySold></SellingStatus>")
    assert _active_item_available_quantity(item, NS) == 1


def test_parse_missing_quantity_is_none():
    assert _active_item_available_quantity(_item("<ItemID>1</ItemID>"), NS) is None


def test_live_listing_equality_ignores_quantity():
    assert LiveListing("1", "A", quantity_available=1) == LiveListing("1", "A")
