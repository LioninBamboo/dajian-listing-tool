"""Regression: category template defaults must never invent product facts.

2026-12-08: an audit-fix dry run (``--fix-key Material``) would have written
"Number of Lights: 6" (chandelier 117503 template) onto a 5-light chandelier
W5008P589536 through required-aspect completion.
"""

import importlib.util
import logging
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.services.ebay_publisher import EbayPublisher  # noqa: E402
from src.utils.category_default_policy import (  # noqa: E402
    contradicts_source,
    derive_aspect_from_text,
    is_placeholder_default,
    resolve_category_default,
    safe_category_defaults,
)
from src.utils.publish_aspect_completion import complete_publish_aspects  # noqa: E402
from src.utils.publish_autofix import try_fix_publish_error  # noqa: E402

FIVE_LIGHT = "Modern 5-Light Black Farmhouse Chandelier Ceiling Pendant Fixture"
TABLE = EbayPublisher.CATEGORY_REQUIRED_ASPECTS


def _load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_publisher():
    publisher = object.__new__(EbayPublisher)
    publisher.logger = logging.getLogger("test_category_default_policy")
    publisher.EBAY_MOTORS_CATEGORIES = set()
    return publisher


# --- policy unit tests -------------------------------------------------------

def test_placeholders_are_allowed_without_evidence():
    assert is_placeholder_default("Unbranded")
    assert is_placeholder_default("Does Not Apply")
    assert resolve_category_default("Brand", "Unbranded", title="Lamp") == "Unbranded"
    assert resolve_category_default("Voltage", "Does Not Apply", title="Lamp") == "Does Not Apply"


@pytest.mark.parametrize(
    "aspect,default,title",
    [
        ("Number of Lights", "6", "Crystal Chandelier Ceiling Fixture"),
        ("Color", "Gold", "Crystal Chandelier Ceiling Fixture"),
        ("Style", "Modern", "Crystal Chandelier Ceiling Fixture"),
        ("Cutting Width", "14 in", "Electric Lawn Mower Cordless"),
        ("Voltage", "110V/220V", "MIG Welder Flux Core Gasless"),
        ("Maximum Load Capacity", "500 lb", "Hitch Cargo Carrier Basket"),
        ("Seating Capacity", "1", "Patio Chair"),
    ],
)
def test_unsupported_template_facts_are_not_filled(aspect, default, title):
    assert resolve_category_default(aspect, default, title=title) is None


def test_digit_in_title_is_not_evidence_for_numeric_default():
    # "16" / "6 ft" must not validate the "6" light-count template.
    assert resolve_category_default("Number of Lights", "6", title="6 ft Chain 16 in Chandelier") is None


def test_light_count_is_derived_from_title():
    assert resolve_category_default("Number of Lights", "6", title=FIVE_LIGHT) == "5"
    assert derive_aspect_from_text("Number of Lights", "Three Lights Island Pendant") == "3"
    assert derive_aspect_from_text("Number of Lights", "8 Light Sputnik Chandelier") == "8"
    # Ambiguous source -> no value.
    assert derive_aspect_from_text("Number of Lights", "5-Light chandelier, 6 bulbs") is None


def test_voltage_is_derived_from_title():
    assert derive_aspect_from_text("Voltage", "MIG Welder 120V Flux Core") == "120V"
    assert derive_aspect_from_text("Voltage", "Dual Voltage 110V/220V TIG Welder") == "110V/220V"
    assert resolve_category_default("Voltage", "110V/220V", title="135A MIG Welder 120V") == "120V"


@pytest.mark.parametrize(
    "text, expected",
    [
        # Live tent copy (2026-12-08): mesh netting is not a repellent treatment.
        ("Bell Tent Mosquito-Proof Design: mesh windows and insect-proof doors", "No"),
        ("All doors and windows have high density mesh layers to prevent insects", "No"),
        ("Oxford Bell Tent with Stove Jack", "No"),
        ("Canopy fabric is Permethrin treated", "Yes"),
        ("Insect repellent treated fabric keeps bugs away", "Yes"),
        ("Insect Shield technology", "Yes"),
    ],
)
def test_insect_repellent_treated_derived_never_unset(text, expected):
    # Required SELECTION_ONLY Yes/No in Tents (179010): leaving it unset
    # blocks the publish, and "Yes" is a claim the source must make.
    assert derive_aspect_from_text("Insect Repellent Treated", text) == expected
    assert resolve_category_default("Insect Repellent Treated", "No", title=text) == expected


