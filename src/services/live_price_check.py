"""Compare the price buyers see with the price we think we set.

An Inventory ``PUT offer`` can succeed, and the offer can read back the new
price, while the live listing keeps the old one. 2026-12-31: 845 listings were
in that state. The offer read-back therefore proves the write was accepted, not
that buyers see it.

The main cause found: when a store-wide markdown sale ends, eBay resets each
item still in the sale to the "original price" it saved when the sale started,
which undoes price changes made while the sale ran. Of the GrovePop 2026-12-24
changes, all 47 items reset that way lost the change and all 27 others kept it.
So a change can also be lost up to two days after a clean read-back, and only a
store-wide comparison finds it.
"""
from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PRICE_TOLERANCE = 0.05
MARKDOWN_TYPES = {"MARKDOWN_SALE", "ITEM_PRICE_MARKDOWN"}


class _NotLive(str):
    """False-y sentinel: eBay took the write, buyers are not confirmed to see it."""

    __slots__ = ()

    def __bool__(self) -> bool:
        return False


PRICE_NOT_LIVE = _NotLive("not_live")


@dataclass(frozen=True)
class BuyerPrice:
    """``current`` is what buyers pay; ``base`` is the price before a sale discount.

    Only ``base`` is compared with the price we set. During a 5% sale an old
    price of 100 sells at 95, which would hide a cut to 95 that never landed.
    """

    current: float
    base: float

    def matches(self, expected: float, tolerance: float = PRICE_TOLERANCE) -> bool:
        return abs(self.base - float(expected)) <= tolerance


def _tag_price(text: str, tag: str) -> Optional[float]:
    match = re.search(rf"<{tag}\b[^>]*>\s*([0-9.]+)\s*</{tag}>", text)
    return float(match.group(1)) if match else None


def parse_buyer_price(payload: Any) -> Optional[BuyerPrice]:
    """Read the buyer price from a GetItem body."""
    text = str(payload or "")
    current = _tag_price(text, "CurrentPrice")
    if current is None:
        current = _tag_price(text, "StartPrice")
    if current is None:
        return None
    sale = re.search(r"<PromotionalSaleDetails>.*?</PromotionalSaleDetails>", text, re.S)
    original = _tag_price(sale.group(0), "OriginalPrice") if sale else None
    return BuyerPrice(current=current, base=original or current)


def running_markdown_sales(service=None) -> list[dict]:
    """Markdown sales running or paused now. A price change made during one is at risk.

    Raises RuntimeError when the list cannot be read. ``fetch_promotions``
    returns an empty list on an API failure, which would look like "no sale
    running" to a caller deciding whether it is safe to write.
    """
    if service is None:
        from src.services.ebay_discount_service import EbayDiscountService

        service = EbayDiscountService()
    sales: list[dict] = []
    offset = 0
    while True:
        response = service._api_request(
            "GET",
            f"{service.base}/sell/marketing/v1/promotion"
            f"?marketplace_id=EBAY_US&limit=200&offset={offset}",
        )
        if response is None or response.status_code != 200:
            status = "no response" if response is None else f"HTTP {response.status_code}"
            raise RuntimeError(f"cannot read running promotions ({status})")
        data = response.json()
        batch = data.get("promotions") or []
        sales.extend(
            {"name": p.get("name"), "end": p.get("endDate"), "id": p.get("promotionId")}
            for p in batch
            if p.get("promotionType") in MARKDOWN_TYPES
            and p.get("promotionStatus") in {"RUNNING", "PAUSED"}
        )
        offset += len(batch)
        if not batch or offset >= int(data.get("total") or 0):
            return sales


def load_target_prices(db_path: Path | str) -> list[dict]:
    """PUBLISHED rows with the price we last set."""
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT sku, listing_id, title, suggested_price, cost_breakdown "
            "FROM collected_products WHERE status = 'PUBLISHED' "
            "AND listing_id IS NOT NULL AND listing_id != ''"
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def find_price_drift(
    rows: Iterable[dict],
    live_prices: dict[str, BuyerPrice],
    tolerance: float = PRICE_TOLERANCE,
) -> list[dict]:
    """Rows whose buyer price differs from the price we last set, widest first."""
    drift = []
    for row in rows:
        live = live_prices.get(str(row.get("listing_id") or "").strip())
        try:
            target = float(row.get("suggested_price") or 0)
        except (TypeError, ValueError):
            target = 0.0
        if live is None or target <= 0 or live.matches(target, tolerance):
            continue
        drift.append({
            **row,
            "live_price": live.base,
            "target_price": target,
            "diff": round(target - live.base, 2),
            "pct": round((target / live.base - 1) * 100, 1),
        })
    return sorted(drift, key=lambda item: item["pct"])


def collect_price_drift(db_path: Path | str | None = None, *, trading=None, discount_service=None) -> dict:
    """Store-wide check. ``complete`` False means some listings were not read."""
    from src.services.listing_status_sync import fetch_all_active_listings

    rows = load_target_prices(db_path or PROJECT_ROOT / "ebay_collection.db")
    listings, _total, complete = fetch_all_active_listings(trading)
    live = {
        item.item_id: BuyerPrice(current=item.price, base=item.base_price or item.price)
        for item in listings
        if item.price
    }
    checked = [row for row in rows if str(row["listing_id"]).strip() in live]
    return {
        "published": len(rows),
        "checked": len(checked),
        "complete": complete,
        "drift": find_price_drift(checked, live),
        "markdown_running": running_markdown_sales(discount_service),
    }
