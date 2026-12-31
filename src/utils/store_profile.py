"""Per-instance store profile configuration.

Each deployment instance (main furniture account, auto-parts sub-account, ...)
carries its own ``config/store_profile.yaml``. All defaults below equal the
current main-account values, so a missing or partial YAML keeps existing
behavior byte-identical.

Usage:
    from src.utils.store_profile import get_store_profile
    profile = get_store_profile()
    profile.brand_name  # "AquaVerve" on the main instance
"""

from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Dict, Optional

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_DEFAULT_PROFILE_PATH = _PROJECT_ROOT / "config" / "store_profile.yaml"
# Untracked per-instance override: lets a sub-account checkout keep its own
# profile without dirtying the tracked default (which would conflict on pull).
_LOCAL_PROFILE_PATH = _PROJECT_ROOT / "config" / "store_profile.local.yaml"

_lock = threading.Lock()
_cached_profile: Optional["StoreProfile"] = None


@dataclass(frozen=True)
class StoreProfile:
    # Store identity
    brand_name: str = "AquaVerve"
    brand_tagline: str = "PREMIUM HOME FURNISHINGS"
    description_footer_line1: str = "✦ Ships from US Warehouse ✦"
    description_footer_line2: str = "Quality Guaranteed • Fast US Shipping • Trusted Seller"
    promotion_prefix: str = "AquaVerve Auto Sale"
    # What this instance sells. Used to sanity-check collected products against
    # the store they were sent to (see product_router). Kept separate from
    # template_style because a store's copy template can change independently of
    # what it sells (e.g. auto parts ran on the furniture template at first).
    store_kind: str = "furniture"   # furniture | auto | arttoy

    # The Sell-API marketplace for offers/policies. US selling is always EBAY_US —
    # the Inventory API rejects EBAY_MOTORS_US here ("Could not serialize field
    # [marketplaceId]", errorId 2004). Motors is a *catalog*, not a marketplace.
    ebay_marketplace_id: str = "EBAY_US"

    # Taxonomy category tree for category/aspect lookups. Independent of the
    # marketplace above: eBay Motors Parts & Accessories are listed ON EBAY_US
    # but their category ids (33651 Roof Racks, 33653 Trailer Hitches, ...) live
    # only in tree 100 and 400 in tree 0. Auto-parts instances set "100".
    category_tree_id: str = "0"

    # eBay account-owned identifiers
    merchant_location_key: str = "DAJIAN_LA_WAREHOUSE"
    fallback_fulfillment_policy_id: str = "321897899021"
    fallback_return_policy_id: str = "321896608021"
    fallback_payment_policy_id: str = "321896606021"

    # Quality-gate description markers (lowercase substrings)
    quality_banner_marker: str = "aquaverve"
    # 2026-07-22: was "california" — the store footer was changed to
    # "✦ Ships from US Warehouse ✦" on 7/15 but this marker was not updated,
    # so every rebuilt description failed has_footer and the rewrite pipeline
    # rejected 100% of candidates (zero pushes 7/17–7/22). Match on the stable
    # part of the footer instead of a city name.
    quality_footer_marker: str = "ships from"
    # furniture (default, main store) uses listing_quality_gate + FactSheet.
    # motors skips those furniture semantic rules and requires fitment instead.
    qc_profile: str = "furniture"  # furniture | motors | arttoy

    # Listing generation (v2). Defaults keep furniture/auto instances unchanged.
    template_style: str = "furniture_classic"   # furniture_classic | arttoy_hype
    footer_html: str = ""                        # whole-block footer; empty => line1/line2
    # Description-template theme colors (furniture navy/gold defaults). A
    # specialized instance (e.g. GrovePop garden) overrides these to REBRAND the
    # SAME mature furniture layout — banner/footer/accent — instead of maintaining
    # a separate template that drifts and breaks.
    theme_banner_from: str = "#0d1b2a"           # banner/footer gradient start (navy)
    theme_banner_to: str = "#1a365d"             # banner/footer gradient end
    theme_accent: str = "#d4af37"                # brand name + accents (gold)
    theme_ink: str = "#1a1a1a"                   # body text
    theme_section_bg: str = "#f8f9fa"            # title bar / package-includes bg
    theme_perfectfor_bg: str = "#f0f4f8"         # PERFECT FOR block bg
    banned_terms: tuple = ()                     # hard-blocked terms (empty => guard is a no-op)
    # True (furniture/auto): stamp the store brand as the product Brand aspect —
    # generic goods carry the house brand. False (art toys): each item keeps its
    # own IP/brand from the source; a missing Brand defaults to "Unbranded".
    force_house_brand: bool = True

    # Pricing (v2). cost_plus = existing PricingEngine model (furniture/auto).
    # undercut = blind-box: price a hair under the collected source listing.
    pricing_strategy: str = "cost_plus"          # cost_plus | undercut
    undercut_pct: float = 0.03                   # fraction below the collected source TOTAL (price+shipping)
    undercut_min_abs: float = 0.0                # also at least this many $ below source total
    price_ends_99: bool = False                  # round to a .99 psychological price
    # How the undercut TOTAL is split into item price vs shipping shown to buyer.
    # free  = list price = total, shipping $0 (Best Match friendly). fixed = charge
    # fixed_shipping_amount, item price = total - shipping (category-norm, protects
    # outbound cost on remorse returns).
    shipping_model: str = "free"                 # free | fixed
    fixed_shipping_amount: float = 8.99          # used only when shipping_model == fixed

    # Listing channel. "inventory" = Sell Inventory API (furniture/general, the
    # default and only path that works for tree-0 categories). "trading" = legacy
    # Trading API AddFixedPriceItem — REQUIRED for eBay Motors parts categories,
    # which the Inventory API rejects (errorId 25005). Auto-parts instances that
    # list into Motors set this to "trading".
    listing_channel: str = "inventory"   # inventory | trading
    # eBay Trading SiteID for the trading channel. 0 = eBay.com US, 100 = eBay
    # Motors US. Only consulted when listing_channel == "trading".
    ebay_site_id: str = "0"
    # Ship-from shown on Trading listings (the Inventory API takes this from the
    # merchant location instead). Defaults to the main LA warehouse.
    warehouse_location: str = "Los Angeles, CA"
    warehouse_postal: str = "90001"
    # Return policy for eBay Motors PARTS & ACCESSORIES publishes (the Trading
    # channel). eBay MANDATES 30-day, SELLER-paid return shipping for Motors P&A,
    # so a buyer-paid return policy is rejected at publish. Everything else — the
    # furniture main store, tools, any non-Motors listing — uses the buyer-paid
    # fallback_return_policy_id (30-day). Empty => fall back to that same id.
    motors_return_policy_id: str = ""

    # Local server
    server_port: int = 8000
    # Optional operator backup root for sku_field_edit. Empty => tool default.
    sku_edit_backup_dir: str = ""

    # Scheduler profile. "full" = main-store cadence (MI/CRO/listing audit/…).
    # "ops" = sub-store lean cadence (inventory sync + ghost recovery + order recheck only).
    scheduler_profile: str = "full"  # full | ops
    # Windows Named Mutex for scheduler_daemon. Empty => main-store default.
    scheduler_mutex_name: str = ""
    # Opt-in ops slices. Defaults stay False so a sub-store that has not
    # flipped them keeps the lean inventory-only cadence, and the main
    # store (scheduler_profile=full) ignores these flags.
    scheduler_enable_qc_autofix: bool = False
    scheduler_enable_ads: bool = False
    # Opt-in automatic Promoted Listings bid *raises* and the 10:25 promote job.
    # Default / absent = False on every store (PR #45):
    # - task_cro_promote skips entirely
    # - task_smart_bid runs with --no-raises (lowers / no-ops still apply)
    # Main AquaVerve additionally blocks ad_restore, ads_enroll, and a queued
    # promote while this flag is false (see scheduled_ad_create_blocked).
    # Other brands keep the previous ad path when the key is absent.
    # Flip in store_profile.local.yaml only. Manual CLI remains available.
    # bid_rollback and ad removal stay on.
    scheduler_enable_cro_promote: bool = False
    # Opt-in scheduled ad_restore on Main AquaVerve without bid raises.
    # ad_restore only enrolls unpromoted live listings at the base 5% rate via
    # create_ad_safe (margin + blacklist guards). It never raises a bid, so it
    # does not need scheduler_enable_cro_promote. Default False keeps the
    # PR #49 behaviour; ads_enroll and queued promote stay on the promote flag.
    scheduler_enable_ad_restore: bool = False
    # Automatic 5% store sale (scripts/auto_rotate_promotions.py). Default True
    # keeps the rotation. False: the script creates no new sale; --force-new
    # still works by hand. Each sale's end resets listing prices to what they
    # were before it, which undid price cuts (2026-12-31).
    scheduler_enable_promotion_rotate: bool = True
    # Opt-in eBay End / Relist / revive. Default / absent = False:
    # scripts/cro_relist_lifecycle.py --execute refuses (non-zero, no eBay).
    # --detect / --evaluate stay local-only. Flip in store_profile.local.yaml only.
    scheduler_enable_cro_relist: bool = False
    # Explicit ops allowlist. Empty on an ops profile => {ops_daily, order_recheck}.
    # The main full/daily profile ignores this field (unrestricted).
    scheduler_allowed_jobs: tuple = ()
    # Daily time (HH:MM) for ops_daily on sub-stores. Defaults to "09:30" so
    # tests/unconfigured ops instances keep the historical slot; staggers
    # sub-stores ahead of Main's 09:30 daily_tasks when set in local yaml.
    scheduler_ops_daily_time: str = "09:30"

    @property
    def brand_name_lower(self) -> str:
        return self.brand_name.lower()

    @property
    def server_base_url(self) -> str:
        return f"http://localhost:{self.server_port}"

    @property
    def streamlit_port(self) -> int:
        """Derived UI port: 8501 for Main (:8000), 8502 for :8001, 8503 for :8002."""
        from src.utils.store_ports import derive_streamlit_port

        return derive_streamlit_port(self.server_port)

    def fallback_listing_policies(self) -> Dict[str, str]:
        return {
            "fulfillmentPolicyId": self.fallback_fulfillment_policy_id,
            "returnPolicyId": self.fallback_return_policy_id,
            "paymentPolicyId": self.fallback_payment_policy_id,
        }

    def motors_listing_policies(self) -> Dict[str, str]:
        """Policies for a Motors P&A (Trading) publish: seller-paid returns.

        Same fulfillment/payment as the fallback, but the return policy is the
        Motors seller-paid one (eBay mandates it for Parts & Accessories). Falls
        back to the buyer-paid return id when no Motors return policy is set, so
        non-auto instances are unaffected.
        """
        policies = self.fallback_listing_policies()
        if self.motors_return_policy_id:
            policies["returnPolicyId"] = self.motors_return_policy_id
        return policies

    @property
    def banned_terms_lower(self) -> tuple:
        return tuple(t.lower() for t in self.banned_terms)

    @property
    def is_motors(self) -> bool:
        """True when this instance lists against the eBay Motors catalog."""
        return str(self.category_tree_id) == "100"

    @property
    def default_brand(self) -> str:
        """Brand to use when an item has none.

        Generic-goods instances stamp the house brand; art-toy instances keep
        per-item IP and fall back to "Unbranded" rather than the store name.
        """
        return self.brand_name if self.force_house_brand else "Unbranded"

    @property
    def is_ops_scheduler(self) -> bool:
        return str(self.scheduler_profile or "full").strip().lower() == "ops"

    @property
    def ops_qc_autofix_enabled(self) -> bool:
        """True only on an ops instance that opted into the QC autofix slice."""
        return self.is_ops_scheduler and bool(self.scheduler_enable_qc_autofix)

    @property
    def ops_ads_enabled(self) -> bool:
        """True only on an ops instance that opted into the ads/marketing slice."""
        return self.is_ops_scheduler and bool(self.scheduler_enable_ads)

    @property
    def cro_promote_scheduler_enabled(self) -> bool:
        """True when any store may run scheduled cro_promote or bid raises.

        Absent or false skips ``task_cro_promote`` and passes ``--no-raises``
        to ``task_smart_bid`` on every store. Ad creation jobs
        (``task_ad_restore``, ``task_ads_enroll``, queued ``promote``) are
        not gated here; Main uses ``scheduled_ad_create_blocked``.
        """
        return bool(self.scheduler_enable_cro_promote)

    @property
    def scheduled_ad_create_blocked(self) -> bool:
        """Block scheduled ad creation only on Main AquaVerve.

        Identity is ``brand_name == "AquaVerve"``, the same check
        ``resolved_scheduler_mutex_name`` uses for the historical Main mutex.
        The flag defaults false and tracked ``config/store_profile.yaml``
        does not set ``scheduler_enable_cro_promote``, so Main is blocked
        with no yaml edit. AquaRides, GrovePop, and any other brand keep
        the previous ``ad_restore`` / ``ads_enroll`` / queued-promote path
        even when the key is absent. Explicit ``true`` on Main unblocks
        those jobs.
        """
        if self.brand_name != "AquaVerve":
            return False
        return not bool(self.scheduler_enable_cro_promote)

    @property
    def scheduled_ad_restore_blocked(self) -> bool:
        """Block the scheduled ad_restore job only on Main AquaVerve.

        Either ``scheduler_enable_ad_restore`` (base-rate enroll only) or
        ``scheduler_enable_cro_promote`` unblocks it. Other brands are never
        blocked here (same as ``scheduled_ad_create_blocked``).
        """
        if not self.scheduled_ad_create_blocked:
            return False
        return not bool(self.scheduler_enable_ad_restore)

    @property
    def cro_relist_scheduler_enabled(self) -> bool:
        """True when ``--execute`` may End, Relist, or revive on eBay.

        ``--detect`` / ``--evaluate`` stay local-only either way.
        Absent or false = fail-closed. Applies on any scheduler_profile.
        """
        return bool(self.scheduler_enable_cro_relist)

    @property
    def resolved_scheduler_allowed_jobs(self) -> frozenset[str] | None:
        """Fail-closed allowlist for ops; None means unrestricted (main/full).

        An ops profile with a missing, empty, or unknown allowlist schedules
        only ``ops_daily`` and ``order_recheck``. Unknown ``scheduler_profile``
        values stay unrestricted so a Main typo cannot shrink the furniture
        cadence.
        """
        name = str(self.scheduler_profile or "full").strip().lower()
        if name in {"full", "daily", ""}:
            return None
        if name != "ops":
            return None
        explicit = tuple(
            str(job).strip()
            for job in (self.scheduler_allowed_jobs or ())
            if str(job).strip()
        )
        if not explicit:
            return frozenset(DEFAULT_OPS_ALLOWED_JOBS)
        unknown = [job for job in explicit if job not in KNOWN_SCHEDULER_JOBS]
        if unknown:
            return frozenset(DEFAULT_OPS_ALLOWED_JOBS)
        return frozenset(explicit)

    def job_is_allowed(self, job_name: str) -> bool:
        allow = self.resolved_scheduler_allowed_jobs
        if allow is None:
            return True
        return str(job_name or "").strip() in allow

    @property
    def resolved_ops_daily_time(self) -> str:
        """Validated HH:MM schedule time for ops_daily; falls back to 09:30."""
        raw = str(self.scheduler_ops_daily_time or "").strip()
        if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", raw):
            return raw
        return "09:30"

    def resolved_scheduler_mutex_name(self) -> str:
        """Kernel mutex name for scheduler_daemon (one per store instance)."""
        explicit = str(self.scheduler_mutex_name or "").strip()
        if explicit:
            return explicit
        # Main store keeps the historical mutex; sub-stores must set explicitly
        # or derive from brand to avoid cross-instance exclusion.
        if self.brand_name == "AquaVerve":
            return "Global\\DajianSchedulerDaemonMutex"
        safe = "".join(ch if ch.isalnum() else "" for ch in self.brand_name) or "SubStore"
        return f"Global\\{safe}SchedulerDaemonMutex"