def test_textual_default_allowed_when_source_states_it():
    assert resolve_category_default("Color", "Gold", title="Gold Crystal Chandelier") == "Gold"
    assert resolve_category_default("Style", "Modern", title=FIVE_LIGHT) == "Modern"
    assert resolve_category_default("Type", "Chandelier", title=FIVE_LIGHT) == "Chandelier"
    assert resolve_category_default("Type", "Bed Frame", title="Queen Platform Bed Frames") == "Bed Frame"
    assert resolve_category_default("Type", "Bunk Bed", title="Twin Loft Bed with Desk") is None


def test_safe_category_defaults_for_chandelier():
    safe = safe_category_defaults(TABLE["117503"], title=FIVE_LIGHT)
    assert safe["Number of Lights"] == "5"
    assert safe["Brand"] == "Unbranded"
    assert "Color" not in safe  # template "Gold"; title says Black
    assert safe_category_defaults(TABLE["117503"], title="Crystal Chandelier") == {
        "Brand": "Unbranded",
        "Type": "Chandelier",
    }


def test_contradicts_source_flags_light_count_mismatch():
    assert contradicts_source("Number of Lights", "6", FIVE_LIGHT) == "5"
    assert contradicts_source("Number of Lights", ["5"], FIVE_LIGHT) is None
    assert contradicts_source("Number of Lights", "6", "Crystal Chandelier") is None


# --- every code path that applies the table ----------------------------------

def test_publish_completion_does_not_invent_chandelier_facts():
    completed = complete_publish_aspects(
        {},
        title=FIVE_LIGHT,
        category_id="117503",
        category_required_aspects=TABLE,
        ensure_required_dimensions=False,
        fill_item_weight=False,
    )
    assert completed["Number of Lights"] == ["5"]
    assert completed.get("Color") != ["Gold"]
    assert completed["Brand"] == ["Unbranded"]


def test_publish_completion_skips_mower_cutting_width_and_welder_voltage():
    mower = complete_publish_aspects(
        {}, title="40V Cordless Lawn Mower 16 Inch", category_id="260921",
        category_required_aspects=TABLE, ensure_required_dimensions=False, fill_item_weight=False,
    )
    assert "Cutting Width" not in mower
    assert "Power Source" not in mower  # template "Manual" on a cordless mower

    welder = complete_publish_aspects(
        {}, title="Flux Core MIG Welder Gasless", category_id="124822",
        category_required_aspects=TABLE, ensure_required_dimensions=False, fill_item_weight=False,
    )
    assert "Voltage" not in welder
    assert welder["Type"] == ["MIG"]


def test_publisher_ensure_required_leaves_unsupported_facts_unset(monkeypatch):
    monkeypatch.setattr("src.utils.listing_quality_gate._store_profile_or_none", lambda: None)
    publisher = _make_publisher()
    completed = publisher._ensure_required_aspects(
        "117503", {}, "Crystal Drum Chandelier Ceiling Fixture", {}
    )
    assert "Number of Lights" not in completed
    assert "Color" not in completed  # no "Gray"/"Gold" fallback
    assert "Style" not in completed
    assert completed["Brand"] == ["Unbranded"]

    completed = publisher._ensure_required_aspects("117503", {}, FIVE_LIGHT, {})
    assert completed["Number of Lights"] == ["5"]
    assert completed["Color"] == ["Black"]


def test_publisher_does_not_fill_unbranded_into_non_brand_aspects(monkeypatch):
    monkeypatch.setattr("src.utils.listing_quality_gate._store_profile_or_none", lambda: None)
    publisher = _make_publisher()
    completed = publisher._ensure_required_aspects("260921", {}, "Reel Lawn Mower", {})
    assert completed.get("Cutting Width") != ["Unbranded"]
    assert "Cutting Width" not in completed


