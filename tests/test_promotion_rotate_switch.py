"""The automatic 5% store sale can be switched off per store."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import src.services.ebay_discount_service as discount_mod
from scripts import auto_rotate_promotions as module
from src.utils import store_profile


def _profile(tmp_path, text):
    path = tmp_path / "store_profile.yaml"
    path.write_text(text, encoding="utf-8")
    return store_profile.load_store_profile(str(path))


def test_rotation_is_on_unless_the_store_turns_it_off(tmp_path):
    assert _profile(tmp_path, "store:\n  brand_name: X\n").scheduler_enable_promotion_rotate is True
    off = _profile(tmp_path, "server:\n  scheduler_enable_promotion_rotate: false\n")
    assert off.scheduler_enable_promotion_rotate is False


class _Service:
    """No sale is running or scheduled, so a rotation would create one."""

    created: list = []

    def fetch_promotions(self, _status):
        return []

    def create_markdown_sale(self, **kwargs):
        self.created.append(kwargs["name"])
        return {"success": False, "error": "stop here"}


@pytest.mark.parametrize("enabled, expected", [(True, 1), (False, 0)])
def test_rotate_follows_the_switch(monkeypatch, enabled, expected):
    monkeypatch.setattr(_Service, "created", [])
    monkeypatch.setattr(discount_mod, "EbayDiscountService", _Service)
    monkeypatch.setattr(
        module, "get_store_profile",
        lambda: SimpleNamespace(scheduler_enable_promotion_rotate=enabled, brand_name="X"),
    )
    assert module.rotate() is bool(expected)
    assert len(_Service.created) == expected
