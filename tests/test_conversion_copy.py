from src.utils.conversion_copy import (
    build_conversion_feature_bullets,
    is_thin_key_features_description,
    _is_keyword_soup,
)


def test_keyword_soup_detection():
    assert _is_keyword_soup("armrest easy to assemble king size storage multi-purpose upholstered")
    assert not _is_keyword_soup(
        "Soft chenille upholstery delivers a plush hand-feel that elevates bedroom style."
    )


def test_conversion_bullets_are_real_sentences():
    bullets = build_conversion_feature_bullets(
        title='65" Ottoman Bench, Chenille Bench for Bedroom, End of Bed Bench Upholstered',
        source_description=(
            "This upholstered ottoman bench offers comfortable seating at the end of your bed. "
            "The soft chenille fabric is easy to maintain. Storage is available under the seat."
        ),
        attributes={"Main Material": "Chenille", "Main Color": "Beige"},
        specs={
            "Assembled Length (in.)": "65.4",
            "Assembled Width (in.)": "17.7",
            "Assembled Height (in.)": "21.6",
            "Product Weight (lbs.)": "31",
        },
        aspects={
            "Item Length": ["65.4 in"],
            "Item Width": ["17.7 in"],
            "Item Height": ["21.6 in"],
            "Material": ["chenille"],
            "Type": ["Ottoman"],
            "Assembly Required": ["No"],
        },
        characteristics=["armrest", "easy to assemble", "king size", "storage", "multi-purpose", "upholstered"],
        limit=6,
    )
    assert len(bullets) >= 4
    for b in bullets:
        assert len(b.split()) >= 6
        assert not _is_keyword_soup(b)
        assert b[0].isupper() or b[0].isdigit()


def test_thin_key_features_detector():
    thin = (
        "<div><h3>KEY FEATURES</h3><ul>"
        "<li>armrest easy to assemble king size storage multi-purpose upholstered</li>"
        "</ul></div>"
    )
    rich = (
        "<div><h3>KEY FEATURES</h3><ul>"
        "<li>Soft chenille upholstery delivers a plush hand-feel that elevates bedroom style.</li>"
        "<li>At about 65 inches long, it anchors the foot of a bed without overwhelming the room.</li>"
        "</ul></div>"
    )
    assert is_thin_key_features_description(thin)
    assert not is_thin_key_features_description(rich)


_TEMPLATE_FILLER = (
    "pairs easily with modern or classic",
    "overwhelming the room",
    "popular palettes",
    "looks and works every day",
    "photograph well",
    "daily friction",
    "aquaverve",
    "minimal assembly",
    "included hardware",
    "stable surface is ready",
    "workshop and garage",
)


def _assert_no_template_filler(bullets):
    joined = " ".join(bullets).lower()
    for phrase in _TEMPLATE_FILLER:
        assert phrase not in joined, phrase


def test_no_template_filler_when_source_is_thin():
    # Reproduces GrovePop N767P365575A: no usable source sentences, only aspects.
    bullets = build_conversion_feature_bullets(
        title="30.3 in Acacia Wood Patio Lounge Chair with Woven Rope Accents",
        source_description="",
        aspects={
            "Type": ["Lounge Chair"],
            "Material": ["Acacia Wood"],
            "Color": ["Natural+Beige"],
            "Item Length": ["30.3 in"],
            "Item Width": ["27 in"],
            "Item Height": ["25.5 in"],
            "Assembly Required": ["Yes"],
        },
        limit=6,
    )
    _assert_no_template_filler(bullets)
    assert bullets == [
        "Material: Acacia Wood.",
        "Color: Natural+Beige.",
        "Overall size: about 30.3 x 27 x 25.5 in (L x W x H).",
    ]


def test_no_padding_when_source_has_real_bullets():
    bullets = build_conversion_feature_bullets(
        title="Large Ceramic Garden Urn Planter with Drainage Hole",
        source_description=(
            "<ul><li>Each piece is individually hand-painted, so every urn is unique.</li>"
            "<li>A drainage hole helps keep plants in this garden urn healthy.</li>"
            "<li>Move portable planters indoors in freezing temperatures.</li></ul>"
        ),
        aspects={"Type": ["Planter"], "Material": ["Ceramic"], "Color": ["Green"], "Item Length": ["20 in"]},
        limit=6,
    )
    _assert_no_template_filler(bullets)
    assert not any(b.startswith(("Material:", "Color:")) for b in bullets)


def test_placeholder_aspects_are_not_stated_as_facts():
    bullets = build_conversion_feature_bullets(
        title="Planter",
        aspects={"Material": ["Not specified in source"], "Color": ["N/A"]},
    )
    assert bullets == []