def test_publish_error_autofix_refuses_template_fact():
    aspects = {}
    fixed = try_fix_publish_error(
        "The item specific Number of Lights is missing.", aspects, "117503", TABLE, []
    )
    assert fixed is False
    assert "Number of Lights" not in aspects

    fixed = try_fix_publish_error("The item specific Brand is missing.", aspects, "117503", TABLE, [])
    assert fixed is True
    assert aspects["Brand"] == ["Unbranded"]


def test_active_audit_fill_does_not_stamp_six_lights_on_five_light_chandelier():
    afl = _load_script("audit_fix_active_listings")
    aspects = afl._fill_missing_required_aspects({"Material": ["Metal"]}, "117503", FIVE_LIGHT)
    assert aspects["Number of Lights"] == ["5"]
    assert aspects.get("Color") != ["Gold"]

    aspects = afl._fill_missing_required_aspects({}, "117503", "Crystal Chandelier")
    assert "Number of Lights" not in aspects
    assert "Color" not in aspects


def test_ready_draft_category_defaults_only_fill_supported_values():
    rd = _load_script("audit_fix_ready_drafts")
    aspects = rd.apply_category_defaults("117503", {}, title=FIVE_LIGHT)
    assert aspects["Number of Lights"] == ["5"]
    assert "Color" not in aspects
    aspects = rd.apply_category_defaults("117503", {})
    assert aspects == {"Brand": ["Unbranded"]}


# --- read-only live scan ------------------------------------------------------

def test_scan_flags_six_lights_on_five_light_title():
    scan = _load_script("scan_template_default_aspects")
    row = {
        "sku": "W5008P589536", "listing_id": "1", "title": FIVE_LIGHT,
        "attributes": "{}", "specs": "{}", "description": "", "optimization": "{}",
    }
    live = {
        "title": FIVE_LIGHT, "category_id": "117503", "status": "Active",
        "aspects": {"Number of Lights": ["6"], "Color": ["Gold"], "Style": ["Modern"], "Brand": ["Unbranded"]},
    }
    result = scan.scan_row(row, TABLE, live)
    verdicts = {hit["aspect"]: hit["verdict"] for hit in result["hits"]}
    assert verdicts["Number of Lights"] == "CONTRADICTED"
    assert verdicts["Color"] == "CONTRADICTED"  # title says Black
    assert verdicts["Style"] == "SUPPORTED"  # title says Modern
    assert "Brand" not in verdicts  # placeholders are not reported


@pytest.mark.parametrize(
    "live,title,attrs",
    [
        # The six 2026-12-08 false alarms: shade names, part colours, stone patterns.
        ("Brown", "Round Coffee Table with Storage, Midcentury Modern, Walnut", {"Main Color": "Walnut"}),
        ("Brown", "Corner Book Shelf - Walnut + Particle Board+MDF", {"Main Color": "Walnut"}),
        ("Brown", "Bamboo Coffee Table, Natural Living Room Table", {"Color": "Brown"}),
        ("Brown", "Natural Wooden End Table", {"Main Color": "Walnut+black"}),
        ("Brown", "Bamboo Dining Table - Black Metal Pedestal Bistro Table", {"Color": "Brown"}),
        ("White", "Sintered Stone Vanity Top, Calacatta Gold Countertop", {"Color": "White+Gold"}),
        # Same titles with no supplier colour field: the title fallback must still not fire.
        ("Brown", "Bamboo Dining Table - Black Metal Pedestal Bistro Table", {}),
        ("White", "Sintered Stone Vanity Top, Calacatta Gold Countertop", {}),
        ("Brown", "Solid Wood Side Table, Natural Wooden End Table", {}),
    ],
)
def test_scan_color_check_ignores_shades_parts_and_patterns(live, title, attrs):
    scan = _load_script("scan_template_default_aspects")
    assert scan.source_contradiction("Color", live, title, "", attrs) is None


def test_scan_color_check_uses_supplier_color_first():
    scan = _load_script("scan_template_default_aspects")
    # Supplier field says Gray; live Black is a real mismatch even if the title is silent.
    assert scan.source_contradiction("Color", "Black", "Modern Sofa", "", {"Main Color": "Gray"}) == "gray"
    # Title colour is still used when the supplier gave none.
    assert scan.source_contradiction("Color", "Black", "Green Velvet Sofa", "", {}) == "green"
