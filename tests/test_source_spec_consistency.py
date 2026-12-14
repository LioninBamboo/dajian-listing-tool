"""Source-spec consistency rules (Item 366682630928 / W1820P510295, 2026-12-13)."""
from src.utils.listing_quality_gate import validate_listing_quality
from src.utils.source_spec_consistency import (
    bed_sizes_in,
    find_bed_size_mismatch,
    find_raw_attribute_bullets,
    find_soft_frame_material,
    find_source_material_conflict,
    find_source_spec_consistency_issues,
    parse_source_spec_table,
)

TD_K = '<td style="width: 40%;background: #F7F8FA">'
TD_V = '<td style="width: 60%">'


def _source_table(rows):
    body = "".join(f"<tr>\n{TD_K}{k}</td>\n{TD_V}{v}</td>\n</tr>" for k, v in rows)
    return f"<div><ul><li>Sturdy steel frame.</li></ul><table><tbody>{body}</tbody></table></div>"


BED_SOURCE_TITLE = (
    "California King Upholstered Platform Bed Frame with Sliding Side Shelves, "
    "Corduroy Padded Bed with High-Density Sponge, Low Profile Metal Slat Bed Frame"
)
BED_SOURCE_DESC = _source_table(
    [
        ("Product Type", "AirFrame Frame Bed"),
        ("Size", "California King Size, 82.3''W x 93.7'' L x 37.6''H"),
        ("Material", "Steel, High-Density Foam, Corduroy"),
    ]
)
BED_ATTRS = {"Main Material": "Foam", "Material": "Foam", "Assembled Length (in.)": "93.7"}

BROKEN_DESC = (
    "<h3>KEY FEATURES</h3><ul>"
    '<li style="margin-bottom:10px">Gliding side trays keep essentials close.</li>'
    '<li style="margin-bottom:10px">Assembled Length (in.): 93.70</li></ul>'
)
BROKEN_ASPECTS = {"Compatible Mattress Size": ["King"], "Frame Material": ["Foam"], "Material": ["Foam"]}
FIXED_DESC = BROKEN_DESC.replace('<li style="margin-bottom:10px">Assembled Length (in.): 93.70</li>', "")
FIXED_ASPECTS = {
    "Compatible Mattress Size": ["California King"],
    "Frame Material": ["Steel"],
    "Material": ["Steel, High-Density Foam, Corduroy"],
}


def _issues(description, aspects):
    return find_source_spec_consistency_issues(
        description=description,
        aspects=aspects,
        source_title=BED_SOURCE_TITLE,
        source_description=BED_SOURCE_DESC,
        attributes=BED_ATTRS,
    )


def test_parse_source_spec_table_reads_two_cell_rows():
    table = parse_source_spec_table(BED_SOURCE_DESC)
    assert table["material"] == "Steel, High-Density Foam, Corduroy"
    assert table["size"].startswith("California King")


def test_incident_listing_trips_all_four_rules():
    issues = {i.code: i.severity for i in _issues(BROKEN_DESC, BROKEN_ASPECTS)}
    assert issues == {
        "bed_size_mismatch": "BLOCKER",
        "frame_material_soft": "BLOCKER",
        "source_material_conflict": "WARNING",
        "raw_attribute_row_in_bullets": "WARNING",
    }


def test_fixed_listing_is_clean():
    assert _issues(FIXED_DESC, FIXED_ASPECTS) == []


def test_validate_listing_quality_surfaces_rules():
    issues = validate_listing_quality(
        {"title": "California King Bed", "description": BROKEN_DESC, "aspects": BROKEN_ASPECTS, "source_facts": {}},
        source_title=BED_SOURCE_TITLE,
        source_description=BED_SOURCE_DESC,
        attributes=BED_ATTRS,
    )
    codes = {i.code for i in issues}
    assert {"bed_size_mismatch", "frame_material_soft", "source_material_conflict", "raw_attribute_row_in_bullets"} <= codes


# ── bed size ──

def test_bed_sizes_consume_longer_names_first():
    assert bed_sizes_in("California King Platform Bed") == {"California King"}
    assert bed_sizes_in("Twin XL Daybed") == {"Twin XL"}
    assert bed_sizes_in("Twin over Full Bunk Bed") == {"Twin", "Full"}
    assert bed_sizes_in("Queen/King Headboard") == {"Queen", "King"}


def test_bed_size_matching_listing_passes():
    assert find_bed_size_mismatch(
        {"Compatible Mattress Size": ["Queen"]}, source_title="Queen Bed Frame", spec_table={}, attributes={}
    ) is None


def test_bed_size_skips_when_source_states_no_size():
    assert find_bed_size_mismatch(
        {"Compatible Mattress Size": ["Queen"]}, source_title="Upholstered Bed Frame", spec_table={}, attributes={}
    ) is None


def test_bed_size_wrong_size_blocks():
    issue = find_bed_size_mismatch(
        {"Compatible Mattress Size": ["King"]}, source_title="Queen Size Bed Frame", spec_table={}, attributes={}
    )
    assert issue is not None and issue.severity == "BLOCKER"


def test_bed_size_ignores_package_size_rows():
    assert find_bed_size_mismatch(
        {"Compatible Mattress Size": ["Queen"]},
        source_title="Queen Bed",
        spec_table={"package size": "King carton"},
        attributes={},
    ) is None


# ── frame material ──

def test_soft_frame_material_blocks_when_source_names_rigid_material():
    issue = find_soft_frame_material(
        {"Frame Material": ["Foam"]},
        spec_table={"material": "Steel, High-Density Foam, Corduroy"},
        attributes={"Material": "Foam"},
    )
    assert issue.code == "frame_material_soft" and issue.severity == "BLOCKER"
    assert "Steel" in issue.message


