import sqlite3

import pytest

from src.services import listing_qc
from src.utils.listing_quality_gate import ListingQualityIssue
from src.services.qc_experience_registry import (
    ensure_qc_experience_registry,
    register_experience,
    register_rule,
)
from src.services.qc_experience_seed import seed_initial_qc_experiences


def _candidate():
    return {
        "title": "Solid Wood Side Table",
        "description": "<div><h2>KEY FEATURES</h2><ul><li>Solid wood side table.</li></ul></div>",
        "categoryId": "38204",
        "categoryName": "End & Side Tables",
        "aspects": {
            "Brand": ["AquaVerve"],
            "Type": ["End & Side Tables"],
        },
    }


def _fact_sheet_result(status="pass", violations=None):
    return {
        "status": status,
        "violations": violations or [],
        "source_fingerprint": "source-hash",
        "candidate_fingerprint": "candidate-hash",
    }


def test_run_listing_qc_returns_pass_with_shared_inputs(monkeypatch):
    monkeypatch.setattr(listing_qc, "validate_listing_quality", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        listing_qc,
        "check_fact_sheet_violations",
        lambda **kwargs: _fact_sheet_result(),
    )

    result = listing_qc.run_listing_qc(
        sku="SKU-PASS",
        candidate=_candidate(),
        source_title="Solid Wood Side Table",
        source_description="A solid wood side table.",
        source_attributes={"Material": "Solid Wood"},
        source_specs={},
        images=["one", "two"],
        videos=[],
        fact_sheet_conn=sqlite3.connect(":memory:"),
        qc_profile="furniture",
    )

    assert result["status"] == "pass"
    assert result["fact_sheet_status"] == "pass"
    assert result["blockers"] == []
    assert result["source_fingerprint"] == "source-hash"
    assert result["candidate_fingerprint"] == "candidate-hash"
    assert result["sku"] == "SKU-PASS"


def test_run_listing_qc_blocks_fact_sheet_violation(monkeypatch):
    monkeypatch.setattr(listing_qc, "validate_listing_quality", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        listing_qc,
        "check_fact_sheet_violations",
        lambda **kwargs: _fact_sheet_result(
            "violations",
            [
                {
                    "claim_type": "semantic_material",
                    "claim_text": "fabric",
                    "severity": "CRITICAL",
                    "source_evidence": "solid wood",
                }
            ],
        ),
    )

    result = listing_qc.run_listing_qc(
        sku="SKU-FACT",
        candidate=_candidate(),
        source_title="Solid Wood Side Table",
        source_description="A solid wood side table.",
        source_attributes={"Material": "Solid Wood"},
        source_specs={},
        images=["one", "two"],
        fact_sheet_conn=sqlite3.connect(":memory:"),
        qc_profile="furniture",
    )

    assert result["status"] == "blocked"
    assert result["fact_sheet_status"] == "violations"
    assert len(result["blockers"]) == 1
    assert "semantic_material" in result["blockers"][0]
    assert result["fact_sheet_violations"][0]["severity"] == "CRITICAL"


