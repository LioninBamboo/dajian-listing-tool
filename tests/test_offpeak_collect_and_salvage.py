"""Zero-API unit tests for tool collection filter and ERROR salvage classifier."""

from scripts.collect_giga_new_arrivals import _is_tool_candidate
from scripts.pick_salvage_error_skus import classify_error_row


def test_is_tool_candidate_filters_tools_and_excludes_vehicles_or_furniture() -> None:
    assert _is_tool_candidate("20 Ton Hydraulic Shop Press Heavy Duty H-Frame Garage Floor") is True
    assert _is_tool_candidate("Portable Benchtop Sandblaster Cabinet Kit 25 Gallon") is True
    assert _is_tool_candidate("Running Boards Side Steps Fit 2019-2024 Ford F-150") is False
    assert _is_tool_candidate("3-Seater Corduroy Sofa with Deep Cushions") is False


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
