"""Regression tests for the 2026-12-07 intercepted dry run of audit auto-fixes.

Every example comes from a live listing whose fix would have published broken
or gutted copy.  No test talks to eBay: the fixer runs against a fake client
and a monkeypatched inventory PUT.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
from pathlib import Path

import pytest

from src.utils.conversion_copy import _expand_token
from src.utils.description_sentence_edit import (
    broken_text_count,
    remove_claim_from_description,
)
from src.utils.listing_quality_gate import (
    find_assembly_description_contradictions,
    rewrite_assembly_copy_by_sentence,
)
from src.utils.source_parameter_alignment import (
    find_source_parameter_mismatches,
    material_exactly_matches_source,
)
from src.utils.title_sanitizer import (
    normalize_listing_title_for_ebay,
    title_has_dangling_trailing_connector,
    title_has_incomplete_trailing_fragment,
)

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "audit_fix_active_listings_safe_edits",
    ROOT / "scripts" / "audit_fix_active_listings.py",
)
afl = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(afl)


def _plain(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", value)).strip()


# ── 1. claim removal at list / sentence level ────────────────────────────

N711_DESC = (
    "<div><h3>KEY FEATURES</h3><ul>"
    "<li>[Lightweight &amp; Durable]:Crafted from magnesium oxide, this side table offers an "
    "excellent balance of durability and portability. It is weather-resistant, fade-resistant, "
    "and moisture-resistant—making it sturdy enough for both indoor and outdoor use while "
    "remaining easy to move whenever needed.</li>"
    "<li>Fluted Texture: A sculptural ribbed silhouette.</li>"
    "</ul></div>"
)

W714S00449_DESC = (
    "<ul><li>Flexible Combination - Not just an accent chair/single sofa, it can combine with "
    "armless units to be 2 seater, 3 seater, 4 seater and more than 22 kinds of sofa combination. "
    "Just need a bit idea then you can spire your living room.</li></ul>"
)

W714P348495_DESC = (
    "<ul><li>Flexible Combination Ways: Freely customize the sofa layout according to space needs. "
    "It offers various combination forms such as 2-seater, 3-seater, and 4-seater, and realizes "
    "personalized splicing with modular components.</li></ul>"
)


def test_n711_weather_and_fade_claims_removed_as_list_items():
    desc = N711_DESC
    for claim in ("weather_resistant", "fade_resistant"):
        desc = remove_claim_from_description(desc, [afl.build_claim_cleanup_pattern(claim)])
        assert desc is not None
    text = _plain(desc)
    assert "It is moisture-resistant—making it sturdy" in text
    assert "weather-resistant" not in text and "fade-resistant" not in text
    assert ", ," not in text and "is ," not in text
    assert "Fluted Texture" in text
    assert broken_text_count(desc) == 0


def test_n711_weather_resistance_fix_key_alone_keeps_paragraph():
    desc = remove_claim_from_description(N711_DESC, afl.WEATHER_RESISTANCE_PATTERNS)
    assert desc is not None
    text = _plain(desc)
    assert "Crafted from magnesium oxide" in text
    assert "It is moisture-resistant—making it sturdy" in text


def test_w714s00449_seat_counts_removed_without_dangling_commas():
    desc = W714S00449_DESC
    for claim in ("claimed 2-seat, source has 1", "claimed 3-seat, source has 1"):
        desc = remove_claim_from_description(desc, [afl.build_claim_cleanup_pattern(claim)])
        assert desc is not None
    text = _plain(desc)
    assert "to be 4 seater and more than 22 kinds" in text
    assert "be ," not in text and ", ," not in text


def test_w714p348495_middle_list_item_removed():
    desc = remove_claim_from_description(
        W714P348495_DESC, [afl.build_claim_cleanup_pattern("claimed 3-seat, source has 1")]
    )
    assert desc is not None
    assert "such as 2-seater and 4-seater, and realizes" in _plain(desc)


def test_already_damaged_list_sentence_is_dropped_not_repaired():
    # Stored copy of W714P348495 already carries an earlier in-place removal.
    desc = (
        "<ul><li>Flexible Combination Ways: Freely customize the sofa layout according to space needs. "
        "It offers various combination forms such as , 3-seater, and 4-seater, and realizes "
        "personalized splicing with modular components.</li></ul>"
    )
    out = remove_claim_from_description(desc, [afl.build_claim_cleanup_pattern("claimed 3-seat, source has 1")])
    assert out is not None
    text = _plain(out)
    assert text == "Flexible Combination Ways: Freely customize the sofa layout according to space needs."
    assert "such as and" not in text


def test_claim_in_bold_label_drops_whole_bullet():
    desc = (
        "<ul><li><strong>Instant Expansion &amp; Zero Assembly:</strong> Ships vacuum-compressed in a "
        "compact box - simply unbox, unfold, and enjoy within minutes.</li><li>Teddy Fabric: Soft.</li></ul>"
    )
    out = rewrite_assembly_copy_by_sentence(desc, "Yes")
    assert out is not None
    text = _plain(out)
    assert "vacuum-compressed" not in text and "Zero Assembly" not in text
    assert "Teddy Fabric: Soft." in text


def test_claim_inside_prose_drops_sentence_not_block():
    desc = (
        "<p>Built for patios. This weather-resistant finish lasts for years. "
        "Easy to clean.</p>"
    )
    out = remove_claim_from_description(desc, [afl.build_claim_cleanup_pattern("weather_resistant")])
    assert _plain(out) == "Built for patios. Easy to clean."


def test_claim_removal_fails_closed_when_claim_survives():
    # The claim is split across inline tags, so neither text node matches on
    # its own; the cleaned text still says it -> refuse rather than publish.
    desc = "<p>It is <b>weather</b>-resistant and sturdy.</p>"
    assert remove_claim_from_description(desc, [afl.build_claim_cleanup_pattern("weather_resistant")]) is None


# ── 2. assembly wording: whole-sentence rewrite or fail closed ──────────

W1151_DESC = (
    "<ul><li><strong>Ready-to-Use:</strong> This coffee table requires no assembly, just unbox and use, "
    "saving you time and effort on setup.</li><li>Sturdy Top: Holds up to 66 lbs.</li></ul>"
)
W708_DESC = (
    "<ul><li>【Easy to install】There are two hooks on the back of this geometric hanging wall mirror, "
    "which can be safely and easily hung on the wall without any assembly, you only need 10 minutes "
    "to enjoy the joy of decorating your house with this boho mirror.</li>"
    "<li>Boho Style: Octagonal geometric frame.</li></ul>"
)
W2510_DESC = (
    "<ul><li>Instant Expansion &amp; Zero Assembly: Ships vacuum-compressed in a compact box - simply "
    "unbox, unfold, and enjoy within minutes.</li><li>Teddy Fabric: Soft and cozy.</li></ul>"
)


@pytest.mark.parametrize(
    "desc, kept, gone",
    [
        (W1151_DESC, "Sturdy Top", "just unbox and use"),
        (W708_DESC, "Boho Style", "hung on the wall"),
        (W2510_DESC, "Teddy Fabric", "Zero Assembly"),
    ],
    ids=["W1151P500000", "W708P588175", "W2510P567244"],
)
def test_assembly_yes_drops_contradicting_sentence(desc, kept, gone):
    out = rewrite_assembly_copy_by_sentence(desc, "Yes")
    assert out is not None
    text = _plain(out)
    assert kept in text
    assert gone not in text
    assert "requires assembly, just unbox" not in text
    assert "wall assembly required" not in text
    assert "& assembly required" not in text.lower()
    assert find_assembly_description_contradictions(out, "Yes") == []
    # No orphan label left behind.
    assert "Ready-to-Use:" not in text and "【Easy to install】" not in text


def test_assembly_rewrite_fails_closed_when_contradiction_spans_tags():
    desc = "<p><b>No</b> assembly required for this cabinet.</p>"
    assert find_assembly_description_contradictions(desc, "Yes")
    assert rewrite_assembly_copy_by_sentence(desc, "Yes") is None


def test_assembly_no_drops_required_sentence():
    desc = "<p>Some assembly required. Solid steel frame.</p>"
    out = rewrite_assembly_copy_by_sentence(desc, "No")
    assert out is not None
    assert "Solid steel frame." in _plain(out)
    assert find_assembly_description_contradictions(out, "No") == []


# ── 3. cushion: drop only the template sentence ────────────────────────

UPHOLSTERY_LINE = "Soft, inviting upholstery adds texture and comfort that elevates bedroom or living-room style."

W465P466484_DESC = (
    "<div><h3>KEY FEATURES</h3>"
    "<p>Kindly note that: Umbrella base is NOT included in the package.</p>"
    "<p>Our patio umbrella canopy is crafted from premium polyester fabric, which is tough, "
    "tear-resistant and not easy to fade when used outdoors.</p>"
    "<p>This outdoor patio umbrella features a solid iron main pole that offers great stability.</p>"
    "<p>This patio umbrella features a practical tilting structure.</p>"
    "<p>This patio umbrella is equipped with a functional top vent.</p>"
    f"<p>{UPHOLSTERY_LINE}</p>"
    "<h3>SPECIFICATIONS</h3><table><tr><td>Material</td><td>Steel</td></tr></table></div>"
)
W465P475077_DESC = (
    "<div><ul>"
    "<li>Our flagpole kit is constructed with 12 gauge thick heavy aluminum flagpoles.</li>"
    "<li>The 3x5ft thickened USA flag is made of 300D fabric, which is anti-fading.</li>"
    "<li>Our flagpole uses a sleeve design, which saves time during the assembly process.</li>"
    f"<li>Durable Pulley: Smooth raising. {UPHOLSTERY_LINE}</li>"
    "</ul></div>"
)


@pytest.mark.parametrize(
    "desc, must_keep",
    [
        (W465P466484_DESC, ["Umbrella base is NOT included", "solid iron main pole", "tilting structure", "top vent", "polyester fabric"]),
        (W465P475077_DESC, ["12 gauge", "300D fabric", "sleeve design", "Durable Pulley: Smooth raising."]),
    ],
    ids=["W465P466484", "W465P475077"],
)
def test_cushion_removal_keeps_feature_paragraphs(desc, must_keep):
    out = remove_claim_from_description(desc, afl.CUSHION_PATTERNS)
    assert out is not None
    text = _plain(out)
    assert "upholstery" not in text.lower()
    for phrase in must_keep:
        assert phrase in text
    assert len(text) >= len(_plain(desc)) - len(UPHOLSTERY_LINE) - 2


class _FakeClient:
    def get_inventory_item(self, sku):
        return {"sku": sku, "product": {"title": "t", "description": "<div>x</div>"}}

    def get_offers_by_sku(self, sku):
        return [{"offerId": "offer-1", "listing": {"listingId": "123"}, "status": "PUBLISHED"}]

    def update_offer_category(self, *args, **kwargs):
        raise AssertionError("no offer write expected in this test")

    def publish_offer(self, offer_id):
        return {"listingId": "123"}


@pytest.fixture
def captured_put(monkeypatch):
    class _Matcher:
        def _get_category_aspects(self, category_id):
            return [], []

    monkeypatch.setattr(afl, "get_category_matcher", lambda: _Matcher())
    monkeypatch.setattr(afl, "_fill_missing_required_aspects", lambda aspects, cat, title: aspects)
    captured: dict = {}

    def _put(ebay_client, sku, title, description, aspects):
        captured.update(title=title, description=description, aspects=dict(aspects), calls=captured.get("calls", 0) + 1)
        return object(), description, aspects

    monkeypatch.setattr(afl, "_put_inventory_product_only", _put)
    return captured


def _row(sku, title, opt):
    return {
        "sku": sku,
        "title": title,
        "description": "<div>Source description</div>",
        "optimization": json.dumps(opt),
        "attributes": "{}",
        "specs": "{}",
        "images": "[]",
        "price": 50,
        "suggested_price": 50,
        "listing_id": "123",
    }


def _conn(sku, opt):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE collected_products (sku TEXT PRIMARY KEY, optimization TEXT)")
    conn.execute("INSERT INTO collected_products VALUES (?, ?)", (sku, json.dumps(opt)))
    return conn


def test_fixer_cushion_on_umbrella_keeps_description(captured_put):
    opt = {"title": "9 ft Patio Umbrella with Crank and Tilt", "description": W465P466484_DESC, "aspects": {}}
    afl.fix_listing_on_ebay(
        "W465P466484", _row("W465P466484", opt["title"], opt), {"__hallucinated_cushion__": True},
        _FakeClient(), _conn("W465P466484", opt),
    )
    text = _plain(captured_put["description"])
    assert "upholstery" not in text.lower()
    assert "solid iron main pole" in text and "top vent" in text


def test_fixer_claim_skips_listing_when_removal_is_unclean(captured_put):
    opt = {"title": "Side Table", "description": "<p>It is <b>weather</b>-resistant and sturdy.</p>", "aspects": {}}
    results = afl.fix_listing_on_ebay(
        "N711P541940A", _row("N711P541940A", opt["title"], opt),
        {"__claim_diff_violations__": ["weather_resistant"]},
        _FakeClient(), _conn("N711P541940A", opt),
    )
    assert any("listing skipped" in r for r in results)
    assert "calls" not in captured_put


def test_fixer_n711_claim_and_weather_keys(captured_put):
    opt = {"title": "18.5 in Tall Outdoor Side Table", "description": N711_DESC, "aspects": {}}
    afl.fix_listing_on_ebay(
        "N711P541940A", _row("N711P541940A", opt["title"], opt),
        {
            "__claim_diff_violations__": ["weather_resistant", "fade_resistant"],
            "__hallucinated_weather_resistance__": True,
        },
        _FakeClient(), _conn("N711P541940A", opt),
    )
    text = _plain(captured_put["description"])
    assert "It is moisture-resistant—making it sturdy" in text
    assert ", ," not in text


def test_fixer_assembly_skips_listing_when_unfixable(captured_put):
    opt = {"title": "Cabinet", "description": "<p><b>No</b> assembly required for this cabinet.</p>", "aspects": {}}
    results = afl.fix_listing_on_ebay(
        "SKU-ASM", _row("SKU-ASM", opt["title"], opt), {"__assembly_desc_update__": "Yes"},
        _FakeClient(), _conn("SKU-ASM", opt),
    )
    assert any("listing skipped" in r for r in results)
    assert "calls" not in captured_put


def test_fixer_inventory_truncation_uses_compressed_html(captured_put):
    # Indentation-heavy HTML whose compressed form is still > 4000 chars: the
    # inventory copy is truncated from the compressed HTML, so it keeps every
    # paragraph that fits in the compressed budget (feeding the raw HTML spent
    # the budget on whitespace and dropped ~600 chars of copy).
    paragraphs = "".join(
        f"\n                <p>Feature line number {i} for this coffee table.</p>" for i in range(120)
    )
    desc = f"<div>{paragraphs}\n</div>"
    compressed = afl.compress_html(desc)
    assert len(compressed) > 4000 and len(desc) - len(compressed) > 1000
    last_fitting = max(i for i in range(120) if compressed.find(f"number {i} ") + 60 < 3600)
    opt = {"title": "Coffee Table", "description": desc, "aspects": {}}
    afl.fix_listing_on_ebay(
        "SKU-TRUNC", _row("SKU-TRUNC", opt["title"], opt), {"__title__": "Coffee Table Modern"},
        _FakeClient(), _conn("SKU-TRUNC", opt),
    )
    inv = captured_put["description"]
    assert len(inv) <= 4000
    assert f"Feature line number {last_fitting} " in inv


# ── conversion_copy root cause ─────────────────────────────────────────


def test_fabric_token_does_not_claim_upholstery_for_umbrella_or_flag():
    for title, label in (("9 ft Patio Umbrella with Crank", "umbrella"), ("16ft Flagpole Kit with USA Flag", "flagpole kit")):
        sentence = _expand_token("Polyester Fabric", label=label, title=title) or ""
        assert "upholstery" not in sentence.lower()


def test_fabric_token_still_upholstery_for_sofa():
    sentence = _expand_token("Chenille Fabric", label="sofa", title="Modular Chenille Sofa")
    assert sentence and "upholstery" in sentence.lower()


def test_no_assembly_token_beats_assembly_rule():
    sentence = _expand_token("No Assembly Required", label="mirror", title="Wall Mirror")
    assert sentence and "little to no assembly" in sentence
    sentence = _expand_token("Easy Assembly", label="table", title="Coffee Table")
    assert sentence and "Assembly is straightforward" in sentence


def test_wood_token_needs_wood_material():
    # 2026-12-08: MgO / fiberglass planters with a wood-grain finish got
    # "Quality wood-based construction".
    for material in ("Magnesium Oxide", "Fiberglass", "Fiberglass,Magnesium Oxide"):
        assert _expand_token("Wood Grain Finish", label="planter", title="Round Wood Grain Planter",
                             material=material) is None
    assert _expand_token("Wood Grain", label="planter", title="Concrete Planter") is None
    for material in ("Acacia Wood", "MDF", "Solid Wood,Metal", "Pine"):
        sentence = _expand_token("Wood Construction", label="table", title="Dining Table", material=material)
        assert sentence and "Wood construction" in sentence


def test_storage_token_needs_storage_product():
    # 2026-12-08: a 3-in-1 lawn trimmer ("save storage space") got the
    # tabletop storage sentence.
    assert _expand_token("save you time, storage space & money", label="multi tool",
                         title="3 in 1 Multi Purpose Lawn Tool 38cc Gas") is None
    sentence = _expand_token("Storage Drawer", label="nightstand", title="Nightstand with 2 Drawers")
    assert sentence and "storage" in sentence.lower()


def test_expanded_sentences_carry_no_decor_template_wording():
    banned = ("pairs with modern or classic", "pairs easily with modern or classic",
              "photograph", "overwhelming the room")
    for token in ("Solid Wood", "Rattan Woven", "Storage Drawer", "Steel Frame", "Adjustable"):
        sentence = (_expand_token(token, label="cabinet", title="Wood Rattan Storage Cabinet",
                                  material="Solid Wood") or "").lower()
        assert not any(b in sentence for b in banned), (token, sentence)


# ── 4. incomplete titles ───────────────────────────────────────────────

GP_INCOMPLETE_TITLES = {
    "W465P216801": "17 Inch Steel Charcoal Smoker Grill for Outdoor Cooking - Round BBQ Smoker with",
    "W465P144253": "10-Pack Steel Fence Posts 5 Feet Tall U-Channel Green Garden Wire Fence Corner A",
    "W2660P369120": "Dog Ramp for Car 71 in Long 19.3 in Wide Portable Folding Ramp for Large Dogs Up",
    "W5398P463785": "White Poodle Puppy Statue with Basket - Cute Resin Dog Figurine Storage Bowl for",
    "W465P187494": "Deep Raised Garden Bed Planter Box - Self-Watering Plastic Planter for",
    "W2699P504463": "Pet Stroller for Dogs and Cats, 2-in-1 Detachable Foldable 4-Wheel Stroller with",
}


@pytest.mark.parametrize("sku", sorted(GP_INCOMPLETE_TITLES))
def test_incomplete_title_fix_clears_detector(sku):
    title = GP_INCOMPLETE_TITLES[sku]
    assert title_has_dangling_trailing_connector(title)
    fixed, changed = normalize_listing_title_for_ebay(title, source_title="")
    assert changed and fixed != title
    assert not title_has_dangling_trailing_connector(fixed)
    assert not title_has_incomplete_trailing_fragment(fixed)
    assert len(fixed) >= len(title) - 12


def test_incomplete_title_examples():
    assert normalize_listing_title_for_ebay(GP_INCOMPLETE_TITLES["W465P216801"])[0] == (
        "17 Inch Steel Charcoal Smoker Grill for Outdoor Cooking - Round BBQ Smoker"
    )
    assert normalize_listing_title_for_ebay(GP_INCOMPLETE_TITLES["W465P144253"])[0].endswith("Wire Fence Corner")
    assert normalize_listing_title_for_ebay(GP_INCOMPLETE_TITLES["W2660P369120"])[0].endswith("for Large Dogs")


def test_dimension_ending_title_untouched():
    title = "Outdoor Rug 80 x 60 in"
    assert not title_has_dangling_trailing_connector(title)
    assert normalize_listing_title_for_ebay(title)[0] == title


def test_fixer_incomplete_title_is_not_a_noop(captured_put):
    title = GP_INCOMPLETE_TITLES["W465P216801"]
    opt = {"title": title, "description": "<p>Round smoker.</p>", "aspects": {}}
    results = afl.fix_listing_on_ebay(
        "W465P216801", _row("W465P216801", title, opt), {"__incomplete_title__": True},
        _FakeClient(), _conn("W465P216801", opt),
    )
    assert captured_put["title"] == "17 Inch Steel Charcoal Smoker Grill for Outdoor Cooking - Round BBQ Smoker"
    assert any("Title" in r for r in results)


# ── Aluminum / Aluminium ───────────────────────────────────────────────


def test_aluminium_spelling_matches_aluminum():
    assert material_exactly_matches_source("Aluminium", ["Aluminum"])
    assert material_exactly_matches_source("Aluminum", ["aluminium"])
    assert material_exactly_matches_source("Aluminium Alloy", ["Aluminum Alloy"])
    assert not material_exactly_matches_source("Aluminium", ["Steel"])


def test_aluminium_source_not_flagged_against_aluminum_live():
    mismatches = find_source_parameter_mismatches(
        source_attributes={"Main Material": "Aluminium"},
        source_title="Flagpole",
        source_description="",
        candidate_aspects={"Material": ["Aluminum"]},
        aspect_metadata_available=False,
    )
    assert not [m for m in mismatches if m.get("field") == "Material"]
