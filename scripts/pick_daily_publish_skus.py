"""Select clean, in-stock READY SKUs for daily automated publishing."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

load_dotenv(PROJECT_ROOT / ".env")

from src.clients.dajian_client import DaJianClient, extract_available_inventory_quantity  # noqa: E402
from src.services.auto_technical_prompt import resolve_effective_listing_profile  # noqa: E402
from src.services.ebay_category_matcher import EbayCategoryMatcher  # noqa: E402
from src.utils.category_decision import _category_index, prepublish_category_check  # noqa: E402
from src.utils.copy_skip_gate import (  # noqa: E402
    CARGO_COST_REASONS,
    evaluate_goods_value_cap,
    seller_is_blacklisted,
)
from src.utils.listing_quality_gate import blocking_issue_messages, validate_listing_quality  # noqa: E402
from src.utils.store_profile import get_store_profile  # noqa: E402


def _load_high_fee_ids(path: Path) -> set[str]:
    if not path.exists():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    ids = {str(x).strip() for x in (data.get("categoryIds") or []) if str(x).strip()}
    for entry in data.get("categories") or []:
        cid = str((entry or {}).get("category_id") or "").strip()
        if cid:
            ids.add(cid)
    return ids


def _verify_and_sync_live_stock(
    conn: sqlite3.Connection,
    candidates: list[tuple[str, int]],
    *,
    limit: int,
    min_stock: int,
) -> list[str]:
    key = os.getenv("DAJIAN_API_KEY", "").strip()
    secret = os.getenv("DAJIAN_API_SECRET", "").strip()
    if not key or not secret or not candidates:
        return [sku for sku, _ in candidates[:limit]]

    dj = DaJianClient(key, secret)
    now_iso = datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
    picked: list[str] = []
    dirty = False

    for start in range(0, len(candidates), 40):
        chunk = candidates[start : start + 40]
        chunk_skus = [sku for sku, _ in chunk]
        try:
            inv_list = dj.get_inventory(chunk_skus) or []
        except Exception:
            picked.extend(chunk_skus)
            if len(picked) >= limit:
                break
            continue
        inv_map = {
            str(entry.get("sku") or "").strip(): extract_available_inventory_quantity(entry)
            for entry in inv_list
            if isinstance(entry, dict)
        }
        for sku, db_stock in chunk:
            if sku not in inv_map:
                # Avoid false-dropping when an API chunk omits an item; batch_publish verifies individually.
                picked.append(sku)
            else:
                live_qty = inv_map[sku]
                if live_qty != int(db_stock):
                    conn.execute(
                        "UPDATE collected_products SET stock = ?, updated_at = ? WHERE sku = ?",
                        (int(live_qty), now_iso, sku),
                    )
                    dirty = True
                if live_qty >= int(min_stock):
                    picked.append(sku)
            if len(picked) >= limit:
                break
        if len(picked) >= limit:
            break

    if dirty:
        conn.commit()
    return picked[:limit]


_ERROR_TS_RE = re.compile(r"^\[ERROR\s+(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})")
_SINGLE_HIT_COOLDOWN_MARKERS = (
    "fee_preview_unavailable",
)
_NON_HEALING_COOLDOWN_MARKERS = (
    "manual confirmation required",
    "unsourced_required_aspect:",
    "aspect_value_not_allowed:",
    "aspect_draft_conflicts_gate:",
    "implausible category ",
    "type should be ",
    "[factsheet] ",
    "source supports foldable/collapsible",
)


def _decode_json_value(raw: object, fallback: object) -> object:
    if isinstance(raw, str):
        try:
            return json.loads(raw or "{}") if isinstance(fallback, dict) else json.loads(raw or "[]")
        except Exception:
            return fallback
    return raw if isinstance(raw, type(fallback)) else fallback


def _passes_local_publish_precheck(
    matcher: EbayCategoryMatcher,
    *,
    cid: str,
    title: str,
    source_title: str,
    desc: str,
    opt: dict,
    attrs: dict,
    specs: dict,
    imgs: list,
    vids: list,
) -> bool:
    """Zero-API deterministic preflight before burning live eBay/LLM tokens."""
    if cid and not matcher.is_category_plausible_for_text(title, cid, desc):
        return False
    issues = validate_listing_quality(
        opt,
        source_title=source_title,
        source_description=desc,
        attributes=attrs,
        specs=specs,
        images=imgs,
        videos=vids,
        category_matcher=matcher,
        listing_status="READY",
    )
    return not blocking_issue_messages(issues)


def _classify_error_tier(raw_logs: object, now_utc: datetime) -> tuple[int, bool]:
    """Return ``(priority_tier, in_cooldown)`` from trailing publish ``[ERROR ...]`` logs.

    Tier 0 = clean / re-analyzed READY (0 trailing errors);
    Tier 1 = 1 recent transient error (tried after clean Tier 0 items);
    Cooldown = >=2 consecutive errors or single-hit non-self-healing blockers
    within 72h.
    """
    try:
        logs = json.loads(raw_logs) if isinstance(raw_logs, str) else list(raw_logs or [])
    except Exception:
        logs = []
    if not isinstance(logs, list):
        logs = []

    streak = 0
    latest_ts: datetime | None = None
    latest_single_cooldown = False
    latest_long_cooldown = False
    cutoff = now_utc - timedelta(hours=72)
    long_cutoff = now_utc - timedelta(days=14)

    for entry in reversed(logs):
        text = str(entry or "").strip()
        if not text.startswith("[ERROR"):
            if text.lower().startswith("reset ready->collected for factsheet/aspect retry"):
                continue
            break
        match = _ERROR_TS_RE.match(text)
        ts: datetime | None = None
        if match:
            try:
                ts = datetime.fromisoformat(match.group(1).replace(" ", "T"))
            except ValueError:
                ts = None
        if latest_ts is None:
            latest_ts = ts
        if ts is not None and ts < long_cutoff:
            break
        low_text = text.lower()
        if any(marker in low_text for marker in _NON_HEALING_COOLDOWN_MARKERS):
            latest_long_cooldown = True
        if ts is not None and ts < cutoff:
            continue
        streak += 1
        if any(marker in low_text for marker in _SINGLE_HIT_COOLDOWN_MARKERS):
            latest_single_cooldown = True

    if streak == 0 and not latest_long_cooldown:
        return (0, False)
    if latest_long_cooldown and (latest_ts is None or latest_ts >= long_cutoff):
        return (2, True)
    recent = latest_ts is None or latest_ts >= cutoff
    if recent and (streak >= 2 or latest_single_cooldown):
        return (2, True)
    return (1, False)


def pick_skus(
    *,
    limit: int = 5,
    min_stock: int = 5,
    mode: str = "all",
    check_live_stock: bool = True,
    include_cooldown: bool = False,
) -> list[str]:
    """Return up to ``limit`` highest-stock READY SKUs passing fee, category & live stock gates."""
    db_path = PROJECT_ROOT / "ebay_collection.db"
    blacklist_ids = _load_high_fee_ids(PROJECT_ROOT / "data" / "config" / "high_fee_category_blacklist.json")
    flat = _category_index(None)
    base_profile = get_store_profile()
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)

    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT sku, title, price, stock, attributes, specs, description, optimization, images, videos, logs
            FROM collected_products
            WHERE status IN ('READY', 'READY_TO_PUBLISH')
              AND COALESCE(stock, 0) >= ?
            ORDER BY COALESCE(created_at, '') DESC, COALESCE(stock, 0) DESC, sku ASC
            """,
            (int(min_stock),),
        ).fetchall()

        tiered_eligible: list[tuple] = []
        for idx, row in enumerate(rows):
            sku = str(row["sku"] or "").strip()
            if not sku or seller_is_blacklisted(sku):
                continue
            tier, cooled = _classify_error_tier(row["logs"], now_utc)
            if cooled and not include_cooldown:
                continue
            opt = _decode_json_value(row["optimization"], {})
            attrs = _decode_json_value(row["attributes"], {})
            specs = _decode_json_value(row["specs"], {})
            cap_reasons, _ = evaluate_goods_value_cap(row["price"], specs=specs, attributes=attrs)
            if any(reason in CARGO_COST_REASONS for reason in cap_reasons):
                continue
            cid = str(opt.get("categoryId") or "").strip()
            cname = str(opt.get("categoryName") or "").strip()
            if not cid or cid in blacklist_ids:
                continue
            source_title = row["title"] or ""
            title = opt.get("title") or source_title
            desc = row["description"] or ""
            verdict = prepublish_category_check(
                sku=sku,
                category_id=cid,
                category_name=cname,
                title=title,
                attributes=attrs,
                description=desc,
                store=base_profile,
                index=flat,
            )
            if not verdict.ok:
                continue
            if mode != "all":
                eff = resolve_effective_listing_profile(
                    base_profile,
                    title=title,
                    description=desc,
                    attributes=attrs,
                    specs=specs,
                )
                is_tool = eff is not base_profile
                if mode == "tool" and not is_tool:
                    continue
                if mode == "furniture" and is_tool:
                    continue
            imgs = _decode_json_value(row["images"], [])
            vids = _decode_json_value(row["videos"], [])
            tiered_eligible.append(
                (tier, idx, sku, int(row["stock"] or 0), cid, title, source_title, desc, opt, attrs, specs, imgs, vids)
            )

        tiered_eligible.sort(key=lambda item: (item[0], item[1]))
        target = max(1, int(limit))
        precheck_cap = max(target * 3, 20) if check_live_stock else target
        matcher = EbayCategoryMatcher.__new__(EbayCategoryMatcher)
        matcher._path_cache = {}
        eligible: list[tuple[str, int]] = []
        for _tier, _idx, sku, stock, cid, title, source_title, desc, opt, attrs, specs, imgs, vids in tiered_eligible:
            if not _passes_local_publish_precheck(
                matcher,
                cid=cid,
                title=title,
                source_title=source_title,
                desc=desc,
                opt=opt,
                attrs=attrs,
                specs=specs,
                imgs=imgs,
                vids=vids,
            ):
                continue
            eligible.append((sku, stock))
            if len(eligible) >= precheck_cap:
                break
        if check_live_stock:
            return _verify_and_sync_live_stock(conn, eligible, limit=target, min_stock=int(min_stock))
        return [sku for sku, _ in eligible[:target]]
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Pick top clean READY SKUs for daily batch publish")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--min-stock", type=int, default=5)
    parser.add_argument("--mode", choices=("all", "furniture", "tool"), default="all")
    parser.add_argument("--skip-live-stock", action="store_true")
    parser.add_argument("--include-cooldown", action="store_true")
    args = parser.parse_args()
    skus = pick_skus(
        limit=args.limit,
        min_stock=args.min_stock,
        mode=args.mode,
        check_live_stock=not args.skip_live_stock,
        include_cooldown=args.include_cooldown,
    )
    print(",".join(skus))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
