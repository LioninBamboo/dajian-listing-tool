#!/usr/bin/env python3
"""Select high-yield salvageable ERROR SKUs purely from local SQLite (zero API calls)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.services.auto_technical_prompt import resolve_effective_listing_profile  # noqa: E402
from src.utils.copy_skip_gate import seller_is_blacklisted  # noqa: E402
from src.utils.store_profile import get_store_profile  # noqa: E402

_HARD_SKIP_MARKERS = (
    "copy_skip",
    "far_above_market",
    "gp_dup_main",
    "fee_nonzero",
    "high_insertion_fee",
    "high_fee_category",
    "out of stock",
    "package geometry suggests a flat-pack product",
    "missing measurement aspect",
    "does not contain the item length",
    "no matching qty evidence",
    "foldable/collapsible",
)

_HIGH_YIELD_MARKERS = (
    "an attempt has been made to start a new process",
    "missing categoryid",
    "implausible",
    "missing category",
    "description missing store brand banner",
)

_RETRYABLE_QC_MARKERS = (
    "unsupported claim:",
    "[factsheet]",
    "aspect_value_not_allowed",
    "unsourced_required_aspect",
    "semantic_",
)


def classify_error_row(sku: str, stock: int | None, logs: list) -> int | None:
    """Return salvage priority (0=highest, 1=retryable QC) or None to skip."""
    if not sku or seller_is_blacklisted(sku):
        return None
    if stock is not None and int(stock) <= 0:
        return None
    joined = " | ".join(str(x) for x in logs)
    low_all = joined.lower()
    if "salvaged error->collected" in low_all:
        return None
    last_low = str(logs[-1] if logs else "").lower()
    if not last_low:
        return None
    if any(m in last_low for m in _HARD_SKIP_MARKERS):
        return None
    if any(m in last_low for m in _HIGH_YIELD_MARKERS):
        return 0
    if any(m in last_low for m in _RETRYABLE_QC_MARKERS):
        return 1
    return None


def pick_salvage_skus(
    *,
    limit: int = 15,
    min_stock: int = 5,
    mode: str = "all",
    reset: bool = False,
    stats_only: bool = False,
) -> list[str]:
    db_path = PROJECT_ROOT / "ebay_collection.db"
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        base_profile = get_store_profile()
        rows = conn.execute(
            """
            SELECT sku, title, stock, logs, description
            FROM collected_products
            WHERE status = 'ERROR'
            ORDER BY id DESC
            """
        ).fetchall()
        tier0: list[str] = []
        tier1: list[str] = []
        for sku, title, stock, logs_raw, desc in rows:
            if stock is not None and int(stock) < min_stock:
                continue
            if mode != "all":
                eff = resolve_effective_listing_profile(
                    base_profile,
                    title=title or "",
                    description=desc or "",
                )
                is_tool = eff is not base_profile
                if mode == "tool" and not is_tool:
                    continue
                if mode == "furniture" and is_tool:
                    continue
            logs = json.loads(logs_raw or "[]")
            tier = classify_error_row(str(sku or ""), stock, logs)
            if tier == 0:
                tier0.append(str(sku))
            elif tier == 1:
                tier1.append(str(sku))

        picked = (tier0 + tier1)[: max(0, limit)]
        if stats_only:
            print(f"tier0={len(tier0)} tier1={len(tier1)} total_salvageable={len(tier0) + len(tier1)}")
        if reset and picked and not stats_only:
            for sku in picked:
                row = conn.execute("SELECT logs FROM collected_products WHERE sku=?", (sku,)).fetchone()
                if not row:
                    continue
                logs = json.loads(row[0] or "[]")
                logs.append("Salvaged ERROR->COLLECTED for off-peak re-analysis")
                conn.execute(
                    "UPDATE collected_products SET status='COLLECTED', logs=? WHERE sku=?",
                    (json.dumps(logs, ensure_ascii=False), sku),
                )
            conn.commit()
        return picked
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Pick salvageable ERROR SKUs locally (0 API calls)")
    parser.add_argument("--limit", type=int, default=15)
    parser.add_argument("--min-stock", type=int, default=5)
    parser.add_argument("--mode", choices=("all", "tool", "furniture"), default="all")
    parser.add_argument("--reset", action="store_true", help="Reset picked SKUs ERROR->COLLECTED")
    parser.add_argument("--stats", action="store_true", help="Print counts without modifying DB")
    args = parser.parse_args()
    skus = pick_salvage_skus(
        limit=args.limit,
        min_stock=args.min_stock,
        mode=args.mode,
        reset=args.reset,
        stats_only=args.stats,
    )
    print(",".join(skus))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
