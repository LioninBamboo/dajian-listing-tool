"""2026-12-08 draft blocks: N708P404595J (Frame Material / Type) and
W2921P505747 (Department=Kids)."""
from src.utils.publish_source_aspect_guard import (
    _resolve_selection_only_values,
    guard_unsourced_aspects,
    material_value_supported_by_source,
)

DEPT = ["Boys", "Girls", "Men", "Unisex Adults", "Unisex Kids", "Women"]


def test_rigid_main_material_supports_frame_material():
    text = "Race Car Bed. Main Material: Plywood"
    fields = {"Main Material": "Plywood", "Product Type": "Race Car Bed"}
    assert material_value_supported_by_source("Frame Material", "Plywood", text, fields)


def test_soft_main_material_does_not_fill_frame_material():
    text = "Sofa. Main Material: Velvet"
    fields = {"Main Material": "Velvet"}
    assert not material_value_supported_by_source("Frame Material", "Velvet", text, fields)


def test_explicit_frame_field_wins_over_main_material():
    text = "Bed. Frame Material: Metal. Main Material: Plywood"
    fields = {"Main Material": "Plywood", "Frame Material": "Metal"}
    assert not material_value_supported_by_source("Frame Material", "Plywood", text, fields)
    assert material_value_supported_by_source("Frame Material", "Metal", text, fields)


def test_main_material_still_not_used_for_seat_or_countertop():
    fields = {"Main Material": "Plywood"}
    assert not material_value_supported_by_source("Seat Material", "Plywood", "Main Material: Plywood", fields)


def test_kids_maps_to_unisex_kids_only_when_allowed():
    assert _resolve_selection_only_values(["Kids"], DEPT) == (["Unisex Kids"], None)
    resolved, bad = _resolve_selection_only_values(["Kids"], ["Boys", "Girls"])
    assert resolved is None and bad == "Kids"
    assert _resolve_selection_only_values(["Kids"], ["Kids", "Adults"])[0] == ["Kids"]


def test_draft_equal_to_gate_expected_is_not_stripped():
    aspects = {"Type": ["Bed Frame"]}
    blockers = guard_unsourced_aspects(
        aspects,
        source_text="Race Car Bed with storage. Main Material: Plywood",
        required_names={"Type"},
        expected_values_by_name={"Type": "Bed Frame"},
        draft_aspects={"Type": ["Bed Frame"]},
    )
    assert blockers == []
    assert aspects["Type"] == ["Bed Frame"]


def test_draft_differing_from_expected_and_unsourced_still_blocks():
    aspects = {"Type": ["Bunk Bed"]}
    blockers = guard_unsourced_aspects(
        aspects,
        source_text="Race Car Bed with storage.",
        required_names={"Type"},
        expected_values_by_name={"Type": "Bed Frame"},
        draft_aspects={"Type": ["Bunk Bed"]},
    )
    assert "unsourced_required_aspect:Type" in blockers