_SECTION_FIELD_MAP = {
    "store": {
        "store_kind",
        "brand_name",
        "brand_tagline",
        "description_footer_line1",
        "description_footer_line2",
        "promotion_prefix",
    },
    "ebay": {
        "ebay_marketplace_id",
        "category_tree_id",
        "listing_channel",
        "ebay_site_id",
        "warehouse_location",
        "warehouse_postal",
        "merchant_location_key",
        "fallback_fulfillment_policy_id",
        "fallback_return_policy_id",
        "fallback_payment_policy_id",
        "motors_return_policy_id",
    },
    "quality_gate": {
        "quality_banner_marker",
        "quality_footer_marker",
        "qc_profile",
    },
    "listing": {
        "template_style",
        "footer_html",
        "banned_terms",
        "force_house_brand",
        "theme_banner_from",
        "theme_banner_to",
        "theme_accent",
        "theme_ink",
        "theme_section_bg",
        "theme_perfectfor_bg",
    },
    "pricing": {
        "pricing_strategy",
        "undercut_pct",
        "undercut_min_abs",
        "price_ends_99",
        "shipping_model",
        "fixed_shipping_amount",
    },
    "server": {
        "server_port",
        "sku_edit_backup_dir",
        "scheduler_profile",
        "scheduler_mutex_name",
        "scheduler_enable_qc_autofix",
        "scheduler_enable_ads",
        "scheduler_enable_cro_promote",
        "scheduler_enable_ad_restore",
        "scheduler_enable_promotion_rotate",
        "scheduler_enable_cro_relist",
        "scheduler_allowed_jobs",
        "scheduler_ops_daily_time",
    },
}