def test_run_listing_qc_attaches_rule_and_experience_provenance(monkeypatch):
    monkeypatch.setattr(listing_qc, "validate_listing_quality", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        listing_qc,
        "check_fact_sheet_violations",
        lambda **kwargs: _fact_sheet_result(
            "violations",
            [
                {
                    "claim_type": "semantic_material",
                    "claim_text": "fabric",
                    "severity": "CRITICAL",
                    "source_evidence": "solid wood",
                }
            ],
        ),
    )
    conn = sqlite3.connect(":memory:")
    ensure_qc_experience_registry(conn)
    register_experience(
        conn,
        experience_id="EXP-MATERIAL-001",
        title="Unsupported material claim",
        domain="fact_sheet",
        root_cause="generator_hallucination",
        evidence={"source": "solid wood", "candidate": "fabric"},
        fix_action="remove unsupported material",
        status="confirmed",
    )
    register_rule(
        conn,
        rule_id="FACT_SHEET-SEMANTIC_MATERIAL",
        experience_id="EXP-MATERIAL-001",
        domain="fact_sheet",
        severity="CRITICAL",
        condition="candidate material is unsupported by source",
        action="block",
        status="enforced",
    )

    result = listing_qc.run_listing_qc(
        sku="SKU-PROVENANCE",
        candidate=_candidate(),
        source_title="Solid Wood Side Table",
        source_description="A solid wood side table.",
        source_attributes={"Material": "Solid Wood"},
        source_specs={},
        images=["one", "two"],
        fact_sheet_conn=conn,
        qc_profile="furniture",
    )

    assert result["rule_ids"] == ["FACT_SHEET-SEMANTIC_MATERIAL"]
    assert result["experience_ids"] == ["EXP-MATERIAL-001"]
    assert result["rule_provenance"][0]["status"] == "enforced"
    assert result["evidence_refs"][0]["source_evidence"] == "solid wood"


def test_run_listing_qc_attaches_narrow_side_table_rule_provenance(monkeypatch):
    monkeypatch.setattr(
        listing_qc,
        "validate_listing_quality",
        lambda *args, **kwargs: [
            ListingQualityIssue(
                "category_mismatch",
                "side_table should use category 38204",
                field="categoryId",
            )
        ],
    )
    monkeypatch.setattr(
        listing_qc,
        "check_fact_sheet_violations",
        lambda **kwargs: _fact_sheet_result(),
    )
    conn = sqlite3.connect(":memory:")
    seed_initial_qc_experiences(conn)

    result = listing_qc.run_listing_qc(
        sku="SKU-SIDE-TABLE",
        candidate=_candidate(),
        source_title="23 inch Mid-Century Side Table",
        source_description="A side table.",
        source_attributes={},
        source_specs={},
        images=["one", "two"],
        fact_sheet_conn=conn,
        qc_profile="furniture",
    )

    assert result["status"] == "blocked"
    assert result["rule_ids"] == [
        "QUALITY_GATE-CATEGORY_MISMATCH",
        "QUALITY_GATE-SIDE_TABLE_CATEGORY_PROFILE",
    ]
    assert "EXP-SIDE-TABLE-CATEGORY-20260804" in result["experience_ids"]


def test_run_listing_qc_marks_fact_sheet_unavailable_and_blocks(monkeypatch):
    monkeypatch.setattr(listing_qc, "validate_listing_quality", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        listing_qc,
        "check_fact_sheet_violations",
        lambda **kwargs: _fact_sheet_result("unavailable"),
    )

    result = listing_qc.run_listing_qc(
        sku="SKU-UNAVAILABLE",
        candidate=_candidate(),
        source_title="Solid Wood Side Table",
        source_description="A solid wood side table.",
        source_attributes={"Material": "Solid Wood"},
        source_specs={},
        images=["one", "two"],
        fact_sheet_conn=sqlite3.connect(":memory:"),
        qc_profile="furniture",
    )

    assert result["status"] == "unavailable"
    assert result["fact_sheet_status"] == "unavailable"
    assert result["blockers"] == ["FactSheet guard unavailable (LLM failed or disabled)"]


def test_run_listing_qc_does_not_skip_fact_sheet_when_connection_is_missing(monkeypatch):
    monkeypatch.setattr(listing_qc, "validate_listing_quality", lambda *args, **kwargs: [])

    result = listing_qc.run_listing_qc(
        sku="SKU-NO-CONN",
        candidate=_candidate(),
        source_title="Solid Wood Side Table",
        source_description="A solid wood side table.",
        source_attributes={"Material": "Solid Wood"},
        source_specs={},
        images=["one", "two"],
        qc_profile="furniture",
    )

    assert result["status"] == "unavailable"
    assert result["fact_sheet_status"] == "unavailable"
    assert result["blockers"]


