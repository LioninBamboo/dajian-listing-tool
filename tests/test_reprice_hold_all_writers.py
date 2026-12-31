"""Every automatic price writer leaves a manually held SKU alone."""
from __future__ import annotations

import json
import logging

import pytest

import src.plugins.inventory_sync.sync_service as sync_mod
from src.utils.reprice_hold import MANUAL_HOLD_FILE_ENV, is_manual_price_hold


def _service(live_price, writes):
    svc = sync_mod.InventorySyncService.__new__(sync_mod.InventorySyncService)
    svc.logger = logging.getLogger(__name__)
    svc._resolve_listing_price = lambda sku, product: live_price
    svc._refresh_stored_cost_on_skip = lambda *a, **k: None

    def fake_update(sku, price):
        writes.append((sku, price))
        return False

    svc.update_ebay_price = fake_update
    return svc


@pytest.fixture
def held(tmp_path, monkeypatch):
    path = tmp_path / "hold.txt"
    path.write_text("COOP  # just sold\n", encoding="utf-8")
    monkeypatch.setenv(MANUAL_HOLD_FILE_ENV, str(path))
    monkeypatch.setattr(sync_mod, "is_price_experiment_pinned", lambda sku: False)


def _product(base_cost):
    return {"cost_breakdown": json.dumps({"base_cost": base_cost, "selling_price": 1.0})}


def test_hold_lookup(held):
    assert is_manual_price_hold("COOP") and not is_manual_price_hold("OTHER")
    assert not is_manual_price_hold(None)


def test_sync_keeps_a_held_price_when_the_cost_rises(held):
    # 2026-12-31: supplier cost of W2326P512070 rose 187.29 -> 208.29 days after a sale at ~311.68.
    writes: list = []
    svc = _service(311.68, writes)
    assert svc._check_and_update_price("COOP", _product(187.29), 159.0, 49.29, dry_run=False) is None
    assert writes == [] and svc.manual_hold_skipped == 1
    with pytest.raises(RuntimeError):  # fake write fails after being attempted
        svc._check_and_update_price("OTHER", _product(187.29), 159.0, 49.29, dry_run=False)
    assert [w[0] for w in writes] == ["OTHER"]


def test_sync_still_raises_a_held_price_that_would_lose_money(held):
    writes: list = []
    svc = _service(311.68, writes)
    with pytest.raises(RuntimeError):
        svc._check_and_update_price("COOP", _product(187.29), 230.0, 49.29, dry_run=False)
    assert [w[0] for w in writes] == ["COOP"]
