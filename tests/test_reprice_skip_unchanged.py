"""Guarded price equal to the live price must not cost an eBay write.

2026-12-08: sales_health low-conversion cuts proposed 450 cuts; the guard
lifted 350 back to the live price and each one was still written (~6 s).
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from scripts import batch_smart_reprice as bsr


def _decision(adjusted):
    return SimpleNamespace(ok=True, reason="pause_ad", adjusted_price=adjusted)


def test_guard_back_to_live_price_skips_write():
    with patch("src.services.repricing_guard.precheck_price", return_value=_decision(198.18)), \
         patch.object(bsr, "requests") as req, \
         patch.object(bsr, "update_trading_price") as trading:
        out = bsr.update_ebay_price(object(), "W882P565019", 191.78, expected_listing_id="1",
                                    current_price=198.18)
    assert out is bsr.PRICE_UNCHANGED
    assert not out
    req.get.assert_not_called()
    req.put.assert_not_called()
    trading.assert_not_called()


def test_real_cut_still_writes():
    with patch("src.services.repricing_guard.precheck_price", return_value=_decision(None)), \
         patch("src.services.repricing_guard.reprice_write_channel", return_value="trading"), \
         patch.object(bsr, "update_trading_price", return_value=True) as trading:
        out = bsr.update_ebay_price(object(), "WF316018AAG", 252.78, expected_listing_id="1",
                                    current_price=266.08)
    assert out and out is not bsr.PRICE_UNCHANGED
    trading.assert_called_once()


def test_without_current_price_behaviour_is_unchanged():
    with patch("src.services.repricing_guard.precheck_price", return_value=_decision(198.18)), \
         patch("src.services.repricing_guard.reprice_write_channel", return_value="trading"), \
         patch.object(bsr, "update_trading_price", return_value=True) as trading:
        out = bsr.update_ebay_price(object(), "W882P565019", 191.78, expected_listing_id="1")
    assert out
    trading.assert_called_once()
