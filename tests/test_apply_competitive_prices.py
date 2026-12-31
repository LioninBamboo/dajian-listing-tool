"""Owner-approved prices below the 10% floor: re-check, pin, write, verify."""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from scripts import apply_competitive_prices as module
from src.services.live_listing_coverage import LiveListing
from src.utils.price_experiment import active_price_experiment_skus

INFO = {"price": 80.0, "shippingFee": 20.0, "skuAvailable": True}


def _row(**changes):
    return {"sku": "A", "listing_id": "1", "live": 200.0, "price": 160.0, "ad": 5.0, **changes}


def test_net_matches_the_engine_once_the_sale_reserve_is_removed():
    from src.services.pricing_engine import PricingEngine

    price, cost = 160.0, 106.0
    with_reserve = float(PricingEngine.net_margin_at_price(price, cost))
    assert module.net_without_sale(price, cost, 0.05) > with_reserve
    assert module.net_without_sale(price, cost, 0.0) > module.net_without_sale(price, cost, 0.05)


@pytest.mark.parametrize("row, live, info, reason", [
    (_row(), {"1": 200.0}, INFO, ""),
    (_row(), {"1": 210.0}, INFO, "live price is now 210.00"),
    (_row(), {"1": 160.0}, INFO, "already at this price"),
    (_row(), {}, INFO, "listing is not active"),
    (_row(), {"1": 200.0}, None, "supplier cost unreadable"),
    (_row(), {"1": 200.0}, {**INFO, "skuAvailable": False}, "supplier cost unreadable"),
    (_row(), {"1": 200.0}, {**INFO, "shippingFee": None}, "supplier cost unreadable"),
    (_row(), {"1": 200.0}, {**INFO, "price": 120.0}, "net would be"),
])
def test_only_rows_that_are_still_safe_are_ready(row, live, info, reason):
    ready, left_out = module.check_rows([row], live, {"A": info} if info else {})
    assert bool(ready) is (reason == "")
    if reason:
        assert left_out[0]["problem"].startswith(reason)


def test_held_sku_is_left_out(monkeypatch):
    monkeypatch.setattr("src.utils.reprice_hold.is_manual_price_hold", lambda sku: True)
    ready, left_out = module.check_rows([_row()], {"1": 200.0}, {"A": INFO})
    assert not ready and left_out[0]["problem"] == "price is on hold"


@pytest.fixture
def run(monkeypatch, tmp_path):
    pins = tmp_path / "pins.json"
    pins.write_text(json.dumps({"pins": [{"sku": "OLD", "until": "2099-01-01"}]}), encoding="utf-8")
    (tmp_path / "reports").mkdir()
    monkeypatch.setattr(module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(module, "PINS_PATH", pins)
    monkeypatch.setattr(module, "fetch_supplier_prices", lambda skus: {sku: INFO for sku in skus})
    listings = [LiveListing(item_id="1", sku="A", price=200.0), LiveListing(item_id="2", sku="B", price=200.0)]
    monkeypatch.setattr("src.services.listing_status_sync.fetch_all_active_listings", lambda: (listings, 2, True))
    monkeypatch.setattr("src.services.ebay_auth.EbayOAuthService", lambda *_a: MagicMock())
    approved = tmp_path / "approved.json"
    approved.write_text(json.dumps([_row(), _row(sku="B", listing_id="2")]), encoding="utf-8")

    def go(*argv, sales=(), statuses=("live", "live")):
        seen = {}

        def fake_apply(rows, _oauth, **kwargs):
            seen["pinned_before_write"] = active_price_experiment_skus(path=pins)
            seen["write"] = kwargs["write"].__name__
            return [{**row, "status": status} for row, status in zip(rows, statuses)]

        monkeypatch.setattr(module, "apply_plan", fake_apply)
        monkeypatch.setattr("src.services.live_price_check.running_markdown_sales", lambda: list(sales))
        code = module.main([str(approved), *argv])
        return code, seen, active_price_experiment_skus(path=pins)

    return go


def test_preview_changes_nothing(run):
    code, seen, pins = run()
    assert (code, seen, pins) == (0, {}, {"OLD"})


def test_refused_during_a_markdown_sale(run):
    code, seen, pins = run("--apply", sales=[{"end": "E"}])
    assert (code, seen, pins) == (2, {}, {"OLD"})


def test_prices_are_pinned_before_they_are_written(run):
    code, seen, pins = run("--apply")
    assert code == 0
    assert seen == {"pinned_before_write": {"OLD", "A", "B"}, "write": "write_listing_price"}
    assert pins == {"OLD", "A", "B"}


def test_pin_is_removed_when_the_price_did_not_go_live(run):
    code, _seen, pins = run("--apply", statuses=("live", "not_live"))
    assert code == 1 and pins == {"OLD", "A"}


def test_pin_is_removed_when_the_run_stopped_early(run):
    code, _seen, pins = run("--apply", statuses=("live",))
    assert code == 1 and pins == {"OLD", "A"}
