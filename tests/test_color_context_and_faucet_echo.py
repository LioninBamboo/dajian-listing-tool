"""2026-12-22: colors that are not the product's, and a prompt example echoed as a claim."""
import pytest

from src.services.listing_qc import motors_deterministic_fact_violations
from src.utils.listing_fact_sheet import compare_fact_sheets


def _colors(description="", *, title="Item", aspects=None, source="Main Color: Black"):
    found = motors_deterministic_fact_violations(
        {"title": title, "description": description, "aspects": aspects or {}},
        source_title="Item",
        source_description=source,
    )
    return [v["claim_text"] for v in found if v["claim_type"] == "semantic_color"]


@pytest.mark.parametrize(
    "description, source",
    [
        ("<li>Pumpkin has built-in warm-white LED lights that glow.</li>", "Main Color: Black"),
        ("LED or incandescent bulbs for soft white illumination.", "Main Color: Black"),
        ("Adjustable 3000K (Warm White) and 6000K (Cool White).", "Main Color: Black"),
        ("Integrated white ceramic basin resists stains.", "Color: Black. Sink: Ceramic"),
        ("Timeless black-on-white contrast in modern baths.", "Color: Black. Premium ceramic basin"),
        ("Walnut finish - pairs beautifully with neutrals, black metal, or earthy accents.", "Color: Walnut"),
        ("Bronze tone while complementing wood tones, gold accents, and neutrals.", "Color: Bronze"),
        ("Seating that complements walnut, gray, beige, or modern interiors.", "Color: Gray, Walnut"),
        ("Ideal for open-fire, charcoal, or wood-fired cooking.", "Color: Black"),
        ("Versatile charcoal-grey tone.", "Main Color: Grey"),
        ("Walnut Brown side table.", "Main Color: Walnut"),
    ],
)
def test_colors_that_are_not_the_products_are_ignored(description, source):
    assert _colors(description, source=source) == []


@pytest.mark.parametrize(
    "description, source, expected",
    [
        ("Smooth white cabinet with LED lights.", "Main Color: Black", ["white"]),
        ("A soft white finish.", "Main Color: Black", ["white"]),
        ("Integrated white ceramic basin.", "Black ceramic sink", ["white"]),
        ("Integrated white ceramic basin.", "Main Color: Black", ["white"]),
        ("White cabinet with ceramic sink.", "Color: Black. Sink: Ceramic", ["white"]),
        ("Walnut top pairs with black metal legs.", "Color: Walnut", ["black"]),
        ("Walnut top paired with black accents.", "Color: Walnut", ["black"]),
        ("Pairs well with neutrals. Black legs.", "Color: Walnut", ["black"]),
        ("Grill with a charcoal finish for cooking.", "Color: Black", ["charcoal"]),
        ("Charcoal-grey tone.", "Main Color: Black", ["charcoal", "gray"]),
        ("Rich brown finish.", "Main Color: Black", ["brown"]),
        # One explained mention does not excuse another.
        ("Warm white LED light. White frame.", "Main Color: Black", ["white"]),
    ],
)
def test_invented_product_colors_still_flag(description, source, expected):
    assert _colors(description, source=source) == expected


def test_title_mentions_are_never_excused():
    assert _colors(title="Fan with Soft White LED Light") == ["white"]


def test_aspect_colors():
    assert _colors(aspects={"Light Color": ["White"], "Color Temperature": ["3000K Warm White"]}) == []
    assert _colors(aspects={"MPN": ["14006011-18-SILVER"]}) == []
    assert _colors(aspects={"Color": ["White"]}) == ["white"]
    assert _colors(aspects={"Special Feature": ["White liner"]}) == ["white"]
    assert _colors(aspects={"Light Color": ["Blue"]}) == ["blue"]


def _sheet(features=()):
    return {"materials": [], "features": list(features), "counts": {}, "capacity": None,
            "certifications": [], "dimensions": {}}


def _faucet(live_text, source_text="Solid wood moving dolly"):
    hits = compare_fact_sheets(
        _sheet(), _sheet(["no faucet cutouts"]), live_text=live_text, source_text=source_text
    )
    return [v for v in hits if v["claim_type"] == "faucet_cutout_contradiction"]


def test_echoed_prompt_example_is_not_a_claim():
    assert _faucet("Heavy duty moving dolly with swivel casters") == []


def test_real_no_faucet_cutout_claim_still_flags():
    assert _faucet("Vanity top, no faucet cutouts needed", "Vanity. 4 inch faucet mount")
