#!/usr/bin/env python3
"""
Robust Batch Publisher — Publish all READY products to eBay

Features:
  1. Dajian API dimension enrichment (auto-fetch missing L/W/H/Weight)
  2. Terapeak market-aware smart pricing
  3. Image upload via eBay Media API (permanent EPS hosting)
  4. Auto category matching + required aspect completion
  5. Price validation against cost + margin
  6. Robust error handling with retries & auto-fix
  7. Detailed logging

Usage:
  python batch_publish.py                  # Publish all READY
  python batch_publish.py --dry-run        # Preview without publishing
  python batch_publish.py --sku LP000138AAE  # Publish single SKU
  python batch_publish.py --enrich-only    # Only enrich dimensions + pricing, no publish
"""
import os
import sys
import json
import re
import time
import argparse
import sqlite3
import logging
import traceback
import requests
from pathlib import Path
from datetime import datetime, timezone

PROJECT_ROOT = Path(__file__).parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")

from sqlalchemy.orm.attributes import flag_modified
from src.utils.html_truncator import smart_truncate_html
from src.utils.title_sanitizer import (
    normalize_listing_title_for_ebay,
    strip_supplier_brand_prefix,
)
from src.utils.publish_validation import (
    MEASUREMENT_ASPECT_KEYS,
    REQUIRED_MEASUREMENT_ASPECT_KEYS,
    category_validation_errors as _category_validation_errors,
    first_aspect_text as _first_aspect_text,
    measurement_issue as _measurement_issue,
    measurement_validation_errors as _measurement_validation_errors,
)
from src.utils.listing_quality_gate import (
    enforce_store_brand_aspect,
    normalize_generated_listing as _normalize_generated_listing,
    quality_gate_expected_aspects,
)
from src.services.listing_qc import run_listing_qc
from src.utils.publish_autofix import (
    is_invalid_category_error,
    sanitize_placeholder_aspects,
    sanitize_single_value_aspects,
    try_fix_publish_error,
)
from src.utils.publish_aspect_completion import complete_publish_aspects
from src.utils.publish_source_aspect_guard import (
    build_giga_source_text,
    guard_unsourced_aspects,
    merge_aspects_for_draft_persist,
    restore_sourced_aspects,
)
from src.utils.approved_category import (
    blocks_automated_category_change,
    evaluate_approved_category,
    is_category_approved,
    is_valid_category_id,
    locked_category_write_error,
    mark_category_approved,
    should_auto_remap_invalid_category,
)
from src.utils.publish_fee_preview import evaluate_insertion_fee_preview
from src.utils.zero_fee_gate import (
    ZeroFeeGateBlocked,
    assert_zero_fee_before_live,
    preview_inventory_listing_fees,
    wrapper_reason,
)
from src.utils.category_decision import TREE_KNOWN_PUBLISHABLE_LEAVES
from src.services.taxonomy_constants import INVALID_CATEGORY_REMAP, PROTECTED_STORED_CATEGORY_IDS
from src.utils.dimension_helpers import (
    extract_all_dimensions, find_dimension,
    build_package_weight_and_size, extract_product_weight_from_text,
    extract_dajian_measurements,
    replace_description_weight_placeholder_with_package_weight,
)
from src.utils.ebay_quantity import resolve_publish_quantity
from src.services.ebay_publisher import EbayPublisher
from src.services.pricing_engine import PricingEngine
from src.services.vehicle_compatibility import (
    EBAY_MOTORS_CATEGORIES,
    MOTORS_TOOL_UNIVERSAL_CATEGORIES,
    TREE0_FORCE_INVENTORY_CATEGORIES,
    analyze_ebay_motors_compatibility,
    apply_compatibility_aspects,
    serialize_compatibility_analysis,
    uses_motors_trading_channel,
)
from src.services.listing_publish_readback import (
    build_publish_readback_expectation,
    verify_publish_readback,
)
from src.clients.real_ebay_client import PRODUCT_IDENTIFIER_UNAVAILABLE_TEXT
from src.clients.ebay_media_images import MediaApiScopeError, MediaImageUploadError
# ─── Logging ───────────────────────────────────────────────────
LOG_DIR = PROJECT_ROOT / "logs"
LOG_DIR.mkdir(exist_ok=True)
LOG_FILE = LOG_DIR / f"batch_publish_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE, encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# ─── Constants ─────────────────────────────────────────────────
from src.utils.store_profile import get_store_profile

BRAND_NAME = get_store_profile().brand_name
MAX_RETRIES = 3
PUBLISH_DELAY_SECS = 2.0    # delay between products


def _publish_image_limit(sku: str) -> int:
    """Return an explicit per-run image cap, bounded by eBay's 24-image limit."""
    raw = os.getenv(f"PUBLISH_IMAGE_LIMIT_{sku}") or os.getenv("PUBLISH_IMAGE_LIMIT")
    if raw is None:
        return 24
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 24
    return value if 1 <= value <= 24 else 24

_CATEGORY_VALIDITY_CACHE = {}
KNOWN_PUBLISHABLE_CATEGORY_IDS = {
    "38217",  # China Cabinets
    "79694",  # Porch Swings
    "262980", # Benches
    "20488",  # TV Stands
    "63108",  # Chicken Coops
    "88057",  # Desks & Tables
    "175758", # Beds & Bed Frames
    "179446", # Tool Storage Organizers (Motors tree-100)
    "179444", # Garage/Shop Tool Chests (Motors tree-100)
    "63700",  # Other Shop Equipment (Motors tree-100)
    "173950", # Air Compressors (Motors tree-100)
    "34999",  # Other Automotive Air Tools (Motors tree-100)
    *TREE0_FORCE_INVENTORY_CATEGORIES,
    *TREE_KNOWN_PUBLISHABLE_LEAVES,
}
# ═══════════════════════════════════════════════════════════════
# Data Layer
# ═══════════════════════════════════════════════════════════════

def _normalize_sku_filters(sku_filters) -> list[str]:
    out = []
    seen = set()
    for raw in sku_filters or []:
        sku = str(raw or '').strip()
        if not sku or sku in seen:
            continue
        seen.add(sku)
        out.append(sku)
    return out


