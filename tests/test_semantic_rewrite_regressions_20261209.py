"""Regressions seen in the 2026-12-09 live runs.

1. A protected, source-backed Frame Material (Rubberwood) was replaced with
   the first source material token (Mirror).
2. A description with no violating claim was rebuilt wholesale from supplier
   copy.
3. A multi-color source ("Black,Green") rewrote a green listing to Black.
"""

from src.services.semantic_rewrite import (
    apply_aspect_fixes,
    description_carries_violation,
)
from src.utils.source_parameter_alignment import find_source_parameter_mismatches


def _material_violation(text="steel"):
    return [
        {
            "claim_type": "semantic_material",
            "claim_text": text,
            "severity": "CRITICAL",
            "source_evidence": "mirror, rubberwood, solid wood, walnut",
        }
    ]


def test_protected_frame_material_kept_when_source_backed():
    aspects = {"Material": ["Mirror"], "Frame Material": ["Rubberwood"]}
    new_a, notes, _ = apply_aspect_fixes(
        aspects,
        violations=_material_violation(),
        source_attrs={"Main Material": "Mirror"},
        source_sheet={"materials": ["mirror", "rubberwood", "solid wood", "walnut"]},
        source_dims_trustworthy=True,
        source_dims={},
        protected_keys={"Frame Material"},
    )
    assert new_a["Frame Material"] == ["Rubberwood"]
    assert any("kept (source-backed)" in n for n in notes)


def test_protected_frame_material_still_replaced_when_unsourced():
    aspects = {"Material": ["Mirror"], "Frame Material": ["Steel"]}
    new_a, notes, _ = apply_aspect_fixes(
        aspects,
        violations=_material_violation(),
        source_attrs={"Main Material": "Rubberwood"},
        source_sheet={"materials": ["rubberwood"]},
        source_dims_trustworthy=True,
        source_dims={},
        protected_keys={"Frame Material"},
    )
    assert new_a["Frame Material"] != ["Steel"]


def test_description_without_claim_is_not_flagged():
    desc = "<p>Dual disc brakes and a high carbon steel frame. Pink.</p>"
    violations = [
        {"claim_type": "semantic_capacity", "claim_text": "300 lbs (source: NOT_FOUND)", "severity": "HIGH"}
    ]
    assert description_carries_violation(desc, violations) is False


def test_description_with_claim_is_flagged_across_formatting():
    desc = "<li>Holds up to 10,000 lbs</li><li>3-person seating</li>"
    assert description_carries_violation(
        desc, [{"claim_type": "semantic_capacity", "claim_text": "10000 lbs", "severity": "HIGH"}]
    )
    assert description_carries_violation(
        desc, [{"claim_type": "semantic_capacity", "claim_text": "3 person (source: 2 person)", "severity": "CRITICAL"}]
    )


def test_description_check_ignores_medium_and_is_conservative_on_empty_claim():
    desc = "<p>Simple table.</p>"
    assert not description_carries_violation(
        desc, [{"claim_type": "semantic_feature", "claim_text": "simple", "severity": "MEDIUM"}]
    )
    assert description_carries_violation(
        desc, [{"claim_type": "semantic_color", "claim_text": "", "severity": "CRITICAL"}]
    )


def _color_rows(live, source, title):
    rows = find_source_parameter_mismatches(
        source_attributes={"Main Color": source},
        source_title=title,
        source_description="",
        candidate_aspects={"Color": live} if live else {},
    )
    return [r for r in rows if r.get("field") == "Color"]


def test_non_primary_source_color_named_in_title_is_faithful():
    assert _color_rows(["Green"], "Black,Green", "AirFrame Upholstered Bed Frame Queen Green") == []


def test_non_primary_source_color_without_title_evidence_still_flagged():
    assert _color_rows(["White"], "Black,White", "AirFrame Upholstered Bed Frame")


def test_color_not_in_source_still_flagged():
    rows = _color_rows(["Red"], "Black,Green", "Bed Frame Green")
    assert rows and rows[0]["expected"] == "Green"


def test_missing_color_prefers_title_component():
    rows = _color_rows([], "Black,Green", "Upholstered Bed Frame Green")
    assert rows and rows[0]["expected"] == "Green"
    rows = _color_rows([], "Black,Green", "Upholstered Bed Frame")
    assert rows and rows[0]["expected"] == "Black"