def test_run_listing_qc_blocks_quality_gate_exception(monkeypatch):
    def fail_quality(*args, **kwargs):
        raise RuntimeError("quality rules unavailable")

    monkeypatch.setattr(listing_qc, "validate_listing_quality", fail_quality)

    result = listing_qc.run_listing_qc(
        sku="SKU-ERROR",
        candidate=_candidate(),
        source_title="Solid Wood Side Table",
        source_description="A solid wood side table.",
        source_attributes={"Material": "Solid Wood"},
        source_specs={},
        images=["one", "two"],
        fact_sheet_conn=sqlite3.connect(":memory:"),
        qc_profile="furniture",
    )

    assert result["status"] == "blocked"
    assert result["fact_sheet_status"] == "not_run"
    assert result["blockers"] == ["Quality gate error: quality rules unavailable"]


def test_motors_profile_ignores_furniture_fact_sheet(monkeypatch):
    called = {"quality": False, "fact": False}

    def boom_quality(*args, **kwargs):
        called["quality"] = True
        raise RuntimeError("furniture gate must not run")

    def boom_fact(**kwargs):
        called["fact"] = True
        return _fact_sheet_result(
            "violations",
            [
                {
                    "claim_type": "semantic_material",
                    "claim_text": "polyurethane",
                    "severity": "CRITICAL",
                    "source_evidence": "pu, steel",
                }
            ],
        )

    monkeypatch.setattr(listing_qc, "validate_listing_quality", boom_quality)
    monkeypatch.setattr(listing_qc, "check_fact_sheet_violations", boom_fact)

    result = listing_qc.run_listing_qc(
        sku="W465P220507",
        candidate={
            "title": 'Air Compressor Accessory Kit - 3/8" OD x 60 Ft Blue PU Tubing',
            "description": "PU air hose kit.",
            "categoryId": "173950",
            "categoryName": "Air Compressors",
            "aspects": {},
        },
        source_title="PU tubing kit",
        source_description="pu steel blue",
        qc_profile="motors",
        fact_sheet_conn=sqlite3.connect(":memory:"),
    )

    assert called["quality"] is False
    assert called["fact"] is False
    assert result["fact_sheet_status"] == "pass"
    assert result["status"] == "pass"
    assert not any("semantic_material" in item or "polyurethane" in item.lower() for item in result["blockers"])


def test_motors_profile_blocks_incomplete_vehicle_fitment(monkeypatch):
    monkeypatch.setattr(listing_qc, "validate_listing_quality", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        listing_qc,
        "check_fact_sheet_violations",
        lambda **kwargs: _fact_sheet_result(),
    )

    result = listing_qc.run_listing_qc(
        sku="W3611P407492",
        candidate={
            "title": "3 inch Running Boards for Chevy trucks",
            "description": "Running boards for Chevy trucks and SUVs. Verify fitment before install.",
            "categoryId": "33650",
            "categoryName": "Running Boards & Step Bars",
            "aspects": {},
        },
        source_title="Running Boards Chevy Silverado",
        source_description="Chevy Silverado GMC Sierra",
        qc_profile="motors",
        fact_sheet_conn=sqlite3.connect(":memory:"),
    )

    assert result["status"] == "blocked"
    assert any("Fitment" in item for item in result["blockers"])


def test_motors_profile_passes_structured_fitment(monkeypatch):
    monkeypatch.setattr(listing_qc, "validate_listing_quality", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        listing_qc,
        "check_fact_sheet_violations",
        lambda **kwargs: _fact_sheet_result(),
    )

    result = listing_qc.run_listing_qc(
        sku="HITCH-OK",
        candidate={
            "title": "Class 3 Trailer Hitch 2 Inch Receiver for 2015-2020 Ford F-150",
            "description": "Fits 2015-2020 Ford F-150.",
            "categoryId": "33653",
            "categoryName": "Trailer Hitches",
            "aspects": {},
        },
        source_title="Trailer Hitch Ford F-150 2015-2020",
        source_description="2015 2016 2017 2018 2019 2020 Ford F-150",
        qc_profile="motors",
        fact_sheet_conn=None,
    )

    assert result["fact_sheet_status"] == "pass"
    assert result["status"] == "pass"
    assert result["blockers"] == []


