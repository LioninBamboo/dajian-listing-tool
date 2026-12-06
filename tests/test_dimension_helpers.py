from src.utils.dimension_helpers import (
    extract_explicit_source_depth,
    extract_product_dimensions_from_text,
    find_weight,
    validate_item_depth,
    validate_optional_item_depth_aspect,
)


def test_product_weight_takes_precedence_over_overall_product_weight():
    """The source's item weight must win when both labels are present."""
    attrs = {
        "Overall Product Weight": "106.52 lbs",
        "Product Weight (lbs.)": "102.52",
    }

    assert find_weight(attrs) == 102.52


def test_extracts_luggage_size_triplet_as_length_width_height():
    text = (
        '28-inch checked luggage size: 18.5*11.6*29.5". '
        "Ideal for long-distance trips."
    )

    assert extract_product_dimensions_from_text(text) == {
        "length": 18.5,
        "width": 11.6,
        "height": 29.5,
    }


def test_extract_explicit_source_depth_ignores_300d_and_seat_package_depths():
    assert extract_explicit_source_depth(
        attrs={"Main Material": "300D Oxford", "Seat Depth": "18.5 in", "Package Depth": "40 in"},
        source_title="618D Camping Tent 3D Mesh",
        source_description=(
            'Drawer Depth: 12 in. Package dimensions 40L x 25W x 10H. '
            'The internal storage size is 46"W*14.5"D*5.3"H with a 15.75"W x 15.55"D x 22.05"H compartment.'
        ),
    ) is None

    assert extract_explicit_source_depth(
        attrs={"Assembled Length (in.)": "18.3", "Assembled Width (in.)": "20.0"},
        source_description='Bathroom vanity 20"W*18.3"D*34"H with ceramic basin.',
    ) == 18.3

    assert extract_explicit_source_depth(
        attrs={"Assembled Depth": "30.71"},
    ) == 30.7

    assert extract_explicit_source_depth(
        source_description=(
            'Weight Capacity Overall: 260LBS / Shelf: 33LBS Detailed Measurement '
            'Overall: 65.7"W x 14.9"D x 25.6"H / Cabinet: 31.4"W x 13.3"D x 20.6"H'
        ),
    ) == 14.9


def test_validate_optional_item_depth_catches_length_swap_and_package_dim():
    attrs = {
        "Assembled Length (in.)": "24.0",
        "Assembled Width (in.)": "18.1",
        "Assembled Height (in.)": "34.0",
    }
    bad = validate_optional_item_depth_aspect(
        {
            "Item Length": ["24.0 in"],
            "Item Width": ["18.1 in"],
            "Item Height": ["34.0 in"],
            "Item Depth": ["24.0 in"],
        },
        attributes=attrs,
    )
    assert bad is not None
    assert "matches Item Length" in bad[0]

    bad_pkg = validate_optional_item_depth_aspect(
        {
            "Item Length": ["24.0 in"],
            "Item Width": ["18.1 in"],
            "Item Height": ["34.0 in"],
            "Item Depth": ["29.5 in"],
        },
        attributes=attrs,
    )
    assert bad_pkg is not None

    assert (
        validate_optional_item_depth_aspect(
            {
                "Item Length": ["24.0 in"],
                "Item Width": ["18.1 in"],
                "Item Height": ["34.0 in"],
                "Item Depth": ["18.1 in"],
            },
            attributes=attrs,
        )
        is None
    )
    assert (
        validate_optional_item_depth_aspect(
            {"Item Length": ["24.0 in"], "Item Width": ["18.1 in"], "Item Height": ["34.0 in"]},
            attributes=attrs,
        )
        is None
    )


def test_qwen_sanitize_llm_dimension_aspects_never_sets_depth_to_length():
    import qwen_optimizer

    aspects = {
        "Item Length": ["24.0 in"],
        "Item Width": ["18.1 in"],
        "Item Height": ["34.0 in"],
        "Item Depth": ["24.0 in"],
        "Product Dimensions": ['1"L x 1"W x 1"H'],
    }
    qwen_optimizer.sanitize_llm_dimension_aspects(
        aspects,
        dimensions={"length": "24.0", "width": "18.1", "height": "34.0"},
        attributes={"Assembled Length (in.)": "24.0", "Assembled Width (in.)": "18.1", "Assembled Height (in.)": "34.0"},
        source_title='24" Bathroom Vanity with Ceramic Sink',
        source_description='4" Centerset faucet will fit (faucet not include)',
    )
    assert aspects["Item Depth"] == ["18.1 in"]
    assert aspects["Product Dimensions"] == ['24.0"L x 18.1"W x 34.0"H']
