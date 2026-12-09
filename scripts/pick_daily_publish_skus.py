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
from src.utils.category_decision import _category_index, prepublish_category_check  # noqa: E402
from src.utils.copy_skip_gate import seller_is_blacklisted  # noqa: E402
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


def _classify_error_tier(raw_logs: object, now_utc: datetime) -> tuple[int, bool]:
    """Return ``(priority_tier, in_cooldown)`` from trailing publish ``[ERROR ...]`` logs.

    Tier 0 = clean / re-analyzed READY (0 trailing errors);
    Tier 1 = 1 recent non-fee error (tried after clean Tier 0 items);
    Cooldown = >=2 consecutive errors or single-hit blockers
    (``fee_preview_unavailable`` / ``manual confirmation required``) within 72h.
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
    cutoff = now_utc - timedelta(hours=72)

    for entry in reversed(logs):
        text = str(entry or "").strip()
        if not text.startswith("[ERROR"):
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
        if ts is not None and ts < cutoff:
            break
        streak += 1
        if "fee_preview_unavailable" in text or "manual confirmation required" in text:
            latest_single_cooldown = True

    if streak == 0:
        return (0, False)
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
            SELECT sku, title, stock, attributes, specs, description, optimization, logs
            FROM collected_products
            WHERE status IN ('READY', 'READY_TO_PUBLISH')
              AND COALESCE(stock, 0) >= ?
            ORDER BY COALESCE(created_at, '') DESC, COALESCE(stock, 0) DESC, sku ASC
            """,
            (int(min_stock),),
        ).fetchall()

        tiered_eligible: list[tuple[int, int, str, int]] = []
        for idx, row in enumerate(rows):
            sku = str(row["sku"] or "").strip()
            if not sku or seller_is_blacklisted(sku):
                continue
            tier, cooled = _classify_error_tier(row["logs"], now_utc)
            if cooled and not include_cooldown:
                continue
            opt = json.loads(row["optimization"] or "{}") if isinstance(row["optimization"], str) else (row["optimization"] or {})
            attrs = json.loads(row["attributes"] or "{}") if isinstance(row["attributes"], str) else (row["attributes"] or {})
            specs = json.loads(row["specs"] or "{}") if isinstance(row["specs"], str) else (row["specs"] or {})
            cid = str(opt.get("categoryId") or "").strip()
            cname = str(opt.get("categoryName") or "").strip()
            if not cid or cid in blacklist_ids:
                continue
            title = opt.get("title") or row["title"] or ""
            desc = row["description"] or ""
            verdict = prepublish_category_check(
                sku=sku,
                category_id=cid,
                category_name=cname,
                title=title,
                attributes=attrs,
                description=desc,
                store="Main",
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
            tiered_eligible.append((tier, idx, sku, int(row["stock"] or 0)))

        tiered_eligible.sort(key=lambda item: (item[0], item[1]))
        eligible = [(sku, stock) for _tier, _idx, sku, stock in tiered_eligible]
        target = max(1, int(limit))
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
