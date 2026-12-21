"""
eBay Category & Item Specifics Auto-Matcher Service

Automatically:
1. Gets the correct category ID based on product title using eBay Taxonomy API
2. Fetches required/recommended Item Specifics for that category
3. Auto-fills missing required Item Specifics based on existing data
"""
import html
import re
import requests
import logging
from typing import Dict, List, Optional, Any, Tuple

from src.utils.product_context_signals import (
    first_product_noun,
    has_any_phrase,
    has_phrase,
    head_clause,
    is_camping_kitchen_title,
    mentions_cooler_product,
    outdoor_context,
    primary_product_noun,
    stored_leaf_locked,
    strip_mixed_indoor_outdoor,
    strip_room_location_lists,
    title_allows_outdoor_chair_remap,
    title_has_clear_outdoor_word,
    title_has_mixed_indoor_outdoor,
    title_is_chair_accessory,
    title_is_dining_set_bundle,
)
from src.services.ebay_auth import EbayOAuthService
from src.utils.category_tree_cache import build_category_path
from src.utils.store_profile import get_store_profile

# Parent ids for one category index. Keyed by object identity plus size so a
# replaced or grown index is rebuilt, and a repeated leaf check does not scan
# the whole tree again.
_INDEX_PARENT_IDS = {}


def _index_parent_ids(index) -> set:
    if not isinstance(index, dict):
        return set()
    key = (id(index), len(index))
    cached = _INDEX_PARENT_IDS.get(key)
    if cached is not None and cached[0] is index:
        return cached[1]
    parents = set()
    for meta in index.values():
        if isinstance(meta, (list, tuple)) and len(meta) > 1 and meta[1]:
            parents.add(str(meta[1]))
    _INDEX_PARENT_IDS[key] = (index, parents)
    return parents


_NON_SOFA_PET_ACCESSORY_MARKERS = (
    "dog bed",
    "cat bed",
    "pet bed",
    "dog ramp",
    "dog stairs",
    "pet ramp",
    "pet stairs",
    "cat tree",
    "cat tower",
    "cat condo",
    "catio",
    "scratching post",
    "cat scratch",
    "scratching pad",
    "sofa protector",
    "couch cover",
    "sofa cover",
)

_NON_DESK_TABLETOP_RE = re.compile(
    r"\b(?:tabletop\s+(?:decor|decoration|planter|pot|vase|fountain|statue|figurine|"
    r"lamp|lantern|fire\s+pit|fireplace|grill|centerpiece|tree|ornament)"
    r"|planter|flower\s+pot|plant\s+pot|vase|statue|sculpture|figurine|fountain)\b",
    re.IGNORECASE,
)


def _strip_sofa_reference_phrases(text: str) -> str:
    """Remove companion/destination sofa phrases (e.g. 'for Bed & Couch', 'for Couch')."""
    return re.sub(
        r"\b(?:beside|next\s+to|by|near|behind)\s+(?:the\s+|a\s+)?(?:couch|sofa)\b"
        r"|\b(?:sofa|couch)\s+side\b"
        r"|\bfor\s+(?:the\s+|a\s+)?(?:(?:bed|chair)\s*(?:&|and|or)\s*)?(?:couch|sofa)\b",
        " ",
        text or "",
        flags=re.IGNORECASE,
    )


def _tabletop_signals_desk(text: str) -> bool:
    """Return True only when 'tabletop' is a desk/worktop, not decor or a planter."""
    low = (text or "").lower()
    if "tabletop" not in low:
        return False
    if _NON_DESK_TABLETOP_RE.search(low) and not re.search(r"\bdesk\b", low):
        return False
    return True


