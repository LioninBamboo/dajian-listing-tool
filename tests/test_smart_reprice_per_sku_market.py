"""Per-SKU market comparables + low-confidence hold for batch smart reprice.

Regression for 2026-12-02 AutoParts dry run: market research was keyed by
category, so welders / a grain mill / bollards in cat 63700 all shared one
$168.85 avg from n=1, and 57 SKUs got a "market avg" below their own cost.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from tests.test_smart_reprice_time_budget import FakeClock, _patch_reprice


@pytest.fixture()
def reprice():
    from scripts import batch_smart_reprice as mod
    return mod


def _kw(reprice, title, category_id="63700"):
    return reprice.generate_search_keywords({"title": title, "category_id": category_id})


# ── keyword generation ───────────────────────────────────────────────────


def test_keyword_uses_title_not_category_preset(reprice, monkeypatch):
    monkeypatch.setitem(reprice.CATEGORY_SEARCH_KEYWORDS, "63700", "garage storage")
    welder = _kw(reprice, "200A MMA Stick Welder Arc Welding Machine IGBT Inverter")
    mill = _kw(reprice, "50L Electric Grain Mill Grinder for Corn Wheat Barley Oats")
    assert "welder" in welder[0]
    assert "grain mill" in mill[0]
    assert welder[0] != mill[0]
    assert "garage storage" not in welder + mill


def test_keyword_keeps_size_and_capacity_attributes(reprice):
    assert _kw(reprice, "3-Ton Floor Jack Steel Hydraulic Low-Profile Dual-Piston")[0].startswith(
        "3 ton floor jack"
    )
    assert _kw(reprice, "Rotating Engine Stand 1000 lb Capacity Steel Motor Cradle")[0].startswith(
        "1000 lb rotating engine stand"
    )
    assert _kw(reprice, "21-inch Portable Steel Tool Box with 4 Drawers, Antique Grey")[0] == "21 inch tool box"
    assert _kw(reprice, "Jumbo Metric Combination Wrench Set 10 PC Extra Large 34-50mm")[0].startswith(
        "10pc"
    )
    assert "50l" in _kw(reprice, "50L Electric Grain Mill Grinder")[0]


def test_keyword_handles_fractions_and_ignores_3_in_1(reprice):
    chain = _kw(reprice, '5/16" x 6\' Grade 70 Tow Chain Pack - 2pcs Heavy Duty')[0]
    assert "5/16 inch" in chain and "tow chain" in chain
    assert "16 inch" not in chain.replace("5/16 inch", "")
    vac = _kw(reprice, "8 Gallon Wet Dry Vacuum Cleaner 3-in-1 Shop Vac 1200W")[0]
    assert "3 inch" not in vac
    assert "wet dry vacuum" in vac


def test_keyword_keeps_thousands_separator_numbers_whole(reprice):
    kw = _kw(reprice, "RV Scissor Jack Set 5,000 lb Capacity - 4 Pack")[0]
    assert kw.startswith("5000 lb")
    assert "000 lb" not in kw.replace("5000 lb", "")


def test_keyword_ignores_accessory_sizes_after_head_clause(reprice):
    kw = _kw(reprice, "Forged Tow Chain with 8 Inch J Hook & Grab Hook - Grade 70")[0]
    assert kw == "forged tow chain"


def test_keyword_adds_vehicle_fitment_only_for_known_makes(reprice):
    hitch = _kw(reprice, 'Class 3 Trailer Hitch 2" Receiver for Toyota RAV4 2006-2018')
    assert hitch[0].endswith("toyota rav4")
    assert "2006" not in hitch[0]
    # broader fallback drops fitment
    assert "toyota" not in hitch[1]
    mill = _kw(reprice, "50L Electric Grain Mill Grinder for Corn Wheat Barley Oats")
    assert "corn" not in " ".join(mill)


def test_keyword_falls_back_to_category_preset_when_title_empty(reprice, monkeypatch):
    monkeypatch.setitem(reprice.CATEGORY_SEARCH_KEYWORDS, "38208", "sofa couch")
    assert reprice.generate_search_keywords({"title": "", "category_id": "38208"}) == ["sofa couch"]
    assert reprice.generate_search_keyword({"title": "Sectional Sofa Couch", "category_id": "38208"})


# ── reliability ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "mkt,cost,reliable,reason_prefix",
    [
        ({"avg_price": 168.85, "sample_size": 1}, 97.25, False, "low_sample"),
        ({"avg_price": 168.85, "sample_size": 4}, 97.25, False, "low_sample"),
        ({"avg_price": 58.52, "sample_size": 40}, 130.93, False, "market_avg_below_cost"),
        ({"avg_price": 0, "sample_size": 0}, 50.0, False, "no_market_data"),
        ({"avg_price": 718.88, "sample_size": 70}, 80.97, False, "market_avg_far_above_cost"),
        ({"avg_price": 210.0, "sample_size": 5}, 130.93, True, None),
    ],
)
def test_assess_market_reliability(reprice, mkt, cost, reliable, reason_prefix):
    ok, reason = reprice.assess_market_reliability(mkt, cost)
    assert ok is reliable
    if reason_prefix:
        assert reason.startswith(reason_prefix)
    else:
        assert reason is None


# ── research cache ───────────────────────────────────────────────────────


def test_research_is_cached_per_keyword_not_per_category(reprice, monkeypatch):
    monkeypatch.setattr(reprice.time, "sleep", lambda *_: None)
    calls = []

    def fake_fetch(_client, kw, category_id=None, min_price=None):
        calls.append((kw, category_id, min_price))
        avg = 400.0 if "welder" in kw else 300.0
        return {"avg_price": avg, "sample_size": 20, "source": "BROWSE_FALLBACK"}

    monkeypatch.setattr(reprice, "fetch_market_price", fake_fetch)
    cache = {}
    welder = {"sku": "W", "title": "200A MMA Stick Welder Arc Welding Machine", "category_id": "63700", "total_cost": 150}
    mill = {"sku": "M", "title": "50L Electric Grain Mill Grinder", "category_id": "63700", "total_cost": 150}
    mill2 = dict(mill, sku="M2")

    a = reprice.research_sku_market(None, welder, cache)
    b = reprice.research_sku_market(None, mill, cache)
    c = reprice.research_sku_market(None, mill2, cache)

    assert a["avg_price"] == 400.0 and b["avg_price"] == 300.0
    assert a["reliable"] and b["reliable"] and c["reliable"]
    assert len(calls) == 2  # same-title variant reuses the cached keyword
    assert all(min_price == 60 for _, _, min_price in calls)  # 40% of landed cost


def test_research_retries_broader_keyword_without_category(reprice, monkeypatch):
    monkeypatch.setattr(reprice.time, "sleep", lambda *_: None)
    calls = []

    def fake_fetch(_client, kw, category_id=None, min_price=None):
        calls.append((kw, category_id))
        if category_id:
            return {"avg_price": 168.85, "sample_size": 1}
        return {"avg_price": 260.0, "sample_size": 30}

    monkeypatch.setattr(reprice, "fetch_market_price", fake_fetch)
    p = {"sku": "J", "title": "3-Ton Floor Jack Steel Hydraulic Low-Profile Dual-Piston", "category_id": "63700", "total_cost": 168.91}
    mkt = reprice.research_sku_market(None, p, {})
    assert mkt["reliable"] is True
    assert mkt["avg_price"] == 260.0
    assert calls[0][1] == "63700" and calls[1][1] is None
    assert calls[0][0] != calls[1][0]


# ── low-confidence hold in run_batch_reprice ─────────────────────────────


def _product(sku, title, cost, category_id="63700"):
    return {
        "sku": sku,
        "title": title,
        "image_url": "",
        "category_id": category_id,
        "total_cost": cost,
        "listing_id": f"L-{sku}",
        "cost_breakdown": {"total_dajian_cost": cost},
        "suggested_price": 0,
    }


def _run(reprice, monkeypatch, tmp_path, products, snapshot_by_kw, current=180.0):
    clock = FakeClock()
    spies = _patch_reprice(monkeypatch, tmp_path, reprice, products, clock)
    monkeypatch.setattr(reprice, "read_current_listing_price", lambda *a, **k: current)

    def fake_fetch(_client, kw, category_id=None, min_price=None):
        for needle, snap in snapshot_by_kw.items():
            if needle in kw:
                return dict(snap)
        return {"avg_price": 0, "sample_size": 0}

    monkeypatch.setattr(reprice, "fetch_market_price", fake_fetch)
    report = reprice.run_batch_reprice(dry_run=False, send_email=False, time_budget_min=0)
    return report, spies


def test_low_sample_market_holds_current_price(reprice, monkeypatch, tmp_path):
    products = [_product("MILL", "50L Electric Grain Mill Grinder", 129.41)]
    report, spies = _run(
        reprice, monkeypatch, tmp_path, products,
        {"grain mill": {"avg_price": 168.85, "sample_size": 1, "source": "BROWSE_FALLBACK"}},
        current=230.0,
    )
    row = report["results"][0]
    assert row["status"] == "held_low_confidence"
    assert row["strategy"] == "HOLD_LOW_CONFIDENCE"
    assert row["new_price"] == 230.0
    assert row["market_unreliable_reason"].startswith("low_sample")
    assert spies["puts"] == []
    assert report["summary"]["held_low_confidence"] == 1
    assert report["summary"]["price_down"] == 0
    assert report["market_by_sku"]["MILL"]["reliable"] is False


def test_market_avg_below_cost_does_not_drop_to_floor(reprice, monkeypatch, tmp_path):
    products = [_product("WRENCH", "11pc Jumbo Combination Wrench Set", 130.93)]
    report, spies = _run(
        reprice, monkeypatch, tmp_path, products,
        {"wrench": {"avg_price": 58.52, "sample_size": 60, "source": "BROWSE_FALLBACK"}},
        current=260.0,  # above the cost floor
    )
    row = report["results"][0]
    assert row["status"] == "held_low_confidence"
    assert row["new_price"] == 260.0
    assert row["floor_price"] < 260.0
    assert row["market_unreliable_reason"].startswith("market_avg_below_cost")
    assert spies["puts"] == []


def test_low_confidence_still_lifts_loss_making_price_to_floor(reprice, monkeypatch, tmp_path):
    products = [_product("HOIST", "2 Ton Engine Hoist Shop Crane", 257.82)]
    report, spies = _run(
        reprice, monkeypatch, tmp_path, products,
        {"hoist": {"avg_price": 95.55, "sample_size": 86}},
        current=200.0,  # below landed cost → below floor
    )
    row = report["results"][0]
    assert row["strategy"] == "LOW_CONFIDENCE_FLOOR_RAISE"
    assert row["new_price"] == pytest.approx(row["floor_price"])
    assert row["new_price"] > 200.0
    assert spies["puts"] == ["HOIST"]


def test_reliable_per_sku_market_reprices_each_sku_independently(reprice, monkeypatch, tmp_path):
    products = [
        _product("WELD", "200A MMA Stick Welder Arc Welding Machine", 100.0),
        _product("MILL", "50L Electric Grain Mill Grinder", 100.0),
    ]
    report, _ = _run(
        reprice, monkeypatch, tmp_path, products,
        {
            "welder": {"avg_price": 260.0, "sample_size": 30},
            "grain mill": {"avg_price": 150.0, "sample_size": 30},
        },
    )
    by_sku = {r["sku"]: r for r in report["results"]}
    assert by_sku["WELD"]["market_avg"] == 260.0
    assert by_sku["MILL"]["market_avg"] == 150.0
    assert by_sku["WELD"]["market_reliable"] and by_sku["MILL"]["market_reliable"]
    assert by_sku["WELD"]["status"] != "held_low_confidence"
