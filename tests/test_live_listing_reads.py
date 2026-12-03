"""Tests for the REST read replacements (Trading sunset P1)."""
import io
import zipfile
from datetime import datetime, timezone

from src.services import live_listing_reads as llr
from src.utils.sold_through_relist import completed_because_sold

REPORT = b"""<?xml version="1.0" encoding="UTF-8"?>
<BulkDataExchangeResponses xmlns="urn:ebay:apis:eBLBaseComponents"><ActiveInventoryReport>
<SKUDetails><SKU>A1</SKU><Price currencyID="USD">10.0</Price><Quantity>2</Quantity><ItemID>111</ItemID></SKUDetails>
<SKUDetails><SKU>B2</SKU><Price currencyID="USD">5.0</Price><Quantity>0</Quantity><ItemID>222</ItemID></SKUDetails>
<SKUDetails><SKU>B2-var</SKU><Price currencyID="USD">5.0</Price><Quantity>1</Quantity><ItemID>222</ItemID></SKUDetails>
</ActiveInventoryReport></BulkDataExchangeResponses>"""


class FakeResp:
    def __init__(self, status=200, json_body=None, content=b"", headers=None):
        self.status_code = status
        self._json = json_body or {}
        self.content = content
        self.headers = headers or {}
        self.text = str(json_body or content)[:200]

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        return self._json


class FakeSession:
    def __init__(self, routes):
        self.routes = routes  # list of (method, url_substring, response-or-list)
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw.get("params")))
        for m, sub, resp in self.routes:
            if m == method and sub in url:
                if isinstance(resp, list):
                    return resp.pop(0) if len(resp) > 1 else resp[0]
                return resp
        return FakeResp(404)


def _reader(routes):
    return llr.RestReader(lambda: "tok", session=FakeSession(routes), sleep=lambda s: None)