class EbayCategoryMatcher:
    """Automatic category and item specifics matching"""
    
    def __init__(self, oauth_service: EbayOAuthService):
        self.oauth = oauth_service
        self.base_url = "https://api.ebay.com"
        self._aspects_cache: Dict[str, List[Dict]] = {}  # Cache category aspects
        self._path_cache: Dict[str, str] = {}

    def get_category_path(
        self,
        category_id: str,
        category_name: str = "",
        title: str = "",
    ) -> str:
        """Return the full taxonomy path (ancestors + leaf) for a category id.

        Built from the on-disk cached tree (data/cache/category_tree_<id>.json).
        Never calls get_category_subtree or get_category_tree. A missing or
        stale cache returns "" so callers can fail safe and rely on
        blacklist-by-id instead of treating the leaf name as a complete path.
        """
        cid = str(category_id or "").strip()
        if cid and cid in self._path_cache:
            return self._path_cache[cid]
        if not cid:
            return ""
        path = build_category_path(cid)
        if path:
            self._path_cache[cid] = path
        return path

    def canonicalize_category(
        self,
        title: str,
        category_id: str,
        category_name: str = None,
        description: str = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Remap stale or semantically drifted category IDs to current tree-0 leaves."""
        cid = str(category_id or "").strip()
        if not cid:
            return None, category_name
        # Retired bathroom/pantry leaf. Never silently remap into furniture
        # cabinets (20487) — a different product family. Publish blocks with
        # retired_category and a report-only suggestion.
        if cid == "42428":
            return cid, category_name

        text_lower = self._normalize_keyword_text(
            " ".join(part for part in (title or "", description or "", category_name or "") if part)
        )
        # Product-only text (NO stored category_name). Signals whose keyword is a
        # substring of their OWN target category name — "wine rack" ⊂ "Wine Racks
        # & Bottle Holders", "hall tree" ⊂ "Hall Trees & Stands" — must read this,
        # not text_lower: folding the stored name back in makes them self-fulfilling
        # (a coffee-bar kitchen hutch mis-stored as 20689 would stay 20689 forever).
        product_text_lower = self._normalize_keyword_text(
            " ".join(part for part in (title or "", description or "") if part)
        )
        title_lower = self._normalize_keyword_text(title or "")
        has_plant_stand = any(
            kw in text_lower
            for kw in (
                "plant stand",
                "plant pedestal",
                "garden pedestal",
                "roman column",
                "column pedestal",
                "pillar",
            )
        )
        has_planter = any(kw in text_lower for kw in ("planter", "flower pot", "plant pot", "window box"))
        has_statuary = any(kw in text_lower for kw in ("statue", "sculpture", "figurine", "ornament"))
        has_decor_lighting = any(kw in text_lower for kw in ("solar", "lantern"))
        has_fountain = any(kw in text_lower for kw in ("fountain", "water feature", "waterfall fountain"))
        has_frog_statuary = any(
            kw in text_lower
            for kw in ("frog garden stool", "garden frog", "frog statue", "frog sitting on rock")
        )
        # "Sofa Table" / "Sofa Side Table" / "Console Table ... Behind Couch"
        # are tables that mention a sofa — never treat them as seating
        # (2026-07-13 live incident: nightstand + console table remapped to 38208).
        has_sofa_accessory_table = (
            re.search(r"\b(?:sofa|couch)\s+(?:side\s+)?table\b", title_lower) is not None
            or "console table" in title_lower
            or re.search(
                r"\b(?:beside|next\s+to|by|near|behind)\s+(?:the\s+|a\s+)?(?:couch|sofa)\b",
                title_lower,
            )
            is not None
            or (
                re.search(r"\btable\b", title_lower) is not None
                and re.search(r"\bfor\s+(?:the\s+|a\s+)?(?:couch|sofa)\b", title_lower) is not None
            )
            or re.search(r"\b(?:sofa|couch)\s+side\b", title_lower) is not None
        )
        primary_noun = primary_product_noun(title_lower)
        sofa_ref_clean_title = _strip_sofa_reference_phrases(title_lower)
        has_sofa = (
            not has_sofa_accessory_table
            and not any(marker in title_lower for marker in _NON_SOFA_PET_ACCESSORY_MARKERS)
            and primary_noun not in {"storage_ottoman", "ottoman_bench", "ottoman", "workbench"}
            and (
                any(
                    has_phrase(sofa_ref_clean_title, kw)
                    for kw in (
                        "sectional sofa",
                        "l-shaped sectional",
                        "l-shaped sofa",
                        "sleeper sofa",
                        "sofa bed",
                        "pull out sofa",
                        "loveseat",
                    )
                )
                or (
                    re.search(r"\b(?:sofa|couch)\b", sofa_ref_clean_title) is not None
                    and not has_any_phrase(
                        title_lower,
                        ("storage ottoman", "ottoman bench", "storage bench"),
                    )
                )
            )
        )
        has_bunk_bed = any(
            kw in title_lower
            for kw in (
                "bunk bed",
                "loft bed",
                "queen over queen",
                "twin over twin",
                "twin over full",
                "full over full",
                "full over queen",
                "queen over full",
            )
        )
        # Word-boundary match: plain substring turned "Storage Bedside Table"
        # into "storage bed" and remapped a nightstand to Bed Frames (175758).
        has_bed_frame = any(
            re.search(rf"\b{kw}\b", title_lower)
            for kw in ("platform bed", "bed frame", "house bed", "floor bed", "montessori bed", "storage bed")
        )
        # Storage-ottoman remaps must read the TITLE only. A description that
        # mentions a storage ottoman as an accessory must not move a sofa/chair
        # off 38208.
        has_storage_ottoman = has_any_phrase(
            title_lower,
            ("storage ottoman", "ottoman bench", "lift top ottoman", "storage footstool"),
        )
        has_storage_ottoman_only = has_storage_ottoman and not has_any_phrase(
            title_lower,
            (
                "sectional sofa",
                "l-shaped sectional",
                "l-shaped sofa",
                "sleeper sofa",
                "sofa bed",
                "pull out sofa",
                "loveseat",
                "sofa",
                "couch",
                "armchair",
                "accent chair",
                "reading chair",
                "club chair",
                "chaise lounge",
            ),
        )
        has_bean_bag = "bean bag" in title_lower
        has_bar_stool = any(
            kw in title_lower
            for kw in (
                "bar stool",
                "bar stools",
                "counter stool",
                "counter stools",
                "barstool",
                "barstools",
            )
        )
        has_desk = any(
            kw in title_lower
            for kw in (
                "computer desk",
                "writing desk",
                "executive desk",
                "l-shaped desk",
                "l shaped desk",
                "corner desk",
                "standing desk",
                "home office desk",
            )
        ) and not (has_bunk_bed or has_bed_frame)
        has_treadmill = (
            any(kw in title_lower for kw in ("treadmill", "walking pad", "running machine"))
            and not any(kw in title_lower for kw in ("dog treadmill", "pet treadmill"))
        )
        has_potting_bench = any(kw in text_lower for kw in ("potting bench", "garden workstation"))
        has_outdoor_context = outdoor_context(title_lower, text_lower)
        has_porch_swing = (
            "porch swing" in text_lower
            or "porch swing bed" in text_lower
            or "patio swing bed" in text_lower
            or "garden swing bed" in text_lower
            or (
                "swing bed" in text_lower
                and has_outdoor_context
                and "rope" in text_lower
                and not any(kw in text_lower for kw in ("cat ", "dog ", "pet ", "kitten", "puppy"))
            )
        )
        # An indoor product that merely mentions one outdoor placement is not an
        # outdoor product. "65.75\" Upholstered Storage Bench ... Bench Daybed ...
        # For Living Room, Entryway, Dormitory, Bedroom" was moved to Outdoor
        # Daybeds on live because the copy said "or a leisure bench on the
        # balcony" — one incidental word outweighed four named indoor rooms
        # (2026-07-27). Require the outdoor signal in the TITLE whenever the copy
        # explicitly places the item indoors.
        daybed_outdoor_signal = outdoor_context(title_lower, text_lower)

        has_outdoor_daybed = any(kw in title_lower for kw in ("outdoor daybed", "patio daybed", "sunbed")) or (
            "daybed" in title_lower
            and daybed_outdoor_signal
            and not has_porch_swing
            and not any(kw in title_lower for kw in ("sofa", "couch", "loveseat", "sectional"))
        )
        has_patio_furniture_set = any(
            kw in text_lower
            for kw in (
                "patio furniture set",
                "patio set",
                "patio conversation",
                "outdoor conversation set",
                "outdoor furniture set",
                "outdoor sectional",
            )
        )
        # Porch/outdoor rockers are patio seating, not indoor Rockers & Gliders
        # (66690). Keyword "rocking chair" alone used to win and leave GrovePop
        # W465P255396 stuck in 66690 (2026-09-29).
        has_outdoor_rocker = (
            not has_porch_swing
            and any(
                kw in title_lower
                for kw in (
                    "outdoor rocking",
                    "outdoor rocker",
                    "patio rocking",
                    "patio rocker",
                    "porch rocker",
                    "porch rocking",
                    "garden rocking",
                    "garden rocker",
                    "rockers for outside",
                    "rocker for outside",
                    "rocking chair for outside",
                    "outdoor rocking chair",
                    "patio rocking chair",
                    "porch rocking chair",
                )
            )
        ) or (
            has_outdoor_context
            and not has_porch_swing
            and any(kw in title_lower for kw in ("rocking chair", "rocker", "rockers", "glider"))
            and not any(
                kw in title_lower
                for kw in ("nursery", "living room", "bedroom", "indoor", "office")
            )
        )
        has_outdoor_chair = (
            title_allows_outdoor_chair_remap(title_lower)
            and not has_outdoor_daybed
            and not any(kw in title_lower for kw in ("sofa", "couch", "loveseat", "sectional"))
            and re.search(r"\btable\b", title_lower) is None
            and (
                has_outdoor_rocker
                or any(
                    kw in title_lower
                    for kw in (
                        "outdoor chair",
                        "patio chair",
                        "club chair",
                        "club chairs",
                        "armchair",
                        "armchairs",
                        "patio armchair",
                        "patio armchairs",
                        "outdoor dining chair",
                        "outdoor dining chairs",
                        "patio dining chair",
                        "patio dining chairs",
                        "camping chair",
                        "camping chairs",
                    )
                )
            )
        )
        has_outdoor_lounger = (
            title_allows_outdoor_chair_remap(title_lower)
            and not has_outdoor_daybed
            and any(
                kw in title_lower
                for kw in (
                    "outdoor chaise",
                    "patio chaise",
                    "chaise lounge",
                    "sun lounger",
                    "outdoor recliner",
                    "patio lounge",
                    "outdoor lounge chair",
                    "outdoor lounge chairs",
                )
            )
        )
        has_putting_green = "golf" in title_lower and (
            "golf putting green" in title_lower or "putting green" in title_lower
        )
        has_golf_mat = (
            "golf" in title_lower
            and not has_putting_green
            and any(
                kw in title_lower
                for kw in ("golf hitting mat", "golf practice mat", "golf training mat", "golf swing mat")
            )
        )
        has_game_table = any(kw in title_lower for kw in ("board game table", "gaming table", "game table"))
        has_shade_sail = any(kw in title_lower for kw in ("shade sail", "sun shade sail", "sunshade sail"))
        has_explicit_dining_set = not has_bar_stool and not has_patio_furniture_set and any(
            kw in title_lower
            for kw in (
                "dining set",
                "dining table set",
                "piece dining set",
                "5-piece dining",
                "5 piece dining",
                "6-piece dining",
                "6 piece dining",
                "7-piece dining",
                "7 piece dining",
            )
        )
        has_dining_set_bundle = title_is_dining_set_bundle(title_lower)
        has_dining_set = has_explicit_dining_set or (
            has_dining_set_bundle
            and has_any_phrase(
                title_lower,
                ("dining set", "dining table set", "piece dining", "table and chair set"),
            )
        )
        pantry_markers = (
            "kitchen pantry",
            "pantry cabinet",
            "freestanding pantry",
            "pantry storage",
            "storage cabinet",
            "cupboard",
            "kitchen hutch",
            "hutch cabinet",
            "microwave shelf",
        )
        has_tool_storage_cabinet = any(
            kw in product_text_lower
            for kw in (
                "tool storage cabinet",
                "tool cabinet",
                "tool chest",
                "garage tool cabinet",
                "metal tool storage",
                "steel tool storage",
                "steel tool cabinet",
            )
        )
        # Kitchen coffee-bar / fridge cabinets often say "wine cabinet" in
        # marketing while remaining buffets/sideboards. Do not force those
        # into Wine Racks 20689 (N707 residual CRITICAL after 183322, 2026-08-06).
        kitchen_buffet_context = any(
            kw in product_text_lower
            for kw in (
                "coffee bar",
                "fridge cabinet",
                "mini fridge",
                "sideboard",
                "buffet",
                "kitchen hutch",
                "microwave stand",
                "pantry",
            )
        )
        wine_head = first_product_noun(title_lower or product_text_lower)
        has_wine_storage = wine_head in {"wine rack", "bottle holder", "stemware rack"}
        has_hall_tree = any(
            kw in product_text_lower for kw in ("hall tree", "coat rack bench", "hall stand")
        )
        has_nightstand_or_dresser = has_any_phrase(
            title_lower,
            ("nightstand", "bedside table", "dresser", "chest of drawers"),
        )
        has_workbench = has_any_phrase(title_lower, ("workbench", "work bench"))
        display_head = first_product_noun(title_lower or product_text_lower)
        has_table_head = bool(display_head and ("table" in display_head or display_head.endswith("table"))) or (
            re.search(r"\b(?:dining|folding|kitchen|drop\s+leaf)\s+table\b", title_lower) is not None
        )
        has_bathroom_vanity = has_any_phrase(
            title_lower,
            (
                "bathroom vanity",
                "vanity with sink",
                "vanity with ceramic sink",
                "vanity with resin sink",
                "makeup vanity",
                "vanity cabinet",
                "vanity desk",
            ),
        )
        has_pantry_cabinet = (
            not (has_bunk_bed or has_bed_frame)
            and not has_wine_storage
            and not has_hall_tree
            and not has_tool_storage_cabinet
            and not has_nightstand_or_dresser
            and not has_workbench
            and not has_table_head
            and not has_bathroom_vanity
            and (
                any(has_phrase(text_lower, kw) for kw in pantry_markers)
                or (
                    has_phrase(text_lower, "hutch")
                    and has_any_phrase(text_lower, ("kitchen", "pantry", "microwave"))
                )
            )
        )
        has_display_cabinet = display_head in {
            "display cabinet",
            "curio cabinet",
            "glass display cabinet",
        } and display_head not in {
            "bookshelf",
            "bookcase",
            "medicine cabinet",
            "bathroom cabinet",
            "pantry cabinet",
        }
        # "cooler" is also the comparative of "cool", and outdoor copy is full of
        # it ("cozy even in cooler weather", "ideal for cooler months"). The bare
        # \bcooler\b match therefore wanted to move 4 bell tents into
        # "Ice Chests & Coolers" — and category_mismatch carries a categoryId fix
        # key, so a --fix run would have done it on live (2026-07-27).
        # Only count "cooler" when it is not modifying a temperature/time noun.
        # Shared with listing_quality_gate via product_context_signals: a bare
        # cooler match sent 4 bell tents to Ice Chests & Coolers because the
        # copy said "cozy even in cooler weather" (2026-07-27).
        has_cooler = mentions_cooler_product(text_lower)
        excluded_bench_context = (
            has_storage_ottoman
            or any(
                kw in text_lower
                for kw in (
                    "garden bench",
                    "outdoor bench",
                    "park bench",
                    "shower bench",
                    "bath stool",
                    "potting bench",
                    "hall tree",
                    "coat rack bench",
                    "shoe bench",
                )
            )
        )
        has_indoor_bench = (
            not excluded_bench_context
            and not has_workbench
            and any(
                has_phrase(text_lower, kw)
                for kw in (
                    "dining bench",
                    "long bench",
                    "upholstered bench",
                    "mid century bench",
                    "bench with",
                    "end of bed",
                    "footrest stool",
                )
            )
        )
        indoor_table_markers = (
            "coffee table",
            "cocktail table",
            "nesting table",
            "side table",
            "end table",
            "console table",
            "center table",
        )
        has_kids_table_set = not any(kw in title_lower for kw in indoor_table_markers) and any(
            kw in text_lower
            for kw in (
                "kids activity table",
                "kids table",
                "kids table and chair",
                "kids table & chair",
                "children table and chair",
                "children's table and chair",
                "childrens table and chair",
                "play table and chair",
                "play table & chair",
                "activity table and chair",
                "toddler table and chair",
                "table and chair set for toddlers",
            )
        )
        title_core = strip_mixed_indoor_outdoor(strip_room_location_lists(title_lower))
        has_outdoor_table = (not title_has_mixed_indoor_outdoor(title_lower)) and (
            any(
                kw in title_core
                for kw in (
                    "patio dining table",
                    "outdoor dining table",
                    "bistro table",
                    "garden table",
                    "outdoor table",
                    "patio table",
                    "outdoor side table",
                    "outdoor end table",
                    "patio side table",
                    "patio end table",
                )
            )
            or (
                any(kw in title_core for kw in ("outdoor", "patio", "garden"))
                and any(kw in title_core for kw in ("side table", "end table", "dining table"))
                and not any(kw in title_core for kw in ("coffee table", "nesting table", "cocktail table"))
            )
        )
        # has_wine_storage / has_hall_tree already computed above (before pantry)
        has_explicit_table = any(
            kw in text_lower
            for kw in (
                "coffee table",
                "cocktail table",
                "dining table",
                "farm table",
                "pub table",
                "bar table",
                "console table",
                "end table",
                "side table",
                "nesting table",
                "board game table",
                "gaming table",
                "game table",
            )
        )

        # Outdoor rockers must win over the retired 20877→66690 leaf remap.
        if has_outdoor_lounger and cid != "79684":
            return "79684", "Loungers"

        if has_outdoor_rocker and cid != "79682":
            return "79682", "Patio Chairs"

        _pet_legacy_beds = {"20751", "20743"}
        if cid in _pet_legacy_beds and re.search(
            r"\b(?:cat|kitten|litter|cat\s+tree)s?\b", title_lower
        ) and not re.search(r"\b(?:dog|puppy|puppies|canine)s?\b", title_lower):
            if re.search(r"\b(?:litter|cat\s+tree|cat\s+furniture)\b", title_lower):
                return "20740", "Furniture & Scratchers"
            return cid, category_name
        direct_replacements = {
            "116363": ("100411", "Litter Boxes"),
            "20751": ("20744", "Beds"),
            "20743": ("20744", "Beds"),
            "116365": ("20748", "Fences & Exercise Pens"),
            "121856": ("20748", "Fences & Exercise Pens"),
            "116366": ("108884", "Dog Houses"),
            "116403": ("116389", "Ramps & Stairs"),
            "38205": ("38204", "Tables"),
            # 42428 is retired. Never silently remap it into furniture
            # cabinets (20487) — a different product family. Publish holds
            # with retired_category and a report-only suggestion.
            "45331": ("20689", "Wine Racks & Bottle Holders"),
            "66756": ("66743", "Play Table & Chair Sets"),
            "175761": ("20490", "Ottomans, Footstools & Poufs"),
            # eBay tree 0 retired these historical IDs. Keep old drafts
            # publishable by canonicalizing them to the current leaves.
            "20877": ("66690", "Rockers, Gliders"),
            "43527": ("43517", "Laundry Carts & Hampers"),
            # Retired tree-0 coat-rack leaf. Current leaf is Coat & Hat Racks.
            "32880": ("22656", "Coat & Hat Racks"),
        }
        if cid in direct_replacements:
            if stored_leaf_locked(title_lower, cid):
                return cid, category_name
            # Coffee-table + ottoman SKUs were historically stored on 175761.
            # That retired leaf must not become 20490 when the head noun is a table.
            if cid == "175761" and has_any_phrase(title_lower, ("coffee table", "cocktail table")):
                return cid, category_name
            if cid == "38205" and has_phrase(title_lower, "console table"):
                return cid, category_name
            if cid in {"42425", "42428"} and has_any_phrase(title_lower, ("medicine cabinet", "bathroom cabinet")):
                return cid, category_name
            return direct_replacements[cid]

        # 42430 Outdoor Storage is retired. Pick the leaf from the product text.
        # 139956 Sheds is an alternate for bin sheds and is not chosen here.
        if cid == "42430":
            if any(kw in product_text_lower for kw in ("garbage bin shed", "trash can storage", "bin shed")):
                return "161059", "Trash Can Storage"
            if "deck box" in product_text_lower:
                return "184533", "Storage Deck Boxes"
            return None, None

        if has_bunk_bed and cid != "175758":
            return "175758", "Beds & Bed Frames"

        if has_bed_frame and not has_bunk_bed and cid != "175758":
            return "175758", "Beds & Bed Frames"

        if has_bar_stool and cid != "103431":
            return "103431", "Bar Stools & Stools"

        if has_desk and cid != "88057":
            return "88057", "Desks & Tables"

        if has_treadmill and cid != "15280":
            return "15280", "Treadmills"

        if has_potting_bench and cid != "139939":
            return "139939", "Greenhouses"

        if has_putting_green and cid != "36234":
            return "36234", "Putting Greens & Aids"

        if has_golf_mat and cid != "50876":
            return "50876", "Nets, Cages & Mats"

        if has_porch_swing and cid != "79694":
            return "79694", "Porch Swings"

        if has_outdoor_daybed and cid != "138996":
            return "138996", "Outdoor Daybeds"

        if has_outdoor_chair and cid != "79682":
            return "79682", "Patio Chairs"

        if has_shade_sail and cid != "180997":
            return "180997", "Shade Sails"

        if has_game_table and cid != "38204":
            return "38204", "Tables"

        if (has_explicit_dining_set or has_dining_set_bundle) and title_has_clear_outdoor_word(title_lower):
            if cid != "139849":
                return "139849", "Patio & Garden Furniture Sets"
            return cid, category_name

        if has_explicit_dining_set and cid != "107578":
            return "107578", "Dining Sets"

        # Display / curio cabinets go to 20493, never 20689. "Wine cabinet"
        # stuffing inside a display-cabinet title is not a wine rack.
        if has_display_cabinet and cid != "20487":
            return "20487", "Cabinets & Cupboards"

        # Wine/bar liquor cabinets and hall trees must win over generic pantry remap.
        if has_wine_storage and not has_display_cabinet and cid != "20689":
            return "20689", "Wine Racks & Bottle Holders"

        if has_hall_tree and cid != "22656":
            return "22656", "Coat & Hat Racks"

        # Aqua/Motors: garage tool cabinets stay on tree-100 shop leaves.
        if (
            get_store_profile().is_motors
            and has_tool_storage_cabinet
            and cid != "179444"
        ):
            return "179444", "Garage/Shop Tool Chests"

        if has_pantry_cabinet and cid != "20487":
            return "20487", "Cabinets & Cupboards"

        if has_display_cabinet and cid != "20487":
            return "20487", "Cabinets & Cupboards"

        if has_patio_furniture_set and not has_outdoor_chair and not has_explicit_dining_set and cid != "139849":
            return "139849", "Patio & Garden Furniture Sets"

        if has_cooler and cid != "79691":
            return "79691", "Ice Chests & Coolers"

        if has_bean_bag and cid != "48319":
            return "48319", "Bean Bags & Inflatables"

        if (
            any(kw in title_lower for kw in ("cat tree", "cat tower", "cat condo", "catio", "scratching post", "cat scratch"))
            and cid != "20740"
        ):
            return "20740", "Furniture & Scratchers"

        if has_explicit_table and not has_sofa and not has_patio_furniture_set and cid == "38208":
            if has_outdoor_table:
                return "112590", "Patio & Garden Tables"
            return "38204", "Tables"

        if has_sofa and not has_bean_bag and not has_patio_furniture_set and not (has_bunk_bed or has_bed_frame) and cid != "38208":
            return "38208", "Sofas, Armchairs & Couches"

        if has_storage_ottoman_only and cid not in {"20490", "262980"}:
            return "20490", "Ottomans, Footstools & Poufs"

        if has_indoor_bench and not has_dining_set and cid not in {"262980", "20490"}:
            return "262980", "Benches"

        if has_kids_table_set and cid != "66743":
            return "66743", "Play Table & Chair Sets"

        if has_outdoor_table and not has_dining_set_bundle and cid in {"38199", "38200", "38204"}:
            return "112590", "Patio & Garden Tables"
        if (
            has_outdoor_table
            and not has_explicit_dining_set
            and not has_dining_set_bundle
            and cid in {"79686"}
            and not any(kw in title_lower for kw in indoor_table_markers)
        ):
            return "112590", "Patio & Garden Tables"

        if has_wine_storage and cid == "45331":
            return "20689", "Wine Racks & Bottle Holders"

        if has_fountain and cid in {"20740", "20518", "29511", "29514", "38208"}:
            return "20507", "Outdoor Fountains"

        if has_frog_statuary and cid in {"20740", "20518", "29514", "79682", "79684", "38208"}:
            return "29511", "Ornaments & Statues"

        if cid == "75669" and any(kw in text_lower for kw in ("garden cart", "dump cart", "utility wagon", "wheelbarrow", "tow behind")):
            return "75671", "Wheelbarrows, Carts & Wagons"

        # Stroller/wagon hybrids for kids: never leave in garden hand-tool carts.
        if any(
            kw in text_lower
            for kw in (
                "wagon stroller",
                "stroller wagon",
                "kids wagon",
                "kid wagon",
                "baby stroller",
                "stroller for",
            )
        ) or ("stroller" in text_lower and "wagon" in text_lower):
            if cid in {"75671", "75669", "180994", "180995", "95495"}:
                return "66700", "Strollers"

        if cid == "38204":
            if has_patio_furniture_set:
                return "139849", "Patio & Garden Furniture Sets"
            if has_indoor_bench:
                return "262980", "Benches"
            if has_explicit_table:
                return cid, category_name
            if any(
                kw in text_lower
                for kw in ("dump cart", "utility wagon", "wheelbarrow", "tow behind", "hauling", "cart trailer")
            ) and "stroller" not in text_lower:
                return "75671", "Wheelbarrows, Carts & Wagons"
            if has_plant_stand:
                return "29514", "Plant Stands"
            if has_decor_lighting:
                return "29511", "Ornaments & Statues"
            if has_statuary and has_planter:
                return "20518", "Baskets, Pots, Window Boxes & Saucers"
            if has_statuary:
                return "29511", "Ornaments & Statues"
            if has_planter:
                return "20518", "Baskets, Pots, Window Boxes & Saucers"

        if cid == "20744" and any(kw in text_lower for kw in ("cat tree", "cat tower", "cat condo", "scratching post", "cat scratch", "catio")):
            return "20740", "Furniture & Scratchers"

        if cid == "116364":
            if any(kw in text_lower for kw in ("cat swing bed", "cat hammock", "hanging cat bed", "hammock", "swing bed", "nester")):
                return "149074", "Beds, Hammocks & Nesters"
            return "66762", "Beds"

        if cid == "116371":
            if any(kw in text_lower for kw in ("litter", "enclosure", "litter box")):
                return "100411", "Litter Boxes"
            return "20740", "Furniture & Scratchers"

        if cid == "116379":
            if "stroller" in text_lower:
                return "116380", "Strollers"
            return "177788", "Carriers & Totes"

        if cid == "116391":
            if any(kw in text_lower for kw in ("litter", "enclosure", "litter box", "cat litter")):
                return "100411", "Litter Boxes"
            return "20740", "Furniture & Scratchers"

        if cid == "116394" and any(kw in text_lower for kw in ("chicken", "poultry", "hen house", "chicken run", "chicken coop")):
            return "63108", "Cages, Hutches & Enclosure"

        if cid in {"20497", "34386"}:
            if has_plant_stand:
                return "29514", "Plant Stands"

            if has_decor_lighting:
                return "29511", "Ornaments & Statues"
            if has_statuary and has_planter:
                return "20518", "Baskets, Pots, Window Boxes & Saucers"
            if has_statuary:
                return "29511", "Ornaments & Statues"
            if has_planter:
                return "20518", "Baskets, Pots, Window Boxes & Saucers"

        return cid, category_name

    def get_keyword_category_hint(
        self,
        title: str,
        description: str = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Return the local keyword-only category hint without Taxonomy API calls."""
        category_id, category_name = self._fallback_category(title, description)
        return self.canonicalize_category(title, category_id, category_name, description)
        
    def get_category_and_aspects(self, title: str, existing_aspects: Dict[str, List[str]] = None, description: str = None) -> Tuple[str, str, Dict[str, List[str]]]:
        """
        Main method: Get category ID and complete aspects for a product
        
        Args:
            title: Product title
            existing_aspects: Already collected aspects (from AI/scraping)
            description: Product description (used as fallback for category matching)
            
        Returns:
            Tuple of (category_id, category_name, completed_aspects)
        """
        existing_aspects = existing_aspects or {}
        
        # Step 1: Get category suggestion (use both title and description)
        category_id, category_name = self._get_best_category(title, description)
        
        if not category_id:
            logging.warning(f"[WARN] No category found for: {title[:50]}")
            return None, None, existing_aspects
        
        logging.info(f"[OK] Category: {category_id} ({category_name})")
        
        # Step 2: Get required/recommended aspects for this category
        required_aspects, recommended_aspects = self._get_category_aspects(category_id)
        
        # Step 3: Auto-fill missing required aspects
        completed_aspects = self._complete_aspects(
            existing_aspects, 
            required_aspects, 
            recommended_aspects,
            title,
            category_name,
            category_id=category_id,
        )
        
        return category_id, category_name, completed_aspects
    
    def _get_best_category(self, title: str, description: str = None) -> Tuple[Optional[str], Optional[str]]:
        """Get the best category ID for a product title.
        
        Strategy: Get keyword-based match first. If it finds a strong match,
        use it directly (our keyword rules are more reliable for our specific
        product types). Only fall back to eBay API when keywords don't match.
        When API is used, cross-validate against keyword match to catch
        API mis-categorizations (e.g., outdoor chaise → sofas).
        """
        # Step 1: Try keyword-based match first (most reliable for known types)
        kw_cat_id, kw_cat_name = self._fallback_category(title, description)
        kw_cat_id, kw_cat_name = self.canonicalize_category(title, kw_cat_id, kw_cat_name, description)
        
        # Step 2: Try eBay Taxonomy API
        api_cat_id, api_cat_name = None, None
        try:
            token = self.oauth.get_application_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json"
            }
            # Auto parts only exist in the Motors tree (100); EBAY_US uses 0.
            url = (
                f"{self.base_url}/commerce/taxonomy/v1/category_tree/"
                f"{get_store_profile().category_tree_id}/get_category_suggestions"
            )
            params = {"q": title[:100]}
            resp = requests.get(url, headers=headers, params=params, timeout=30)
            if resp.status_code == 200:
                data = resp.json()
                suggestions = data.get("categorySuggestions", [])
                if suggestions:
                    best = suggestions[0].get("category", {})
                    api_cat_id = best.get("categoryId")
                    api_cat_name = best.get("categoryName")
                    api_cat_id, api_cat_name = self.canonicalize_category(title, api_cat_id, api_cat_name, description)
        except Exception as e:
            logging.warning(f"[WARN] Taxonomy API failed: {e}")
        
        # Step 3: Cross-validate and decide
        # Motors stores publish against category tree 100. Keep the verified
        # tree-100 keyword map (values are tree-100 leaves, not tree-0 ids).
        # Drop only the raw tree-0 keyword fallback and "return API anyway".
        # TREE0_FORCE_INVENTORY_CATEGORIES still publish on tree 0.
        _MOTORS_TREE0_TO_TREE100 = {
            "174020": ("33653", "Trailer Hitches"),
            "174021": ("33653", "Trailer Hitches"),  # hitch cargo / scooter hauler
            "262210": ("33650", "Running Boards & Step Bars"),
            "262216": ("33651", "Roof Racks & Cross Bars"),
            "262093": ("33654", "Body Moldings & Trims"),
        }
        if get_store_profile().is_motors:
            from src.utils.category_decision import publish_tree_id_for_target
            from src.utils.category_tree_cache import is_cached_leaf_in_tree

            if api_cat_id:
                api_id = str(api_cat_id)
                tree_id = publish_tree_id_for_target(api_id, is_motors=True)
                if (
                    is_cached_leaf_in_tree(api_id, tree_id)
                    and self._is_api_category_plausible(title, api_cat_id, api_cat_name)
                ):
                    if kw_cat_id and str(kw_cat_id) != api_id:
                        logging.info(
                            f"[CAT] Motors tree {tree_id}: using API={api_cat_id} ({api_cat_name}) "
                            f"over keyword={kw_cat_id} ({kw_cat_name})"
                        )
                    return api_id, api_cat_name
                mapped = _MOTORS_TREE0_TO_TREE100.get(str(kw_cat_id or "").strip())
                if mapped:
                    logging.warning(
                        f"[CAT] Motors API={api_cat_id} ({api_cat_name}) implausible or "
                        f"not a publish-tree leaf; using tree-100 keyword map "
                        f"{mapped[0]} ({mapped[1]})"
                    )
                    return mapped
                logging.warning(
                    "[CAT] Motors tree 100: rejecting category %s (%s); "
                    "not falling back to tree-0 keyword %s (%s)",
                    api_cat_id,
                    api_cat_name,
                    kw_cat_id,
                    kw_cat_name,
                )
                return None, None
            logging.warning(
                "[CAT] Motors Taxonomy API down; holding (no tree-0 keyword id %s)",
                kw_cat_id,
            )
            return None, None

        def _usable(cid, name) -> bool:
            if not cid:
                return False
            if not self.is_category_plausible_for_text(title, str(cid), name):
                return False
            if not self._keyword_allowed_on_store_tree(str(cid)):
                return False
            return True

        generic = bool(getattr(self, "_last_keyword_was_generic", False))
        kw_ok = _usable(kw_cat_id, kw_cat_name)
        api_ok = False
        if api_cat_id and self._is_api_category_plausible(title, api_cat_id, api_cat_name):
            api_ok = _usable(api_cat_id, api_cat_name)
        elif api_cat_id:
            logging.warning(
                f"[CAT] API suggested {api_cat_id} ({api_cat_name}) rejected as implausible for: {title[:60]}"
            )
        # A specific plausible keyword may win. Catch-alls (table/chair/cabinet)
        # and the 38208 default must not override a plausible API answer.
        strong_kw = kw_ok and not generic and str(kw_cat_id) != "38208"
        if strong_kw:
            if api_cat_id and str(api_cat_id) != str(kw_cat_id):
                logging.info(
                    f"[CAT] Keyword={kw_cat_id} ({kw_cat_name}), API={api_cat_id} ({api_cat_name}) — using keyword match"
                )
            return kw_cat_id, kw_cat_name
        if api_ok:
            return api_cat_id, api_cat_name
        if kw_ok and (str(kw_cat_id) == "38208" or generic):
            return kw_cat_id, kw_cat_name
        # A rejected keyword must not fall through to 38208.
        return None, None

    def _keyword_allowed_on_store_tree(self, category_id: str) -> bool:
        """Conservative publish-tree check for a keyword id.

        Unknown ids missing from a partial offline index are allowed. Reject a
        known leaf of the other tree, and the known Motors ids when this store
        is not tree 100 and that id is not a leaf of the store tree.
        """
        cid = str(category_id or "").strip()
        if not cid:
            return False
        motors_ids = {"262216", "262210", "174020", "174021", "262093"}
        try:
            from src.utils.category_tree_cache import load_category_indexes
            from src.utils.store_profile import get_store_profile

            profile = get_store_profile()
            tree_id = str(getattr(profile, "category_tree_id", "0") or "0")
            indexes = load_category_indexes() or {}
        except Exception:
            return True
        if not isinstance(indexes, dict) or not indexes:
            return True

        def _is_leaf(index, leaf_id: str) -> bool:
            if not isinstance(index, dict) or leaf_id not in index:
                return False
            return leaf_id not in _index_parent_ids(index)

        store_index = indexes.get(tree_id) if isinstance(indexes.get(tree_id), dict) else {}
        if tree_id != "100" and cid in motors_ids and not _is_leaf(store_index, cid):
            return False
        for other_id, other in indexes.items():
            if str(other_id) == tree_id or not isinstance(other, dict):
                continue
            if _is_leaf(other, cid) and cid not in store_index:
                return False
        return True

    def is_category_plausible_for_text(
        self,
        title: str,
        category_id: str,
        category_name: str = None,
    ) -> bool:
        """Check whether a category is semantically plausible for a product title."""
        title_lower = self._normalize_keyword_text(title)
        name_lower = self._normalize_keyword_text(category_name or "")
        # Trash-can sheds are not the bin. 20608 is the can; 161059 is the shed.
        # 139956 Sheds stays plausible as a documented alternate.
        if any(kw in title_lower for kw in ("garbage bin shed", "trash can storage", "bin shed")):
            if str(category_id) == "20608" or "wastebasket" in name_lower:
                return False
            if str(category_id) in {"161059", "139956"} or "trash can storage" in name_lower or "shed" in name_lower:
                return True
            return False
        if "deck box" in title_lower:
            return str(category_id) == "184533" or "deck box" in name_lower or "storage deck" in name_lower
        if any(kw in title_lower for kw in ("coat rack", "coat stand")) and "bench" not in title_lower:
            if str(category_id) in {"22656"} or "coat" in name_lower or "hat rack" in name_lower:
                return True
        cid, category_name = self.canonicalize_category(title, category_id, category_name)
        cid = str(cid or "").strip()
        if not cid:
            return False

        tent_keywords = [
            "camping tent", "camping tents", "inflatable tent", "inflatable tents",
            "inflatabletent", "glamping tent", "glamping tents", "blow up tent",
            "blow-up tent", "air tent", "suv tent", "bell tent", "yurt tent",
        ]
        grill_keywords = [
            "bbq grill", "barbecue grill", "propane grill", "gas grill",
            "grill with side burner", "grill & griddle", "grill griddle",
        ]
        pet_categories = {
            "100411", "108884", "116362", "116363", "116380", "116383", "116388", "116389",
            "117029", "121851", "149074", "177788", "20740", "20744", "20748", "46289",
            "63108", "66762", "77639", "63112", "26684", "14769",
        }
        decor_categories = {"20518", "29511", "36025", "86916", "260926"}
        plant_stand_categories = {"29514"}
        motors_keywords = [
            "running board", "running boards", "nerf bar", "nerf bars",
            "side step", "side steps", "step bar", "truck step",
            "roof rack", "cross bar", "crossbars", "cargo carrier",
            "trailer hitch", "scooter hauler", "motorcycle hitch", "hitch mount",
            "hitch carrier", "tailgate assist", "tailgate ladder", "tailgate handle",
            "silverado", "sierra", "wrangler",
            "f-150", "f150", "tacoma", "ram 1500", "glc", "glb", "pickup",
        ]
        # eBay Motors ids plus tree-0 equivalents. An account without eBay Motors
        # selling privileges is refused those categories at publish (errorId 25005)
        # even though they are correct, so a rack/carrier may legitimately be
        # listed under 177849 "Car & Truck Racks", which lives in the normal
        # EBAY_US tree. Additive — the Motors ids stay valid for accounts that
        # do have the privilege.
        motors_categories = {
            "262210", "174020", "174021", "262216", "262093", "85040",
            "177849",  # Car & Truck Racks (tree 0)
            # eBay Motors tree-100 leaves. A Motors store (tree 100) resolves auto
            # categories through the Taxonomy API against tree 100, so plausibility
            # must accept the tree-100 id or it blocks its own correct category.
            # 33653 is live-publish verified; add each new tree-100 leaf here as it
            # is confirmed by a real publish.
            "33653",   # Trailer Hitches (tree 100) — verified live 2026-07-23
            # Tree-100 leaves confirmed via Taxonomy API name-check 2026-08-12
            # (category name matches product type — running boards, racks, trims).
            "33650",   # Running Boards & Step Bars
            "33651",   # Roof Racks & Cross Bars
            "33654",   # Body Moldings & Trims
            "33655",   # Truck Bed Accessories
            "33746",   # Other Tire Accessories
            "14769",   # Other Exterior Parts & Accessories
            "63690",   # Cargo Nets, Pet Barriers & Storage Bins (vehicle MOLLE storage)
            "63700",   # Other Shop Equipment — live verified
            "179446",  # Tool Storage Organizers — live verified (kayak rack / slatwall)
            "179444",  # Garage/Shop Tool Chests
            "179512",  # Roller Seats & Creepers
            "179511",  # Jacks & Jack Stands
            "43994",   # Wrenches
            "35625",   # Other Automotive Hand Tools
        }
        outdoor_chair_categories = {"79682", "79684", "138996"}
        porch_swing_categories = {"79694"}
        sofa_categories = {"38208"}
        ottoman_categories = {"20490", "262980"}
        bean_bag_categories = {"48319"}
        trellis_categories = {"43538"}
        arbor_categories = {"180993"}
        luggage_categories = {"16080"}
        arcade_game_categories = {"36278", "20270", "13716", "2540"}
        kids_table_set_categories = {"66743"}
        outdoor_table_categories = {"112590"}
        if title_is_dining_set_bundle(title_lower):
            outdoor_table_categories = {"112590", "139849", "107578"}
        wine_storage_categories = {"20689"}
        hall_tree_categories = {"22656", "261263"}
        patio_furniture_set_categories = {"139849"}
        dining_set_categories = {"107578"}
        cooler_categories = {"79691"}
        indoor_bench_categories = {"262980", "20490"}
        desk_categories = {"88057", "25290"}
        table_categories = {"38204", "107578"}
        game_table_categories = {"38204"}
        table_tennis_categories = {"97075", "97076", "158955"}
        shade_sail_categories = {"180997"}
        sandbox_categories = {"145990"}
        cart_categories = {"75671", "95495"}
        putting_green_categories = {"36234"}
        golf_mat_categories = {"50876"}
        golf_product_markers = (
            "golf bag", "golf club", "golf clubs", "golf practice", "golf training",
            "hitting net", "batting cage", "golf simulator", "club holder", "club rack",
        )
        outdoor_shelter_markers = (
            "gazebo", "pergola", "outdoor canopy", "patio canopy", "garden canopy",
        )
        porch_swing_markers = (
            "porch swing",
            "porch swing bed",
            "patio swing bed",
            "garden swing bed",
        )
        trellis_markers = (
            "garden trellis",
            "metal trellis",
            "plant trellis",
            "trellis for climbing",
            "climbing plants support",
        )
        arbor_markers = (
            "garden arch",
            "rose arch",
            "garden arbor",
            "arbor arch",
            "arch with gate",
        )
        shade_sail_markers = ("shade sail", "sun shade sail", "sunshade sail")
        game_table_markers = ("board game table", "gaming table", "game table")
        table_tennis_markers = ("table tennis", "ping pong")
        golf_putting_green_markers = ("golf putting green", "putting green")
        golf_hitting_mat_markers = (
            "golf hitting mat",
            "golf practice mat",
            "golf training mat",
            "golf swing mat",
        )
        indoor_recliner_markers = (
            "recliner", "recliner chair", "manual reclining", "reclining footrest",
            "armchair", "accent chair",
        )
        luggage_markers = (
            "spinner wheel luggage",
            "spinner luggage",
            "hard shell luggage",
            "luggage set",
            "carry on suitcase",
            "travel suitcase",
            "checked luggage",
            "travel luggage",
        )
        basketball_arcade_markers = (
            "basketball arcade",
            "arcade basketball",
            "dual shot",
            "electronic scorer",
        )

        pet_identity_terms = ("cat ", " cat", "cats", "dog ", " dog", "dogs", "pet ", " pet", "kitten", "puppy")
        pet_product_markers = (
            "cat tree", "cat tower", "cat condo", "cat bed", "cat cabinet", "cat house", "cat litter",
            "dog crate", "dog kennel", "dog cage", "dog bed", "dog house", "dog ramp", "dog stairs",
            "pet gate", "pet fence", "pet carrier", "pet stroller", "pet playpen", "dog treadmill",
            "pet treadmill", "scratching post", "cat scratch", "hidden design", "cat retreat",
            "chicken coop", "chicken house", "poultry coop", "hen house", "chicken run",
            "rabbit hutch", "rabbit cage",
        )
        decor_markers = (
            "planter", "statue", "figurine", "sculpture", "ornament", "solar lantern",
            "garden decor", "yard decor", "flower bed",
        )
        statuary_markers = (
            "statue", "figurine", "sculpture", "ornament", "solar lantern", "garden decor",
        )
        fountain_markers = ("fountain", "water feature", "waterfall fountain", "cascading water")
        garden_stool_markers = ("garden stool", "outdoor stool", "patio stool")
        frog_statuary_markers = ("frog garden stool", "garden frog", "frog statue", "frog sitting on rock")
        sofa_markers = (
            "sectional sofa", "l-shaped sectional", "l-shaped sofa", "sleeper sofa",
            "sofa bed", "pull out sofa", "loveseat", "couch",
        )
        bunk_bed_markers = (
            "bunk bed",
            "loft bed",
            "queen over queen",
            "twin over twin",
            "twin over full",
            "full over full",
            "full over queen",
            "queen over full",
        )
        bed_frame_markers = ("platform bed", "bed frame", "house bed", "floor bed", "montessori bed", "storage bed")
        ottoman_markers = ("storage ottoman", "ottoman bench", "lift top ottoman", "storage footstool")
        bean_bag_markers = ("bean bag",)
        patio_furniture_set_markers = (
            "patio furniture set",
            "patio set",
            "patio conversation",
            "outdoor conversation set",
            "outdoor furniture set",
            "outdoor sectional",
        )
        dining_set_markers = (
            "dining set",
            "dining table set",
            "piece dining set",
            "5-piece dining",
            "5 piece dining",
            "6-piece dining",
            "6 piece dining",
            "table set",
            "kitchen table set",
            "dining table and chair",
            "dining table with chair",
            "table and chair set",
            "table with chair set",
        )
        bar_stool_markers = (
            "bar stool",
            "bar stools",
            "counter stool",
            "counter stools",
            "barstool",
            "barstools",
        )
        cooler_markers = (
            "hard cooler",
            "insulated cooler",
            "ice chest",
            "portable cooler",
            "cooler can",
            " coolers",
        )
        excluded_bench_markers = (
            "storage ottoman",
            "ottoman bench",
            "storage footstool",
            "garden bench",
            "outdoor bench",
            "park bench",
            "shower bench",
            "bath stool",
            "potting bench",
            "hall tree",
            "coat rack bench",
            "shoe bench",
        )
        indoor_bench_markers = (
            "dining bench",
            "long bench",
            "upholstered bench",
            "mid century bench",
            "bench with",
            "end of bed",
            "footrest stool",
        )
        kids_table_set_markers = (
            "kids activity table", "kids table", "kids table and chair", "kids table & chair",
            "children table and chair", "children's table and chair", "childrens table and chair",
            "play table and chair", "play table & chair", "activity table and chair", "toddler table and chair",
            "table and chair set for toddlers",
        )
        non_dining_table_set_markers = (
            "coffee table",
            "cocktail table",
            "side table",
            "end table",
            "console table",
            "nesting table",
        )
        outdoor_table_markers = (
            "patio dining table", "outdoor dining table", "bistro table", "garden table",
            "outdoor table", "patio table",
            "outdoor side table", "outdoor end table", "patio side table", "patio end table",
        )
        wine_storage_markers = ("wine rack", "bottle holder", "stemware rack")
        hall_tree_markers = ("hall tree", "coat rack bench", "hall stand")

        if any(kw in title_lower for kw in pet_identity_terms):
            if any(marker in title_lower for marker in decor_markers):
                if cid not in decor_categories:
                    return False
            elif any(marker in title_lower for marker in pet_product_markers):
                if cid not in pet_categories and not any(kw in title_lower for kw in motors_keywords):
                    return False

        # Some ids collide across trees: 14769 is a pet category in tree 0 but
        # "Other Exterior Parts & Accessories" in Motors tree 100. Don't apply the
        # pet-marker guard when the title is clearly an auto part.
        if (
            cid in pet_categories
            and not any(marker in title_lower for marker in pet_product_markers)
            and not any(kw in title_lower for kw in motors_keywords)
        ):
            return False

        if any(marker in title_lower for marker in fountain_markers):
            if cid != "20507":
                return False

        if any(marker in title_lower for marker in bunk_bed_markers):
            return cid == "175758"

        if any(marker in title_lower for marker in bed_frame_markers) and not any(
            marker in title_lower for marker in bunk_bed_markers
        ):
            return cid == "175758"

        sofa_plaus_title = _strip_sofa_reference_phrases(title_lower)
        if (
            any(marker in sofa_plaus_title for marker in sofa_markers)
            and not any(marker in title_lower for marker in patio_furniture_set_markers)
            and not any(marker in title_lower for marker in bean_bag_markers)
            and not any(marker in title_lower for marker in bunk_bed_markers + bed_frame_markers)
            and not any(marker in title_lower for marker in _NON_SOFA_PET_ACCESSORY_MARKERS)
        ):
            if cid not in sofa_categories:
                return False

        if any(marker in title_lower for marker in bean_bag_markers):
            if cid not in bean_bag_categories:
                return False

        title_core = strip_room_location_lists(title_lower)
        has_outdoor_chair_title = (
            title_allows_outdoor_chair_remap(title_core)
            and not has_any_phrase(title_core, ("sofa", "couch", "loveseat", "sectional"))
            and re.search(r"\btable\b", title_core) is None
            and has_any_phrase(
                title_core,
                (
                    "outdoor chair",
                    "patio chair",
                    "club chair",
                    "club chairs",
                    "armchair",
                    "armchairs",
                    "patio armchair",
                    "patio armchairs",
                    "outdoor dining chair",
                    "outdoor dining chairs",
                    "outdoor lounge chair",
                    "outdoor lounge chairs",
                    "patio lounge",
                    "sun lounger",
                    "camping chair",
                    "camping chairs",
                ),
            )
        )
        if any(marker in title_lower for marker in patio_furniture_set_markers) and not has_outdoor_chair_title and not any(
            marker in title_lower for marker in dining_set_markers
        ):
            if cid not in patio_furniture_set_categories:
                return False

        if any(marker in title_lower for marker in shade_sail_markers):
            if cid not in shade_sail_categories:
                return False

        if any(marker in title_lower for marker in game_table_markers):
            if cid not in game_table_categories:
                return False

        if any(marker in title_lower for marker in table_tennis_markers):
            return cid in table_tennis_categories

        if any(marker in title_lower for marker in golf_putting_green_markers) and "golf" in title_lower:
            if cid not in putting_green_categories:
                return False

        if any(marker in title_lower for marker in golf_hitting_mat_markers) and not any(
            marker in title_lower for marker in golf_putting_green_markers
        ):
            if cid not in golf_mat_categories:
                return False

        if any(marker in title_lower for marker in bar_stool_markers):
            return cid == "103431"

        if (
            any(marker in title_lower for marker in dining_set_markers)
            or title_is_dining_set_bundle(title_lower)
        ) and not any(
            marker in title_lower for marker in non_dining_table_set_markers
        ) and not any(marker in title_lower for marker in bar_stool_markers):
            if title_has_clear_outdoor_word(title_lower):
                return cid in {"107578", "139849"}
            if any(marker in title_lower for marker in dining_set_markers):
                return cid in dining_set_categories

        if any(marker in title_lower for marker in cooler_markers) or re.search(r"\bcooler\b", title_lower):
            if cid not in cooler_categories:
                return False

        has_ottoman_title = any(marker in title_lower for marker in ottoman_markers + ("ottoman", "footstool", "pouf")) and not any(
            marker in title_lower
            for marker in sofa_markers
            + _NON_SOFA_PET_ACCESSORY_MARKERS
            + ("armchair", "accent chair", "reading chair", "club chair", "chaise lounge", "recliner", "manual reclining", "reclining footrest")
        )
        if has_ottoman_title:
            return cid in ottoman_categories

        has_indoor_bench_context = (
            not any(has_phrase(title_lower, marker) for marker in excluded_bench_markers)
            and not has_any_phrase(title_lower, ("workbench", "work bench"))
            and any(has_phrase(title_lower, marker) for marker in indoor_bench_markers)
        )
        if has_indoor_bench_context and cid not in indoor_bench_categories:
            return False

        if any(marker in title_lower for marker in kids_table_set_markers):
            if cid not in kids_table_set_categories:
                return False

        # Indoor table leaves are canonicalized to 112590 above, so a stored
        # 38200 would otherwise look plausible. Reject unless both the requested
        # id and the canonical id are camping-kitchen leaves.
        requested_cid = str(category_id or "").strip()
        if is_camping_kitchen_title(title_lower) and (
            cid not in {"112590", "16038"} or requested_cid not in {"112590", "16038"}
        ):
            return False

        if any(marker in title_lower for marker in outdoor_table_markers) and not any(
            marker in title_lower for marker in dining_set_markers
        ) and not is_camping_kitchen_title(title_lower):
            if cid not in outdoor_table_categories:
                return False

        wine_head = first_product_noun(title_lower)
        has_wine_storage_context = wine_head in {"wine rack", "bottle holder", "stemware rack"}
        if has_wine_storage_context:
            if cid not in wine_storage_categories:
                return False
        elif cid in wine_storage_categories:
            return False

        if any(marker in title_lower for marker in hall_tree_markers):
            if cid not in hall_tree_categories:
                return False

        if any(marker in title_lower for marker in porch_swing_markers) or (
            "swing bed" in title_lower
            and any(kw in title_lower for kw in ("outdoor", "patio", "garden", "backyard", "poolside", "porch"))
            and "rope" in title_lower
            and not any(kw in title_lower for kw in ("cat ", "dog ", "pet ", "kitten", "puppy"))
        ):
            if cid not in porch_swing_categories:
                return False

        if any(marker in title_lower for marker in frog_statuary_markers):
            if cid != "29511":
                return False

        if any(marker in title_lower for marker in garden_stool_markers):
            allowed_garden_stool_categories = {"79682", "79684"}
            if any(marker in title_lower for marker in frog_statuary_markers) or any(
                marker in title_lower for marker in statuary_markers
            ):
                allowed_garden_stool_categories.add("29511")
            head_for_table = head_clause(title_lower)
            if (
                not title_has_mixed_indoor_outdoor(head_for_table)
                and any(kw in head_for_table for kw in ("outdoor", "patio", "garden"))
                and any(kw in head_for_table for kw in ("side table", "end table", "accent table"))
            ):
                allowed_garden_stool_categories.add("112590")
            if cid not in allowed_garden_stool_categories:
                return False

        if any(kw in title_lower for kw in golf_product_markers):
            if cid in pet_categories:
                return False

        if any(kw in title_lower for kw in outdoor_shelter_markers):
            if cid not in {"180994", "180995"}:
                return False

        if any(marker in title_lower for marker in trellis_markers) and "arch" not in title_lower:
            if cid not in trellis_categories:
                return False

        if any(marker in title_lower for marker in arbor_markers):
            if cid not in arbor_categories:
                return False

        if any(marker in title_lower for marker in luggage_markers):
            if cid not in luggage_categories:
                return False

        if any(marker in title_lower for marker in basketball_arcade_markers):
            if cid not in arcade_game_categories:
                return False

        if any(kw in title_lower for kw in indoor_recliner_markers):
            if cid in {"175758", "88057", "180994", "180995"}:
                return False

        zero_gravity_is_indoor_recliner = "zero gravity" in title_lower and any(
            kw in title_lower
            for kw in (
                "recliner",
                "air leather",
                "vibration",
                "heating",
                "heat",
                "massage",
            )
        )
        if zero_gravity_is_indoor_recliner and cid in outdoor_chair_categories:
            return False

        if any(kw in title_lower for kw in ("cat tree", "cat tower", "cat condo", "catio", "scratching post", "cat scratch")):
            if cid != "20740":
                return False

        if any(kw in title_lower for kw in ("cat cabinet", "cat retreat", "cat hideaway", "cat house", "litter box enclosure", "cat enclosure")):
            allowed = {"20740", "100411"}
            if cid not in allowed:
                return False

        if any(kw in title_lower for kw in ("cat swing bed", "cat hammock", "hanging cat bed", "pet hammock")):
            if cid not in {"149074", "66762", "20744"}:
                return False

        if "cat bed" in title_lower and cid not in {"66762", "149074", "20744"}:
            return False

        if any(kw in title_lower for kw in ("dog bed", "pet bed")):
            if cid not in {"20744", "149074", "66762"}:
                return False

        if "dog house" in title_lower and cid != "108884":
            return False

        if any(kw in title_lower for kw in ("dog ramp", "dog stairs", "pet stairs")):
            if cid not in {"116389", "75067"}:
                return False

        if any(kw in title_lower for kw in ("pet gate", "pet playpen", "dog pen", "exercise pen")):
            if cid not in {"20748", "117029"}:
                return False

        if any(kw in title_lower for kw in ("chicken coop", "poultry coop", "hen house", "chicken run")):
            if cid not in {"63108", "177801", "10864"}:
                return False

        if any(kw in title_lower for kw in ("rabbit hutch", "rabbit cage")):
            if cid != "63108":
                return False

        # "pillar" alone also matches automotive A-pillar/B-pillar/C-pillar trim
        # parts (e.g. "Carbon Fiber A-Pillar"); require garden context so an auto
        # trim piece is not misread as a plant-stand column.
        plant_stand_title = any(
            kw in title_lower
            for kw in (
                "plant stand",
                "plant pedestal",
                "garden pedestal",
                "roman column",
                "column pedestal",
            )
        ) or ("pillar" in title_lower and not any(
            p in title_lower for p in ("a-pillar", "b-pillar", "c-pillar", "a pillar", "b pillar", "c pillar")
        ))
        if plant_stand_title and not any(marker in title_lower for marker in fountain_markers):
            allowed_plant_stand_categories = set(plant_stand_categories)
            if any(marker in title_lower for marker in arbor_markers):
                allowed_plant_stand_categories.update(arbor_categories)
            head_for_table = head_clause(title_lower)
            if (
                not title_has_mixed_indoor_outdoor(head_for_table)
                and any(kw in head_for_table for kw in ("outdoor", "patio", "garden"))
                and any(kw in head_for_table for kw in ("side table", "end table", "accent table"))
            ):
                allowed_plant_stand_categories.add("112590")
            if cid not in allowed_plant_stand_categories:
                return False

        if (
            any(
                kw in title_lower
                for kw in ("dump cart", "wheelbarrow", "tow behind", "hauling", "cart trailer", "garden cart")
            )
            or re.search(r"\bwagon\b", title_lower) is not None
        ) and not any(
            ex in title_lower
            for ex in (
                "wagon wheel",
                "wagon planter",
                "wagon flower",
                "flower planter",
                "planter box",
                "wagon stroller",
                "stroller wagon",
            )
        ):
            if cid not in cart_categories:
                return False

        if any(kw in title_lower for kw in statuary_markers) and not any(marker in title_lower for marker in fountain_markers):
            head_for_table = head_clause(title_lower)
            outdoor_side_table_head = any(
                kw in head_for_table
                for kw in ("outdoor side table", "patio side table", "outdoor end table", "patio end table")
            )
            if cid not in decor_categories and cid not in plant_stand_categories and not (cid == "112590" and outdoor_side_table_head):
                return False

        if any(kw in title_lower for kw in tent_keywords):
            if cid not in {"179010", "175750"}:
                return False

        if any(kw in title_lower for kw in grill_keywords):
            if cid != "151621":
                return False

        if any(kw in title_lower for kw in ("treadmill", "walking pad", "running machine")) and not any(
            kw in title_lower for kw in ("dog treadmill", "pet treadmill")
        ):
            return cid == "15280"

        if any(kw in title_lower for kw in motors_keywords):
            if cid not in motors_categories:
                return False

        if "adirondack" in title_lower and cid != "79682":
            return False

        outdoor_rocker_markers = (
            "outdoor rocking",
            "outdoor rocker",
            "patio rocking",
            "patio rocker",
            "porch rocker",
            "porch rocking",
            "garden rocking",
            "garden rocker",
            "rockers for outside",
            "rocker for outside",
            "rocking chair for outside",
            "outdoor rocking chair",
            "patio rocking chair",
            "porch rocking chair",
        )
        if any(kw in title_lower for kw in outdoor_rocker_markers) or (
            any(kw in title_lower for kw in ("outdoor", "patio", "garden", "backyard", "poolside", "deck", "porch"))
            and any(kw in title_lower for kw in ("rocking chair", "rocker", "rockers"))
            and "porch swing" not in title_lower
            and not any(kw in title_lower for kw in ("nursery", "living room", "bedroom", "indoor", "office"))
        ):
            if cid not in outdoor_chair_categories:
                return False

        has_outdoor_daybed_title = any(kw in title_lower for kw in ("outdoor daybed", "patio daybed", "sunbed")) or (
            "daybed" in title_lower
            and any(kw in title_lower for kw in ("outdoor", "patio", "garden", "backyard", "poolside"))
            and not (
                any(marker in title_lower for marker in porch_swing_markers)
                or ("swing bed" in title_lower and "rope" in title_lower)
            )
            and not any(kw in title_lower for kw in ("cat ", "dog ", "pet "))
        )
        if has_outdoor_daybed_title:
            if any(kw in title_lower for kw in ("sofa", "couch", "loveseat", "sectional")):
                if cid not in sofa_categories:
                    return False
            elif cid != "138996":
                return False

        if any(kw in title_lower for kw in (
            "outdoor chaise", "outdoor chaise lounge", "outdoor lounge chair", "patio lounge",
            "zero gravity", "pool lounge", "sun lounger",
        )) and not zero_gravity_is_indoor_recliner:
            if cid not in outdoor_chair_categories:
                return False

        if any(kw in title_lower for kw in ("outdoor chair", "patio chair", "egg chair", "hanging egg chair", "hanging swing chair")):
            if any(kw in title_lower for kw in ("cat", "dog", "pet")):
                return cid in pet_categories
            if title_is_chair_accessory(title_lower) or title_has_mixed_indoor_outdoor(title_lower):
                return True
            if cid not in outdoor_chair_categories:
                return False

        if (
            any(kw in title_lower for kw in ("club chair", "club chairs", "outdoor dining chair", "outdoor dining chairs"))
            and any(kw in title_lower for kw in ("outdoor", "patio", "garden", "backyard", "poolside", "deck", "balcony"))
            and not any(kw in title_lower for kw in ("sofa", "couch", "loveseat", "sectional"))
            and re.search(r"\btable\b", title_lower) is None
        ):
            if cid not in {"79682", "79684"}:
                return False

        if (
            any(
                kw in title_lower
                for kw in (
                    "computer desk", "writing desk", "executive desk", "standing desk", "desktop",
                    "l-shaped desk", "l shaped desk", "corner desk",
                )
            )
            or _tabletop_signals_desk(title_lower)
        ) and "dining table" not in title_lower and not any(kw in title_lower for kw in outdoor_shelter_markers):
            if cid not in desk_categories:
                return False
        elif cid in desk_categories and _NON_DESK_TABLETOP_RE.search(title_lower) and not re.search(r"\bdesk\b", title_lower):
            return False

        if any(kw in title_lower for kw in (
            "coffee table", "cocktail table", "nesting table", "pub table", "bar table",
        )):
            if any(marker in title_lower for marker in patio_furniture_set_markers):
                if cid not in patio_furniture_set_categories:
                    return False
                return True
            head_for_table = head_clause(title_lower)
            outdoor_side_table_head = any(
                kw in head_for_table
                for kw in ("outdoor side table", "patio side table", "outdoor end table", "patio end table")
            ) or (
                not title_has_mixed_indoor_outdoor(head_for_table)
                and any(kw in head_for_table for kw in ("outdoor", "patio", "garden"))
                and any(kw in head_for_table for kw in ("side table", "end table", "accent table"))
            )
            if cid != "38204" and not (cid == "112590" and outdoor_side_table_head):
                return False

        if any(kw in title_lower for kw in ("dining table", "farm table", "rectangular dining")):
            if any(marker in title_lower for marker in outdoor_table_markers):
                if cid not in outdoor_table_categories:
                    return False
            elif cid not in table_categories:
                return False

        if cid in table_categories and re.search(r"\btable\b", title_lower) is None:
            return False

        if any(kw in title_lower for kw in ("sandbox", "sandpit", "sand box")):
            if cid not in sandbox_categories:
                return False

        if cid == "38208":
            non_sofa_keywords = [
                'outdoor', 'patio', 'chaise lounge', 'pool cover', 'water slide',
                'inflatable', 'bounce house', 'trampoline', 'bar stool',
                'dining', 'bed frame', 'bunk bed', 'loft bed',
                'lamp', 'hall tree', 'fence', 'fire pit', 'garden fence',
                'tent', 'cat', 'dog', 'pet', 'desk', 'tabletop',
            ]
        if any(kw in title_lower for kw in ("sandbox", "sandpit", "sand box")):
            if cid not in sandbox_categories:
                return False

        if cid == "38208":
            non_sofa_keywords = [
                'outdoor', 'patio', 'chaise lounge', 'pool cover', 'water slide',
                'inflatable', 'bounce house', 'trampoline', 'bar stool',
                'dining', 'bed frame', 'bunk bed', 'loft bed',
                'lamp', 'hall tree', 'fence', 'fire pit', 'garden fence',
                'tent', 'cat', 'dog', 'pet', 'desk', 'tabletop',
            ]
            if any(kw in title_lower for kw in non_sofa_keywords):
                sofa_check_text = _strip_sofa_reference_phrases(title_lower)
                sofa_keywords = ['sofa', 'couch', 'loveseat', 'futon', 'recliner', 'sectional']
                if not any(sk in sofa_check_text for sk in sofa_keywords):
                    return False

        if cid == "175758":
            if any(kw in title_lower for kw in ['sofa bed', 'pull out sofa', 'sleeper couch', 'convertible sofa']):
                return False
            # Bed Frames (175758) should not match tables/nightstands
            table_keywords = ['end table', 'side table', 'coffee table', 'nightstand', 'night stand', 'dining table']
            if any(kw in title_lower for kw in table_keywords) and not any(kw in title_lower for kw in bed_frame_markers + bunk_bed_markers):
                return False

        if cid == "54235":
            if 'bar stool' in title_lower or 'counter stool' in title_lower or 'barstool' in title_lower:
                return False
            if any(kw in title_lower for kw in ('outdoor', 'patio', 'adirondack', 'chaise', 'daybed')):
                return False
            if 'zero gravity' in title_lower and not zero_gravity_is_indoor_recliner:
                return False

        if cid == "36449":
            if any(kw in title_lower for kw in ['recliner', 'lift chair', 'lift recliner', 'armchair', 'chair', 'sofa']):
                return False

        if cid == "103431":
            if any(kw in title_lower for kw in ['hall tree', 'entryway bench', 'storage bench', 'shoe bench']):
                return False
            if has_indoor_bench_context:
                return False

        try:
            from src.utils.category_decision import title_vs_category_implausible

            path = ""
            try:
                path = self.get_category_path(cid, category_name or "")
            except Exception:
                path = ""
            if title_vs_category_implausible(
                title, cid, path=path, category_name=category_name or ""
            ):
                return False
        except Exception:
            logging.debug("[CAT] title/category plausibility check skipped", exc_info=True)

        return True
    
    def _is_api_category_plausible(self, title: str, api_cat_id: str, api_cat_name: str) -> bool:
        """Check if API-suggested category makes sense for the product title.
        
        Rejects clearly wrong API suggestions like:
        - Outdoor furniture → Sofas (38208)
        - Pool covers → Sofas (38208)
        - Water slides → Sofas (38208)
        """
        return self.is_category_plausible_for_text(title, api_cat_id, api_cat_name)

    def _normalize_keyword_text(self, value: str) -> str:
        """Strip HTML noise before keyword matching so tags don't trigger false categories."""
        if not value:
            return ""
        text = html.unescape(value)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text)
        return text.lower().strip()
    
    def _fallback_category(self, title: str, description: str = None) -> Tuple[Optional[str], Optional[str]]:
        """Fallback category mapping based on keywords - comprehensive for GigaCloud products"""
        self._last_keyword_was_generic = False
        # Combine title and description for better matching
        title_lower = self._normalize_keyword_text(title)
        desc_lower = self._normalize_keyword_text((description or "")[:3000])
        outdoor_title = title_has_clear_outdoor_word(title_lower)
        if title_is_dining_set_bundle(title_lower):
            if outdoor_title:
                return "139849", "Patio & Garden Furniture Sets"
            if any(
                kw in title_lower
                for kw in (
                    "dining set",
                    "dining table set",
                    "piece dining set",
                    "5-piece dining",
                    "5 piece dining",
                    "6-piece dining",
                    "6 piece dining",
                    "7-piece dining",
                    "7 piece dining",
                )
            ):
                return "107578", "Dining Sets"
            return None, None
        if title_is_chair_accessory(title_lower) and has_any_phrase(title_lower, ("chair", "chairs")):
            return None, None
        head_lower = head_clause(title_lower)
        _set_or_seating_markers = (
            "patio furniture set",
            "patio set",
            "patio conversation",
            "outdoor conversation set",
            "outdoor furniture set",
            "outdoor sectional",
            "dining set",
            "dining table set",
        )
        if any(kw in title_lower for kw in _set_or_seating_markers[:6]) and not title_has_mixed_indoor_outdoor(title_lower):
            return "139849", "Patio & Garden Furniture Sets"
        if (
            any(
                kw in head_lower
                for kw in ("outdoor side table", "patio side table", "outdoor end table", "patio end table")
            )
            or (
                not title_has_mixed_indoor_outdoor(head_lower)
                and any(kw in head_lower for kw in ("outdoor", "patio", "garden"))
                and any(kw in head_lower for kw in ("side table", "end table", "accent table"))
            )
        ) and not any(kw in title_lower for kw in _set_or_seating_markers + ("chair",)):
            return "112590", "Patio & Garden Tables"
        if title_has_mixed_indoor_outdoor(title_lower):
            if (
                any(
                    kw in strip_mixed_indoor_outdoor(head_lower)
                    for kw in ("side table", "end table", "accent table")
                )
                and not any(
                    kw in title_lower
                    for kw in _set_or_seating_markers
                    + ("dining", "chair", "coffee table", "nesting table", "cocktail table")
                )
            ):
                if any(
                    kw in title_lower
                    for kw in ("outdoor side table", "patio", "porch", "garden", "balcony")
                ):
                    return "112590", "Patio & Garden Tables"
                self._last_keyword_was_generic = True
                return "38204", "Tables"
            return None, None
        if outdoor_title and "dining chair" in title_lower and title_allows_outdoor_chair_remap(title_lower):
            return "79682", "Patio Chairs"
        if outdoor_title and any(
            kw in title_lower for kw in ("side table", "end table", "dining table")
        ) and not any(kw in title_lower for kw in ("coffee table", "nesting table", "cocktail table")):
            return "112590", "Patio & Garden Tables"

        mappings = [
            # ==================== MOTORS ====================
            (["running board", "running boards", "nerf bar", "nerf bars", "side step", "side steps", "step bar", "truck step"], "262210", "Running Boards & Nerf Bars"),
            (["scooter hauler", "motorcycle hitch", "motorcycle trailer hitch", "hitch mount rack"], "174021", "Hitch Cargo Carriers"),
            (["trailer hitch", "receiver hitch"], "174020", "Trailer Hitches"),
            (["hitch cargo carrier", "cargo carrier hitch", "hitch carrier"], "174021", "Hitch Cargo Carriers"),
            (["roof rack", "cross bar", "cross bars", "crossbar", "cargo rack"], "262216", "Roof Racks & Cross Bars"),
            (["tailgate ladder", "tailgate handle", "tailgate assist", "tailgate utility"], "262093", "Tailgate Parts"),
            (["bike trailer"], "85040", "Bike Trailers"),

            # ==================== SPORTING GOODS ====================
            # Match golf before pet rules; "Golf Practice Net Cage" is not an animal cage.
            (["golf practice net", "golf training net", "golf hitting net", "hitting net", "golf batting cage", "batting cage", "golf simulator net"], "50876", "Nets, Cages & Mats"),
            (["golf putting green", "putting green"], "36234", "Putting Greens & Aids"),
            (["golf hitting mat", "golf practice mat", "golf training mat", "golf swing mat"], "50876", "Nets, Cages & Mats"),
            (["golf bag organizer", "golf club organizer", "golf clubs storage", "golf club storage", "golf bag rack", "golf club holder", "club holder"], "30109", "Golf Club Bags"),

            # ==================== PET SUPPLIES ====================
            # Dog Products
            (["dog crate", "dog kennel", "dog cage", "pet cage"], "121851", "Dog Cages & Crates"),
            (["dog bed"], "20744", "Beds"),
            (["dog house"], "108884", "Dog Houses"),
            (["dog ramp", "dog stairs", "pet stairs"], "116389", "Ramps & Stairs"),
            (["dog treadmill", "pet treadmill"], "116383", "Agility Training"),
            (["pet gate", "pet fence", "pet playpen", "dog pen"], "20748", "Fences & Exercise Pens"),
            (["pet stroller"], "116380", "Strollers"),
            (["pet carrier"], "177788", "Carriers & Totes"),
            
            # Cat Products
            (["cat tree", "cat tower", "cat condo", "catio"], "20740", "Furniture & Scratchers"),
            (["cat litter", "litter box", "litter box enclosure", "cat enclosure"], "100411", "Litter Boxes"),
            (["cat swing bed", "cat hammock", "hanging cat bed"], "149074", "Beds, Hammocks & Nesters"),
            (["cat bed"], "66762", "Beds"),
            (["scratching post", "cat scratch", "cat scratcher", "cat scratchers"], "20740", "Furniture & Scratchers"),
            (["cat cabinet", "cat retreat", "cat hideaway", "cat house"], "20740", "Furniture & Scratchers"),
            
            # Chicken/Poultry
            (["chicken coop", "chicken house", "poultry coop", "hen house", "chicken run"], "63108", "Cages, Hutches & Enclosure"),
            
            # Small Animals
            (["rabbit hutch", "rabbit cage"], "63108", "Cages, Hutches & Enclosure"),
            (["hamster cage", "guinea pig", "small animal cage"], "26684", "Small Animal Cages"),
            (["bird cage", "aviary"], "14769", "Bird Cages"),
            (["fish tank", "aquarium"], "77639", "Aquarium Tanks"),
            (["reptile cage", "terrarium"], "63112", "Reptile Cages"),
            
            # ==================== KIDS FURNITURE ====================
            (["race car bed", "car bed", "kids bed", "toddler bed", "children bed"], "175758", "Beds & Bed Frames"),
            (["bunk bed", "loft bed", "queen over queen", "twin over twin", "twin over full", "full over full"], "175758", "Beds & Bed Frames"),
            (["kids desk"], "25290", "Kids Desks"),
            (["kids chair"], "66758", "Kids Chairs"),
            (["kids activity table", "kids table and chair", "kids table & chair", "children table and chair", "children's table and chair", "play table and chair", "table and chair set for toddlers"], "66743", "Play Table & Chair Sets"),
            (["kids table"], "66743", "Play Table & Chair Sets"),
            (["toy storage", "toy box", "toy chest"], "66763", "Kids Storage"),
            (["changing table"], "20422", "Changing Tables"),
            (["crib", "baby crib"], "20421", "Cribs"),

            # ==================== OUTDOOR SPECIAL CASES ====================
            # Must come before indoor sofa / accent chair rules.
            (["patio furniture set", "patio set", "patio conversation", "outdoor conversation set", "outdoor furniture set", "outdoor sectional"], "139849", "Patio & Garden Furniture Sets"),
            (["patio dining table", "outdoor dining table", "bistro table", "garden table", "outdoor table", "patio table"], "112590", "Patio & Garden Tables"),
            (["garden arch", "rose arch", "garden arbor", "arbor arch", "arch with gate"], "180993", "Arbors & Arches"),
            (["garden trellis", "metal trellis", "plant trellis", "trellis for climbing", "climbing plants support"], "43538", "Trellises"),
            (["table tennis table", "ping pong table", "table tennis", "ping pong"], "97075", "Tables"),
            (["fountain", "water feature", "waterfall fountain", "cascading water"], "20507", "Outdoor Fountains"),
            (["frog garden stool", "garden frog", "frog statue", "frog sitting on rock"], "29511", "Ornaments & Statues"),
            (["garden stool", "outdoor stool", "patio stool"], "79682", "Patio Chairs"),
            (["camping tent", "camping tents", "inflatable tent", "inflatable tents", "inflatabletent", "glamping tent", "glamping tents", "blow up tent", "blow-up tent", "air tent", "suv tent"], "179010", "Tents"),
            (["bbq grill", "barbecue grill", "propane grill", "gas grill", "grill with side burner", "grill & griddle", "grill griddle"], "151621", "Barbecues, Grills & Smokers"),
            (["shade sail", "sun shade sail", "sunshade sail"], "180997", "Shade Sails"),
            (["gazebo", "outdoor canopy", "patio canopy", "garden canopy"], "180995", "Gazebos"),
            (["pergola"], "180994", "Pergolas"),
            (["egg chair", "egg swing chair", "hanging egg chair", "hanging swing chair", "hanging chair with stand", "wicker hanging swing chair", "patio hammock swing chair", "hanging basket chair"], "79682", "Patio Chairs"),
            (["outdoor daybed", "patio daybed", "sunbed"], "138996", "Outdoor Daybeds"),
            (["outdoor chair set", "patio chair set", "armchair set", "rattan chair set", "outdoor armchair", "outdoor armchairs", "patio armchair", "patio armchairs", "armchairs set"], "79682", "Patio Chairs"),
            (["outdoor folding chair", "patio folding chair", "outdoor folding chair set", "patio folding chair set", "camping chair", "camping chairs"], "79682", "Patio Chairs"),
            (["outdoor lounge chair", "outdoor lounge chairs", "patio lounge", "sun lounger", "outdoor chaise", "patio chaise"], "79684", "Loungers"),
            (["porch swing bed", "patio swing bed", "garden swing bed"], "79694", "Porch Swings"),
            
            # ==================== SOFA BEDS (before Bedroom to avoid false match) ====================
            (["pull out sofa", "sofa bed", "sleeper sofa", "sleeper couch", "convertible sofa",
              "convertible sleeper"], "38208", "Sofas, Armchairs & Couches"),
            (["storage ottoman", "ottoman bench", "lift top ottoman", "storage footstool"], "20490", "Ottomans, Footstools & Poufs"),
            (["dining bench", "long bench", "upholstered bench", "mid century bench", "bench with", "end of bed", "footrest stool"], "262980", "Benches"),

            # Recliners/chairs must come before bedroom rules; "upholstered bedroom"
            # otherwise contains the substring "upholstered bed".
            (["power lift recliner", "lift recliner", "lift chair", "recliner chair", "manual reclining", "reclining footrest", "armchair", "accent chair"], "54235", "Chairs"),
            
            # ==================== BEDROOM ====================
            (["platform bed", "bed frame", "upholstered bed", "panel bed"], "175758", "Beds & Bed Frames"),
            (["canopy bed", "sleigh bed", "murphy bed", "daybed"], "175758", "Beds & Bed Frames"),
            (["house bed", "floor bed", "montessori bed"], "175758", "Beds & Bed Frames"),
            (["headboard"], "175756", "Headboards"),
            (["nightstand", "night stand", "bedside table"], "38199", "Nightstands"),
            (["dresser", "chest of drawer", "drawer chest"], "114397", "Dressers & Chests of Drawers"),
            (["wardrobe", "armoire", "closet"], "103430", "Armoires & Wardrobes"),
            (["clothes rack", "garment rack"], "175755", "Clothing Racks"),
            (["vanity", "makeup table"], "32878", "Vanities & Makeup Tables"),
            (["mirror"], "20580", "Mirrors"),
            
            # ==================== LIVING ROOM ====================
            # TV & Entertainment
            (["tv stand", "television stand", "entertainment center", "media console", "media center", "tv cabinet"], "20488", "TV Stands & Entertainment Units"),
            (["electric fireplace"], "175759", "Electric Fireplaces"),
            
            # Sofas & Seating
            (["bean bag"], "48319", "Bean Bags & Inflatables"),
            (["pull out sofa", "sofa bed", "sleeper sofa", "sleeper couch", "convertible sofa", "convertible sleeper"], "38208", "Sofas, Armchairs & Couches"),
            (["sectional", "sectional sofa"], "38208", "Sectional Sofas"),
            (["sofa", "couch", "loveseat", "futon"], "38208", "Sofas, Armchairs & Couches"),
            (["chaise lounge"], "38208", "Sofas"),
            (["power lift recliner", "lift recliner", "lift chair", "recliner chair"], "54235", "Chairs"),
            (["recliner", "power recliner", "push back recliner"], "38208", "Recliners"),
            (["massage chair"], "181270", "Massage Chairs"),
            (["gaming chair"], "22513", "Gaming Chairs"),
            (["round chair", "cushioned backrest", "compressible chair"], "54235", "Chairs"),
            (["accent chair", "arm chair", "lounge chair", "club chair"], "54235", "Chairs"),
            # Outdoor rockers before indoor Rockers/Gliders — see has_outdoor_rocker.
            (["outdoor rocking chair", "outdoor rocker", "patio rocking chair", "patio rocker", "porch rocker", "porch rocking chair", "garden rocker", "rockers for outside"], "79682", "Patio Chairs"),
            (["rocking chair", "glider"], "66690", "Rockers, Gliders"),
            (["ottoman", "footstool", "pouf"], "20490", "Ottomans, Footstools & Poufs"),
            
            # Tables
            (["coffee table", "cocktail table"], "38204", "Coffee Tables"),
            (["board game table", "gaming table", "game table"], "38204", "Tables"),
            (["sofa table", "console table", "entry table", "hall table"], "38205", "Console Tables"),
            (["end table", "side table", "accent table", "lamp table"], "38204", "Tables"),
            (["nesting table"], "38204", "Nesting Tables"),
            
            # Bookcases
            (["bookshelf", "bookcase", "book shelf"], "3199", "Bookcases"),
            (["cube storage", "cube organizer", "shelf unit", "etagere", "ladder shelf"], "3199", "Shelving Units"),
            (["wall shelf", "floating shelf"], "20487", "Wall Shelves"),
            (["kitchen pantry", "pantry cabinet", "freestanding pantry", "pantry storage", "storage cabinet", "kitchen hutch", "hutch cabinet", "microwave shelf"], "20487", "Cabinets & Cupboards"),
            (["display cabinet", "curio cabinet"], "20487", "Cabinets & Cupboards"),
            
            # ==================== LIGHTING (must precede "for kitchen island") ====================
            (["chandelier", "linear chandelier", "pendant light", "pendant fixture", "ceiling light fixture"], "117503", "Chandeliers & Ceiling Fixtures"),

            # ==================== DINING ROOM ====================
            # Bar stools first (higher specificity than "counter height" for dining)
            (["bar stool", "bar stools", "counter stool", "counter stools", "barstool", "stool cushion", "barstools"], "103431", "Bar Stools & Stools"),
            # More specific patterns first
            (["dining table set", "dining set", "piece dining set", "5-piece dining", "5 piece dining", "6-piece dining", "6 piece dining"], "107578", "Dining Sets"),
            (["farmhouse table", "farmhouse dining", "farm table"], "107578", "Dining Sets"),
            (["table and stool", "table with stool", "table set", "counter height"], "107578", "Dining Sets"),
            (["pub set", "bar set", "breakfast set", "nook set"], "107578", "Dining Sets"),
            (["dining table"], "38204", "Dining Tables"),
            (["dining set"], "107578", "Dining Sets"),
            (["dining chair", "counter chair"], "54235", "Chairs"),
            (["pub table", "bar table", "counter table"], "38204", "Tables"),
            (["kitchen island", "kitchen cart", "microwave cart", "baker rack"], "260157", "Kitchen Islands"),
            (["buffet", "sideboard", "credenza"], "183322", "Sideboards & Buffets"),
            (["china cabinet"], "38217", "China Cabinets"),
            (["hutch"], "20487", "Cabinets & Cupboards"),
            (["wine rack", "bottle holder", "stemware rack"], "20689", "Wine Racks & Bottle Holders"),
            (["pantry", "pantry cabinet"], "42428", "Pantry Cabinets"),
            
            # ==================== OFFICE ====================
            (["office chair", "desk chair", "executive chair", "ergonomic chair", "task chair"], "54235", "Office Chairs"),
            (["computer desk", "writing desk", "executive desk", "l-shaped desk", "corner desk", "standing desk"], "88057", "Desks & Tables"),
            (["desktop", "tabletop"], "88057", "Desks"),
            (["desk"], "88057", "Desks"),
            (["file cabinet", "filing cabinet"], "25306", "Filing Cabinets"),
            (["printer stand", "monitor stand"], "111508", "Printer Stands"),
            
            # ==================== BATHROOM ====================
            (["bathroom vanity", "sink vanity"], "32878", "Bathroom Vanities"),
            (["bathroom cabinet", "medicine cabinet", "linen cabinet"], "42428", "Bathroom Cabinets"),
            (["bathroom mirror"], "133696", "Bathroom Mirrors"),
            (["towel rack", "towel bar"], "42427", "Towel Racks"),
            (["shower bench", "bath stool"], "42429", "Shower Benches"),
            (["laundry hamper", "laundry basket"], "43517", "Laundry Carts & Hampers"),
            
            # ==================== OUTDOOR ====================
            (["patio furniture set", "patio set", "patio conversation", "outdoor conversation set", "outdoor furniture set", "outdoor sectional"], "139849", "Patio & Garden Furniture Sets"),
            (["patio dining table", "outdoor dining table", "bistro table", "garden table", "outdoor table", "patio table"], "112590", "Patio & Garden Tables"),
            (["fountain", "water feature", "waterfall fountain", "cascading water"], "20507", "Outdoor Fountains"),
            (["frog garden stool", "garden frog", "frog statue", "frog sitting on rock"], "29511", "Ornaments & Statues"),
            (["garden stool", "outdoor stool", "patio stool"], "79682", "Patio Chairs"),
            (["outdoor daybed", "patio daybed", "sunbed"], "138996", "Outdoor Daybeds"),
            (["camping tent", "camping tents", "inflatable tent", "inflatable tents", "inflatabletent", "glamping tent", "glamping tents", "blow up tent", "blow-up tent", "air tent", "suv tent"], "179010", "Tents"),
            (["egg chair", "egg swing chair", "hanging egg chair", "hanging swing chair", "hanging chair with stand", "wicker hanging swing chair", "patio hammock swing chair", "hanging basket chair"], "79682", "Patio Chairs"),
            (["outdoor chair set", "patio chair set", "armchair set", "rattan chair set", "outdoor armchair", "outdoor armchairs", "patio armchair", "patio armchairs", "armchairs set"], "79682", "Patio Chairs"),
            (["outdoor chaise", "patio chaise", "outdoor lounge chair", "outdoor lounge chairs", "patio lounge", "sun lounger"], "79684", "Loungers"),
            (["patio chat set", "patio conversation"], "139849", "Patio & Garden Furniture Sets"),
            (["patio set", "patio furniture", "outdoor sofa", "outdoor sectional"], "139849", "Patio & Garden Furniture Sets"),
            (["outdoor chair", "patio chair", "adirondack"], "79682", "Patio Chairs"),
            (["outdoor table", "patio table"], "112590", "Patio & Garden Tables"),
            (["garden bench", "park bench", "outdoor bench"], "79683", "Garden Benches"),
            (["porch swing bed", "patio swing bed", "garden swing bed"], "79694", "Porch Swings"),
            (["hall tree", "coat rack bench", "hall stand"], "22656", "Coat & Hat Racks"),
            (["storage bench", "entryway bench", "shoe bench"], "262980", "Benches"),
            (["porch swing"], "79694", "Porch Swings"),
            (["hammock"], "79693", "Hammocks"),
            (["shade sail", "sun shade sail", "sunshade sail"], "180997", "Shade Sails"),
            (["gazebo"], "180995", "Gazebos"),
            (["pergola", "canopy"], "180994", "Pergolas"),
            # Retired 42430 is not a current leaf. Bare "outdoor storage" is
            # intentionally absent so it falls through to the Taxonomy API.
            # 139956 Sheds is an alternate only; bin sheds use 161059.
            (["garbage bin shed", "trash can storage", "bin shed"], "161059", "Trash Can Storage"),
            (["deck box"], "184533", "Storage Deck Boxes"),
            (["patio umbrella", "umbrella base"], "180998", "Patio Umbrellas"),
            (["fire pit", "outdoor fireplace"], "85916", "Fire Pits"),
            # ==================== TOOLS & WORKSHOP ====================
            (["draw knife", "drawknife", "debarking tool", "log debarking"], "178973", "Cutting Tools"),
            (["pipe bender", "tube bender", "compact bender", "metal tubing bender", "rebar bender"], "303", "Other Hand Tools"),
            (["work stand", "folding work stand", "sawhorse", "saw horse"], "43593", "Jacks, Stands & Sawhorses"),
            (["urn planter", "pedestal planter", "flower pot planter", "planter statue"], "20518", "Baskets, Pots, Window Boxes & Saucers"),
            (["plant stand", "plant pedestal", "garden pedestal", "display pedestal", "statue pedestal", "roman column", "pillar"], "29514", "Plant Stands"),
            (["solar lantern planter", "solar puppy planter", "solar dog planter"], "29511", "Ornaments & Statues"),
            (["statue", "sculpture", "figurine", "ornament"], "29511", "Ornaments & Statues"),
            (["planter", "flower pot"], "20518", "Baskets, Pots, Window Boxes & Saucers"),
            (["greenhouse", "potting bench"], "139939", "Greenhouses"),
            (["raised bed", "garden bed"], "181017", "Raised Garden Beds"),
            (["fence panel", "garden fence", "privacy screen panel"], "139946", "Fence Panels"),
            # Kids / baby stroller wagons must win over garden utility wagons.
            (["wagon stroller", "stroller wagon", "kids wagon", "kid wagon", "baby stroller", "double stroller", "stroller for"], "66700", "Strollers"),
            (["dump cart", "garden cart", "utility wagon", "folding wagon", "collapsible wagon", "wheelbarrow", "tow behind"], "75671", "Wheelbarrows, Carts & Wagons"),
            # Bare "wagon" only when not a stroller context (checked earlier rules first).
            (["wagon"], "75671", "Wheelbarrows, Carts & Wagons"),

            # ==================== LIGHTING ====================
            (["floor lamp", "standing lamp", "crystal lamp"], "112581", "Lamps"),
            
            # ==================== POOL & WATER ====================
            (["pool cover", "pool fence", "pool reel"], "181068", "Pool Covers & Reels"),
            (["water slide", "bounce house", "inflatable water", "inflatable slide", "water park"], "145996", "Inflatable Bouncers"),
            (["inflatable bounce", "bouncy castle", "jumper house"], "145996", "Inflatable Bouncers"),
            (["hard cooler", "insulated cooler", "ice chest", "portable cooler", "cooler can", "cooler"], "79691", "Ice Chests & Coolers"),
            
            # ==================== SPORTS & FITNESS ====================
            (["stair stepper", "stepper machine", "spine twist stretcher", "twist stretcher", "waist trainer machine"], "28062", "Stair Machines & Steppers"),
            (["treadmill", "walking pad", "running machine"], "15280", "Treadmills"),
            (["exercise bike", "stationary bike", "spin bike"], "58102", "Exercise Bikes"),
            (["basketball arcade", "arcade basketball", "dual shot", "electronic scorer"], "36278", "Other Indoor Games"),
            (["trampoline"], "57275", "Trampolines"),
            (["sandbox", "sandpit", "sand box"], "145990", "Sandbox Toys and Sandboxes"),
            
            # ==================== STORAGE ====================
            (["storage cabinet", "utility cabinet", "garage cabinet"], "20487", "Cabinets & Cupboards"),
            (["hall tree"], "22656", "Coat & Hat Racks"),
            (["dining bench", "long bench", "upholstered bench", "mid century bench", "bench with", "end of bed", "footrest stool"], "262980", "Benches"),
            (["storage bench", "entryway bench", "shoe bench"], "262980", "Benches"),
            (["shoe rack", "shoe cabinet", "shoe bench", "shoe storage"], "38221", "Shoe Racks"),
            (["coat rack", "coat stand"], "22656", "Coat & Hat Racks"),
            (["umbrella stand"], "108044", "Umbrella Stands"),
            (["room divider", "partition", "screen"], "175764", "Room Dividers"),
            
            # ==================== TABLES (GENERAL) ====================
            (["camping kitchen", "camp kitchen", "camping cook station", "camping cooking station", "camping table"], "112590", "Patio & Garden Tables"),
            (["folding table", "card table", "utility table"], "98044", "Folding Tables"),
            (["spinner wheel luggage", "spinner luggage", "hard shell luggage", "luggage set", "carry on suitcase", "travel suitcase", "checked luggage", "travel luggage"], "16080", "Luggage"),
            
            # Catch-all for common terms
            (["table"], "38204", "Tables"),
            (["chair"], "54235", "Chairs"),
            (["cabinet"], "38221", "Cabinets & Cupboards"),
        ]

        if get_store_profile().is_motors:
            # Tree-100 leaf — keep out of the shared furniture map so Main/tree-0
            # stores never resolve garage slatwall to a Motors-only id.
            insert_at = next(i for i, row in enumerate(mappings) if "storage cabinet" in row[0])
            mappings.insert(
                insert_at,
                (
                    ["slatwall", "slat wall", "garage wall storage", "wall storage system", "pvc wall panel"],
                    "179446",
                    "Tool Storage Organizers",
                ),
            )
            # Tool / garage metal cabinets must not fall through to tree-0 20487.
            mappings.insert(
                insert_at,
                (
                    [
                        "tool storage cabinet",
                        "tool cabinet",
                        "tool chest",
                        "garage tool cabinet",
                        "metal tool storage",
                        "steel tool storage",
                    ],
                    "179444",
                    "Garage/Shop Tool Chests",
                ),
            )

        generic_mappings = mappings[-3:]
        specific_mappings = mappings[:-3]
        self._last_keyword_was_generic = False
        _crossbar_kws = {"cross bar", "cross bars", "crossbar"}
        _roof_ctx = re.compile(
            r"\b(?:roofs?|rooftops?|cargo\s+baskets?|cargo\s+carriers?|truck\s+beds?|roof\s+racks?)\b",
            re.IGNORECASE,
        )
        _jack_ctx = re.compile(
            r"\b(?:floor\s+jacks?|cross\s+beams?|engine\s+hoists?|shop\s+cranes?|(?:for|under)\s+jacks?)\b",
            re.IGNORECASE,
        )
        _specific_head = re.compile(
            r"\b(?:tool\s+chests?|tool\s+box(?:es)?|tool\s+carts?|tool\s+storages?|"
            r"tool\s+cabinets?|dog\s+crates?|dog\s+kennels?|pet\s+cages?|dog\s+cages?)\b",
            re.IGNORECASE,
        )

        def _keyword_in_text(text: str, keyword: str) -> bool:
            keyword = (keyword or "").strip().lower()
            if not keyword or not text:
                return False
            return re.search(rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])", text) is not None

        def _keyword_allowed(text: str, keyword: str) -> bool:
            keyword = (keyword or "").strip().lower()
            if keyword == "tabletop" and not _tabletop_signals_desk(text):
                return False
            if keyword in _crossbar_kws:
                if _jack_ctx.search(text or ""):
                    return False
                if not _roof_ctx.search(text or ""):
                    return False
            return _keyword_in_text(text, keyword)

        # The camping-kitchen leaf has no exclude list of its own. "Camping Cook
        # Station with Griddle Plate" contains the phrase and must keep the
        # upstream hint. Gate on the title only — a description must not exclude.
        title_is_camping_kitchen = is_camping_kitchen_title(title_lower)

        def match(text: str, rules, *, generic: bool = False) -> Tuple[Optional[str], Optional[str]]:
            if generic and _specific_head.search(text or ""):
                return None, None
            for keywords, cat_id, cat_name in rules:
                if any(_keyword_allowed(text, kw) for kw in keywords):
                    if "camping kitchen" in keywords and not title_is_camping_kitchen:
                        continue
                    return cat_id, cat_name
            return None, None

        for text, rules, generic in (
            (title_lower, specific_mappings, False),
            (title_lower, generic_mappings, True),
            (f"{title_lower} {desc_lower}".strip(), specific_mappings, False),
        ):
            cat_id, cat_name = match(text, rules, generic=generic)
            if cat_id:
                self._last_keyword_was_generic = generic
                return cat_id, cat_name

        # Default to generic Home & Garden. Not a catch-all noun hit.
        self._last_keyword_was_generic = False
        return "38208", "Furniture"
    
    def _get_category_aspects(self, category_id: str) -> Tuple[List[Dict], List[Dict]]:
        """
        Get required and recommended aspects for a category
        Uses eBay Taxonomy API (Commerce)
        """
        if category_id in self._aspects_cache:
            cached = self._aspects_cache[category_id]
            required = [a for a in cached if a.get("required")]
            recommended = [a for a in cached if not a.get("required")]
            return required, recommended
        
        # Taxonomy is public catalog data: prefer the APPLICATION token. Sub-account
        # tokens carry only sell.* scopes (the keyset does not grant
        # commerce.taxonomy in the user-consent flow), so a user token returns 403
        # here and every aspect lookup silently degrades.
        token = None
        try:
            token = self.oauth.get_application_token()
        except Exception as app_err:
            logging.warning(f"[WARN] App token for aspects failed, trying user token: {app_err}")
            try:
                token = self.oauth.get_valid_token()
            except Exception as e:
                logging.warning(f"[WARN] Failed to get token for aspects: {e}")
                return [], []

        profile = get_store_profile()
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "X-EBAY-C-MARKETPLACE-ID": profile.ebay_marketplace_id,
        }

        # Auto parts live in the Motors tree (100); furniture/EBAY_US and
        # AquaRides kitchen/general leaves live in tree 0.
        from src.services.vehicle_compatibility import TREE0_FORCE_INVENTORY_CATEGORIES

        tree_id = (
            "0"
            if str(category_id or "").strip() in TREE0_FORCE_INVENTORY_CATEGORIES
            else profile.category_tree_id
        )
        url = f"{self.base_url}/commerce/taxonomy/v1/category_tree/{tree_id}/get_item_aspects_for_category"
        params = {"category_id": category_id}
        
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=30)
            
            if resp.status_code != 200:
                logging.warning(f"[WARN] Aspects API failed: {resp.status_code}")
                return self._fallback_aspects(category_id)
            
            data = resp.json()
            aspects = data.get("aspects", [])
            
            # Parse aspects
            parsed = []
            for a in aspects:
                name = a.get("localizedAspectName", "")
                constraint = a.get("aspectConstraint", {})
                values = a.get("aspectValues", [])
                allowed_values = [
                    v.get("localizedValue")
                    for v in values
                    if str(v.get("localizedValue") or "").strip()
                ] if values else []

                parsed.append({
                    "name": name,
                    "required": constraint.get("aspectRequired", False),
                    "mode": constraint.get("aspectMode", "FREE_TEXT"),
                    # FULL allowed list — Material SELECTION_ONLY decisions must
                    # not silently miss a value past the old [:50] cap.
                    "allowed_values": allowed_values,
                    "cardinality": constraint.get(
                        "itemToAspectCardinality",
                        "SINGLE",
                    ),
                    "data_type": constraint.get("aspectDataType", "STRING")
                })
            
            # Cache it
            self._aspects_cache[category_id] = parsed
            
            required = [a for a in parsed if a.get("required")]
            recommended = [a for a in parsed if not a.get("required")]
            
            logging.info(f"[OK] Found {len(required)} required, {len(recommended)} recommended aspects")
            
            return required, recommended
            
        except Exception as e:
            logging.warning(f"[WARN] Failed to get aspects: {e}")
            return self._fallback_aspects(category_id)
    
    def _fallback_aspects(self, category_id: str) -> Tuple[List[Dict], List[Dict]]:
        """Fallback required aspects for common categories"""
        fallbacks = {
            # Sofas require Upholstery Fabric
            "38208": [
                {"name": "Upholstery Fabric", "required": True, "allowed_values": 
                 ["Velvet", "Linen", "Corduroy", "Leather", "Faux Leather", "Polyester", "Cotton", "Microfiber"]},
                {"name": "Brand", "required": True, "allowed_values": []},
                {"name": "Type", "required": False, "allowed_values": ["Sofa", "Sectional", "Loveseat"]},
            ],
            # Beds require Compatible Mattress Size
            "131604": [
                {"name": "Compatible Mattress Size", "required": True, "allowed_values": 
                 ["Twin", "Twin XL", "Full", "Queen", "King", "California King"]},
                {"name": "Size", "required": False, "allowed_values": 
                 ["Twin", "Twin XL", "Full", "Queen", "King", "California King"]},
                {"name": "Brand", "required": True, "allowed_values": []},
            ],
            # Dog crates - typical aspects
            "121851": [
                {"name": "Brand", "required": True, "allowed_values": []},
                {"name": "Type", "required": False, "allowed_values": ["Cage", "Crate", "Kennel"]},
                {"name": "Size", "required": False, "allowed_values": ["Small", "Medium", "Large", "XL", "XXL"]},
            ],
        }
        
        required = []
        recommended = []
        
        for aspect in fallbacks.get(category_id, []):
            if aspect.get("required"):
                required.append(aspect)
            else:
                recommended.append(aspect)
        
        return required, recommended

    # Collectibles aspects are never invented. The allowlist is empty on
    # purpose: detectors may fill a value, allowed_values[0] may not.
    _COLLECTIBLE_ASPECT_NAMES = {
        "certification",
        "grade",
        "quality",
        "professional grader",
        "certification number",
        "era",
        "vintage",
    }
    _STAMP_FABRICATIONS = {"apex", "gem", "mint hinged"}
    _FAMILY_ASPECT_DEFAULTS: Dict[str, Dict[str, str]] = {}

    def _aspect_family(self, category_id: str, category_name: str) -> str:
        cid = str(category_id or "").strip()
        name = (category_name or "").lower()
        if cid in {"3489", "975"} or "collectible" in name or "stamp" in name:
            return "collectibles"
        try:
            path = self.get_category_path(cid, category_name or "")
        except Exception:
            path = ""
        plow = (path or "").lower()
        if plow.startswith("collectibles") or plow.startswith("stamps") or plow.startswith("antiques"):
            return "collectibles"
        if "stamps" in plow:
            return "collectibles"
        return ""

    def _complete_aspects(
        self,
        existing: Dict[str, List[str]],
        required: List[Dict],
        recommended: List[Dict],
        title: str,
        category_name: str,
        category_id: str = None,
    ) -> Dict[str, List[str]]:
        """Complete missing aspects from source data. Never invent a value."""
        completed = dict(existing)
        title_lower = (title or "").lower()

        for aspect in required:
            name = aspect.get("name", "")
            is_measurement_aspect = name in {"Item Length", "Item Width", "Item Height", "Item Weight"}
            if name in completed and completed[name]:
                continue
            value = self._detect_aspect_value(name, aspect, existing, title_lower, category_name)
            if value:
                if str(value).strip().lower() in self._STAMP_FABRICATIONS:
                    continue
                if (
                    str(name).strip().lower() in self._COLLECTIBLE_ASPECT_NAMES
                    and self._aspect_family(category_id, category_name) != "collectibles"
                ):
                    continue
                completed[name] = [value] if isinstance(value, str) else value
                logging.info(f"[AUTO] Added required aspect: {name} = {value}")
            else:
                if is_measurement_aspect:
                    continue
                family = self._aspect_family(category_id, category_name)
                if str(name).strip().lower() in self._COLLECTIBLE_ASPECT_NAMES and family != "collectibles":
                    continue
                allowed_default = (self._FAMILY_ASPECT_DEFAULTS.get(family) or {}).get(name)
                if not allowed_default:
                    continue
                if str(allowed_default).strip().lower() in self._STAMP_FABRICATIONS:
                    continue
                completed[name] = [allowed_default]
                logging.info(f"[FAMILY] Added family default for {name}: {allowed_default}")

        return completed
    
    def _detect_aspect_value(
        self, 
        aspect_name: str, 
        aspect: Dict, 
        existing: Dict, 
        title_lower: str,
        category_name: str
    ) -> Optional[str]:
        """Smart detection of aspect values"""
        
        # Map aspect name to detection logic
        detectors = {
            "Upholstery Fabric": self._detect_fabric,
            "Compatible Mattress Size": self._detect_size,
            "Size": self._detect_size,
            "Brand": self._detect_brand,
            "Color": self._detect_color,
            "Material": self._detect_material,
        }
        
        # Check if we have a detector for this aspect
        if aspect_name in detectors:
            return detectors[aspect_name](existing, title_lower, aspect.get("allowed_values", []))
        
        return None
    
    def _detect_fabric(self, existing: Dict, title: str, allowed: List[str]) -> Optional[str]:
        """Detect upholstery fabric from Material or title"""
        # Check existing Material aspect
        material = existing.get("Material", [""])[0].lower() if existing.get("Material") else ""
        
        fabric_map = {
            "velvet": "Velvet",
            "linen": "Linen",
            "corduroy": "Corduroy",
            "leather": "Leather",
            "faux leather": "Faux Leather",
            "pu leather": "Faux Leather",
            "microsuede": "Microfiber",
            "microfiber": "Microfiber",
            "chenille": "Chenille",
            "plush fabric": "Plush Fabric",
            "plush": "Plush Fabric",
            "cotton": "Cotton",
            "polyester": "Polyester",
            # Bare "fabric" / foam fill is not a specific fiber — do not invent
            # Microfiber/Polyester (FactSheet semantic_material CRITICAL).
            "fabric": "Fabric",
        }

        # Check material first (prefer longer keys via sorted order)
        for key, val in sorted(fabric_map.items(), key=lambda kv: -len(kv[0])):
            if key in material:
                return val

        # Check title
        for key, val in sorted(fabric_map.items(), key=lambda kv: -len(kv[0])):
            if key in title:
                return val

        # Generic Fabric is safer than inventing a fiber name absent from source.
        return "Fabric"
    
    def _detect_size(self, existing: Dict, title: str, allowed: List[str]) -> Optional[str]:
        """Detect bed/mattress size"""
        # Check existing Size aspect
        size = existing.get("Size", [""])[0].lower() if existing.get("Size") else ""
        
        size_map = {
            "twin xl": "Twin XL",
            "twin": "Twin",
            "full": "Full",
            "queen": "Queen",
            "king": "King",
            "california king": "California King",
            "cal king": "California King",
        }
        
        # Check existing size
        for key, val in size_map.items():
            if key in size:
                return val
        
        # Check title
        for key, val in size_map.items():
            if key in title:
                return val
        
        # Default for kids beds
        if "kid" in title or "child" in title or "race car" in title:
            return "Twin"
        
        return "Queen"  # Default
    
    def _detect_brand(self, existing: Dict, title: str, allowed: List[str]) -> Optional[str]:
        """Detect or create brand"""
        if existing.get("Brand"):
            return existing["Brand"][0]
        
        return "Unbranded"
    
    def _detect_color(self, existing: Dict, title: str, allowed: List[str]) -> Optional[str]:
        """Detect color from title or existing"""
        if existing.get("Color"):
            return existing["Color"][0]
        
        colors = ["red", "blue", "green", "black", "white", "gray", "grey", 
                  "brown", "beige", "yellow", "orange", "purple", "pink"]
        
        for color in colors:
            if color in title:
                return color.capitalize()
        
        return None
    
    def _detect_material(self, existing: Dict, title: str, allowed: List[str]) -> Optional[str]:
        """Detect material"""
        if existing.get("Material"):
            return existing["Material"][0]
        
        materials = {
            "wood": "Wood",
            "metal": "Metal",
            "plastic": "Plastic",
            "fabric": "Fabric",
            "leather": "Leather",
            "plywood": "Plywood",
            "mdf": "MDF",
            "steel": "Steel",
            "aluminum": "Aluminum",
        }
        
        for key, val in materials.items():
            if key in title:
                return val
        
        return None


