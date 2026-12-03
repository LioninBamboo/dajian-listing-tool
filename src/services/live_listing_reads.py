"""REST replacements for the shared Trading read paths (Trading sunset P1).

Each function returns the same shape as the Trading reader it replaces, so a
caller only swaps the import:

* ``fetch_all_active_listings``  ← ``listing_status_sync.fetch_all_active_listings``
  (GetMyeBaySelling ActiveList) — via Sell Feed ``LMS_ACTIVE_INVENTORY_REPORT``.
  The report covers Trading-created listings too and includes zero-quantity
  Out-of-Stock-Control listings, same as ActiveList.
* ``get_listing_snapshot``       ← ``sold_through_relist.parse_trading_item_xml``
  (GetItem status fields) — via Inventory ``getOffers``. Only Inventory-managed
  listings are visible; anything else returns ``NOT_FOUND`` so callers fail
  closed exactly as they do on a Trading NOT_FOUND.
* ``fetch_recent_orders``        ← ``scripts/order_source_recheck.fetch_recent_orders``
  (GetOrders) — via Fulfillment ``getOrders``.

Known REST/Trading differences (see docs/MIGRATION_TRADING_API_SUNSET.md):
* Inventory has no EndingReason. An ENDED offer maps to ``Completed`` with an
  empty ``ending_reason``; ``completed_because_sold`` then decides on
  ``quantity_sold`` alone, which is its existing fallback for Trading too.
* Offer ``listing.listingStatus`` OUT_OF_STOCK is still a live listing (it is
  in ActiveList), so it maps to ``Active`` — unless the offer itself is
  UNPUBLISHED (withdrawn), which means the listing ended.
* Quantity comes from the inventory_item, not the offer's availableQuantity
  (observed stale).
* Browse ``get_item_by_legacy_id`` answers 200 for ENDED listings too, so it
  is not a liveness check.
* Offer price is the pre-markdown price; nothing here returns price for that
  reason.
"""
from __future__ import annotations

import io
import logging
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import requests

from src.services.live_listing_coverage import LiveListing

logger = logging.getLogger(__name__)

API_BASE = "https://api.ebay.com"
FEED_TYPE_ACTIVE = "LMS_ACTIVE_INVENTORY_REPORT"

# Inventory offer listing.listingStatus → Trading SellingStatus.ListingStatus
_OFFER_STATUS_TO_TRADING = {
    "ACTIVE": "Active",
    "OUT_OF_STOCK": "Active",
    "ENDED": "Completed",
    "INACTIVE": "Ended",
}