# ── plan-level: keep live description / skip no-op republish ─────────────

import pytest

import src.services.semantic_rewrite as sr
from src.services.semantic_rewrite import RewritePlan, SkipResult, plan_rewrite
try:
    from tests.test_semantic_rewrite import FakeDajian, FakeEbay, FakeSnapshot, _insert_sku, _mem_db
except ModuleNotFoundError:  # collected with rootdir-relative module names
    from test_semantic_rewrite import FakeDajian, FakeEbay, FakeSnapshot, _insert_sku, _mem_db

LIVE_DESC = "<div><p>Curated live copy for a pink kids bike with dual disc brakes.</p></div>"


@pytest.fixture
def _plan_env(monkeypatch):
    def setup(violations, live_aspects):
        conn = _mem_db()
        _insert_sku(conn, "SKU-KEEP")
        monkeypatch.setattr(sr, "_fetch_source_snapshot", lambda d, s: (FakeSnapshot(sku="SKU-KEEP"), {}))
        import src.services.source_refresh as sref

        monkeypatch.setattr(sref, "refresh_skus", lambda *a, **k: {})
        from src.utils import listing_fact_sheet as lfs

        monkeypatch.setattr(lfs, "fact_sheet_for_content", lambda *a, **k: None)
        monkeypatch.setattr(
            lfs,
            "check_fact_sheet_violations",
            lambda **k: {"status": "violations", "violations": violations},
        )
        import src.utils.claim_diff_engine as cde

        monkeypatch.setattr(cde, "detect_claim_violations", lambda *a, **k: [])
        monkeypatch.setattr(sr, "validate_rewrite", lambda **k: {"passed": True})
        monkeypatch.setattr(sr, "get_required_aspect_names", lambda c: set())
        monkeypatch.setattr(
            sr,
            "build_description_from_source",
            lambda **k: "<div>REBUILT FROM SOURCE " + ("x " * 200) + "</div>",
        )
        ebay = FakeEbay()
        ebay.inventory["product"]["title"] = "Kids Bike Pink"
        ebay.inventory["product"]["aspects"] = live_aspects
        ebay.offers[0]["listingDescription"] = LIVE_DESC
        return plan_rewrite(conn, FakeDajian(), ebay, "SKU-KEEP")

    return setup


def test_plan_keeps_live_description_when_claim_only_in_aspects(_plan_env):
    result = _plan_env(
        [{"claim_type": "semantic_capacity", "claim_text": "8 person", "severity": "HIGH"}],
        {"Seating Capacity": ["8"], "Color": ["Pink"]},
    )
    assert isinstance(result, RewritePlan), getattr(result, "reason", result)
    assert result.after["description"] == LIVE_DESC
    assert "Seating Capacity" not in result.after["aspects"]
    assert any("kept live copy" in n for n in result.notes)


def test_plan_rebuilds_when_description_carries_claim(_plan_env):
    result = _plan_env(
        [{"claim_type": "semantic_capacity", "claim_text": "dual disc brakes", "severity": "HIGH"}],
        {"Color": ["Pink"]},
    )
    assert isinstance(result, RewritePlan), getattr(result, "reason", result)
    assert "REBUILT FROM SOURCE" in result.after["description"]


def test_plan_skips_when_nothing_would_change(_plan_env):
    result = _plan_env(
        [{"claim_type": "semantic_color", "claim_text": "purple", "severity": "CRITICAL"}],
        {"Brand": ["Unbranded"], "Color": ["Pink"]},
    )
    assert isinstance(result, SkipResult)
    assert result.code == "no_change"


# ── 2026-12-09 batch dry-run findings ─────────────────────────────────────

from src.services.semantic_rewrite import _deterministic_source_counts


def test_seat_count_ignores_decimals_and_measurement_fields():
    counts = _deterministic_source_counts(
        "Foldable sofa bed recliner",
        "Seat Height: 16.95” Seat Width: 35.04”",
        {"Seat Width": "35.04”", "Seat Height": "16.95”", "Assembled Height (in.)": "27.95"},
        {},
    )
    assert "seat" not in counts