# YAML keys inside each section may omit the section-derived prefix,
# e.g. quality_gate.banner_marker -> quality_banner_marker.
_SECTION_KEY_ALIASES = {
    "ebay": {
        "marketplace_id": "ebay_marketplace_id",
    },
    "quality_gate": {
        "banner_marker": "quality_banner_marker",
        "footer_marker": "quality_footer_marker",
    },
    "server": {
        "port": "server_port",
    },
}


_INT_FIELDS = {"server_port"}
_FLOAT_FIELDS = {"undercut_pct", "undercut_min_abs", "fixed_shipping_amount"}
_BOOL_FIELDS = {
    "price_ends_99",
    "force_house_brand",
    "scheduler_enable_qc_autofix",
    "scheduler_enable_ads",
    "scheduler_enable_cro_promote",
    "scheduler_enable_ad_restore",
    "scheduler_enable_promotion_rotate",
    "scheduler_enable_cro_relist",
}
_TUPLE_FIELDS = {"banned_terms", "scheduler_allowed_jobs"}

DEFAULT_OPS_ALLOWED_JOBS = ("ops_daily", "order_recheck")
KNOWN_SCHEDULER_JOBS = frozenset(
    {
        "ops_daily",
        "order_recheck",
        "smart_reprice",
        "ad_restore",
        "blacklist_cleanup",
        "guard_anomaly",
        "ads_enroll",
        "smart_bid",
        "bid_rollback",
        "promotion_rotate",
        "source_refresh",
        "listing_audit",
        "source_aspect_autofix",
        "semantic_rewrite",
        "missing_video_autofix",
    }
)


