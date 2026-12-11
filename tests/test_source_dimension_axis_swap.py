from scripts.audit_fix_active_listings import source_text_dimension_axis_swap as swap


def test_bookshelf_axis_swap_is_detected():
    desc = "<p>【Dimensions】35.8 inch wide, 11.8 inch deep, 35.8 inch height. Shelf gap 14.37 inches.</p>"
    assert "axes swapped" in swap(desc, [35.8, 35.8, 11.8])


def test_consistent_source_is_not_flagged():
    desc = "35.8 inch wide, 11.8 inch deep, 35.8 inch height"
    assert swap(desc, [35.8, 11.8, 35.8]) == ""


def test_different_size_is_not_an_axis_swap():
    desc = "48 inch wide, 16 inch deep, 30 inch height"
    assert swap(desc, [35.8, 35.8, 11.8]) == ""


def test_needs_three_axes_including_height():
    assert swap("35.8 inch wide and 11.8 inch deep", [35.8, 35.8, 11.8]) == ""
    assert swap("", [35.8, 35.8, 11.8]) == ""
    assert swap("35.8 inch wide, 11.8 inch deep, 35.8 inch height", [35.8, None, 11.8]) == ""