def test_seat_count_still_read_from_explicit_fields():
    assert _deterministic_source_counts("Sofa", "", {"Seats": "4 Seat"}, {})["seat"] == 4
    assert _deterministic_source_counts("3-Seat Couch", "", {}, {})["seat"] == 3
    assert _deterministic_source_counts("Bookcase", "", {"Number of Tiers": "5"}, {})["shelf"] == 5


def test_source_backed_unprotected_material_fields_are_kept():
    aspects = {
        "Material": ["Linen"],
        "Frame Material": ["Solid Wood"],
        "Upholstery Material": ["Velvet"],
    }
    new_a, notes, _ = apply_aspect_fixes(
        aspects,
        violations=[{"claim_type": "semantic_material", "claim_text": "velvet", "severity": "CRITICAL"}],
        source_attrs={"Main Material": "Linen"},
        source_sheet={"materials": ["linen", "solid wood"]},
        source_dims_trustworthy=True,
        source_dims={},
        protected_keys=set(),
    )
    assert new_a.get("Frame Material") == ["Solid Wood"]
    assert "Upholstery Material" not in new_a


def test_generator_prompts_make_perfect_for_optional_and_source_only():
    from pathlib import Path

    from src.services import garden_lifestyle_prompt as glp

    garden = Path(glp.__file__).read_text(encoding="utf-8")
    assert "Never invent a use scene" in garden
    main = Path("qwen_optimizer.py").read_text(encoding="utf-8")
    assert "Include all standard sections: Features, Perfect For" not in main
    assert "never invent use cases" in main


def test_material_tags_no_longer_expand_to_sturdy_filler():
    from src.utils.conversion_copy import _expand_token

    for tag in ("metal", "steel frame", "sturdy", "durable", "solid"):
        out = _expand_token(tag, label="chair", title="Metal Dining Chair") or ""
        assert "sturdy build is designed" not in out.lower()


def test_variant_marketing_is_not_used_as_a_feature_bullet():
    from scripts.audit_fix_active_listings import extract_source_feature_bullets

    src = (
        "<ul><li>Dual disc brakes give strong, consistent stopping power on any terrain</li>"
        "<li>Multiple Colors for Boys &amp; Girls - Available in blue, pink, red, black, and green</li></ul>"
        "<p>Available in two stylish colors, this lounge is both practical and elegant outdoors.</p>"
    )
    bullets = extract_source_feature_bullets(src)
    assert any("disc brakes" in b for b in bullets)
    assert not any("available in" in b.lower() or "multiple colors" in b.lower() for b in bullets)


def test_powered_tools_do_not_get_built_in_power_access_claim():
    from src.utils.conversion_copy import _expand_token

    for tag in ("battery powered", "gasoline powered", "power cord", "electric power"):
        out = _expand_token(tag, label="pump", title="Battery Powered Mini Pump") or ""
        assert "built-in power access" not in out.lower()
    out = _expand_token("usb charging station", label="end table", title="End Table with Charging Station") or ""
    assert "built-in power access" in out.lower()


def test_ebay_required_specific_is_restored_from_live_value():
    from src.services.semantic_rewrite import _restore_ebay_required_aspects

    exc = RuntimeError(
        'product-only inventory update failed 400: {"message":"A user error has occurred. '
        'The item specific Base Material is missing. Add Base Material to this listing"}'
    )
    aspects = {"Material": ["MDF"]}
    restored = _restore_ebay_required_aspects(exc, aspects, {"Base Material": ["Wood"], "Material": ["Wood"]})
    assert restored == ["Base Material"]
    assert aspects == {"Material": ["MDF"], "Base Material": ["Wood"]}
    assert _restore_ebay_required_aspects(RuntimeError("timeout"), {}, {"Base Material": ["Wood"]}) == []


def test_material_is_written_verbatim_from_source():
    from src.utils.source_parameter_alignment import material_exactly_matches_source

    for src in ("Solid Wood", "Particle Board+MDF", "Rubber Wood"):
        new_a, notes, _ = apply_aspect_fixes(
            {"Material": ["Metal"]},
            violations=[{"claim_type": "semantic_material", "claim_text": "metal", "severity": "CRITICAL"}],
            source_attrs={"Main Material": src},
            source_sheet={"materials": [src.lower()]},
            source_dims_trustworthy=True,
            source_dims={},
            protected_keys=set(),
        )
        assert material_exactly_matches_source(src, new_a["Material"]), (src, new_a["Material"])
