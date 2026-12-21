"""Zero-API unit tests for tool collection filter and ERROR salvage classifier."""

from datetime import datetime

from scripts.collect_giga_new_arrivals import _is_tool_candidate
from scripts.pick_daily_publish_skus import _classify_error_tier
from scripts.pick_salvage_error_skus import classify_error_row


def test_is_tool_candidate_filters_tools_and_excludes_vehicles_or_furniture() -> None:
    assert _is_tool_candidate("20 Ton Hydraulic Shop Press Heavy Duty H-Frame Garage Floor") is True
    assert _is_tool_candidate("Portable Benchtop Sandblaster Cabinet Kit 25 Gallon") is True
    assert _is_tool_candidate("4PACK Heavy Duty Work Stand Folding Work Table") is True
    assert _is_tool_candidate("Pedestal Floor Compact Bender 7 Dies Metal Tubing Bender") is True
    assert _is_tool_candidate("2 Pack 10 Inch Curved Draw knife Log Debarking Tool") is True
    assert _is_tool_candidate("Running Boards Side Steps Fit 2019-2024 Ford F-150") is False
    assert _is_tool_candidate("3-Seater Corduroy Sofa with Deep Cushions") is False


def test_flat_pack_manual_confirmation_cools_on_first_error() -> None:
    now = datetime(2026, 12, 14, 1, 0, 0)
    for err in (
        "[ERROR 2026-12-07T18:15:38] package geometry suggests a flat-pack product; manual confirmation required",
        "[ERROR 2026-12-09T18:15:38] unsourced_required_aspect:Base Material",
        "[ERROR 2026-12-09T18:15:38] implausible category 112590 for title 'Metal Side Table'",
        "[ERROR 2026-12-09T18:15:38] Type should be Bench",
        "[ERROR 2026-12-09T18:15:38] [FactSheet] semantic_capacity (CRITICAL): 400 lbs",
    ):
        tier, cooled = _classify_error_tier([err], now)
        assert tier == 2
        assert cooled is True

    tier_transient, cooled_transient = _classify_error_tier(
        ["[ERROR 2026-12-13T18:15:38] FactSheet guard unavailable (LLM failed or disabled)"],
        now,
    )
    assert tier_transient == 1
    assert cooled_transient is False


def test_pre_llm_assembly_conflict_skips_bad_flat_pack_before_qwen() -> None:
    from src.utils.listing_quality_gate import find_pre_llm_assembly_conflict

    conflict = find_pre_llm_assembly_conflict(
        source_title="Upholstered Dining Chairs Set of 2, No Assembly Required",
        source_description="Ships flat packed in carton. Assembly not required.",
        attributes={
            "Assembly Required": "No",
            "Assembled Length (in.)": "21.85",
            "Assembled Width (in.)": "19.69",
            "Assembled Height (in.)": "32.28",
        },
        specs={"Package Length (in.)": "35.0", "Package Width (in.)": "10.0", "Package Height (in.)": "22.0"},
    )
    assert conflict is not None and "manual confirmation required" in conflict
    assert (
        find_pre_llm_assembly_conflict(
            source_title="Oak Side Table",
            source_description="Simple assembly with included hardware.",
            attributes={"Assembly Required": "Yes"},
            specs={"Package Length (in.)": "24", "Package Width (in.)": "20", "Package Height (in.)": "6"},
        )
        is None
    )


def test_classify_error_row_prioritizes_salvageable_and_skips_hard_blocks() -> None:
    assert classify_error_row("SKU1", 10, ["Batch analysis error: missing categoryId"]) == 0
    assert classify_error_row("SKU2", 10, ["An attempt has been made to start a new process"]) == 0
    assert classify_error_row("SKU3", 10, ["Listing QC failed: Unsupported claim: hardwood"]) == 1
    assert classify_error_row("SKU4", 10, ["copy_skip reasons=far_above_market"]) is None
    assert classify_error_row("SKU5", 0, ["Batch analysis error: missing categoryId"]) is None
    assert (
        classify_error_row(
            "SKU6",
            10,
            ["Salvaged ERROR->COLLECTED for off-peak re-analysis", "missing categoryId"],
        )
        is None
    )


def test_blind_factsheet_retry_reset_does_not_clear_cooldown() -> None:
    from datetime import datetime, timezone

    now = datetime(2026, 12, 20, 0, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    logs = [
        "[ERROR 2026-12-19T18:00:00+00:00] unsourced_required_aspect:Type",
        "Reset READY->COLLECTED for FactSheet/aspect retry at 2026-12-19T18:36:53.435253",
    ]
    assert _classify_error_tier(logs, now) == (2, True)
    fold_logs = [
        "[ERROR 2026-12-19T18:05:00+00:00] source supports foldable/collapsible but Features is missing Foldable",
    ]
    assert _classify_error_tier(fold_logs, now) == (2, True)