# Convenience function
def create_category_matcher(environment: str = "PRODUCTION") -> EbayCategoryMatcher:
    """Create a category matcher instance"""
    oauth = EbayOAuthService(environment)
    return EbayCategoryMatcher(oauth)


if __name__ == "__main__":
    # Test the matcher
    logging.basicConfig(level=logging.INFO)
    
    matcher = create_category_matcher("PRODUCTION")
    
    test_products = [
        ("Modern Velvet Sofa 3 Seater Living Room Furniture", {"Material": ["Velvet"]}),
        ("Twin Size Race Car Bed for Kids - Red", {"Color": ["Red"]}),
        ("Large Dog Crate Heavy Duty Metal Kennel", {"Material": ["Metal"]}),
    ]
    
    for title, aspects in test_products:
        print(f"\n{'='*60}")
        print(f"Title: {title}")
        print(f"Existing: {aspects}")
        
        cat_id, cat_name, completed = matcher.get_category_and_aspects(title, aspects)
        
        print(f"Category: {cat_id} ({cat_name})")
        print(f"Completed Aspects: {list(completed.keys())}")
        
        # Show new aspects
        new_aspects = {k: v for k, v in completed.items() if k not in aspects}
        if new_aspects:
            print(f"Auto-added: {new_aspects}")