def _zip(data: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("activeinventory.xml", data)
    return buf.getvalue()


# ─── active listings ───

def test_parse_report_keeps_zero_qty_and_dedupes_variations():
    rows = llr.parse_active_inventory_report(REPORT)
    assert [(r.item_id, r.sku) for r in rows] == [("111", "A1"), ("222", "B2")]


def test_fetch_all_active_listings_happy_path_zipped():
    task = "https://api.ebay.com/sell/feed/v1/task/task-1"
    reader = _reader([
        ("POST", "/inventory_task", FakeResp(202, headers={"Location": task})),
        ("GET", "download_result_file", FakeResp(200, content=_zip(REPORT))),
        ("GET", "task-1", [FakeResp(200, {"status": "IN_PROCESS"}), FakeResp(200, {"status": "COMPLETED"})]),
    ])
    listings, total, complete = llr.fetch_all_active_listings(reader, poll_interval=0)
    assert complete is True and total == 2
    assert {l.item_id for l in listings} == {"111", "222"}


def test_fetch_all_active_listings_failure_is_incomplete():
    task = "https://api.ebay.com/sell/feed/v1/task/task-2"
    reader = _reader([
        ("POST", "/inventory_task", FakeResp(202, headers={"Location": task})),
        ("GET", "task-2", FakeResp(200, {"status": "FAILURE"})),
    ])
    assert llr.fetch_all_active_listings(reader, poll_interval=0) == ([], 0, False)


def test_fetch_all_active_listings_create_error_is_incomplete():
    reader = _reader([("POST", "/inventory_task", FakeResp(403, {"errors": []}))])
    assert llr.fetch_all_active_listings(reader, poll_interval=0)[2] is False


# ─── snapshot ───

def _offer(lid, status, sold=0, avail=None, mp="EBAY_US"):
    o = {"offerId": "O1", "sku": "S1", "marketplaceId": mp, "categoryId": "33653",
         "listing": {"listingId": lid, "listingStatus": status, "soldQuantity": sold}}
    if avail is not None:
        o["availableQuantity"] = avail
    return o


def test_snapshot_out_of_stock_maps_to_active():
    snap = llr.snapshot_from_offers([_offer("9", "OUT_OF_STOCK")], "9", inventory_qty=1)
    assert snap["listing_status"] == "Active"
    assert snap["available"] == 1 and snap["quantity"] == 1


def test_snapshot_ended_with_sales_counts_as_sold_through():
    snap = llr.snapshot_from_offers([_offer("9", "ENDED", sold=2, avail=0)], "9")
    assert snap["listing_status"] == "Completed"
    assert completed_because_sold(snap["listing_status"], snap["ending_reason"], snap["quantity_sold"])


def test_snapshot_ended_without_sales_not_sold_through():
    snap = llr.snapshot_from_offers([_offer("9", "ENDED", sold=0, avail=0)], "9")
    assert not completed_because_sold(snap["listing_status"], snap["ending_reason"], snap["quantity_sold"])


def test_snapshot_picks_offer_matching_item_id_across_marketplaces():
    offers = [_offer("1", "ENDED"), _offer("9", "ACTIVE", avail=3, mp="EBAY_MOTORS")]
    snap = llr.snapshot_from_offers(offers, "9")
    assert snap["marketplace_id"] == "EBAY_MOTORS" and snap["available"] == 3


def test_snapshot_withdrawn_offer_is_seller_end_despite_stale_listing_status():
    o = _offer("9", "OUT_OF_STOCK")
    o["status"] = "UNPUBLISHED"
    snap = llr.snapshot_from_offers([o], "9", inventory_qty=0)
    assert snap["listing_status"] == "Completed" and snap["ending_reason"] == "NotAvailable"
    assert not completed_because_sold(snap["listing_status"], snap["ending_reason"], snap["quantity_sold"])


def test_snapshot_prefers_inventory_qty_over_stale_offer_qty():
    snap = llr.snapshot_from_offers([_offer("9", "ACTIVE", avail=1)], "9", inventory_qty=2)
    assert snap["available"] == 2


def test_snapshot_no_matching_offer_is_not_found():
    assert llr.snapshot_from_offers([_offer("1", "ACTIVE")], "9") == {"listing_status": "NOT_FOUND"}


def test_get_listing_snapshot_transport_error_returns_none():
    reader = _reader([("GET", "/offer", FakeResp(503))])
    assert llr.get_listing_snapshot("9", "S1", reader) is None


def test_get_listing_snapshot_falls_back_to_inventory_qty():
    reader = _reader([
        ("GET", "/offer", FakeResp(200, {"offers": [_offer("9", "ACTIVE")]})),
        ("GET", "/inventory_item/S1", FakeResp(200, {"availability": {"shipToLocationAvailability": {"quantity": 4}}})),
    ])
    snap = llr.get_listing_snapshot("9", "S1", reader)
    assert snap["available"] == 4 and snap["listing_status"] == "Active"


def test_get_listing_snapshot_without_sku_fails_closed():
    assert llr.get_listing_snapshot("9", "", _reader([])) == {"listing_status": "NOT_FOUND"}


# ─── orders ───

def test_order_rows_from_fulfillment():
    orders = [{"orderId": "O-1", "creationDate": "2026-12-01T00:00:00.000Z",
               "lineItems": [{"sku": "A1", "legacyItemId": "111"}, {"sku": "", "legacyItemId": "x"}]}]
    assert llr.order_rows_from_fulfillment(orders) == [
        {"order_id": "O-1", "sku": "A1", "item_id": "111", "created": "2026-12-01T00:00:00.000Z"}]


def test_fetch_recent_orders_paginates_and_filters_since():
    page1 = FakeResp(200, {"total": 2, "orders": [{"orderId": "1", "lineItems": [{"sku": "A"}]}]})
    page2 = FakeResp(200, {"total": 2, "orders": [{"orderId": "2", "lineItems": [{"sku": "B"}]}]})
    reader = _reader([("GET", "/fulfillment/v1/order", [page1, page2])])
    rows = llr.fetch_recent_orders(48, reader, now=datetime(2026, 12, 3, tzinfo=timezone.utc))
    assert [r["order_id"] for r in rows] == ["1", "2"]
    params = reader.session.calls[0][2]
    assert params["filter"] == "creationdate:[2026-12-01T00:00:00.000Z..]"


def test_fetch_recent_orders_raises_on_error():
    reader = _reader([("GET", "/fulfillment/v1/order", FakeResp(401, {"errors": []}))])
    try:
        llr.fetch_recent_orders(1, reader)
    except RuntimeError:
        return
    raise AssertionError("expected RuntimeError")