def get_ready_products(sku_filter: str = None, sku_filters=None) -> list:
    """Load all READY products from SQLite."""
    conn = sqlite3.connect(str(PROJECT_ROOT / "ebay_collection.db"), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.row_factory = sqlite3.Row
    sku_list = _normalize_sku_filters(sku_filters)

    if sku_filter and sku_list:
        conn.close()
        raise ValueError("Use either sku_filter or sku_filters, not both")

    if sku_list:
        placeholders = ",".join("?" for _ in sku_list)
        rows = conn.execute(
            "SELECT * FROM collected_products "
            "WHERE status IN ('READY','READY_TO_PUBLISH') "
            f"AND sku IN ({placeholders})",
            sku_list,
        ).fetchall()
    elif sku_filter:
        rows = conn.execute(
            "SELECT * FROM collected_products WHERE status IN ('READY','READY_TO_PUBLISH') AND sku=?",
            (sku_filter,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM collected_products WHERE status IN ('READY','READY_TO_PUBLISH') ORDER BY sku"
        ).fetchall()

    products_by_sku = {}
    products = []
    for r in rows:
        d = dict(r)
        for field in ('optimization', 'cost_breakdown', 'images', 'videos', 'specs', 'attributes', 'logs'):
            if d.get(field):
                try:
                    d[field] = json.loads(d[field])
                except Exception:
                    pass
        if sku_list:
            products_by_sku[d.get('sku')] = d
        else:
            products.append(d)

    if sku_list:
        products = [products_by_sku[sku] for sku in sku_list if sku in products_by_sku]

    conn.close()
    return products


def update_product_status(sku: str, listing_id: str, offer_id: str = None,
                          category_id: str = None, extra_logs: list = None):
    """Mark product as PUBLISHED in the database."""
    from src.db.collection_db import SessionLocal
    from src.db.collection_models import CollectedProduct

    db = SessionLocal()
    try:
        product = db.query(CollectedProduct).filter_by(sku=sku).first()
        if not product:
            return
        product.status = "PUBLISHED"
        product.listing_id = listing_id
        product.published_at = datetime.now(timezone.utc)
        log_entries = product.logs or []
        log_entries.append(f"Published at {datetime.now(timezone.utc).isoformat()}")
        log_entries.append(f"Listing: {listing_id}, Offer: {offer_id}, Cat: {category_id}")
        if extra_logs:
            log_entries.extend(extra_logs)
        product.logs = log_entries
        flag_modified(product, 'logs')
        db.commit()
    finally:
        db.close()


def is_tree_unavailable_hold(result):
    """True when a publish result should abort the rest of the batch."""
    if not isinstance(result, dict):
        return False
    return result.get("action") == "hold_tree_unavailable"


def is_media_scope_abort(result):
    """True when a Media API scope failure should abort the rest of the batch."""
    if not isinstance(result, dict):
        return False
    return result.get("action") == "abort_media_scope"


def record_error(sku: str, error_msg: str):
    """Append error to product logs without changing status."""
    from src.db.collection_db import SessionLocal
    from src.db.collection_models import CollectedProduct

    db = SessionLocal()
    try:
        product = db.query(CollectedProduct).filter_by(sku=sku).first()
        if not product:
            return
        log_entries = product.logs or []
        log_entries.append(f"[ERROR {datetime.now(timezone.utc).isoformat()}] {error_msg[:300]}")
        product.logs = log_entries
        flag_modified(product, 'logs')
        db.commit()
    finally:
        db.close()


def _persist_prepared_listing(
    sku: str,
    category_id: str,
    category_name: str,
    title: str,
    description: str,
    aspects: dict,
    compatibility=None,
):
    """Persist prepared title/description/category/aspects into the local optimization record."""
    from src.db.collection_db import SessionLocal
    from src.db.collection_models import CollectedProduct

    db = SessionLocal()
    try:
        product = db.query(CollectedProduct).filter_by(sku=sku).first()
        if not product:
            return

        optimization = dict(product.optimization or {})
        optimization["categoryId"] = category_id
        if category_name:
            optimization["categoryName"] = category_name
        optimization["title"] = title
        optimization["description"] = description
        optimization["aspects"] = aspects
        if compatibility is not None:
            new_mc = serialize_compatibility_analysis(compatibility)
            prior_cp = (optimization.get("motorsCompatibility") or {}).get("compatibleProducts") or []
            new_cp = (new_mc or {}).get("compatibleProducts") or []
            # Never overwrite authoritative structured fitment (77 Year/Make/Model
            # from GIGA) with a poorer text re-derivation (0). This runs on BOTH
            # dry-run and live, so a clobber here silently poisons the next publish.
            if len(new_cp) >= len(prior_cp):
                optimization["motorsCompatibility"] = new_mc
        product.optimization = optimization
        flag_modified(product, "optimization")

        log_entries = product.logs or []
        if compatibility is not None:
            compat_summary = f"[COMPAT {datetime.now(timezone.utc).isoformat()}] {compatibility.summary}"
            if compat_summary not in log_entries:
                log_entries.append(compat_summary)
            for issue in compatibility.issues:
                msg = f"[COMPAT-WARN {datetime.now(timezone.utc).isoformat()}] {issue}"
                if msg not in log_entries:
                    log_entries.append(msg)
        product.logs = log_entries
        flag_modified(product, "logs")
        db.commit()
    except Exception as e:
        logger.warning(f"  [{sku}] Failed to persist prepared listing metadata: {e}")
        db.rollback()
    finally:
        db.close()


def _sync_motors_compatibility(ebay_client, sku: str, compatibility) -> None:
    """Apply or clear eBay Motors compatibility for the inventory item."""
    if compatibility.mode == "not_applicable":
        return

    if compatibility.compatible_products:
        ebay_client.create_or_replace_product_compatibility(sku, compatibility.compatible_products)
        return

    ebay_client.delete_product_compatibility(sku)


def _target_marketplace(category_id: str):
    """Return the correct marketplace for the target category."""
    return "EBAY_MOTORS" if category_id in EBAY_MOTORS_CATEGORIES else None


def _is_invalid_category_error(error_msg: str) -> bool:
    """Match eBay category validation errors robustly."""
    return is_invalid_category_error(error_msg)


MOTORS_INVALID_NORMALIZE_LEAVES = frozenset({"262980", "38208", "38204", "107578", "20456"})
MOTORS_FALLBACK_CATEGORY_ID = "63700"


def apply_motors_tool_category_restore(
    stored_cat,
    category_id,
    title="",
    listing_status="READY",
    *,
    is_motors=False,
):
    """Gate the Aqua-only Motors 63700 fallback.

    Unapproved remap keeps stored (report-only). Empty/implausible stored holds.
    """
    from src.utils.category_decision import gate_publish_category_choice

    current = str(category_id or "").strip()
    stored = str(stored_cat or "").strip()
    if not is_motors or current in TREE0_FORCE_INVENTORY_CATEGORIES:
        return current, "keep", ""
    restore_cat = ""
    restore_name = ""
    if stored in MOTORS_TOOL_UNIVERSAL_CATEGORIES and current != stored:
        restore_cat, restore_name = stored, ""
    elif current in MOTORS_INVALID_NORMALIZE_LEAVES:
        restore_cat = stored if stored in MOTORS_TOOL_UNIVERSAL_CATEGORIES else MOTORS_FALLBACK_CATEGORY_ID
        restore_name = "Other Shop Equipment" if restore_cat == MOTORS_FALLBACK_CATEGORY_ID else ""
    if not restore_cat or restore_cat == current:
        return current, "keep", ""
    gated, action, hold_err = gate_publish_category_choice(
        stored,
        restore_cat,
        title,
        listing_status,
        reason="motors_63700_fallback",
    )
    if hold_err:
        return None, action, hold_err
    return gated or stored or current, action, restore_name


def _leaf_flag_from_taxonomy_response(resp):
    """True/False on HTTP 200, or None when the response is not definitive."""
    if getattr(resp, "status_code", None) != 200:
        return None
    node = (resp.json() or {}).get("categorySubtreeNode", {}) or {}
    return bool(node.get("leafCategoryTreeNode"))


def _is_sellable_leaf_category(oauth, category_id: str):
    """Return True/False for a definitive leaf answer, or None when unknown.

    A non-200 response or an exception is a transient miss. It is not cached
    and it is not a not-sellable hold. Only a 200 that says the node is or is
    not a leaf is cached.
    """
    cid = str(category_id or "").strip()
    if not cid:
        return False
    if cid in KNOWN_PUBLISHABLE_CATEGORY_IDS:
        _CATEGORY_VALIDITY_CACHE[cid] = True
        return True
    if cid in _CATEGORY_VALIDITY_CACHE:
        return _CATEGORY_VALIDITY_CACHE[cid]

    try:
        token = oauth.get_application_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        # Kitchen / tree-0 general goods validate on tree 0. Motors P&A / shop
        # tools validate on this instance's Motors tree (usually 100).
        tree_id = (
            "0"
            if cid in TREE0_FORCE_INVENTORY_CATEGORIES
            else get_store_profile().category_tree_id
        )
        resp = requests.get(
            f"{oauth.api_base}/commerce/taxonomy/v1/category_tree/"
            f"{tree_id}/get_category_subtree",
            headers=headers,
            params={"category_id": cid},
            timeout=30,
        )
        primary = _leaf_flag_from_taxonomy_response(resp)
        if primary is True:
            _CATEGORY_VALIDITY_CACHE[cid] = True
            return True
        # Fall back: Motors-primary store may still carry a tree-0 leaf that
        # isn't in the force-inventory set yet.
        fallback = None
        if tree_id != "0":
            resp0 = requests.get(
                f"{oauth.api_base}/commerce/taxonomy/v1/category_tree/0/get_category_subtree",
                headers=headers,
                params={"category_id": cid},
                timeout=30,
            )
            fallback = _leaf_flag_from_taxonomy_response(resp0)
            if fallback is True:
                _CATEGORY_VALIDITY_CACHE[cid] = True
                return True
        definitive_false = primary is False and (tree_id == "0" or fallback is False)
        if definitive_false:
            _CATEGORY_VALIDITY_CACHE[cid] = False
            return False
        return None
    except Exception:
        return None


def _publish_sellable_verdict(sellable_check, cid):
    """True, False, or None (unknown). Unknown must not become a hold."""
    if not callable(sellable_check) or not cid:
        return True
    try:
        result = sellable_check(cid)
    except Exception:
        return None
    if result is None:
        return None
    return bool(result)


def _resolve_publish_store_kind(store_kind):
    """Explicit argument wins. A profile with no store_kind and is_motors is auto."""
    if str(store_kind or "").strip():
        return str(store_kind).strip().lower()
    from src.utils.store_profile import get_store_profile

    profile = get_store_profile()
    if hasattr(profile, "store_kind"):
        kind = str(getattr(profile, "store_kind") or "").strip().lower()
        return kind or "furniture"
    if getattr(profile, "is_motors", False):
        return "auto"
    return "furniture"


def _aspects_for_final_leaf(
    category_matcher,
    leaf,
    existing_aspects,
    completed_aspects,
    matcher_leaf,
    title_context,
    selected_name,
):
    """Aspects for the leaf that will publish. Recompute when it is not the matcher leaf."""
    existing_aspects = dict(existing_aspects or {})
    if not leaf:
        return existing_aspects
    if matcher_leaf and str(leaf) == str(matcher_leaf):
        return dict(completed_aspects or existing_aspects)
    if category_matcher is None or not hasattr(category_matcher, "_complete_aspects"):
        return existing_aspects
    required, recommended = [], []
    if hasattr(category_matcher, "_get_category_aspects"):
        required, recommended = category_matcher._get_category_aspects(leaf)
    try:
        return category_matcher._complete_aspects(
            existing_aspects,
            required,
            recommended,
            title_context,
            selected_name or "",
            category_id=str(leaf),
        )
    except TypeError:
        return category_matcher._complete_aspects(
            existing_aspects,
            required,
            recommended,
            title_context,
            selected_name or "",
        )


def select_batch_publish_category(
    *,
    stored_cat,
    stored_cat_name=None,
    title="",
    description="",
    existing_aspects=None,
    opt=None,
    listing_status="READY",
    category_matcher=None,
    preserve_approved_category=False,
    sellable_check=None,
    store_kind=None,
    attributes=None,
    tools_route_to_auto=None,
    index=None,
):
    """Pick a publish category, then run the shared write gate.

    Remap, canonicalize, matcher, and empty-fill all go through
    ``apply_category_write_gate``. Unapproved changes keep the original
    stored id (report-only). Empty stored holds. Implausible stored on
    READY/PENDING holds.
    """
    from src.utils.category_decision import (
        apply_category_write_gate,
        category_gate_report_flags,
        conflicting_category_keys,
        unpublished_listing_status,
    )

    original_stored = str(stored_cat or "").strip() or None
    original_name = stored_cat_name
    report_flags = category_gate_report_flags(original_stored, optimization=opt)
    title_context = title or ""
    existing_aspects = dict(existing_aspects or {})
    opt = opt or {}
    candidate = original_stored
    candidate_name = original_name
    completed_aspects = existing_aspects
    locked = blocks_automated_category_change(opt)
    if locked:
        preserve_approved_category = True
        if not is_valid_category_id(original_stored):
            return {
                "category_id": None,
                "category_name": None,
                "aspects": completed_aspects,
                "action": "hold_empty",
                "original_stored": original_stored,
                "held": True,
                "selected": None,
                "flags": report_flags,
                "reasons": ["hold_empty"],
                "suggestion": None,
            }

    if original_stored in INVALID_CATEGORY_REMAP and not preserve_approved_category:
        candidate = INVALID_CATEGORY_REMAP[original_stored]
        logger.warning(f"  [CAT] Remapping legacy invalid stored category {original_stored} -> {candidate}")
    if candidate and not preserve_approved_category and category_matcher is not None:
        canonical_cat, canonical_name = category_matcher.canonicalize_category(
            title_context,
            candidate,
            candidate_name,
            description,
        )
        if canonical_cat != candidate:
            logger.warning(f"  [CAT] Canonicalizing stored category {candidate} -> {canonical_cat}")
        candidate, candidate_name = canonical_cat, canonical_name
    if (
        candidate
        and not preserve_approved_category
        and _publish_sellable_verdict(sellable_check, candidate) is False
    ):
        logger.warning(f"  [CAT] Stored category {candidate} is not a sellable leaf in EBAY_US; ignoring stored category")
        candidate = None
        candidate_name = None

    api_cat_id = None
    api_cat_name = None
    matcher_leaf = None
    if category_matcher is not None:
        api_cat_id, api_cat_name, completed_aspects = category_matcher.get_category_and_aspects(
            title_context, existing_aspects, description
        )
        if api_cat_id:
            api_cat_id = str(api_cat_id).strip()
        matcher_leaf = api_cat_id
        if api_cat_id:
            if api_cat_id in INVALID_CATEGORY_REMAP:
                remapped = INVALID_CATEGORY_REMAP[api_cat_id]
                logger.warning(f"  [CAT] Remapping legacy invalid auto category {api_cat_id} -> {remapped}")
                api_cat_id = remapped
            api_cat_id, api_cat_name = category_matcher.canonicalize_category(
                title_context,
                api_cat_id,
                api_cat_name,
                description,
            )
            if _publish_sellable_verdict(sellable_check, api_cat_id) is False:
                logger.warning(f"  [CAT] Auto category {api_cat_id} is not a sellable leaf in EBAY_US; ignoring auto category")
                api_cat_id, api_cat_name = None, None

    protected_stored_categories = PROTECTED_STORED_CATEGORY_IDS
    stored_plausible = bool(
        candidate and (
            preserve_approved_category
            or candidate in protected_stored_categories
            or (
                category_matcher is not None
                and category_matcher.is_category_plausible_for_text(
                    title_context, candidate, candidate_name
                )
            )
        )
    )
    auto_plausible = bool(
        api_cat_id
        and category_matcher is not None
        and category_matcher.is_category_plausible_for_text(
            title_context,
            api_cat_id,
            api_cat_name,
        )
    )

    selected = None
    selected_name = None
    if candidate and stored_plausible:
        selected = candidate
        selected_name = candidate_name or api_cat_name or f"Category {candidate}"
        if api_cat_id and api_cat_id != candidate and auto_plausible:
            logger.info(f"  [CAT] Preserving audited stored category {candidate}; ignoring auto-match {api_cat_id}")
        if candidate in protected_stored_categories and api_cat_id and api_cat_id != candidate:
            completed_aspects = existing_aspects
        elif preserve_approved_category:
            completed_aspects = existing_aspects
        elif (
            api_cat_id
            and api_cat_id != candidate
            and category_matcher is not None
            and hasattr(category_matcher, "_get_category_aspects")
            and hasattr(category_matcher, "_complete_aspects")
        ):
            required_aspects, recommended_aspects = category_matcher._get_category_aspects(candidate)
            try:
                completed_aspects = category_matcher._complete_aspects(
                    existing_aspects,
                    required_aspects,
                    recommended_aspects,
                    title_context,
                    selected_name,
                    category_id=candidate,
                )
            except TypeError:
                completed_aspects = category_matcher._complete_aspects(
                    existing_aspects,
                    required_aspects,
                    recommended_aspects,
                    title_context,
                    selected_name,
                )
    elif api_cat_id and auto_plausible:
        selected = api_cat_id
        selected_name = api_cat_name
    elif candidate:
        selected = candidate
        selected_name = candidate_name
    else:
        selected = api_cat_id
        selected_name = api_cat_name

    def _sellable_for_gate(cid):
        verdict = _publish_sellable_verdict(sellable_check, cid)
        if verdict is None:
            return True
        return verdict

    gate_result = apply_category_write_gate(
        original_stored,
        selected,
        title_context,
        listing_status=listing_status,
        reason="publish_candidate",
        index=index,
        sellable_check=_sellable_for_gate if callable(sellable_check) else None,
    )
    gated_id, action = gate_result
    suggestion = getattr(gate_result, "suggestion", None)
    reasons = []
    if action == "hold_implausible":
        reasons.append("implausible_category")
    elif action == "hold_not_sellable":
        reasons.append("not_sellable_in_store_tree")
    elif action == "hold_empty":
        reasons.append("hold_empty")
    elif action == "hold_tree_unavailable":
        reasons.append("hold_tree_unavailable")
    held = action in {
        "hold_empty",
        "hold_implausible",
        "hold_tree_unavailable",
        "hold_not_sellable",
        "hold_wrong_store",
        "hold_category_key_conflict",
    }
    unpublished = unpublished_listing_status(listing_status)

    def _sellable(cid) -> bool:
        # True for a sellable leaf and for an unknown/transient answer.
        # Only a definitive False is not sellable.
        return _publish_sellable_verdict(sellable_check, cid) is not False

    if unpublished and original_stored and callable(sellable_check) and not _sellable(original_stored):
        # An approved remap already replaced the unsellable stored id.
        approved_replacement = action == "remap" and gated_id and _sellable(gated_id)
        if not approved_replacement:
            if "not_sellable_in_store_tree" not in reasons:
                reasons.append("not_sellable_in_store_tree")
            held = True
            if action in {"keep", "remap"}:
                action = "hold_not_sellable"
            gated_id = None

    conflict_map, key_suggestion = conflicting_category_keys(
        original_stored, opt, attributes
    )
    if conflict_map and unpublished:
        reasons.append("category_key_conflict")
        held = True
        action = "hold_category_key_conflict"
        gated_id = None
        if key_suggestion:
            suggestion = key_suggestion

    supplier = ""
    if isinstance(attributes, dict):
        supplier = str(attributes.get("category") or attributes.get("supplier_category") or "")
    if not supplier and isinstance(opt, dict):
        supplier = str(opt.get("supplier_category") or "")
    from src.services.product_router import publish_wrong_store_reason

    if action == "remap" and gated_id:
        considered_ids = [gated_id]
    else:
        considered_ids = []
        for cid in (original_stored, gated_id, selected):
            if cid and cid not in considered_ids:
                considered_ids.append(cid)
    wrong_store = publish_wrong_store_reason(
        title=title_context,
        supplier_category=supplier,
        store_kind=_resolve_publish_store_kind(store_kind),
        tools_route_to_auto=tools_route_to_auto,
        category_ids=considered_ids,
    )
    if wrong_store and unpublished:
        if wrong_store not in reasons:
            reasons.append(wrong_store)
        held = True
        if action in {"keep", "remap"}:
            action = "hold_wrong_store"
        gated_id = None

    if suggestion and original_stored and str(suggestion) == str(original_stored):
        suggestion = None
    if (
        suggestion
        and callable(sellable_check)
        and not _sellable(suggestion)
        and "category_key_conflict" not in reasons
    ):
        suggestion = None

    if held:
        gated_id = None
        aspects_out = dict(existing_aspects)
        if "category_key_conflict" not in reasons and suggestion and not _sellable(suggestion):
            suggestion = None
    else:
        suggestion = None
        if gated_id and gated_id == original_stored:
            selected_name = original_name or selected_name or f"Category {gated_id}"
        aspects_out = _aspects_for_final_leaf(
            category_matcher,
            gated_id,
            existing_aspects,
            completed_aspects,
            matcher_leaf,
            title_context,
            selected_name,
        )
    return {
        "category_id": gated_id,
        "category_name": selected_name if gated_id else None,
        "aspects": aspects_out,
        "action": action,
        "original_stored": original_stored,
        "held": held,
        "selected": selected,
        "flags": report_flags,
        "reasons": reasons,
        "suggestion": suggestion if held else None,
    }


def _is_invalid_compatibility_error(error_msg: str) -> bool:
    """Match eBay Motors structured compatibility validation failures."""
    normalized = (error_msg or "").lower()
    markers = (
        "all compatibilities are invalid",
        "compatibilities are invalid",
        "invalid compatibility",
    )
    return any(marker in normalized for marker in markers)


def _delete_stale_offers(ebay_client, sku: str) -> int:
    """Delete unpublished offers so the next retry can recreate them cleanly."""
    deleted = 0
    for offer in ebay_client.get_offers_by_sku(sku):
        offer_id = offer.get("offerId")
        listing_status = (offer.get("listing") or {}).get("listingStatus", "")
        if not offer_id or listing_status == "ACTIVE":
            continue
        if ebay_client.delete_offer(offer_id):
            deleted += 1
    return deleted


# ═══════════════════════════════════════════════════════════════
# Dajian Dimension Enrichment
# ═══════════════════════════════════════════════════════════════

def fetch_dajian_dimensions(sku: str) -> dict:
    """Fetch product dimensions & weight from Dajian API.
    
    Returns dict with keys:
      - length/width/height/packageWeight for shipping/package data
      - assembledLength/Width/Height/productWeight for product display data
    """
    try:
        from src.clients.dajian_client import DaJianClient
        client_id = os.getenv("DAJIAN_API_KEY")
        client_secret = os.getenv("DAJIAN_API_SECRET")
        if not client_id or not client_secret:
            logger.warning(f"  [{sku}] Dajian API credentials not configured")
            return {}
        dajian = DaJianClient(client_id, client_secret)
        detail = dajian.get_product_detail_by_sku(sku)
        if not detail:
            logger.warning(f"  [{sku}] No Dajian detail data")
            return {}
        dims = extract_dajian_measurements(detail)
        logger.info(f"  [{sku}] Dajian dims: L={dims.get('length')} W={dims.get('width')} "
                    f"H={dims.get('height')} PkgWt={dims.get('packageWeight')}lb "
                    f"ProdWt={dims.get('productWeight')}lb "
                    f"Asm=({dims.get('assembledLength')},{dims.get('assembledWidth')},{dims.get('assembledHeight')})")
        return dims
    except Exception as e:
        logger.warning(f"  [{sku}] Dajian dims fetch failed: {e}")
        return {}


def enrich_product_dimensions(product: dict) -> dict:
    """Enrich product attributes/specs with Dajian API dimensions.
    
    Fetches from Dajian API if key dimensions are missing, then persists to DB.
    Returns the dajian_dims dict (may be empty).
    """
    sku = product['sku']
    attrs = dict(product.get('attributes') or {})
    specs = dict(product.get('specs') or {})
    desc_weight = extract_product_weight_from_text(product.get('description', ''))
    current_product_weight = attrs.get('Product Weight (lbs.)')
    package_weight_raw = specs.get('Package Weight (lbs.)')
    current_description = product.get('description', '') or ''
    suspect_product_weight = False
    try:
        if current_product_weight and package_weight_raw and desc_weight:
            suspect_product_weight = (
                str(current_product_weight).strip() == str(package_weight_raw).strip()
                and abs(float(desc_weight) - float(package_weight_raw)) > 0.5
            )
    except (TypeError, ValueError):
        suspect_product_weight = False
    
    # Check which dimensions are missing
    missing_keys = [k for k in ['Assembled Length (in.)', 'Assembled Width (in.)',
                                 'Assembled Height (in.)', 'Product Weight (lbs.)']
                    if k not in attrs or not attrs.get(k)]
    if suspect_product_weight and 'Product Weight (lbs.)' not in missing_keys:
        missing_keys.append('Product Weight (lbs.)')

    missing_description_context = not current_description.strip()

    if not missing_keys and not missing_description_context:
        logger.info(f"  [{sku}] Dimensions and description context already present")
        return {}  # all good

    logger.info(f"  [{sku}] Missing: {missing_keys or ['description context']} — fetching from Dajian API...")
    dajian_dims = fetch_dajian_dimensions(sku)
    
    if not dajian_dims:
        return {}
    
    changed = False
    # Package dims → specs
    for k, s in [('length', 'Package Length (in.)'), ('width', 'Package Width (in.)'),
                 ('height', 'Package Height (in.)'), ('packageWeight', 'Package Weight (lbs.)')]:
        v = dajian_dims.get(k)
        if v and s not in specs:
            specs[s] = str(v)
            changed = True
    
    # Assembled dims → attributes
    for k, a in [('assembledLength', 'Assembled Length (in.)'), 
                 ('assembledWidth', 'Assembled Width (in.)'),
                 ('assembledHeight', 'Assembled Height (in.)')]:
        v = dajian_dims.get(k)
        if v and a not in attrs:
            attrs[a] = str(v)
            changed = True
    
    # Product weight → attributes (never use package weight as a product-weight fallback)
    product_weight = dajian_dims.get('productWeight')
    package_weight_raw = specs.get('Package Weight (lbs.)')
    try:
        package_weight_num = float(package_weight_raw) if package_weight_raw is not None else None
    except (TypeError, ValueError):
        package_weight_num = None

    if desc_weight and (
        not attrs.get('Product Weight (lbs.)')
        or (
            package_weight_num is not None
            and str(attrs.get('Product Weight (lbs.)')).strip() == str(package_weight_raw).strip()
            and abs(float(desc_weight) - package_weight_num) > 0.5
        )
    ):
        attrs['Product Weight (lbs.)'] = str(desc_weight)
        changed = True
        logger.info(f"  [{sku}] Product Weight corrected from description: {desc_weight}")
    elif product_weight and 'Product Weight (lbs.)' not in attrs:
        attrs['Product Weight (lbs.)'] = str(product_weight)
        changed = True

    dajian_description = dajian_dims.get('description') or ''
    if (
        dajian_description
        and missing_description_context
    ):
        product['description'] = dajian_description
        current_description = dajian_description
        changed = True
        logger.info(f"  [{sku}] Description enriched from Dajian API")
    
    if changed:
        product['attributes'] = attrs
        product['specs'] = specs
        # Persist to DB
        _persist_enriched_data(sku, attrs, specs, description=current_description)
    
    return dajian_dims


def _persist_enriched_data(sku: str, attrs: dict, specs: dict, description: str | None = None):
    """Persist enriched attributes/specs back to the database."""
    from src.db.collection_db import SessionLocal
    from src.db.collection_models import CollectedProduct
    db = SessionLocal()
    try:
        p = db.query(CollectedProduct).filter_by(sku=sku).first()
        if p:
            p.attributes = attrs
            p.specs = specs
            if description is not None:
                p.description = description
            flag_modified(p, 'attributes')
            flag_modified(p, 'specs')
            db.commit()
            logger.info(f"  [{sku}] Enriched dims persisted to DB")
    except Exception as e:
        logger.warning(f"  [{sku}] Failed to persist: {e}")
        db.rollback()
    finally:
        db.close()


# ═══════════════════════════════════════════════════════════════
# Terapeak Market-Aware Pricing
# ═══════════════════════════════════════════════════════════════

def fetch_market_price(title: str) -> float | None:
    """Fetch market median price from Browse (cache/429 backoff) or Terapeak.

    Returns median market price, or None when unavailable. When None, publish
    pricing must use SAFE_15 and tag pricing_basis=SAFE_15_NO_MARKET.
    """
    try:
        from qwen_optimizer import QwenOptimizer
        api_key = os.getenv("QWEN_API_KEY")
        if not api_key:
            return None
        qwen = QwenOptimizer(api_key=api_key)
        intel = qwen.fetch_market_intelligence(title)
        if intel and intel.get('price_stats'):
            stats = intel['price_stats']
            median = stats.get('median') or stats.get('average') or stats.get('avg')
            if median and median > 0:
                logger.info(
                    f"  [MARKET] median=${median:.2f}, "
                    f"avg=${stats.get('avg', stats.get('average', 0)):.2f}, "
                    f"n={intel.get('total_listings', 0)}, "
                    f"basis={intel.get('pricing_basis', 'BROWSE')}"
                )
                return float(median)
        logger.info(
            "  [MARKET] no usable price_stats; will price at SAFE_15 "
            f"(basis={((intel or {}).get('pricing_basis') if intel else None) or 'SAFE_15_NO_MARKET'})"
        )
    except Exception as e:
        logger.warning(f"  [MARKET] Browse/Terapeak fetch failed: {e}")
    return None


def calculate_smart_final_price(product: dict, market_price: float | None = None) -> float:
    """Calculate final price using smart pricing with Terapeak data.
    
    Strategy per USAGE.md:
    - FLOOR_PRICE: market competitive, ~10% margin
    - COMPETITIVE: 5% below market, 10-25% margin  
    - CEILING_PRICE: high market price, ~26% margin
    - STANDARD: no market data, 15% margin

    Hard floor: fee-aware 15% after refreshing live DaJian price+shippingFee.
    Collection often stored shipping=0; without the refresh, smart pricing
    understates landed cost and publishes near break-even.
    """
    cb = product.get('cost_breakdown', {}) or {}
    total_cost = cb.get('total_dajian_cost', 0)
    current_price = product.get('suggested_price', 0) or product.get('price', 0)
    product_price = float(product.get('price', 0) or 0)
    shipping = float(product.get('shipping', 0) or 0)

    # Refresh live supplier price + freight before pricing.
    try:
        from src.clients.dajian_client import DaJianClient
        key = os.getenv("DAJIAN_API_KEY")
        secret = os.getenv("DAJIAN_API_SECRET")
        if key and secret:
            info = DaJianClient(key, secret).get_stock_info(product.get("sku") or "")
            if "quantity" in info:
                product["live_quantity"] = int(info.get("quantity") or 0)
            if "in_stock" in info:
                product["live_in_stock"] = bool(info.get("in_stock"))
            from src.utils.copy_skip_gate import apply_live_supplier_quote

            list_price = info.get("list_price") or info.get("price")
            quote = {
                "price": info.get("effective_price") or list_price,
                "list_price": list_price,
            }
            if info.get("shipping_fee") is not None:
                quote["shipping"] = info.get("shipping_fee")
            if info.get("currency") not in (None, ""):
                quote["currency"] = info.get("currency")
            apply_live_supplier_quote(product, quote)
            product_price = float(product.get("price") or 0)
            shipping = float(product.get("shipping") or 0)
            logger.info(
                f"  [PRICE] Live supplier cost: price=${product_price:.2f} "
                f"ship=${shipping:.2f}"
            )
    except Exception as exc:
        logger.warning(f"  [PRICE] Live supplier cost refresh failed: {exc}")

    if product_price > 0:
        attrs = product.get("attributes") or {}
        specs = product.get("specs") or {}
        is_oversize = "Dimensions" in attrs or "Dimensions" in specs
        cost_data = PricingEngine.calculate_dajian_cost(
            product_price, shipping, is_oversize=is_oversize
        )
        total_cost = cost_data["total_dajian_cost"]
        product["cost_breakdown"] = cost_data
    elif not total_cost:
        return current_price  # Can't recalculate

    # Fee-aware 15% hard floor (pipeline requirement).
    safe_15 = PricingEngine.calculate_selling_price(float(total_cost), 0.15)["selling_price"]

    if market_price and market_price > 0:
        smart = PricingEngine.calculate_smart_price(total_cost, market_price)
        final = smart['final_price']
        strategy = smart['strategy']
        margin = smart['margin']
        if final < safe_15:
            logger.info(
                f"  [PRICE] Raise smart ${final:.2f} -> safe15 ${safe_15:.2f} "
                f"(was strategy={strategy}, margin={margin:.1%}, "
                f"market=${market_price:.2f}, cost=${total_cost:.2f})"
            )
            final = safe_15
            strategy = "SAFE_15_FLOOR"
        else:
            logger.info(
                f"  [PRICE] Smart: ${final:.2f} (strategy={strategy}, margin={margin:.1%}, "
                f"market=${market_price:.2f}, cost=${total_cost:.2f})"
            )
        product["pricing_basis"] = strategy
        product["market_price"] = float(market_price)
        return final
    else:
        # No market price (Browse 429/empty + Terapeak miss): still publish at
        # SAFE_15 — do not hard-stop the collect→publish path. Flag clearly.
        final = safe_15
        product["pricing_basis"] = "SAFE_15_NO_MARKET"
        product["market_price"] = None
        logger.info(
            f"  [PRICE] SAFE_15_NO_MARKET: ${final:.2f} "
            f"(15% margin, cost=${total_cost:.2f}; no Browse/Terapeak median)"
        )
        return final


# ═══════════════════════════════════════════════════════════════
# Validation & Enrichment
# ═══════════════════════════════════════════════════════════════

def validate_product(product: dict) -> list:
    """Run pre-publish checks. Returns list of error strings (empty = OK)."""
    errors = []
    sku = product.get('sku', '?')

    opt = product.get('optimization')
    if not opt:
        errors.append("missing optimization data")
        return errors

    raw_title = opt.get('title', product.get('title', ''))
    title, _ = normalize_listing_title_for_ebay(
        raw_title,
        source_title=product.get('title', ''),
    )
    if not title:
        errors.append("missing title")

    price = product.get('suggested_price', 0) or product.get('price', 0)
    # SQL NULL arrives as None; dict.get default only applies when the key is missing.
    cb = product.get('cost_breakdown', {}) or {}
    total_cost = cb.get('total_dajian_cost', 0)
    
    # 确保有成本数据或价格可以计算最终价格
    if not price and not total_cost:
        errors.append("no price or cost data to calculate final price")
    elif total_cost and price and price < total_cost:
        # 仅警告，不阻止发布 — calculate_smart_final_price 会重新计算
        logger.warning(f"  [{sku}] suggested_price ${price:.2f} below cost ${total_cost:.2f} — will be recalculated")

    images = product.get('images', [])
    if not images:
        errors.append("no images")

    desc = opt.get('description', product.get('description', ''))
    if not desc:
        errors.append("missing description")

    category_id = str(opt.get('categoryId', '') or '')
    if not category_id:
        errors.append("missing categoryId")

    aspects = opt.get('aspects', {}) or {}
    missing_measurements = [
        key for key in REQUIRED_MEASUREMENT_ASPECT_KEYS
        if not aspects.get(key)
    ]
    if missing_measurements:
        logger.warning(
            f"  [{sku}] Stored optimization is missing measurements: {', '.join(missing_measurements)} "
            "— publish flow will backfill from attributes/description or fall back conservatively."
        )
    placeholder_measurements = [
        issue for issue in _measurement_validation_errors(aspects)
        if issue.startswith('placeholder measurement aspect') or issue.startswith('non-positive measurement aspect')
    ]
    if placeholder_measurements:
        logger.warning(f"  [{sku}] Stored optimization has weak measurement data: {'; '.join(placeholder_measurements)}")

    return errors


def enrich_aspects(product: dict) -> dict:
    """
    Enrich product aspects with dimensions, weight, and auto-detect missing values.
    Returns the completed aspects dict.
    """
    opt = product.get('optimization', {})
    attrs = product.get('attributes', {})
    aspects = dict(opt.get('aspects', {}))
    raw_title = opt.get('title', product.get('title', ''))
    title, _ = normalize_listing_title_for_ebay(
        raw_title,
        source_title=product.get('title', ''),
    )
    title_lower = title.lower()
    cat_id = opt.get('categoryId', '')

    # 1. Brand — generic goods stamp the house brand; art-toy instances keep
    #    each item's own IP brand and default a missing one to "Unbranded".
    if 'Brand' not in aspects or not aspects.get('Brand'):
        aspects['Brand'] = [get_store_profile().default_brand]

    aspects = complete_publish_aspects(
        aspects,
        title=title,
        category_id=cat_id,
        attrs=attrs,
        description=product.get('description', ''),
        category_required_aspects=EbayPublisher.CATEGORY_REQUIRED_ASPECTS,
        log=lambda message: logger.info(f"  {message}"),
    )
    enforce_store_brand_aspect(aspects)

    # 8. Pre-publish sanitization: enforce single-value for most aspects
    sanitize_placeholder_aspects(
        aspects,
        title=title,
        category_id=cat_id,
        log=lambda message: logger.info(f"  {message}"),
    )
    sanitize_single_value_aspects(aspects, log=lambda message: logger.info(f"  {message}"))

    return aspects


# ═══════════════════════════════════════════════════════════════
# Publishing
# ═══════════════════════════════════════════════════════════════

def category_hold_publish_result(
    choice,
    *,
    stored_cat,
    title,
    opt=None,
    attributes=None,
    flags=None,
) -> dict:
    """Error payload for a held publish category.

    not-sellable, wrong-store, and key-conflict keeps the reason code, the
    conflicting ids, and the suggestion. They do not use the generic
    "not plausible" sentence.
    """
    from src.utils.category_decision import conflicting_category_keys, tree_unavailable_publish_error

    action = str((choice or {}).get("action") or "")
    reasons = [str(item) for item in ((choice or {}).get("reasons") or [])]
    suggestion = (choice or {}).get("suggestion")
    conflict_map, key_suggestion = conflicting_category_keys(stored_cat, opt, attributes)
    specific = [
        item for item in reasons
        if item in {"not_sellable_in_store_tree", "category_key_conflict"}
        or item.startswith("wrong_store")
    ]
    if action == "hold_not_sellable" and "not_sellable_in_store_tree" not in specific:
        specific.append("not_sellable_in_store_tree")
    if action == "hold_category_key_conflict" and "category_key_conflict" not in specific:
        specific.append("category_key_conflict")
    if action == "hold_wrong_store" and not any(item.startswith("wrong_store") for item in specific):
        specific.append("wrong_store")
    key_conflict = "category_key_conflict" in specific or action == "hold_category_key_conflict"
    if suggestion is None and key_conflict:
        suggestion = key_suggestion

    if action == "hold_tree_unavailable" and not specific:
        message = tree_unavailable_publish_error()
    elif action == "hold_empty" and not specific:
        message = "Cannot determine eBay category"
    elif action == "hold_implausible" and not specific:
        message = (
            f"Stored category {stored_cat} is not publishable for title "
            f"'{str(title or '')[:120]}'"
        )
    elif specific or action in {
        "hold_not_sellable",
        "hold_wrong_store",
        "hold_category_key_conflict",
    }:
        parts = [action] if action else []
        if specific:
            parts.append(", ".join(specific))
        if key_conflict and conflict_map:
            primary = conflict_map.get("categoryId") or (str(stored_cat) if stored_cat else "")
            others = []
            for label, cid in conflict_map.items():
                if label == "categoryId" or cid == primary or cid in others:
                    continue
                others.append(cid)
            if primary and others:
                parts.append(f"{primary} vs {' / '.join(others)}")
        parts.append(f"suggestion={suggestion}")
        message = "; ".join(part for part in parts if part)
    else:
        message = (
            f"Stored category {stored_cat} is not plausible for title "
            f"'{str(title or '')[:120]}'"
        )
    return {
        "status": "error",
        "message": message,
        "flags": list(flags or []),
        "action": action,
        "reasons": reasons,
        "suggestion": suggestion,
        "conflicts": conflict_map or None,
    }


def publish_single_product(product: dict, dry_run: bool = False) -> dict:
    """
    Publish a single product to eBay with full pipeline:
      1. Validate  2. Auth  3. Category match  4. Enrich aspects
      5. EPS images  6. Create inventory  7. Create offer  8. Publish  9. Video
    """
    from src.clients.real_ebay_client import RealEbayClient
    from src.services.ebay_policy_manager import EbayPolicyManager
    from src.services.ebay_auth import EbayOAuthService
    from src.services.ebay_category_matcher import EbayCategoryMatcher

    sku = product['sku']
    environment = os.getenv("EBAY_ENVIRONMENT", "PRODUCTION")
    publish_image_limit = _publish_image_limit(sku)

    # Publish gate: never live-list blacklisted GIGA sellers (N735*/W1706*/ZL*).
    from src.utils.copy_skip_gate import seller_is_blacklisted
    if seller_is_blacklisted(sku):
        msg = f"Blocked seller prefix (blacklist_seller): {sku}"
        record_error(sku, msg)
        return {"status": "error", "message": msg, "copy_skip_reasons": ["blacklist_seller"]}

    # ── Step 0: Enrich missing dimensions from Dajian API ──
    enrich_product_dimensions(product)

    # ── Pre-validation ──
    errors = validate_product(product)
    if errors:
        msg = f"Validation failed: {'; '.join(errors)}"
        record_error(sku, msg)
        return {"status": "error", "message": msg}

    # ── Auth ──
    oauth = EbayOAuthService(environment)
    if not oauth.is_authorized():
        return {"status": "error", "message": "eBay not authorized"}

    opt = product.get('optimization', {})
    original_opt_aspects = dict(opt.get('aspects') or {})
    raw_title = opt.get('title', product.get('title', ''))
    title, title_changed = normalize_listing_title_for_ebay(
        raw_title,
        source_title=product.get('title', ''),
    )
    if title_changed:
        stripped_title, removed_supplier_brand, removed_prefix = strip_supplier_brand_prefix(raw_title)
        if removed_supplier_brand:
            logger.info(f"  [TITLE] Removed supplier prefix '{removed_prefix}' for {sku}")
        elif raw_title != title:
            logger.info(f"  [TITLE] Removed non-product title marker(s) for {sku}")
        opt['title'] = title
    description = opt.get('description', product.get('description', ''))
    description = smart_truncate_html(description, max_length=50000, min_length=45000)
    package_weight_for_description = (
        build_package_weight_and_size(
            product.get('attributes', {}) or {},
            product.get('specs', {}) or {},
        ) or {}
    ).get('weight', {}).get('value')
    description = replace_description_weight_placeholder_with_package_weight(
        description,
        package_weight_for_description,
    )

    # ── Step 0b: Smart pricing with Terapeak market data ──
    market_p = fetch_market_price(title)
    final_price = calculate_smart_final_price(product, market_p)

    # Re-check live stock + supplier cargo after the live supplier refresh.
    # Same gates apply to --dry-run so the preview matches real publish outcome.
    from src.utils.copy_skip_gate import evaluate_goods_value_cap
    live_qty = product.get("live_quantity")
    live_in_stock = product.get("live_in_stock")
    if live_qty is not None or live_in_stock is not None:
        qty_oos = live_qty is not None and int(live_qty) <= 0
        if qty_oos or live_in_stock is False:
            msg = (
                f"Blocked out_of_stock: live quantity={live_qty}, "
                f"in_stock={live_in_stock}"
            )
            record_error(sku, msg)
            return {
                "status": "error",
                "message": msg,
                "copy_skip_reasons": ["out_of_stock"],
            }

    cap_reasons, cap_detail = evaluate_goods_value_cap(
        product.get("price"),
        currency=product.get("supplier_currency") or product.get("currency"),
        specs=product.get("specs") if isinstance(product.get("specs"), dict) else None,
        attributes=product.get("attributes") if isinstance(product.get("attributes"), dict) else None,
        apply=True,
    )
    if cap_reasons:
        shown = cap_detail.get("supplier_product_price_usd")
        price_bit = f"${shown:.2f}" if isinstance(shown, (int, float)) else str(product.get("price"))
        msg = (
            f"Blocked {cap_reasons[0]}: supplier product price "
            f"{price_bit} (shipping excluded)"
        )
        if cap_detail.get("currency_reason"):
            msg = f"Blocked {cap_reasons[0]}: {cap_detail['currency_reason']}"
        record_error(sku, msg)
        return {
            "status": "error",
            "message": msg,
            "copy_skip_reasons": list(cap_reasons),
        }

    # Guard: refuse to publish with empty or placeholder description
    if not description or len(description) < 100 or 'Brand new product' in description[:100]:
        logger.warning(f"  {sku}: Description too short or placeholder ({len(description)} chars). Skipping publish.")
        record_error(sku, f"Empty/placeholder description ({len(description)} chars)")
        return {"status": "error", "message": f"Description is empty or placeholder ({len(description)} chars)"}

    # ── Category matching ──
    category_matcher = EbayCategoryMatcher(oauth)
    existing_aspects = dict(opt.get('aspects', {'Brand': [get_store_profile().default_brand]}))
    source_title = (product.get('title') or '').strip()
    category_lookup_title = title or source_title
    title_context = title or source_title
    stored_cat = str(opt.get('categoryId') or '').strip() or None
    stored_cat_name = opt.get('categoryName')
    approved_decision = evaluate_approved_category(
        stored_cat or "",
        opt,
        blacklist_path=os.getenv("HIGH_FEE_CATEGORY_BLACKLIST_PATH"),
    )
    if approved_decision.approved and approved_decision.error:
        record_error(sku, approved_decision.error)
        result = {"status": "error", "message": approved_decision.error}
        if approved_decision.error == "high_insertion_fee":
            result["copy_skip_reasons"] = ["high_insertion_fee"]
        return result
    preserve_approved_category = approved_decision.preserve
    if blocks_automated_category_change(opt):
        preserve_approved_category = True
        if not is_valid_category_id(stored_cat):
            msg = locked_category_write_error(opt) or (
                "category lock is set with blank/invalid categoryId; refusing rematch"
            )
            record_error(sku, msg)
            return {"status": "error", "message": msg}
    listing_status = str(product.get('status') or opt.get('status') or opt.get('listingStatus') or 'READY')
    choice = select_batch_publish_category(
        stored_cat=stored_cat,
        stored_cat_name=stored_cat_name,
        title=title_context,
        description=product.get('description', ''),
        existing_aspects=existing_aspects,
        opt=opt,
        listing_status=listing_status,
        category_matcher=category_matcher,
        preserve_approved_category=preserve_approved_category,
        sellable_check=(
            None
            if preserve_approved_category
            else (lambda cid, _oauth=oauth: _is_sellable_leaf_category(_oauth, cid))
        ),
        attributes=product.get("attributes") if isinstance(product.get("attributes"), dict) else None,
    )
    stored_cat = choice.get("original_stored") or stored_cat
    completed_aspects = choice.get("aspects") or existing_aspects
    category_flags = list(choice.get("flags") or [])
    if choice.get("held"):
        held_result = category_hold_publish_result(
            choice,
            stored_cat=stored_cat,
            title=title_context,
            opt=opt,
            attributes=product.get("attributes") if isinstance(product.get("attributes"), dict) else None,
            flags=category_flags,
        )
        if held_result.get("action") == "hold_tree_unavailable":
            return {
                "status": "error",
                "message": held_result["message"],
                "action": "hold_tree_unavailable",
                "flags": category_flags,
            }
        record_error(sku, held_result["message"])
        return held_result
    category_id = choice.get("category_id")
    category_name = choice.get("category_name")
    from src.utils.category_decision import (
        format_prepublish_error,
        is_prepublish_block,
        prepublish_category_check,
    )

    pre_verdict = prepublish_category_check(
        sku,
        category_id,
        category_name,
        title_context,
        product.get("attributes") if isinstance(product.get("attributes"), dict) else None,
        product.get("description", "") or description,
        store=get_store_profile(),
    )
    # Immediate refuse for leaf/family mismatches, retired, empty, missing tree.
    # unknown_product_type / wrong_store still run later local gates (aspect /
    # fee) so those existing blockers keep their error identity; they still
    # refuse before any eBay write if nothing else blocked.
    if not pre_verdict.ok and (
        (
            is_prepublish_block(pre_verdict)
            and pre_verdict.reason != "wrong_store"
        )
        or pre_verdict.reason in {"retired_category", "hold_empty", "hold_tree_unavailable"}
    ):
        msg = format_prepublish_error(pre_verdict)
        if not dry_run:
            record_error(sku, msg)
        result = {
            "status": "error",
            "message": msg,
            "reason": pre_verdict.reason,
            "suggestion": pre_verdict.suggestion,
        }
        if pre_verdict.reason == "hold_tree_unavailable":
            result["action"] = "hold_tree_unavailable"
        return result
    if not category_id:
        msg = "Cannot determine eBay category"
        if not dry_run:
            record_error(sku, msg)
        return {"status": "error", "message": msg}
    protected_stored_categories = PROTECTED_STORED_CATEGORY_IDS

    # ── Enrich aspects ──
    enriched_product = dict(product)
    enriched_product['optimization'] = dict(opt)
    enriched_product['optimization']['aspects'] = completed_aspects
    enriched_product['optimization']['categoryId'] = category_id
    completed_aspects = enrich_aspects(enriched_product)
    compatibility = analyze_ebay_motors_compatibility(
        category_id=category_id,
        title=title,
        description=description,
        aspects=completed_aspects,
        is_motors_store=get_store_profile().is_motors,
    )
    completed_aspects = apply_compatibility_aspects(category_id, completed_aspects, compatibility)
    sanitize_placeholder_aspects(
        completed_aspects,
        title=title,
        category_id=category_id,
        log=lambda message: logger.info(f"  {message}"),
    )

    quality_listing = {
        "title": title,
        "description": description,
        "categoryId": category_id,
        "categoryName": category_name,
        "aspects": completed_aspects,
    }
    if is_category_approved(opt):
        mark_category_approved(quality_listing, opt.get("categoryId"))
    quality_opt = _normalize_generated_listing(
        quality_listing,
        source_title=source_title or product.get('title', ''),
        source_description=product.get('description', ''),
        attributes=product.get('attributes', {}) or {},
        specs=product.get('specs', {}) or {},
        images=product.get('images', []) or [],
        videos=product.get('videos', []) or [],
        category_matcher=category_matcher,
    )
    title, _ = normalize_listing_title_for_ebay(
        quality_opt.get("title") or title,
        source_title=source_title or product.get('title', ''),
    )
    description = smart_truncate_html(
        quality_opt.get("description") or description,
        max_length=50000,
        min_length=45000,
    )
    category_id = str(quality_opt.get("categoryId") or category_id)
    category_name = quality_opt.get("categoryName") or category_name
    completed_aspects = quality_opt.get("aspects") or completed_aspects
    # Normalize / semantic rewrite can shove Motors shop tools into EBAY_US
    # furniture cats (e.g. "Furniture Moving Dolly" → 38208 Sofas, workbench →
    # 262980 Benches). Restore the audited Motors tool category before fitment
    # + Trading publish. Also fall back to Other Shop Equipment when the leaf
    # is known-invalid on SiteID 100.
    restored_id, restore_action, restore_detail = apply_motors_tool_category_restore(
        stored_cat,
        category_id,
        title,
        listing_status,
        is_motors=get_store_profile().is_motors,
    )
    if restore_action == "hold_tree_unavailable":
        from src.utils.category_decision import tree_unavailable_publish_error

        return {
            "status": "error",
            "message": restore_detail or tree_unavailable_publish_error(),
            "action": "hold_tree_unavailable",
        }
    if restore_action in {"hold_empty", "hold_implausible"}:
        msg = restore_detail or f"Stored category {stored_cat} is not publishable"
        record_error(sku, msg)
        return {"status": "error", "message": msg}
    if restored_id and restored_id != category_id:
        if restore_action == "remap":
            logger.info(
                f"  [CAT] Restoring Motors tool category {restored_id} after normalize "
                f"remapped to {category_id}"
            )
            category_name = (
                stored_cat_name
                if restored_id == stored_cat
                else (restore_detail or f"Category {restored_id}")
            )
        elif restored_id == stored_cat:
            logger.info(
                f"  [CAT] Keeping stored Motors category {restored_id} after normalize "
                f"remapped to {category_id}"
            )
            category_name = stored_cat_name or category_name or f"Category {restored_id}"
        else:
            logger.warning(
                f"  [CAT] Unapproved Motors 63700 fallback; keeping stored "
                f"{restored_id} (report-only)"
            )
            category_name = stored_cat_name or category_name or f"Category {restored_id}"
        category_id = restored_id
        quality_opt["categoryId"] = category_id
        quality_opt["categoryName"] = category_name
    compatibility = analyze_ebay_motors_compatibility(
        category_id=category_id,
        title=title,
        description=description,
        aspects=completed_aspects,
        is_motors_store=get_store_profile().is_motors,
    )
    completed_aspects = apply_compatibility_aspects(category_id, completed_aspects, compatibility)
    sanitize_placeholder_aspects(
        completed_aspects,
        title=title,
        category_id=category_id,
        log=lambda message: logger.info(f"  {message}"),
    )

    source_text = build_giga_source_text(
        title=source_title or product.get('title', ''),
        description=product.get('description', ''),
        attributes=product.get('attributes', {}) or {},
        specs=product.get('specs', {}) or {},
    )
    source_fields: dict = {}
    for blob in (product.get("attributes") or {}, product.get("specs") or {}):
        if isinstance(blob, dict):
            source_fields.update(blob)
    restore_sourced_aspects(
        completed_aspects,
        original_opt_aspects,
        source_text,
        source_fields=source_fields or None,
    )
    required_aspects_meta, recommended_aspects_meta = category_matcher._get_category_aspects(category_id)
    required_aspect_names_for_guard = {
        aspect.get("name")
        for aspect in required_aspects_meta
        if aspect.get("name")
    }
    allowed_values_by_name = {}
    aspect_modes_by_name = {}
    single_value_aspect_names = set()
    for aspect in list(required_aspects_meta) + list(recommended_aspects_meta):
        aspect_name = aspect.get("name")
        if not aspect_name:
            continue
        if aspect.get("allowed_values"):
            allowed_values_by_name[aspect_name] = aspect["allowed_values"]
        mode = aspect.get("mode") or aspect.get("aspectMode")
        if mode:
            aspect_modes_by_name[aspect_name] = mode
        if str(aspect.get("cardinality") or "").strip().upper() == "SINGLE":
            single_value_aspect_names.add(aspect_name)
    aspect_blockers = guard_unsourced_aspects(
        completed_aspects,
        source_text=source_text,
        required_names=required_aspect_names_for_guard,
        allowed_values_by_name=allowed_values_by_name,
        aspect_modes_by_name=aspect_modes_by_name,
        draft_aspects=original_opt_aspects,
        expected_values_by_name=quality_gate_expected_aspects(
            title=title,
            description=description,
            source_title=source_title or product.get("title", ""),
            source_description=product.get("description", ""),
            attributes=product.get("attributes", {}) or {},
            specs=product.get("specs", {}) or {},
            category_id=category_id,
            current_aspects=completed_aspects,
        ),
        sku=sku,
        source_fields=source_fields or None,
        log=lambda message: logger.info(f"  {message}"),
    )

    if compatibility.mode != "not_applicable":
        logger.info(f"  [COMPAT] {compatibility.summary}")
        for issue in compatibility.issues:
            logger.warning(f"  [COMPAT] {issue}")

    publish_blockers = []
    publish_blockers.extend(aspect_blockers)
    publish_blockers.extend(_measurement_validation_errors(completed_aspects))
    publish_blockers.extend(
        _category_validation_errors(
            category_matcher,
            title_context,
            category_id,
            category_name,
            skip_canonicalize=preserve_approved_category,
        )
    )
    # Same structured checks the daily live audit runs tomorrow: fix what is
    # deterministic now, block the rest, so nothing goes live only to be
    # flagged CRITICAL and "repaired" by a republish the next morning.
    from src.services.prepublish_audit_parity import enforce_audit_parity

    parity = enforce_audit_parity(
        sku,
        {
            "title": title,
            "description": description,
            "categoryId": category_id,
            "categoryName": category_name,
            "aspects": completed_aspects,
        },
        source={
            "title": source_title or product.get('title', ''),
            "description": product.get('description', ''),
            "attributes": product.get('attributes', {}) or {},
            "specs": product.get('specs', {}) or {},
            "images": product.get('images', []) or [],
            "videos": product.get('videos', []) or [],
        },
    )
    if parity["applied"]:
        title = parity["draft"].get("title") or title
        completed_aspects = dict(parity["draft"].get("aspects") or completed_aspects)
        logger.info(f"  [AuditParity] applied: {parity['applied']}")
    publish_blockers.extend(parity["blockers"])

    category_path = resolve_publish_category_path(
        category_matcher,
        category_id,
        category_name=category_name,
        title=title_context,
        blacklist_path=os.getenv("HIGH_FEE_CATEGORY_BLACKLIST_PATH"),
    )
    fee_category_reason = evaluate_insertion_fee_preview(
        category_id=category_id,
        category_path=category_path,
        category_name=category_name or "",
        lookup_attempted=False,
        blacklist_path=os.getenv("HIGH_FEE_CATEGORY_BLACKLIST_PATH"),
    )
    if fee_category_reason:
        publish_blockers.append(fee_category_reason)

    qc_candidate = {
        "title": title,
        "description": description,
        "categoryId": category_id,
        "categoryName": category_name,
        "aspects": completed_aspects,
        "status": listing_status,
    }
    if is_category_approved(opt):
        mark_category_approved(qc_candidate, opt.get("categoryId"))
    fs_conn = None
    try:
        fs_conn = sqlite3.connect(str(PROJECT_ROOT / "ebay_collection.db"), timeout=30)
    except Exception as fact_conn_error:
        logger.warning(f"FactSheet connection unavailable for {sku}: {fact_conn_error}")
    try:
        qc_result = run_listing_qc(
            sku=sku,
            candidate=qc_candidate,
            source_title=source_title or product.get('title', ''),
            source_description=product.get('description', ''),
            source_attributes=product.get('attributes', {}) or {},
            source_specs=product.get('specs', {}) or {},
            images=product.get('images', []) or [],
            videos=product.get('videos', []) or [],
            category_matcher=category_matcher,
            fact_sheet_conn=fs_conn,
            skip_fact_sheet=bool(publish_blockers),
        )
    finally:
        if fs_conn is not None:
            fs_conn.close()
    publish_blockers.extend(qc_result["blockers"])
    source_fingerprint = qc_result["source_fingerprint"]
    candidate_fingerprint = qc_result["candidate_fingerprint"]

    publish_blockers = list(dict.fromkeys(publish_blockers))
    if not publish_blockers and not pre_verdict.ok:
        msg = format_prepublish_error(pre_verdict)
        if not dry_run:
            record_error(sku, msg)
        result = {
            "status": "error",
            "message": msg,
            "reason": pre_verdict.reason,
            "suggestion": pre_verdict.suggestion,
        }
        if pre_verdict.reason == "hold_tree_unavailable":
            result["action"] = "hold_tree_unavailable"
        return result
    if publish_blockers:
        msg = "; ".join(publish_blockers)
        record_error(sku, msg)
        result = {"status": "error", "message": msg}
        skip_reasons = [
            blocker
            for blocker in publish_blockers
            if blocker.startswith("unsourced_required_aspect:")
            or blocker.startswith("aspect_value_not_allowed:")
            or blocker.startswith("aspect_draft_conflicts_gate:")
            or blocker in {
                "high_insertion_fee",
                "fee_preview_unavailable",
                "fee_nonzero",
                "high_fee_category",
                "high_fee_blacklist_unavailable",
                "category_unknown",
            }
        ]
        if skip_reasons:
            result["copy_skip_reasons"] = skip_reasons
        return result

    def _persist_prepared_after_success():
        # Persist only after fee gate + publish succeed so a later block
        # cannot write auto-filled aspects into the local draft.
        # Non-empty draft fields stay as draft (or their allowed-list
        # normalization); auto-fill is written only where draft was empty.
        if dry_run:
            return
        _persist_prepared_listing(
            sku=sku,
            category_id=category_id,
            category_name=category_name,
            title=title,
            description=description,
            aspects=merge_aspects_for_draft_persist(
                original_opt_aspects,
                completed_aspects,
            ),
            compatibility=compatibility if compatibility.mode != "not_applicable" else None,
        )

    logger.info(f"  Category: {category_id} ({category_name})")
    logger.info(f"  Aspects: {len(completed_aspects)} items")
    logger.info(f"  Price: ${final_price:.2f}")

    # ── Dry run ──
    if dry_run:
        dims = {k: completed_aspects.get(k) for k in
                ['Item Length','Item Width','Item Height','Item Weight']
                if completed_aspects.get(k)}
        # Preview the ACTUAL channel payload. A Trading (Motors) publish sources
        # fitment from the stored authoritative compatibleProducts and uses the
        # seller-paid return policy — mirror the Trading branch so the dry-run
        # reflects exactly what would go live, not the Inventory-path estimate.
        _prof = get_store_profile()
        if uses_motors_trading_channel(category_id, listing_channel=_prof.listing_channel):
            _stored_fitment = (
                (product.get("optimization") or {}).get("motorsCompatibility") or {}
            ).get("compatibleProducts") or []
            _fitment = _stored_fitment or (
                compatibility.compatible_products
                if compatibility and compatibility.mode != "not_applicable" else []
            )
            _ret = _prof.motors_listing_policies().get("returnPolicyId")
            logger.info(
                f"  DRY: [TRADING] cat {category_id}, {len(_fitment)} fitment, "
                f"return policy {_ret} (seller-paid Motors P&A)"
            )
            return {
                "status": "dry_run",
                "channel": "trading",
                "message": (
                    f"[TRADING] Would publish at ${final_price:.2f} in cat "
                    f"{category_id} ({category_name}), {len(_fitment)} fitment, "
                    f"seller-paid return {_ret}"
                ),
                "category_id": category_id,
                "category_name": category_name,
                "aspects_count": len(completed_aspects),
                "dimensions": dims,
                "images": min(len(product.get('images', [])), publish_image_limit),
                "compatibility_count": len(_fitment),
                "return_policy_id": _ret,
                "qc_status": qc_result["status"],
                "candidate_fingerprint": candidate_fingerprint,
                "source_fingerprint": source_fingerprint,
            }
        return {
            "status": "dry_run",
            "channel": "inventory",
            "message": (
                f"[INVENTORY] Would publish at ${final_price:.2f} in cat "
                f"{category_id} ({category_name})"
            ),
            "category_id": category_id,
            "category_name": category_name,
            "aspects_count": len(completed_aspects),
            "dimensions": dims,
            "images": min(len(product.get('images', [])), publish_image_limit),
            "compatibility_mode": compatibility.mode,
            "compatibility_count": len(compatibility.compatible_products),
            "compatibility_issues": compatibility.issues,
            "qc_status": qc_result["status"],
            "qc_ruleset_version": qc_result["ruleset_version"],
            "fact_sheet_version": qc_result["fact_sheet_version"],
            "qc_warnings": qc_result["warnings"],
            "qc_rule_ids": qc_result.get("rule_ids", []),
            "qc_experience_ids": qc_result.get("experience_ids", []),
            "qc_evidence_refs": qc_result.get("evidence_refs", []),
            "candidate_fingerprint": candidate_fingerprint,
            "source_fingerprint": source_fingerprint,
        }

    # Check fingerprint against expected dry-run fingerprint if passed via env or args
    expected_fingerprint = os.getenv(f"EXPECTED_FINGERPRINT_{sku}")
    if expected_fingerprint and candidate_fingerprint != expected_fingerprint:
        msg = f"Candidate fingerprint drifted: expected {expected_fingerprint} vs actual {candidate_fingerprint}"
        record_error(sku, msg)
        return {"status": "error", "message": msg}

    # ── Publish with retries ──
    last_error = None
    eps_images = None  # cache across retries so we don't re-upload
    category_reselected = False
    marketplace_id = _target_marketplace(category_id)
    required_aspect_names = [
        aspect.get("name")
        for aspect in category_matcher._get_category_aspects(category_id)[0]
        if aspect.get("name")
    ]

    for attempt in range(MAX_RETRIES):
        ebay_client = None
        try:
            policy_manager = EbayPolicyManager(oauth)
            ebay_client = RealEbayClient(oauth, policy_manager)

            # Upload images via Media API (once — reuse on retries)
            if eps_images is None:
                raw_images = product.get('images', [])[:publish_image_limit]
                if raw_images:
                    logger.info(f"  Preparing {len(raw_images)} stable image URLs...")
                    try:
                        eps_images = ebay_client._prepare_inventory_image_urls(
                            sku,
                            raw_images,
                            max_images=publish_image_limit,
                        )
                    except MediaApiScopeError as scope_err:
                        record_error(sku, str(scope_err))
                        raise
                    except MediaImageUploadError as upload_err:
                        msg = (
                            f"image upload failed: {upload_err.uploaded_count} of "
                            f"{len(raw_images)} images: {upload_err.reasons_text()}"
                        )
                        record_error(sku, msg)
                        return {"status": "error", "message": msg}
                    logger.info(f"  Images: {len(eps_images)}/{len(raw_images)} ready")
                else:
                    eps_images = []

            if not eps_images:
                return {"status": "error", "message": "No images after EPS upload"}

            video_id, video_status = _try_upload_video(product, oauth, sku, title)
            if video_status == "upload_failed":
                msg = "publishable source video failed to upload/link; refusing to publish without video"
                record_error(sku, msg)
                return {"status": "error", "message": msg}
            if video_status == "unsupported_source":
                _persist_video_status(sku, "UNSUPPORTED_SOURCE")
            elif video_id:
                _persist_video_status(sku, "UPLOADED", video_id=video_id)

            # Create inventory item
            logger.info(f"  Creating inventory item (attempt {attempt+1})...")
            # Build shipping dimensions from product attributes/specs
            attrs = product.get('attributes', {}) or {}
            specs = product.get('specs', {}) or {}
            pws = build_package_weight_and_size(attrs, specs)
            
            inv_product = {
                "sku": sku,  # carried into Trading <SKU> (Custom Label) for order->supplier mapping
                "title": title,
                "description": description,
                "image_urls": eps_images,
                "price": final_price,
                "quantity": resolve_publish_quantity(sku, logger=logger),
                "condition": "NEW",
                "aspects": completed_aspects,
                "required_aspect_names": required_aspect_names,
                "single_value_aspects": sorted(single_value_aspect_names),
            }
            if video_id:
                inv_product["video_urls"] = [video_id]
            if pws:
                inv_product["packageWeightAndSize"] = pws

            # --- Channel split: Motors parts must go via the Trading API -------
            # eBay Motors categories can't be published through the Inventory API
            # (errorId 25005). Trading AddFixedPriceItem on SiteID 100 does it in
            # one call (item + fitment + publish), so branch out entirely here.
            if uses_motors_trading_channel(
                category_id,
                listing_channel=get_store_profile().listing_channel,
            ):
                trading_product = dict(inv_product)
                trading_product["description"] = description
                # Fitment is authoritative structured source data (GIGA
                # motorsCompatibility), NOT something the LLM should re-derive.
                # Prefer the stored compatibleProducts; only fall back to the
                # text-parsed analysis when the source carried none.
                stored_fitment = (
                    (product.get("optimization") or {}).get("motorsCompatibility") or {}
                ).get("compatibleProducts") or []
                trading_product["compatibility"] = stored_fitment or (
                    compatibility.compatible_products
                    if compatibility and compatibility.mode != "not_applicable"
                    else []
                )
                logger.info(
                    f"  [TRADING] Motors publish via AddFixedPriceItem "
                    f"(cat {category_id}, {len(trading_product['compatibility'])} fitment)"
                )
                motors_xml = ebay_client.build_motors_add_fixed_price_xml(
                    trading_product,
                    category_id=category_id,
                    price=final_price,
                    quantity=inv_product["quantity"],
                )
                fee_sink: list = []
                try:
                    assert_zero_fee_before_live(
                        path_name="batch_publish.motors_trading",
                        sku=sku,
                        category_id=category_id,
                        category_path=category_path,
                        category_name=category_name or "",
                        preview=lambda: ebay_client.verify_add_fixed_price_item_motors(motors_xml),
                        results_sink=fee_sink,
                        blacklist_path=os.getenv("HIGH_FEE_CATEGORY_BLACKLIST_PATH"),
                    )
                except ZeroFeeGateBlocked as exc:
                    motors_fee_reason = wrapper_reason(exc.result) or exc.result.reason
                    record_error(sku, motors_fee_reason)
                    return {
                        "status": "error",
                        "message": motors_fee_reason,
                        "copy_skip_reasons": [motors_fee_reason],
                        "blocked_fee": True,
                        "fee_preview": fee_sink,
                    }
                trade = ebay_client.add_fixed_price_item_motors(
                    trading_product,
                    category_id=category_id,
                    price=final_price,
                    quantity=inv_product["quantity"],
                    xml=motors_xml,
                )
                listing_id = trade.get("itemId")
                if not listing_id:
                    return {"status": "error", "message": "Trading publish returned no ItemID"}
                _persist_prepared_after_success()
                extra_logs = [f"Trading Motors publish (Ack={trade.get('ack')})"]
                if video_id:
                    extra_logs.append(f"Video: {video_id}")
                update_product_status(sku, listing_id, None, category_id, extra_logs)
                logger.info(f"  OK: Published (Trading Motors)! Listing: {listing_id}")
                return {
                    "status": "success",
                    "message": f"Published via Trading! Listing: {listing_id}",
                    "listing_id": listing_id,
                    "channel": "trading",
                    "fee_preview": fee_sink,
                }
            # --- Inventory API path (tree-0 general / furniture) --------------

            ebay_client.create_or_replace_inventory_item(
                sku=sku,
                product=inv_product,
            )
            _sync_motors_compatibility(ebay_client, sku, compatibility)

            # Create or reuse offer
            offer_id = _create_or_get_offer(
                ebay_client,
                sku,
                final_price,
                category_id,
                listing_description=description,
                marketplace_id=marketplace_id,
            )
            if not offer_id:
                return {"status": "error", "message": "Failed to create/get offer"}

            listing_id, listing_status = _published_listing_for_offer(ebay_client, offer_id)
            if listing_id:
                logger.info(
                    f"  Offer {offer_id} is already published as listing {listing_id}"
                    f" ({listing_status or 'UNKNOWN'}); reusing it."
                )
            else:
                fee_sink = []
                try:
                    assert_zero_fee_before_live(
                        path_name="batch_publish.inventory",
                        sku=sku,
                        category_id=category_id,
                        category_path=category_path,
                        category_name=category_name or "",
                        preview=lambda: preview_inventory_listing_fees(ebay_client, offer_id),
                        offer_id=offer_id,
                        results_sink=fee_sink,
                        blacklist_path=os.getenv("HIGH_FEE_CATEGORY_BLACKLIST_PATH"),
                    )
                except ZeroFeeGateBlocked as exc:
                    fee_reason = wrapper_reason(exc.result) or exc.result.reason
                    _withdraw_unpublished_offer(ebay_client, offer_id)
                    record_error(sku, fee_reason)
                    return {
                        "status": "error",
                        "message": fee_reason,
                        "copy_skip_reasons": [fee_reason],
                        "blocked_fee": True,
                        "fee_preview": fee_sink,
                    }
                # Publish
                logger.info(f"  Publishing offer {offer_id}...")
                publish_result = ebay_client.publish_offer(offer_id)
                listing_id = publish_result.get("listingId") if publish_result else None

            if not listing_id:
                return {"status": "error", "message": "No listing ID after publish"}

            _persist_prepared_after_success()
            readback_expectation = build_publish_readback_expectation(
                sku=sku,
                inventory_product=inv_product,
                category_id=category_id,
                offer_id=offer_id,
                listing_id=listing_id,
            )
            try:
                inventory_readback = ebay_client.get_inventory_item(sku)
                offer_readback = ebay_client.get_offer(offer_id)
            except Exception as readback_error:
                readback = {
                    "status": "transport_failure",
                    "passed": False,
                    "issues": [],
                    "transport_failures": [
                        {
                            "code": "readback_exception",
                            "message": str(readback_error),
                        }
                    ],
                    "sku": sku,
                    "offer_id": offer_id,
                    "listing_id": listing_id,
                }
            else:
                readback = verify_publish_readback(
                    readback_expectation,
                    inventory_readback,
                    offer_readback,
                )
            if not readback["passed"]:
                message = (
                    f"Publish readback failed ({readback['status']}): "
                    f"{readback.get('issues') or readback.get('transport_failures')}"
                )
                record_error(sku, message)
                return {
                    "status": "error",
                    "message": message,
                    "write_state": readback["status"],
                    "readback": readback,
                }

            # Update DB
            extra_logs = [f"Video: {video_id}"] if video_id else []
            update_product_status(sku, listing_id, offer_id, category_id, extra_logs)

            success = {
                "status": "success",
                "message": f"Published! Listing: {listing_id}",
                "listing_id": listing_id,
                "offer_id": offer_id,
                "category_id": category_id,
                "flags": category_flags,
                "write_state": "verified",
                "readback": readback,
                "qc_rule_ids": qc_result.get("rule_ids", []),
                "qc_experience_ids": qc_result.get("experience_ids", []),
                "qc_evidence_refs": qc_result.get("evidence_refs", []),
            }
            if "fee_sink" in locals():
                success["fee_preview"] = fee_sink
            return success

        except MediaApiScopeError:
            raise
        except MediaImageUploadError as upload_err:
            msg = (
                f"image upload failed: {upload_err.uploaded_count} of "
                f"{len(product.get('images', [])[:publish_image_limit])} images: "
                f"{upload_err.reasons_text()}"
            )
            record_error(sku, msg)
            return {"status": "error", "message": msg}
        except Exception as e:
            last_error = str(e)
            logger.warning(f"  [Attempt {attempt+1}/{MAX_RETRIES}] {last_error[:300]}")
            logger.debug(traceback.format_exc())

            if _is_invalid_compatibility_error(last_error) and attempt < MAX_RETRIES - 1:
                logger.info("  [FIX] eBay rejected structured Motors compatibility — retrying without compatibleProducts.")
                if ebay_client is not None:
                    try:
                        ebay_client.delete_product_compatibility(sku)
                    except Exception as clear_exc:
                        logger.warning(f"  [FIX] Failed to clear compatibility payload: {clear_exc}")

                for compat_key in ("Compatible Year", "Compatible Make", "Compatible Model"):
                    if compat_key in completed_aspects:
                        completed_aspects.pop(compat_key, None)

                compatibility.compatible_products = []
                compatibility.mode = "needs_review"
                compatibility.summary = "Structured compatibility disabled after eBay validation failure"
                compatibility.issues = list(compatibility.issues) + [
                    "eBay rejected the generated compatibleProducts payload; retried without structured compatibility."
                ]
                continue

            if _try_fix_missing_product_identifier(last_error, completed_aspects) and attempt < MAX_RETRIES - 1:
                continue

            # Auto-fix: missing aspect or multi-value aspect
            fixed = _try_fix_missing_aspect(last_error, completed_aspects, category_id)
            if fixed and attempt < MAX_RETRIES - 1:
                continue

            # Auto-fix: mixed EPS/non-EPS images — delete existing offer and force re-upload
            if "mixture of Self Hosted and EPS" in last_error and attempt < MAX_RETRIES - 1:
                logger.info("  [FIX] Deleting stale offer to fix mixed image URLs...")
                try:
                    offer_id_to_del = _create_or_get_offer(
                        ebay_client,
                        sku,
                        final_price,
                        category_id,
                        marketplace_id=marketplace_id,
                    )
                    if offer_id_to_del:
                        ebay_client.delete_offer(offer_id_to_del)
                        logger.info(f"  [FIX] Deleted offer {offer_id_to_del}")
                except Exception:
                    pass
                # Force re-upload EPS images (all must be EPS)
                eps_images = None
                continue

            # Auto-fix: invalid category / not a leaf category
            if _is_invalid_category_error(last_error) and attempt < MAX_RETRIES - 1:
                try:
                    deleted = _delete_stale_offers(ebay_client, sku)
                    if deleted:
                        logger.info(f"  [FIX] Deleted {deleted} stale offer(s) after category error")

                    if (
                        category_id not in protected_stored_categories
                        and not category_reselected
                        and should_auto_remap_invalid_category(
                            opt, preserve=preserve_approved_category
                        )
                    ):
                        new_id, new_name, new_aspects = category_matcher.get_category_and_aspects(
                            title, completed_aspects, description
                        )
                        if new_id:
                            new_id = str(new_id).strip()
                            new_id = INVALID_CATEGORY_REMAP.get(new_id, new_id)
                            if not _is_sellable_leaf_category(oauth, new_id):
                                logger.warning(f"  [FIX] Auto reselected category {new_id} is not sellable leaf; keeping current category")
                                new_id = None
                        retry_choice = select_batch_publish_category(
                            stored_cat=stored_cat,
                            stored_cat_name=stored_cat_name,
                            title=title,
                            description=description,
                            existing_aspects=completed_aspects,
                            opt=opt,
                            listing_status=listing_status,
                            category_matcher=category_matcher,
                            preserve_approved_category=preserve_approved_category,
                            sellable_check=lambda cid, _oauth=oauth: _is_sellable_leaf_category(_oauth, cid),
                            attributes=product.get("attributes") if isinstance(product.get("attributes"), dict) else None,
                        )
                        gated_retry = retry_choice.get("category_id")
                        if retry_choice.get("held") or not gated_retry:
                            new_id = None
                        elif gated_retry != stored_cat and retry_choice.get("action") != "remap":
                            new_id = None
                        else:
                            new_id = gated_retry
                            new_name = retry_choice.get("category_name") or new_name
                        if new_id and new_id != category_id:
                            retry_verdict = prepublish_category_check(
                                sku,
                                new_id,
                                new_name,
                                title,
                                product.get("attributes") if isinstance(product.get("attributes"), dict) else None,
                                description,
                                store=get_store_profile(),
                            )
                            if not retry_verdict.ok:
                                msg = format_prepublish_error(retry_verdict)
                                if not dry_run:
                                    record_error(sku, msg)
                                return {
                                    "status": "error",
                                    "message": msg,
                                    "reason": retry_verdict.reason,
                                    "suggestion": retry_verdict.suggestion,
                                }
                            logger.info(
                                f"  [FIX] Category {category_id} invalid; "
                                f"accepted {new_id} after prepublish check"
                            )
                            category_id, category_name = new_id, new_name
                            completed_aspects.clear()
                            completed_aspects.update(retry_choice.get("aspects") or {})
                            marketplace_id = _target_marketplace(category_id)
                            category_reselected = True
                    continue
                except Exception:
                    pass

            if attempt >= MAX_RETRIES - 1:
                break
            time.sleep(2)

    msg = f"Failed after {MAX_RETRIES} attempts: {last_error}"
    record_error(sku, msg)
    return {"status": "error", "message": msg}


def resolve_publish_category_path(
    category_matcher,
    category_id,
    category_name="",
    title="",
    blacklist_path=None,
):
    """Full taxonomy path from the on-disk tree cache; never fetches inline.

    Missing or stale cache returns "". Optional blacklist ``categories[].path``
    entries can supply a known path for the same category id.
    """
    getter = getattr(category_matcher, "get_category_path", None)
    if callable(getter):
        try:
            path = getter(category_id, category_name=category_name or "", title=title or "")
            if path:
                return str(path)
        except Exception as exc:
            logger.warning(f"  Failed to resolve category path for {category_id}: {exc}")
    from src.utils.publish_fee_preview import load_high_fee_blacklist_category_paths

    extra = load_high_fee_blacklist_category_paths(blacklist_path)
    known = extra.get(str(category_id or "").strip())
    if known:
        return known
    return ""


def _withdraw_unpublished_offer(ebay_client, offer_id) -> None:
    deleter = getattr(ebay_client, "delete_offer", None)
    if not callable(deleter):
        logger.warning(f"  Cannot withdraw unpublished offer {offer_id}: delete_offer missing")
        return
    try:
        deleter(offer_id)
        logger.info(f"  Withdrew unpublished offer {offer_id} after fee preview block")
    except Exception as exc:
        logger.warning(f"  Failed to withdraw unpublished offer {offer_id}: {exc}")


def preview_offer_listing_fees(
    ebay_client,
    offer_id,
    *,
    category_id,
    category_name="",
    category_path="",
):
    """Call Sell Inventory getListingFees and return a block reason, if any."""
    sink: list = []
    try:
        assert_zero_fee_before_live(
            path_name="batch_publish.preview_offer_listing_fees",
            sku="",
            category_id=category_id,
            category_path=category_path or category_name or "",
            category_name=category_name or "",
            preview=lambda: preview_inventory_listing_fees(ebay_client, offer_id),
            offer_id=str(offer_id or ""),
            results_sink=sink,
            blacklist_path=os.getenv("HIGH_FEE_CATEGORY_BLACKLIST_PATH"),
        )
    except ZeroFeeGateBlocked as exc:
        return wrapper_reason(exc.result) or exc.result.reason
    return None


def _create_or_get_offer(ebay_client, sku, price, category_id, listing_description=None, marketplace_id=None) -> str:
    """Create a new offer or retrieve existing one."""
    try:
        offer = ebay_client.create_offer(
            sku=sku,
            price=price,
            category_id=category_id,
            listing_description=listing_description,
            marketplace_id=marketplace_id,
        )
        if offer and offer.get("offerId"):
            return offer["offerId"]
    except Exception as e:
        err_str = str(e)
        if "already exists" in err_str:
            m = re.search(r'"offerId","value":"(\d+)"', err_str)
            if m:
                offer_id = m.group(1)
                logger.info(f"  Reusing offer: {offer_id}")
                try:
                    ebay_client.update_offer_category(offer_id, category_id, listing_description=listing_description)
                except Exception:
                    pass
                return offer_id
        raise
    return None


def _published_listing_for_offer(ebay_client, offer_id: str) -> tuple[str | None, str | None]:
    """Return listing info when an offer is already published."""
    offer = ebay_client.get_offer(offer_id) or {}
    if offer.get("status") != "PUBLISHED":
        return None, None

    listing = offer.get("listing") or {}
    listing_id = listing.get("listingId")
    if not listing_id:
        return None, listing.get("listingStatus")
    return listing_id, listing.get("listingStatus")


def _try_upload_video(product, oauth, sku, title):
    """Upload source video when publishable.

    Returns ``(video_id | None, status)`` where status is one of:
    - ``ok``: uploaded (or no source video)
    - ``unsupported_source``: source present but not eBay-publishable; caller
      should persist ``video_status=UNSUPPORTED_SOURCE`` and continue without video
    - ``upload_failed``: source was publishable but upload/link failed — block publish
    """
    videos = product.get('videos', []) or []
    if not videos:
        return None, "ok"
    try:
        from src.utils.listing_quality_gate import evaluate_source_video_urls
        from src.services.ebay_video_uploader import EbayVideoUploader

        video_info = evaluate_source_video_urls(videos)
        if video_info.get("present") and video_info.get("preflight_status") == "blocked":
            detail = ", ".join(video_info.get("issue_codes") or []) or "blocked"
            logger.warning(f"  Video unsupported for eBay publish ({detail}); marking UNSUPPORTED_SOURCE")
            return None, "unsupported_source"

        uploader = EbayVideoUploader(oauth)
        vid = uploader.upload_video_sync(videos[0], sku, title[:50])
        if vid:
            logger.info(f"  Video: {vid}")
            return vid, "ok"
        err = str(getattr(uploader, "last_upload_error", "") or "")
        if err.startswith("unsupported_source") or "not a direct downloadable" in err:
            logger.warning(f"  Video source dead/unsupported: {err}")
            return None, "unsupported_source"
        logger.error(f"  Publishable source video failed to upload: {err or 'unknown'}")
        return None, "upload_failed"
    except Exception as e:
        logger.error(f"  Video upload exception (blocking publish): {e}")
        return None, "upload_failed"


def _persist_video_status(sku: str, status: str, video_id: str | None = None) -> None:
    """Best-effort local optimization update for publish-time video outcome."""
    try:
        conn = sqlite3.connect(str(PROJECT_ROOT / "ebay_collection.db"), timeout=30)
        row = conn.execute(
            "SELECT optimization FROM collected_products WHERE sku = ?",
            (sku,),
        ).fetchone()
        if not row:
            conn.close()
            return
        opt = {}
        raw = row[0]
        if raw:
            try:
                opt = json.loads(raw) if isinstance(raw, str) else dict(raw)
            except (TypeError, ValueError, json.JSONDecodeError):
                opt = {}
        if not isinstance(opt, dict):
            opt = {}
        opt["video_status"] = status
        if video_id:
            opt["video_id"] = video_id
        elif status == "UNSUPPORTED_SOURCE":
            opt.pop("video_id", None)
        conn.execute(
            "UPDATE collected_products SET optimization = ? WHERE sku = ?",
            (json.dumps(opt, ensure_ascii=False), sku),
        )
        conn.commit()
        conn.close()
    except Exception as exc:
        logger.warning(f"  Failed to persist video_status={status} for {sku}: {exc}")

def _try_fix_missing_aspect(error_msg: str, aspects: dict, category_id: str) -> bool:
    """Try to auto-fix a missing/invalid aspect error. Returns True if fixed."""
    return try_fix_publish_error(
        error_msg,
        aspects,
        category_id,
        EbayPublisher.CATEGORY_REQUIRED_ASPECTS,
        MEASUREMENT_ASPECT_KEYS,
        log=lambda message: logger.info(f"  {message}"),
        allow_template_defaults=False,
    )


def _try_fix_missing_product_identifier(error_msg: str, aspects: dict) -> bool:
    """Add eBay US's official unavailable text after an explicit missing-ID error."""
    msg = error_msg or ""
    if re.search(r"<BrandMPN>\s+is\s+(?:invalid|missing)", msg, re.IGNORECASE) or re.search(
        r"Manufacturer\s+Part\s+Number\s+is\s+missing", msg, re.IGNORECASE
    ) or re.search(r"\bMPN\s+(?:field\s+)?is\s+missing\b", msg, re.IGNORECASE):
        aspects["MPN"] = [PRODUCT_IDENTIFIER_UNAVAILABLE_TEXT]
        aspects["Manufacturer Part Number"] = [PRODUCT_IDENTIFIER_UNAVAILABLE_TEXT]
        logger.info(
            f"  [FIX] MPN/Manufacturer Part Number is required but unavailable; "
            f"using eBay US identifier text '{PRODUCT_IDENTIFIER_UNAVAILABLE_TEXT}'"
        )
        return True

    for aspect_name in ("UPC", "EAN", "ISBN"):
        if re.search(rf"\b{aspect_name}\s+field\s+is\s+missing\b", msg, re.IGNORECASE):
            aspects[aspect_name] = [PRODUCT_IDENTIFIER_UNAVAILABLE_TEXT]
            logger.info(
                f"  [FIX] {aspect_name} is required but unavailable; "
                f"using eBay US identifier text '{PRODUCT_IDENTIFIER_UNAVAILABLE_TEXT}'"
            )
            return True
    return False


# ═══════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="Batch publish READY products to eBay")
    parser.add_argument('--dry-run', action='store_true', help='Preview without publishing')
    parser.add_argument('--sku', type=str, help='Publish single SKU only')
    parser.add_argument('--sku-list', type=str,
                        help='Comma-separated READY SKU allowlist; preserves the given order')
    parser.add_argument('--enrich-only', action='store_true', help='Only enrich dimensions + pricing, no publish')
    parser.add_argument('--limit', type=int, default=0,
                        help='Max products to publish this run (0 = all; safety cap for auto-publish)')
    args = parser.parse_args()

    if args.sku and args.sku_list:
        parser.error('--sku and --sku-list are mutually exclusive')

    logger.info("=" * 60)
    mode = '(DRY RUN)' if args.dry_run else ('(ENRICH ONLY)' if args.enrich_only else '')
    logger.info(f"eBay Batch Publisher {mode}")
    logger.info(f"Log: {LOG_FILE}")
    logger.info("=" * 60)

    sku_filters = None
    if args.sku_list:
        sku_filters = [s.strip() for s in args.sku_list.split(',') if s.strip()]
    products = get_ready_products(args.sku, sku_filters=sku_filters)
    if not products:
        logger.info("No READY products to publish.")
        return

    if args.limit and args.limit > 0 and len(products) > args.limit:
        logger.info(f"Limiting to first {args.limit} of {len(products)} READY products (--limit)")
        products = products[:args.limit]

    logger.info(f"Products: {len(products)}\n")

    # ── Enrich-only mode ──
    if args.enrich_only:
        enriched, no_data = 0, 0
        for i, product in enumerate(products, 1):
            sku = product['sku']
            logger.info(f"[{i}/{len(products)}] {sku}")
            dajian_dims = enrich_product_dimensions(product)
            if dajian_dims:
                enriched += 1
            else:
                no_data += 1
            # Also log smart price
            title, _ = normalize_listing_title_for_ebay(
                product.get('optimization', {}).get('title', '') or product.get('title', ''),
                source_title=product.get('title', ''),
            )
            market_p = fetch_market_price(title)
            smart_price = calculate_smart_final_price(product, market_p)
            current_price = product.get('suggested_price', 0) or product.get('price', 0)
            if abs(smart_price - current_price) > 0.5:
                logger.info(f"  [PRICE] Would change: ${current_price:.2f} → ${smart_price:.2f}")
        logger.info(f"\nEnrich complete: {enriched} enriched, {no_data} no API data, total={len(products)}")
        return

    success, fail = 0, 0
    results = []

    for i, product in enumerate(products, 1):
        sku = product['sku']
        title = (product.get('optimization', {}).get('title', '') or product.get('title', ''))[:60]
        price = product.get('suggested_price', 0) or product.get('price', 0)

        logger.info(f"[{i}/{len(products)}] {sku}")
        logger.info(f"  Title: {title}...")
        logger.info(f"  Price: ${price:.2f}")

        try:
            result = publish_single_product(product, dry_run=args.dry_run)
        except MediaApiScopeError as e:
            logger.error(f"  MEDIA SCOPE: {e}")
            result = {"status": "error", "message": str(e), "action": "abort_media_scope"}
        except Exception as e:
            logger.error(f"  UNHANDLED: {e}")
            logger.error(traceback.format_exc())
            result = {"status": "error", "message": str(e)[:300]}

        result['sku'] = sku
        results.append(result)

        if result['status'] == 'success':
            success += 1
            logger.info(f"  OK: {result['message']}\n")
        elif result['status'] == 'dry_run':
            logger.info(f"  DRY: {result['message']}\n")
        else:
            fail += 1
            logger.error(f"  FAIL: {result['message']}\n")

        if is_media_scope_abort(result):
            logger.error(
                "Media API scope refused; stopping batch: %s",
                result.get("message"),
            )
            break

        if is_tree_unavailable_hold(result):
            logger.error(
                "Category tree unavailable; stopping batch: %s",
                result.get("message"),
            )
            break

        if not args.dry_run and i < len(products):
            time.sleep(PUBLISH_DELAY_SECS)

    # ── Summary ──
    logger.info("=" * 60)
    logger.info("COMPLETE")
    logger.info(f"  Success: {success}  |  Failed: {fail}  |  Total: {len(products)}")
    logger.info("=" * 60)

    results_file = LOG_DIR / f"publish_results_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    with open(results_file, 'w', encoding='utf-8') as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    logger.info(f"Results: {results_file}")

    if fail > 0:
        logger.info("\nFailed:")
        for r in results:
            if r['status'] == 'error':
                logger.info(f"  {r['sku']}: {r['message'][:120]}")
        # Scheduler treats exit 2 as partial_success (per-SKU QC/category/price
        # or image-upload blocks). Only a Media API scope abort is exit 1.
        if any(is_media_scope_abort(r) for r in results):
            return 1
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except Exception as e:
        logging.error(f"FATAL: {e}")
        logging.error(traceback.format_exc())
        sys.exit(1)