def _forbid_furniture_gate(monkeypatch):
    def boom_quality(*args, **kwargs):
        raise RuntimeError("furniture gate must not run")

    def boom_fact(**kwargs):
        raise RuntimeError("fact sheet must not run")

    monkeypatch.setattr(listing_qc, "validate_listing_quality", boom_quality)
    monkeypatch.setattr(listing_qc, "check_fact_sheet_violations", boom_fact)


def test_motors_universal_fit_blocks_pieces_vs_package_includes_1x(monkeypatch):
    """W2680P518198: universal-fit must still fail Set/Number of Pieces vs 1 x."""
    _forbid_furniture_gate(monkeypatch)
    aspects = {
        "Type": ["Floor Mat"],
        "Number of Pieces": ["4"],
        "Fitment Type": ["Universal Fit"],
    }
    candidate = {
        "title": "Universal Fit All Weather Floor Mat Set",
        "description": "<h3>PACKAGE INCLUDES</h3><p>1 x Floor Mat</p>",
        "categoryId": "179462",
        "categoryName": "Other Automotive Care Supplies",
        "aspects": aspects,
    }

    result = listing_qc.run_listing_qc(
        sku="W2680P518198",
        candidate=candidate,
        source_title=candidate["title"],
        source_description="Universal fit floor mat set, 4 pieces.",
        qc_profile="motors",
        fact_sheet_conn=None,
    )

    assert result["fact_sheet_status"] == "pass"
    assert result["status"] == "blocked"
    assert any("package includes" in item.lower() for item in result["blockers"])
    assert not any(item.startswith("[Fitment]") for item in result["blockers"])
    assert candidate["aspects"] == aspects
    assert "compatibleProducts" not in candidate


def test_motors_universal_fit_blocks_set_word_vs_package_includes_1x(monkeypatch):
    _forbid_furniture_gate(monkeypatch)
    candidate = {
        "title": "Universal Fit Cabin Air Filter Set",
        "description": "<strong>PACKAGE INCLUDES</strong> 1 x Cabin Air Filter",
        "categoryId": "179462",
        "aspects": {"Type": ["Cabin Air Filter"], "Fitment Type": ["Universal Fit"]},
    }

    result = listing_qc.run_listing_qc(
        sku="W2680P518198",
        candidate=candidate,
        qc_profile="motors",
        fact_sheet_conn=None,
    )

    assert result["status"] == "blocked"
    assert result["quality_issues"][0]["code"] == "package_includes_set_qty_mismatch"
    assert not any(item.startswith("[Fitment]") for item in result["blockers"])


def test_motors_universal_fit_passes_when_package_qty_matches(monkeypatch):
    _forbid_furniture_gate(monkeypatch)
    candidate = {
        "title": "Universal Fit All Weather Floor Mat",
        "description": "<h3>PACKAGE INCLUDES</h3><p>4 x Floor Mat</p>",
        "categoryId": "179462",
        "aspects": {
            "Type": ["Floor Mat"],
            "Number of Pieces": ["4"],
            "Fitment Type": ["Universal Fit"],
        },
    }

    result = listing_qc.run_listing_qc(
        sku="MAT-OK",
        candidate=candidate,
        source_title=candidate["title"],
        source_description=candidate["description"],
        qc_profile="motors",
        fact_sheet_conn=None,
    )

    assert result["fact_sheet_status"] == "pass"
    assert result["status"] == "pass"
    assert result["blockers"] == []