# Quoted / padded / flow-map ``scheduler_profile: ops`` (not ops_daily).
_SCHEDULER_PROFILE_OPS_RE = re.compile(
    r"""(?ix)
    scheduler_profile
    \s*:\s*
    (?:['"]\s*)?
    ops
    (?:\s*['"])?
    (?=\s|$|[,}\]#])
    """
)


def peek_yaml_says_ops(*paths: os.PathLike | str) -> bool:
    """True when a profile file text says ``scheduler_profile: ops``.

    Used when the YAML is unreadable: fail closed to the two ops jobs instead
    of loading the Main furniture cadence on a GrovePop checkout.

    Accepts ``ops``, ``"OPS "``, ``'ops'``, and flow maps such as
    ``{scheduler_profile: ops}``.
    """
    candidates = [Path(p) for p in paths if p]
    if not candidates:
        env_path = os.getenv("STORE_PROFILE_PATH")
        if env_path:
            candidates.append(Path(env_path))
        candidates.extend((_LOCAL_PROFILE_PATH, _DEFAULT_PROFILE_PATH))
    for path in candidates:
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        uncommented = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
        if _SCHEDULER_PROFILE_OPS_RE.search(uncommented):
            return True
    return False


def _coerce(field_name: str, value: Any) -> Any:
    if field_name in _INT_FIELDS:
        return int(value)
    if field_name in _FLOAT_FIELDS:
        return float(value)
    if field_name in _BOOL_FIELDS:
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}
    if field_name in _TUPLE_FIELDS:
        if isinstance(value, (list, tuple)):
            return tuple(str(v) for v in value if str(v).strip())
        # allow a single scalar or comma-separated string
        return tuple(t.strip() for t in str(value).split(",") if t.strip())
    return str(value)