class RestReader:
    """Tiny authenticated GET/POST helper with retry; injectable for tests."""

    def __init__(
        self,
        token_fn: Callable[[], str],
        session: Optional[requests.Session] = None,
        base: str = API_BASE,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.token_fn = token_fn
        self.session = session or requests.Session()
        self.base = base.rstrip("/")
        self.sleep = sleep

    def _headers(self, extra: Optional[dict] = None) -> dict:
        h = {"Authorization": f"Bearer {self.token_fn()}", "Accept": "application/json"}
        if extra:
            h.update(extra)
        return h

    def request(self, method: str, url: str, *, retries: int = 3, **kw) -> requests.Response:
        if url.startswith("/"):
            url = self.base + url
        headers = self._headers(kw.pop("headers", None))
        timeout = kw.pop("timeout", 60)
        last_exc: Optional[Exception] = None
        for attempt in range(retries):
            try:
                resp = self.session.request(method, url, headers=headers, timeout=timeout, **kw)
            except requests.RequestException as exc:
                last_exc = exc
            else:
                if resp.status_code not in (429, 500, 502, 503, 504):
                    return resp
                last_exc = RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
            if attempt < retries - 1:
                self.sleep(2 * (attempt + 1))
        raise RuntimeError(f"{method} {url} failed after {retries} attempts: {last_exc}")


def default_reader() -> RestReader:
    from src.services.ebay_auth import EbayOAuthService
    import os

    oauth = EbayOAuthService(os.getenv("EBAY_ENVIRONMENT", "PRODUCTION"))
    return RestReader(oauth.get_valid_token)


# ─── Active listings (Sell Feed) ───────────────────────────────────────────

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_active_inventory_report(xml_bytes: bytes) -> list[LiveListing]:
    """Parse an LMS_ACTIVE_INVENTORY_REPORT XML into LiveListing rows.

    Variation listings repeat the ItemID once per SKU; we keep the first row
    per ItemID, matching ActiveList's one-row-per-listing shape.
    """
    root = ET.fromstring(xml_bytes)
    out: list[LiveListing] = []
    seen: set[str] = set()
    for el in root.iter():
        if _local(el.tag) != "SKUDetails":
            continue
        fields = {_local(c.tag): (c.text or "").strip() for c in el}
        item_id = fields.get("ItemID", "")
        if not item_id or item_id in seen:
            continue
        seen.add(item_id)
        out.append(LiveListing(item_id=item_id, sku=fields.get("SKU", "")))
    return out


def _unzip_first(data: bytes) -> bytes:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            return z.read(names[0]) if names else b""
    except zipfile.BadZipFile:
        return data


def fetch_all_active_listings(
    reader: Optional[RestReader] = None,
    *,
    poll_interval: float = 5.0,
    timeout_s: float = 600.0,
) -> tuple[list[LiveListing], int, bool]:
    """REST twin of ``listing_status_sync.fetch_all_active_listings``.

    Returns (listings, total, fetch_complete). ``fetch_complete`` is False on
    any task failure/timeout — callers must then not treat a missing id as
    ended, same contract as the Trading version.
    """
    reader = reader or default_reader()
    try:
        resp = reader.request(
            "POST", "/sell/feed/v1/inventory_task",
            json={"feedType": FEED_TYPE_ACTIVE, "schemaVersion": "1.0"},
            headers={"Content-Type": "application/json"},
        )
        if resp.status_code not in (201, 202) or not resp.headers.get("Location"):
            logger.error("Feed inventory_task create failed: HTTP %s %s", resp.status_code, resp.text[:300])
            return [], 0, False
        task_url = resp.headers["Location"]

        waited = 0.0
        status = ""
        while waited <= timeout_s:
            st = reader.request("GET", task_url)
            status = str((st.json() if st.ok else {}).get("status") or "")
            if status in ("COMPLETED", "COMPLETED_WITH_ERROR", "FAILURE"):
                break
            reader.sleep(poll_interval)
            waited += poll_interval
        if status != "COMPLETED":
            logger.error("Feed active inventory task ended with status=%s", status or "TIMEOUT")
            return [], 0, False

        f = reader.request("GET", task_url.rstrip("/") + "/download_result_file", timeout=120)
        if not f.ok:
            logger.error("Feed result download failed: HTTP %s", f.status_code)
            return [], 0, False
        listings = parse_active_inventory_report(_unzip_first(f.content))
    except Exception as exc:  # network / parse
        logger.error("Feed active inventory fetch failed: %s", exc)
        return [], 0, False
    return listings, len(listings), True


# ─── Single-listing status snapshot (Inventory) ────────────────────────────

def snapshot_from_offers(offers: list[dict], item_id: str, inventory_qty: Optional[int] = None) -> dict:
    """Map Inventory offers for one SKU to the parse_trading_item_xml shape."""
    lid = str(item_id or "").strip()
    match = None
    for offer in offers or []:
        listing = offer.get("listing") or {}
        if str(listing.get("listingId") or "") == lid:
            match = offer
            break
    if match is None:
        return {"listing_status": "NOT_FOUND"}

    listing = match.get("listing") or {}
    raw_status = str(listing.get("listingStatus") or "").upper()
    sold = int(listing.get("soldQuantity") or 0)
    # inventory_item quantity matches Trading Quantity/ActiveList; the offer's
    # availableQuantity was observed stale (offer 1 vs live 2) on 2026-12-03.
    available = inventory_qty if inventory_qty is not None else match.get("availableQuantity")
    available = int(available) if available is not None else None
    quantity = (available + sold) if available is not None else None

    ending_reason = ""
    status = _OFFER_STATUS_TO_TRADING.get(raw_status, raw_status.title() or "NOT_FOUND")
    if str(match.get("status") or "").upper() == "UNPUBLISHED":
        # withdrawOffer leaves listing.listingStatus stale (e.g. OUT_OF_STOCK)
        # while Trading reports Completed/NotAvailable. A withdrawn offer is a
        # seller end, never a sold-through.
        status, ending_reason = "Completed", "NotAvailable"
    return {
        "item_id": lid,
        "sku": str(match.get("sku") or ""),
        "listing_status": status,
        "ending_reason": ending_reason,
        "quantity": quantity,
        "quantity_sold": sold,
        "available": available,
        "category_id": str(match.get("categoryId") or ""),
        "category_name": "",
        "offer_id": str(match.get("offerId") or ""),
        "marketplace_id": str(match.get("marketplaceId") or ""),
        "source": "inventory",
    }


def get_listing_snapshot(item_id: str, sku: str, reader: Optional[RestReader] = None) -> Optional[dict]:
    """REST twin of GetItem + parse_trading_item_xml for one listing.

    Returns None on transport failure (callers treat as unknown, not ended).
    ``sku`` is required: Inventory looks offers up by SKU, not ItemID.
    """
    if not str(sku or "").strip():
        return {"listing_status": "NOT_FOUND"}
    reader = reader or default_reader()
    try:
        r = reader.request("GET", "/sell/inventory/v1/offer", params={"sku": sku})
    except Exception as exc:
        logger.warning("getOffers(%s) failed: %s", sku, exc)
        return None
    if r.status_code == 404:
        return {"listing_status": "NOT_FOUND"}
    if not r.ok:
        logger.warning("getOffers(%s) HTTP %s", sku, r.status_code)
        return None
    offers = r.json().get("offers") or []

    inventory_qty = None
    if offers:
        try:
            ir = reader.request("GET", f"/sell/inventory/v1/inventory_item/{sku}")
            if ir.ok:
                inventory_qty = ((ir.json().get("availability") or {})
                                 .get("shipToLocationAvailability") or {}).get("quantity")
        except Exception as exc:
            logger.warning("getInventoryItem(%s) failed: %s", sku, exc)
    return snapshot_from_offers(offers, item_id, inventory_qty)


# ─── Orders (Fulfillment) ──────────────────────────────────────────────────

def order_rows_from_fulfillment(orders: list[dict]) -> list[dict]:
    """Map Fulfillment orders to order_source_recheck rows {order_id, sku, item_id, created}."""
    rows: list[dict] = []
    for order in orders or []:
        order_id = str(order.get("orderId") or "").strip()
        created = str(order.get("creationDate") or "").strip()
        for li in order.get("lineItems") or []:
            sku = str(li.get("sku") or "").strip()
            if sku:
                rows.append({
                    "order_id": order_id,
                    "sku": sku,
                    "item_id": str(li.get("legacyItemId") or "").strip(),
                    "created": created,
                })
    return rows


def fetch_recent_orders(hours_back: float, reader: Optional[RestReader] = None,
                        *, now: Optional[datetime] = None, max_pages: int = 40) -> list[dict]:
    """REST twin of order_source_recheck.fetch_recent_orders. Raises on API failure."""
    reader = reader or default_reader()
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=hours_back)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    orders: list[dict] = []
    offset, limit = 0, 200
    for _ in range(max_pages):
        r = reader.request("GET", "/sell/fulfillment/v1/order", params={
            "filter": f"creationdate:[{since}..]", "limit": str(limit), "offset": str(offset),
        })
        if not r.ok:
            raise RuntimeError(f"Fulfillment getOrders HTTP {r.status_code}: {r.text[:200]}")
        data = r.json()
        batch = data.get("orders") or []
        orders.extend(batch)
        offset += len(batch)
        if not batch or offset >= int(data.get("total") or 0):
            break
    return order_rows_from_fulfillment(orders)