def test_motors_one_named_set_in_box_does_not_false_fail(monkeypatch):
    _forbid_furniture_gate(monkeypatch)
    candidate = {
        "title": "10Pcs Chrome Vanadium Socket Set",
        "description": "<h3>PACKAGE INCLUDES</h3><p>1 x Socket Set</p>",
        "categoryId": "43998",
        "aspects": {
            "Type": ["Socket Set"],
            "Number of Pieces": ["10"],
        },
    }

    result = listing_qc.run_listing_qc(
        sku="SOCKET-SET",
        candidate=candidate,
        source_title=candidate["title"],
        source_description=candidate["description"],
        qc_profile="motors",
        fact_sheet_conn=None,
    )

    assert result["status"] == "pass"
    assert result["blockers"] == []


def test_motors_fitment_block_still_reports_package_includes_mismatch(monkeypatch):
    _forbid_furniture_gate(monkeypatch)
    candidate = {
        "title": "Running Board Set for Chevy trucks",
        "description": (
            "Running boards for Chevy trucks and SUVs. Verify fitment before install."
            "<h3>PACKAGE INCLUDES</h3><p>1 x Running Board</p>"
        ),
        "categoryId": "33650",
        "aspects": {"Type": ["Running Board"], "Number of Pieces": ["2"]},
    }

    result = listing_qc.run_listing_qc(
        sku="W3611P407492",
        candidate=candidate,
        qc_profile="motors",
        fact_sheet_conn=None,
    )

    assert result["status"] == "blocked"
    assert any(item.startswith("[Fitment]") for item in result["blockers"])
    assert any("package includes" in item.lower() for item in result["blockers"])


def test_motors_universal_fitment_type_without_ymm_does_not_hard_block(monkeypatch):
    """Sergey: Universal Fitment Type with no YMM table must not be a fitment blocker."""
    _forbid_furniture_gate(monkeypatch)
    candidate = {
        "title": "Mechanic Rolling Creeper Seat for trucks and SUVs",
        "description": "Low profile steel shop seat, black.",
        "categoryId": "33650",
        "aspects": {
            "Fitment Type": ["Universal"],
            "Material": ["Steel"],
            "Color": ["Black"],
        },
    }

    result = listing_qc.run_listing_qc(
        sku="CREEPER-UNI",
        candidate=candidate,
        source_title="Mechanic Rolling Creeper Seat",
        source_description="Steel shop seat, black. Fits trucks and SUVs.",
        source_attributes={"Material": "Steel", "Color": "Black"},
        qc_profile="motors",
        fact_sheet_conn=sqlite3.connect(":memory:"),
    )

    assert result["fact_sheet_status"] == "pass"
    assert result["status"] == "pass"
    assert result["blockers"] == []
    assert not any(item.startswith("[Fitment]") for item in result["warnings"])


def test_motors_universal_fit_still_blocks_invented_material(monkeypatch):
    _forbid_furniture_gate(monkeypatch)
    result = listing_qc.run_listing_qc(
        sku="SEAT-CANVAS",
        candidate={
            "title": "Universal Canvas Seat Cover",
            "description": "Canvas seat cover for trucks.",
            "categoryId": "33650",
            "aspects": {
                "Fitment Type": ["Universal Fitment Type"],
                "Material": ["Canvas"],
            },
        },
        source_title="Seat Cover",
        source_description="Polyester seat cover.",
        source_attributes={"Material": "Polyester"},
        qc_profile="motors",
    )

    assert result["status"] == "blocked"
    assert result["fact_sheet_status"] == "violations"
    assert any("semantic_material" in item and "canvas" in item for item in result["blockers"])
    assert not any(item.startswith("[Fitment]") for item in result["blockers"])


def test_motors_blocks_invented_color_against_source(monkeypatch):
    _forbid_furniture_gate(monkeypatch)
    result = listing_qc.run_listing_qc(
        sku="HITCH-COLOR",
        candidate={
            "title": "Universal Steel Trailer Hitch",
            "description": "Steel hitch.",
            "categoryId": "33653",
            "aspects": {
                "Fitment Type": ["Universal"],
                "Material": ["Steel"],
                "Color": ["Blue"],
            },
        },
        source_title="Steel trailer hitch",
        source_description="Black steel hitch.",
        source_attributes={"Material": "Steel", "Color": "Black"},
        qc_profile="motors",
    )

    assert result["status"] == "blocked"
    assert any("semantic_color" in item and "blue" in item for item in result["blockers"])
    assert not any(item.startswith("[Fitment]") for item in result["blockers"])