def _flatten_yaml(data: Dict[str, Any]) -> Dict[str, Any]:
    """Map sectioned YAML onto flat StoreProfile field names."""
    valid_fields = {f.name for f in fields(StoreProfile)}
    flat: Dict[str, Any] = {}
    for section, entries in (data or {}).items():
        if not isinstance(entries, dict):
            continue
        aliases = _SECTION_KEY_ALIASES.get(section, {})
        allowed = _SECTION_FIELD_MAP.get(section, set())
        for key, value in entries.items():
            field_name = aliases.get(key, key)
            if field_name in allowed and field_name in valid_fields and value is not None:
                flat[field_name] = _coerce(field_name, value)
    return flat


class StoreProfileError(RuntimeError):
    """A store profile file exists but could not be loaded.

    Raised instead of silently falling back to defaults: on a sub-account
    checkout the defaults are ANOTHER instance's brand/policies, so a silent
    fallback would publish listings under the wrong store. Fail loud so the
    misconfiguration is fixed before anything goes live.
    """


def load_store_profile(path: Optional[os.PathLike] = None) -> StoreProfile:
    """Load a profile from YAML.

    Resolution order: explicit ``path`` > ``STORE_PROFILE_PATH`` env >
    ``config/store_profile.local.yaml`` > tracked ``config/store_profile.yaml``.

    No profile file present -> built-in defaults (equal to the main account).
    A file that is present but unreadable/unparsable -> StoreProfileError.
    Unknown keys are ignored so the tracked default can grow new fields safely.
    """
    if path:
        profile_path = Path(path)
    elif os.getenv("STORE_PROFILE_PATH"):
        profile_path = Path(os.getenv("STORE_PROFILE_PATH"))
    elif _LOCAL_PROFILE_PATH.exists():
        profile_path = _LOCAL_PROFILE_PATH
    else:
        profile_path = _DEFAULT_PROFILE_PATH
    if not profile_path.exists():
        return StoreProfile()

    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - environment guard
        raise StoreProfileError(
            f"pyyaml is required to read store profile {profile_path}; "
            "install requirements.txt. Refusing to fall back to default "
            "profile, which is another instance's brand."
        ) from exc

    try:
        with open(profile_path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise StoreProfileError(f"cannot read store profile {profile_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise StoreProfileError(
            f"store profile {profile_path} must be a mapping, got {type(data).__name__}"
        )
    return StoreProfile(**_flatten_yaml(data))


def get_store_profile() -> StoreProfile:
    """Process-wide cached profile."""
    global _cached_profile
    if _cached_profile is None:
        with _lock:
            if _cached_profile is None:
                _cached_profile = load_store_profile()
    return _cached_profile


def reset_store_profile_cache() -> None:
    """Test hook: force re-load on next get_store_profile()."""
    global _cached_profile
    with _lock:
        _cached_profile = None
