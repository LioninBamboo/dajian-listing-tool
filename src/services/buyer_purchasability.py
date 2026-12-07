"""Can a buyer actually purchase this eBay listing right now?

Sell Inventory ``offer.listing.listingStatus == "OUT_OF_STOCK"`` is NOT a
reliable signal: after a quantity restore (inventory/offer PUT or Trading
ReviseInventoryStatus) eBay often leaves that flag stale until the next
``publishOffer``. 2026-12-06 main-store survey: 15 listings showed
OUT_OF_STOCK with inventory qty 2 while Browse said IN_STOCK, Trading said
Active/Quantity 2, and they were getting impressions.

Use :func:`is_buyer_purchasable` before acting on an OUT_OF_STOCK flag
(audits, health checks, "restore" writes, CRO rules). It asks the buyer-facing
Browse API first and falls back to Trading GetItem. ``purchasable`` is
``None`` when neither source gives a definite answer; callers that would
write on "not purchasable" must require an explicit ``False``.
"""
from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional
from xml.sax.saxutils import escape as xml_escape

logger = logging.getLogger(__name__)

BROWSE_PURCHASABLE_STATUSES = frozenset({"IN_STOCK", "LIMITED_STOCK"})
BROWSE_UNAVAILABLE_STATUSES = frozenset({"OUT_OF_STOCK"})
TRADING_ENDED_STATUSES = frozenset({"COMPLETED", "ENDED"})


@dataclass(frozen=True)
class PurchasabilityResult:
    purchasable: Optional[bool]  # None = undetermined
    source: str  # "browse" | "trading" | "none"
    status: str = ""  # raw status from the deciding source
    quantity: Optional[int] = None
    detail: str = ""


def _as_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def is_stale_out_of_stock_flag(offer: Optional[dict], inventory_item: Optional[dict]) -> bool:
    """True for the suspicious signature: Sell offer says OUT_OF_STOCK but
    the inventory item still holds quantity > 0. Such rows need
    :func:`is_buyer_purchasable` before anyone treats them as unbuyable."""
    listing = (offer or {}).get("listing") or {}
    if listing.get("listingStatus") != "OUT_OF_STOCK":
        return False
    ship = (((inventory_item or {}).get("availability") or {})
            .get("shipToLocationAvailability") or {})
    qty = _as_int(ship.get("quantity"))
    return qty is not None and qty > 0


def _browse_verdict(item: Dict[str, Any]) -> PurchasabilityResult:
    avail = item.get("estimatedAvailabilities") or []
    first = avail[0] if avail and isinstance(avail[0], dict) else {}
    status = str(first.get("estimatedAvailabilityStatus") or "").upper()
    qty = _as_int(first.get("estimatedAvailableQuantity"))
    if status in BROWSE_UNAVAILABLE_STATUSES:
        return PurchasabilityResult(False, "browse", status, qty)
    if status in BROWSE_PURCHASABLE_STATUSES:
        if qty == 0:
            return PurchasabilityResult(False, "browse", status, qty, "status in stock but quantity 0")
        return PurchasabilityResult(True, "browse", status, qty)
    return PurchasabilityResult(None, "browse", status, qty, "no usable estimatedAvailabilities")


def _hide_from_search(xml_text: str) -> tuple[bool, str]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return False, ""
    hidden, reason = False, ""
    for el in root.iter():
        name = el.tag.rsplit("}", 1)[-1]
        if name == "HideFromSearch" and (el.text or "").strip().lower() == "true":
            hidden = True
        elif name == "ReasonHideFromSearch":
            reason = (el.text or "").strip()
    return hidden, reason


def _trading_verdict(xml_text: str) -> PurchasabilityResult:
    from src.utils.sold_through_relist import parse_trading_item_xml

    snap = parse_trading_item_xml(xml_text)
    if snap is None:
        return PurchasabilityResult(None, "trading", "", None, "unparseable GetItem response")
    status = str(snap.get("listing_status") or "")
    available = snap.get("available")
    if status.upper() == "NOT_FOUND":
        # Ack Failure can be transient; never conclude "unbuyable" from it.
        return PurchasabilityResult(None, "trading", status, available, "GetItem returned no item")
    if status.upper() in TRADING_ENDED_STATUSES:
        return PurchasabilityResult(False, "trading", status, available, "listing ended")
    if status.upper() != "ACTIVE":
        return PurchasabilityResult(None, "trading", status, available, "unrecognized listing status")
    hidden, reason = _hide_from_search(xml_text)
    if hidden and reason.lower() == "outofstock":
        return PurchasabilityResult(False, "trading", status, available, "hidden from search: OutOfStock")
    if available is None:
        return PurchasabilityResult(None, "trading", status, None, "no quantity in GetItem")
    return PurchasabilityResult(available > 0, "trading", status, available)


def _default_browse_fetch(listing_id: str) -> Dict[str, Any]:
    from src.clients.ebay_browse_collector import fetch_item

    return fetch_item(listing_id)


def _default_trading_fetch(listing_id: str) -> str:
    import os

    from src.clients.ebay_client import EbayClient
    from src.clients.ebay_trading_client import EbayTradingClient
    from src.utils.sold_through_relist import trading_site_id

    ebay = EbayClient(
        os.getenv("EBAY_APP_ID"),
        os.getenv("EBAY_CERT_ID"),
        os.getenv("EBAY_DEV_ID"),
        env="production",
    )
    return EbayTradingClient(ebay).call(
        "GetItem",
        f"<ItemID>{xml_escape(str(listing_id))}</ItemID><DetailLevel>ReturnAll</DetailLevel>",
        site_id=trading_site_id(),
    )


def is_buyer_purchasable(
    listing_id: str,
    *,
    browse_fetch: Optional[Callable[[str], Dict[str, Any]]] = None,
    trading_fetch: Optional[Callable[[str], str]] = None,
    use_trading_fallback: bool = True,
) -> PurchasabilityResult:
    """Buyer-facing purchasability of an eBay listing (read-only).

    Browse getItem is authoritative when it answers; Trading GetItem is the
    fallback. Never raises: failures yield ``purchasable=None``.
    """
    listing_id = str(listing_id or "").strip()
    if not listing_id:
        return PurchasabilityResult(None, "none", detail="missing listing_id")

    notes = []
    try:
        result = _browse_verdict((browse_fetch or _default_browse_fetch)(listing_id) or {})
        if result.purchasable is not None:
            return result
        notes.append(f"browse: {result.detail}")
    except Exception as exc:  # noqa: BLE001 — fall through to Trading
        notes.append(f"browse error: {str(exc)[:120]}")
        logger.debug("Browse purchasability lookup failed for %s: %s", listing_id, exc)

    if use_trading_fallback:
        try:
            result = _trading_verdict((trading_fetch or _default_trading_fetch)(listing_id) or "")
            if result.purchasable is not None:
                return result
            notes.append(f"trading: {result.detail}")
        except Exception as exc:  # noqa: BLE001
            notes.append(f"trading error: {str(exc)[:120]}")
            logger.debug("Trading purchasability lookup failed for %s: %s", listing_id, exc)

    return PurchasabilityResult(None, "none", detail="; ".join(notes))