def test_motors_blocks_invented_capacity_against_source(monkeypatch):
    _forbid_furniture_gate(monkeypatch)
    result = listing_qc.run_listing_qc(
        sku="FUEL-CAN",
        candidate={
            "title": "Universal 5 Gallon Fuel Can",
            "description": "Portable 5 gallon fuel can.",
            "categoryId": "33650",
            "aspects": {"Fitment Type": ["Universal Fit"]},
        },
        source_title="Fuel Can",
        source_description="2 gallon portable fuel can.",
        qc_profile="motors",
    )

    assert result["status"] == "blocked"
    assert result["fact_sheet_status"] == "violations"
    assert any("semantic_capacity" in item and "5" in item for item in result["blockers"])
    assert not any(item.startswith("[Fitment]") for item in result["blockers"])


def test_motors_blocks_invented_load_and_keeps_source_range(monkeypatch):
    _forbid_furniture_gate(monkeypatch)
    invented = listing_qc.run_listing_qc(
        sku="LOAD-CHAIR",
        candidate={
            "title": "Universal Chair supports up to 45 lb",
            "description": "Supports up to 45 lb.",
            "categoryId": "33650",
            "aspects": {"Fitment Type": ["Universal"]},
        },
        source_title="Chair",
        source_description="Steel chair. No load figure.",
        qc_profile="motors",
    )
    assert invented["status"] == "blocked"
    assert any("semantic_capacity" in item and "45" in item for item in invented["blockers"])

    ranged = listing_qc.run_listing_qc(
        sku="OCC-TENT",
        candidate={
            "title": "Universal 6 person tent",
            "description": "6 person tent.",
            "categoryId": "33650",
            "aspects": {"Fitment Type": ["Universal"]},
        },
        source_title="4-6 person tent",
        source_description="Occupancy 4-6 person.",
        qc_profile="motors",
    )
    assert ranged["status"] == "blocked"
    assert any("semantic_capacity" in item and "6" in item for item in ranged["blockers"])
    assert any("4-6" in item for item in ranged["blockers"])

    five = listing_qc.run_listing_qc(
        sku="OCC-FIVE",
        candidate={
            "title": "Universal 5 person tent",
            "description": "5 person tent.",
            "categoryId": "33650",
            "aspects": {"Fitment Type": ["Universal"]},
        },
        source_title="4-6 person tent",
        source_description="Occupancy 4-6 person.",
        qc_profile="motors",
    )
    assert five["status"] == "blocked"
    assert any("semantic_capacity" in item and "5" in item for item in five["blockers"])

    keep = listing_qc.run_listing_qc(
        sku="OCC-KEEP",
        candidate={
            "title": "Universal 4-6 person tent",
            "description": "4-6 person tent.",
            "categoryId": "33650",
            "aspects": {"Fitment Type": ["Universal"]},
        },
        source_title="4-6 person tent",
        source_description="Occupancy 4-6 person.",
        qc_profile="motors",
    )
    assert not any("semantic_capacity" in item for item in keep["blockers"])


