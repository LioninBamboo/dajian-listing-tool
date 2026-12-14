from scripts.fix_frame_material_unsourced_20261213 import decide, frame_evidence


def test_frame_evidence_picks_most_specific_material():
    values, _ = frame_evidence("Accent Chair", "<p>Built on a solid wood frame.</p><p>The wooden frame is sturdy.</p>")
    assert values == ["Solid Wood"]


def test_frame_evidence_reads_word_between_material_and_frame():
    values, _ = frame_evidence("", "Sturdy metal chrome frame supports 300 lb.")
    assert values == ["Metal"]


def test_frame_evidence_none_for_upholstery_only():
    assert frame_evidence("Chenille Sofa", "Soft chenille fabric over high-density foam.")[0] == []


def test_decide_removes_only_when_optional():
    assert decide([], ["Brand", "Type"]) == ("REMOVE", None)
    assert decide([], ["Frame Material"]) == ("MANUAL", None)
    assert decide([], None) == ("MANUAL", None)
    assert decide(["Steel"], ["Frame Material"]) == ("SET", "Steel")
    assert decide(["Solid Wood", "Metal"], []) == ("MANUAL", None)


def test_frame_evidence_hardwood_and_bentwood():
    assert frame_evidence("Side Chairs, Cushioned Seat Solid Hardwood Frame Chairs", "")[0] == ["Solid Wood"]
    assert frame_evidence("Counter Stools, Walnut Bentwood Frame, Linen Upholstered", "")[0] == ["Wood"]


def test_frame_evidence_made_of_and_structure_phrasing():
    assert frame_evidence("", "The chair's frame and legs are made of solid wood with enough security.")[0] == ["Solid Wood"]
    assert frame_evidence("", "The combination of wooden structure gives the sofa good support.")[0] == ["Wood"]


def test_frame_evidence_ignores_legs_only():
    assert frame_evidence("", "Brushed stainless steel chair legs with stable curved design.")[0] == []


def test_relocate_soft_material_moves_fabric_and_fill():
    from scripts.fix_frame_material_unsourced_20261213 import relocate_soft_material, transform

    out = relocate_soft_material({"Material": ["Corduroy,Foam+Spring"], "Upholstery Fabric": ["Fabric"]})
    assert out == {"Upholstery Fabric": ["Corduroy"], "Fill Material": ["Foam, Spring"]}
    out = relocate_soft_material({"Material": ["Boucle"], "Upholstery Fabric": ["Corduroy"], "Fill Material": ["Foam"]})
    assert out == {"Upholstery Fabric": ["Corduroy"], "Fill Material": ["Foam"]}
    assert transform({"Frame Material": ["Foam"], "Material": ["Foam"]}, "REMOVE", None, False) == {"Material": ["Foam"]}
    assert transform({"Frame Material": ["Foam"], "Material": ["Foam"]}, "REMOVE", None, True) == {"Fill Material": ["Foam"]}
