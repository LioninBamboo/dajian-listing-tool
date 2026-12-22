"""Collected source text must match what the daily source refresh would store."""

from scripts.collect_giga_new_arrivals import _build_description
from src.services.source_refresh import build_source_snapshot
from src.utils.claim_diff_engine import build_source_constraints, detect_claim_violations
from src.utils.listing_quality_gate import (
    infer_source_assembly_required,
    source_supports_foldable,
)


def _detail(**overrides):
    detail = {
        "sku": "WY000485AAC",
        "productName": "Outdoor Sun Lounger",
        "description": "<div>Details table only</div>",
        "characteristics": ["Hassle-Free Assembly: all screws included"],
        "comboFlag": True,
        "comboInfo": [{"sku": "A"}, {"sku": "B"}],
    }
    detail.update(overrides)
    return detail


def test_collected_description_keeps_features_and_carton_count():
    description = _build_description(_detail())
    assert "Hassle-Free Assembly" in description
    assert "Ships as 2 separate carton(s)" in description
    assert "Details table only" in description
    assert infer_source_assembly_required(source_description=description) == "Yes"


def test_collected_description_equals_refresh_snapshot():
    detail = _detail()
    assert _build_description(detail) == build_source_snapshot(detail).description_html


def test_grovepop_collector_matches_refresh_snapshot():
    from scripts.collect_giga_new_arrivals_grovepop import _build_description as build_grovepop

    detail = _detail()
    assert build_grovepop(detail) == build_source_snapshot(detail).description_html


def test_collected_description_falls_back_when_snapshot_unusable():
    assert _build_description({"description": "<p>raw</p>"}) == "<p>raw</p>"


def test_collapsed_shed_is_not_foldable_evidence():
    assert not source_supports_foldable(
        source_title="8ft x 6ft Outdoor Metal Storage Shed",
        source_description="Nothing irks a hobbyist more than the sight of a collapsed shed.",
    )
    assert source_supports_foldable(
        source_title="Metal Dog Playpen",
        source_description="Fold flat when not in use.",
    )


def _weather_violations(source_description):
    constraints = build_source_constraints({}, {}, source_description, "MGO Side Table")
    violations = detect_claim_violations(
        constraints, "MGO Side Table, Weather-Resistant", "", {}
    )
    return [v for v in violations if "weather_resistant" in str(v)]


def test_built_for_weather_grounds_weather_resistant_claim():
    assert not _weather_violations("MGO BUILT FOR WEATHER, NOT BABIED")
    assert _weather_violations("Shown in sunny weather on a patio")