def test_motors_capacity_accepts_kg_lb_and_rejects_weight_as_load(monkeypatch):
    _forbid_furniture_gate(monkeypatch)
    converted = listing_qc.run_listing_qc(
        sku="KG-LB",
        candidate={
            "title": "Universal motor",
            "description": "Unit weighs 44 lb.",
            "categoryId": "33650",
            "aspects": {"Fitment Type": ["Universal"], "Item Weight": ["44 lb"]},
        },
        source_title="Motor",
        source_description="Weighs 20 kg.",
        source_specs={"Item Weight": "20 kg"},
        qc_profile="motors",
    )
    assert not any("semantic_capacity" in item for item in converted["blockers"])

    load_converted = listing_qc.run_listing_qc(
        sku="KG-LB-LOAD",
        candidate={
            "title": "Universal chair supports 44 lb",
            "description": "Supports 44 lb.",
            "categoryId": "33650",
            "aspects": {"Fitment Type": ["Universal"]},
        },
        source_title="Chair",
        source_description="Weight capacity 20 kg.",
        qc_profile="motors",
    )
    assert not any("semantic_capacity" in item for item in load_converted["blockers"])

    sixteen = listing_qc.run_listing_qc(
        sku="SIX-VS-16",
        candidate={
            "title": "Universal 6 person canopy",
            "description": "6 person canopy.",
            "categoryId": "33650",
            "aspects": {"Fitment Type": ["Universal"]},
        },
        source_title="16 persons canopy",
        source_description="Occupancy 16 persons.",
        qc_profile="motors",
    )
    assert any("semantic_capacity" in item and "6" in item for item in sixteen["blockers"])

    mixed = listing_qc.run_listing_qc(
        sku="WEIGHT-NOT-LOAD",
        candidate={
            "title": "Universal chair supports 45 lb",
            "description": "Supports 45 lb.",
            "categoryId": "33650",
            "aspects": {"Fitment Type": ["Universal"]},
        },
        source_title="Chair",
        source_description="Weighs 45 lb.",
        qc_profile="motors",
    )
    assert any("semantic_capacity" in item and "45" in item for item in mixed["blockers"])


def test_motors_universal_fit_still_blocks_claim_invent(monkeypatch):
    _forbid_furniture_gate(monkeypatch)
    result = listing_qc.run_listing_qc(
        sku="SEAT-WATER",
        candidate={
            "title": "Universal Shop Seat",
            "description": "Waterproof shop seat.",
            "categoryId": "33650",
            "aspects": {"Fitment Type": ["Universal"]},
        },
        source_title="Shop Seat",
        source_description="Steel frame shop seat.",
        qc_profile="motors",
    )

    assert result["fact_sheet_status"] == "pass"
    assert result["status"] == "blocked"
    assert any(item.startswith("[Claim]") and "waterproof" in item for item in result["blockers"])
    assert not any(item.startswith("[Fitment]") for item in result["blockers"])


def test_motors_fitment_block_still_runs_material_invent(monkeypatch):
    """Empty or failing fitment must not skip the deterministic FactSheet gate."""
    _forbid_furniture_gate(monkeypatch)
    result = listing_qc.run_listing_qc(
        sku="BOARD-CANVAS",
        candidate={
            "title": "Running Boards for Chevy trucks",
            "description": "Canvas running boards. Verify fitment before install.",
            "categoryId": "33650",
            "aspects": {"Material": ["Canvas"], "Fitment Type": ["Vehicle Specific Fit"]},
        },
        source_title="Running Boards",
        source_description="Steel running boards for Chevy Silverado.",
        source_attributes={"Material": "Steel"},
        qc_profile="motors",
    )

    assert result["status"] == "blocked"
    assert result["fact_sheet_status"] == "violations"
    assert any(item.startswith("[Fitment]") for item in result["blockers"])
    assert any("semantic_material" in item and "canvas" in item for item in result["blockers"])


def test_tool_table_item_weight_not_confused_with_load_capacity(monkeypatch):
    _forbid_furniture_gate(monkeypatch)
    html_desc = (
        "<p>Movers Dolly Heavy Duty 800 lb Capacity.</p>"
        "<table><tr><td>Item Weight</td><td><b>10.3 lbs</b></td></tr>"
        "<tr><td>Material</td><td><b>Aluminium Alloy</b></td></tr>"
        "<tr><td>Load Capacity</td><td><b>800 lb</b></td></tr></table>"
    )
    det = listing_qc.motors_deterministic_fact_violations(
        {
            "title": "Movers Dolly 800 lb Capacity",
            "description": html_desc,
            "aspects": {"Material": ["Aluminium Alloy"], "Item Weight": ["10.3 lbs"], "Load Capacity": ["800 lb"]},
        },
        source_title="Movers Dolly 800 lb Capacity, 7,000 lbs rated steel frame",
        source_description="Product Weight: 10.3 lbs. Maximum Weight Capacity: 800 lbs, 7,000 lbs static.",
        source_attributes={"Product Weight (lbs.)": "10.3"},
        source_specs={},
    )
    assert not any(v.get("claim_type") == "semantic_capacity" for v in det)


