from __future__ import annotations

import json
import logging
from datetime import datetime

import pytest

import src.plugins.inventory_sync.sync_service as sync_mod
from src.plugins.inventory_sync.sync_service import InventorySyncService
from src.utils.price_experiment import (
    active_price_experiment_skus,
    is_price_experiment_pinned,
    load_price_experiment_pins,
)


def _pins(tmp_path, rows):
    p = tmp_path / "price_experiment_pins.json"
    p.write_text(json.dumps({"pins": rows}), encoding="utf-8")
    return p


def test_pin_active_through_until_date_inclusive(tmp_path):
    path = _pins(tmp_path, [{"sku": "W5230P450590", "until": "2027-01-17"}])
    assert is_price_experiment_pinned("W5230P450590", now=datetime(2027, 1, 17, 23, 0), path=path)
    assert not is_price_experiment_pinned("W5230P450590", now=datetime(2027, 1, 18, 0, 1), path=path)
    assert not is_price_experiment_pinned("OTHER", now=datetime(2027, 1, 1), path=path)


def test_malformed_or_missing_pins_are_ignored(tmp_path):
    path = _pins(tmp_path, [{"sku": "A"}, {"until": "2027-01-01"}, "junk", {"sku": "B", "until": "2027-01-01"}])
    assert [p["sku"] for p in load_price_experiment_pins(path)] == ["B"]
    assert active_price_experiment_skus(now=datetime(2026, 12, 20), path=tmp_path / "missing.json") == set()
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert load_price_experiment_pins(bad) == []


def _service(live_price, writes):
    svc = InventorySyncService.__new__(InventorySyncService)
    svc.logger = logging.getLogger(__name__)
    svc._resolve_listing_price = lambda sku, product: live_price
    svc._refresh_stored_cost_on_skip = lambda *a, **k: None

    def fake_update(sku, price):
        writes.append((sku, price))
        return False

    svc.update_ebay_price = fake_update
    return svc


def _product(base_cost):
    return {"cost_breakdown": json.dumps({"base_cost": base_cost, "selling_price": 1.0})}


def test_sync_skips_below_floor_raise_for_pinned_sku(monkeypatch):
    monkeypatch.setattr(sync_mod, "is_price_experiment_pinned", lambda sku: sku == "PINNED")
    writes: list = []
    # live $60 on a $66.67 base cost is below the 10% floor; cost unchanged.
    svc = _service(60.0, writes)
    assert svc._check_and_update_price("PINNED", _product(66.67), 66.67, 0.0, dry_run=False) is None
    assert writes == []
    assert getattr(svc, "experiment_floor_skipped", 0) == 1

    svc2 = _service(60.0, writes)
    with pytest.raises(RuntimeError):  # fake write fails after being attempted
        svc2._check_and_update_price("UNPINNED", _product(66.67), 66.67, 0.0, dry_run=False)
    assert [w[0] for w in writes] == ["UNPINNED"]


def test_sync_still_reprices_pinned_sku_on_material_cost_change(monkeypatch):
    monkeypatch.setattr(sync_mod, "is_price_experiment_pinned", lambda sku: True)
    writes: list = []
    svc = _service(60.0, writes)
    # GIGA cost jumped from $66.67 to $90: loss protection must still fire.
    with pytest.raises(RuntimeError):  # fake write fails after being attempted
        svc._check_and_update_price("PINNED", _product(66.67), 90.0, 0.0, dry_run=False)
    assert [w[0] for w in writes] == ["PINNED"]


def test_sync_holds_pinned_price_when_cost_drops(monkeypatch):
    # 2026-12-21: W5123P397514 cost fell 155.06 -> 147.26 and sync moved the
    # test price 246.99 -> 264.51.
    monkeypatch.setattr(sync_mod, "is_price_experiment_pinned", lambda sku: sku == "PINNED")
    writes: list = []
    svc = _service(246.99, writes)
    assert svc._check_and_update_price("PINNED", _product(155.06), 101.40, 45.86, dry_run=False) is None
    assert writes == []
    assert getattr(svc, "experiment_cost_drop_skipped", 0) == 1

    with pytest.raises(RuntimeError):  # fake write fails after being attempted
        svc._check_and_update_price("UNPINNED", _product(155.06), 101.40, 45.86, dry_run=False)
    assert [w[0] for w in writes] == ["UNPINNED"]