def test_soft_frame_material_only_warns_when_source_names_no_rigid_material():
    issue = find_soft_frame_material({"Frame Material": ["Chenille"]}, spec_table={}, attributes={"Main Material": "Chenille"})
    assert issue.code == "frame_material_soft_unsourced" and issue.severity == "WARNING"


def test_rigid_or_mixed_frame_material_passes():
    assert find_soft_frame_material({"Frame Material": ["Steel"]}) is None
    assert find_soft_frame_material({"Frame Material": ["Solid Wood"]}) is None
    assert find_soft_frame_material({"Frame Material": ["Rattan"]}) is None
    assert find_soft_frame_material({}) is None


# ── material conflict ──

def test_material_conflict_needs_internal_source_conflict():
    table = {"material": "Engineered Wood, Metal"}
    attrs = {"Material": "Engineered Wood, Metal"}
    assert find_source_material_conflict({"Material": ["Engineered Wood"]}, spec_table=table, attributes=attrs) is None


def test_material_conflict_passes_when_listing_follows_table():
    table = {"material": "Steel, High-Density Foam, Corduroy"}
    assert find_source_material_conflict(
        {"Material": ["Steel, Foam, Corduroy"]}, spec_table=table, attributes={"Material": "Foam"}
    ) is None


# ── raw attribute rows ──

def test_raw_attribute_rows_detected_only_in_bullets():
    desc = (
        "<ul><li>Product Weight (lbs.): 76.1</li><li>Holds 1100 lb (500 kg) of weight.</li></ul>"
        "<table><tr><td>Assembled Length (in.)</td><td>93.7</td></tr></table>"
    )
    assert find_raw_attribute_bullets(desc) == ["Product Weight (lbs.): 76.1"]


def test_prose_bullet_with_unit_is_not_raw_row():
    assert find_raw_attribute_bullets("<li>Measures 93.7 (in.) long for tall sleepers</li>") == []


def test_material_conflict_ignores_part_words():
    table = {"material": "Cabinet: MDF+Solid Wood/ Handle (iron)/ Sink: Ceramic"}
    issue = find_source_material_conflict(
        {"Material": ["Ceramic, MDF, Solid Wood, Iron"]}, spec_table=table, attributes={"Material": "Ceramic"}
    )
    assert issue is None


def test_source_bullet_extractor_drops_raw_attribute_rows():
    from scripts.audit_fix_active_listings import extract_source_feature_bullets

    bullets = extract_source_feature_bullets(
        "<ul><li>Assembled Length (in.): 93.70</li>"
        "<li>Two wooden side trays slide along the bed frame for bedside essentials.</li></ul>"
    )
    assert bullets == ["Two wooden side trays slide along the bed frame for bedside essentials."]


# ── lexicon-based material rule (2026-12-13 rework) ──

from src.utils.source_spec_consistency import canonical_materials  # noqa: E402


def test_canonical_materials_folds_typos_and_part_labels():
    assert canonical_materials("Cabinet: MDF+Solid Wood(Rubberwood+ Poplar)/ Handle (iron)/ Sink: Ceramic") == [
        "MDF", "Solid Wood", "Rubberwood", "Poplar", "Iron", "Ceramic"
    ]
    assert canonical_materials("Particboard + Rattan") == ["Particle Board", "Rattan"]
    assert canonical_materials("MDF + +Veener Birch") == ["MDF", "Birch Veneer"]


def test_less_specific_but_true_material_is_not_flagged():
    for listed, table in (("Wood", "Pine"), ("Metal", "Cold Rolled Steel"), ("MDF", "MDF board, painted finish")):
        assert find_source_material_conflict(
            {"Material": [listed]}, spec_table={"material": table}, attributes={"Material": listed}
        ) is None


def test_wood_does_not_cover_particle_board():
    issue = find_source_material_conflict(
        {"Material": ["Wood"]}, spec_table={"material": "Particboard + Rattan"}, attributes={"Material": "Wood+Rattan"}
    )
    assert issue is not None and "Particle Board" in issue.message


def test_material_fix_proposal_drops_generics_and_misleading_wood():
    from scripts.fix_material_conflict_20261213 import proposed_materials, rewrite_material_row

    assert proposed_materials("Particboard + Rattan", "Wood", "Wood+Rattan") == ["Particle Board", "Rattan"]
    assert proposed_materials(
        "Cabinet: MDF Board+ Solid Wood/ Glass: Tempered Glass/ Hardware: Metal", "Solid Wood+MDF+Glass", "x"
    ) == ["MDF", "Solid Wood", "Tempered Glass", "Metal"]
    assert proposed_materials("Cabinet: MDF/ Hardware: Metal/ Feet: Solid Wood", "Partice Board+MDF+Pine Wood",
                              "Partice Board+MDF+Pine Wood") == ["MDF", "Metal", "Particle Board", "Pine"]
    desc = '<tr><td style="a">Material</td><td style="b">MDF</td></tr>'
    out, changed = rewrite_material_row(desc, "MDF", "MDF, Particle Board")
    assert changed and ">MDF, Particle Board</td>" in out


def test_specific_listed_material_covers_generic_source_name():
    assert find_source_material_conflict(
        {"Material": ["MDF, Rubberwood, Poplar, Iron, Ceramic"]},
        spec_table={"material": "Cabinet: MDF+Solid Wood(Rubberwood+ Poplar)/ Handle (iron)/ Sink: Ceramic"},
        attributes={"Material": "Ceramic"},
    ) is None