def test_furniture_run_listing_qc_blocks_vanity_cutout_assembly_and_depth_blindspots():
    src_attrs = {
        "Assembled Length (in.)": "24.0",
        "Assembled Width (in.)": "18.1",
        "Assembled Height (in.)": "34.0",
        "Product Weight (lbs.)": "83.78",
        "Assembly Required": "Yes",
        "Main Material": "MDF",
        "Color": "White",
    }
    src_specs = {"Faucet Mount": '4" Centerset'}
    src_desc = 'Bathroom vanity with ceramic sink. 4" Centerset faucet will fit (faucet not include). Assembly Required: Yes.'
    candidate = {
        "title": '24" Bathroom Vanity with Ceramic Sink',
        "description": (
            "<div><p>Pre-configured vanity with no separate faucet cutouts needed and "
            "no assembly headaches on finish or function.</p></div>"
        ),
        "categoryId": "175749",
        "aspects": {
            "Brand": ["AquaVerve"],
            "Type": ["Vanity Cabinet"],
            "Assembly Required": ["Yes"],
            "Item Length": ["24.0 in"],
            "Item Width": ["18.1 in"],
            "Item Height": ["34.0 in"],
            "Item Depth": ["24.0 in"],
            "Item Weight": ["83.78 lbs"],
        },
    }
    result = listing_qc.run_listing_qc(
        sku="N710P293309C",
        candidate=candidate,
        source_title='24" Bathroom Vanity with Ceramic Sink',
        source_description=src_desc,
        source_attributes=src_attrs,
        source_specs=src_specs,
        qc_profile="furniture",
        fact_sheet_conn=None,
    )
    assert result["status"] == "blocked"
    fact_types = {v["claim_type"] for v in result["fact_sheet_violations"]}
    assert {"faucet_cutout_contradiction", "assembly_contradiction", "semantic_dimension"} <= fact_types


def test_run_listing_qc_skips_fact_sheet_llm_when_already_blocked(monkeypatch):
    called = {"fact": False}

    def boom_fact(**kwargs):
        called["fact"] = True
        return _fact_sheet_result()

    monkeypatch.setattr(listing_qc, "check_fact_sheet_violations", boom_fact)
    monkeypatch.setattr(
        listing_qc,
        "validate_listing_quality",
        lambda *args, **kwargs: [
            ListingQualityIssue("category_mismatch", "bad category", field="categoryId")
        ],
    )
    res_local = listing_qc.run_listing_qc(
        sku="SKU-LOCAL-BLOCK",
        candidate=_candidate(),
        source_title="Table",
        source_description="Table",
        fact_sheet_conn=sqlite3.connect(":memory:"),
        qc_profile="furniture",
    )
    assert called["fact"] is False
    assert res_local["fact_sheet_status"] == "skipped_blocker"
    assert res_local["status"] == "blocked"

    monkeypatch.setattr(listing_qc, "validate_listing_quality", lambda *args, **kwargs: [])
    res_caller = listing_qc.run_listing_qc(
        sku="SKU-CALLER-BLOCK",
        candidate=_candidate(),
        source_title="Table",
        source_description="Table",
        fact_sheet_conn=sqlite3.connect(":memory:"),
        qc_profile="furniture",
        skip_fact_sheet=True,
    )
    assert called["fact"] is False
    assert res_caller["fact_sheet_status"] == "skipped_blocker"
    assert res_caller["status"] == "pass"

