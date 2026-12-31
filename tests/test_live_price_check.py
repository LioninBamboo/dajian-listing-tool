"""An offer read-back is not proof that buyers see the new price."""
from __future__ import annotations

import json
import sqlite3
import types
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from src.plugins.inventory_sync.sync_service import InventorySyncService
from src.services.listing_status_sync import fetch_all_active_listings
from src.services.live_price_check import (
    PRICE_NOT_LIVE,
    BuyerPrice,
    collect_price_drift,
    find_price_drift,
    parse_buyer_price,
    running_markdown_sales,
)

NS = 'xmlns="urn:ebay:apis:eBLBaseComponents"'


def _item(current, original=None):
    sale = (
        f"<PromotionalSaleDetails><OriginalPrice currencyID='USD'>{original}</OriginalPrice>"
        "</PromotionalSaleDetails>" if original else ""
    )
    return (
        "<GetItemResponse><Ack>Success</Ack><Item><StartPrice>1.00</StartPrice><SellingStatus>"
        f"<CurrentPrice currencyID='USD'>{current}</CurrentPrice>{sale}</SellingStatus></Item></GetItemResponse>"
    )


# --- parsing -----------------------------------------------------------------

def test_buyer_price_without_sale():
    assert parse_buyer_price(_item("244.47")) == BuyerPrice(244.47, 244.47)


def test_buyer_price_in_visible_sale_matches_only_the_original():
    price = parse_buyer_price(_item("95.00", original="100.00"))
    assert price == BuyerPrice(95.0, 100.0)
    assert price.matches(100.0)
    # A cut to 95 that never landed must not pass because of the 5% discount.
    assert not price.matches(95.0)


@pytest.mark.parametrize("payload", ["", None, "<GetItemResponse/>"])
def test_unreadable_buyer_price_is_none(payload):
    assert parse_buyer_price(payload) is None


# --- running markdown sales --------------------------------------------------

def _discount_service(response):
    return types.SimpleNamespace(base="https://api.ebay.com", _api_request=lambda *_a, **_k: response)


def _response(payload, status=200):
    return types.SimpleNamespace(status_code=status, json=lambda: payload)


def test_running_markdown_sales_ignores_ended_and_order_discounts():
    promos = [
        {"name": "A", "promotionType": "MARKDOWN_SALE", "promotionStatus": "RUNNING", "endDate": "E"},
        {"name": "B", "promotionType": "MARKDOWN_SALE", "promotionStatus": "ENDED"},
        {"name": "C", "promotionType": "ORDER_DISCOUNT", "promotionStatus": "RUNNING"},
    ]
    sales = running_markdown_sales(_discount_service(_response({"promotions": promos, "total": 3})))
    assert [s["name"] for s in sales] == ["A"]


@pytest.mark.parametrize("response", [None, _response({}, status=500)])
def test_unreadable_promotions_are_an_error_not_no_sale(response):
    with pytest.raises(RuntimeError):
        running_markdown_sales(_discount_service(response))


# --- store-wide drift --------------------------------------------------------

def test_find_price_drift_reports_only_real_differences():
    rows = [
        {"sku": "OLD", "listing_id": "1", "suggested_price": 225.44},
        {"sku": "OK", "listing_id": "2", "suggested_price": 90.40},
        {"sku": "IN_SALE", "listing_id": "3", "suggested_price": 100.0},
        {"sku": "ENDED", "listing_id": "4", "suggested_price": 50.0},
        {"sku": "NO_TARGET", "listing_id": "5", "suggested_price": None},
    ]
    live = {
        "1": BuyerPrice(244.47, 244.47), "2": BuyerPrice(90.40, 90.40),
        "3": BuyerPrice(95.0, 100.0), "5": BuyerPrice(9.0, 9.0),
    }
    drift = find_price_drift(rows, live)
    assert [d["sku"] for d in drift] == ["OLD"]
    assert drift[0]["live_price"] == 244.47
    assert drift[0]["target_price"] == 225.44
    assert drift[0]["diff"] == pytest.approx(-19.03)


def _active_list():
    return (
        f"<GetMyeBaySellingResponse {NS}><Ack>Success</Ack><ActiveList><PaginationResult>"
        "<TotalNumberOfPages>1</TotalNumberOfPages><TotalNumberOfEntries>3</TotalNumberOfEntries>"
        "</PaginationResult><ItemArray>"
        "<Item><ItemID>1</ItemID><SKU>OLD</SKU><SellingStatus><CurrentPrice>244.47</CurrentPrice></SellingStatus></Item>"
        "<Item><ItemID>2</ItemID><SKU>SALE</SKU><SellingStatus><CurrentPrice>95.0</CurrentPrice>"
        "<PromotionalSaleDetails><OriginalPrice>100.0</OriginalPrice></PromotionalSaleDetails></SellingStatus></Item>"
        "<Item><ItemID>3</ItemID><SKU>NOPRICE</SKU></Item>"
        "</ItemArray></ActiveList></GetMyeBaySellingResponse>"
    )


def test_collect_price_drift_reads_active_list_and_db(tmp_path):
    db = tmp_path / "c.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE collected_products (sku TEXT, listing_id TEXT, title TEXT, "
        "suggested_price REAL, cost_breakdown TEXT, status TEXT)"
    )
    conn.executemany("INSERT INTO collected_products VALUES (?,?,?,?,?,?)", [
        ("OLD", "1", "t", 225.44, "{}", "PUBLISHED"),
        ("SALE", "2", "t", 100.0, "{}", "PUBLISHED"),
        ("NOPRICE", "3", "t", 10.0, "{}", "PUBLISHED"),
        ("DEL", "1", "t", 1.0, "{}", "DELISTED"),
    ])
    conn.commit()
    conn.close()
    trading = MagicMock()
    trading.call.return_value = _active_list()
    check = collect_price_drift(
        db, trading=trading, discount_service=_discount_service(_response({"promotions": [], "total": 0}))
    )
    assert (check["published"], check["checked"], check["complete"]) == (3, 2, True)
    assert [d["sku"] for d in check["drift"]] == ["OLD"]
    assert check["markdown_running"] == []


def test_active_list_prices_do_not_change_listing_identity():
    trading = MagicMock()
    trading.call.return_value = _active_list()
    listings, _total, _complete = fetch_all_active_listings(trading)
    assert [(x.price, x.base_price) for x in listings] == [(244.47, None), (95.0, 100.0), (None, None)]
    from src.services.live_listing_coverage import LiveListing
    assert listings[0] == LiveListing(item_id="1", sku="OLD")


# --- batch reprice read-back -------------------------------------------------

@pytest.fixture
def reprice(monkeypatch):
    from scripts import batch_smart_reprice as module

    monkeypatch.setattr(module, "_backoff_sleep", lambda *_a, **_k: None)
    monkeypatch.setattr("src.services.repricing_guard.reprice_write_channel", lambda *_a, **_k: "inventory")
    return module


def test_verify_fails_when_offer_is_new_but_buyers_see_old(reprice, monkeypatch):
    monkeypatch.setattr(reprice, "fetch_live_offer_price", lambda *_a, **_k: 225.44)
    monkeypatch.setattr(reprice, "fetch_buyer_price", lambda *_a, **_k: BuyerPrice(244.47, 244.47))
    verified, seen = reprice.verify_ebay_price_update(None, "SKU", 225.44, expected_listing_id="1")
    assert verified is PRICE_NOT_LIVE and not verified
    assert seen == 244.47


def test_verify_does_not_claim_success_when_buyer_price_is_unreadable(reprice, monkeypatch):
    monkeypatch.setattr(reprice, "fetch_live_offer_price", lambda *_a, **_k: 225.44)
    monkeypatch.setattr(reprice, "fetch_buyer_price", lambda *_a, **_k: None)
    assert reprice.verify_ebay_price_update(None, "SKU", 225.44, expected_listing_id="1") == (PRICE_NOT_LIVE, None)


def test_verify_passes_when_buyers_see_the_price(reprice, monkeypatch):
    monkeypatch.setattr(reprice, "fetch_live_offer_price", lambda *_a, **_k: 225.44)
    monkeypatch.setattr(reprice, "fetch_buyer_price", lambda *_a, **_k: BuyerPrice(225.44, 225.44))
    assert reprice.verify_ebay_price_update(None, "SKU", 225.44, expected_listing_id="1") == (True, 225.44)


def test_verify_reports_write_failure_when_offer_did_not_change(reprice, monkeypatch):
    monkeypatch.setattr(reprice, "fetch_live_offer_price", lambda *_a, **_k: 244.47)
    monkeypatch.setattr(reprice, "fetch_buyer_price", lambda *_a, **_k: pytest.fail("not needed"))
    verified, seen = reprice.verify_ebay_price_update(None, "SKU", 225.44, expected_listing_id="1")
    assert verified is False and seen == 244.47


def test_drift_section_in_report_and_email(reprice):
    drift = {
        "published": 2, "checked": 2, "complete": True,
        "markdown_running": [{"name": "Sale <1>", "end": "E"}],
        "drift": [{"sku": "OLD", "listing_id": "1", "live_price": 2.0, "target_price": 1.0,
                   "diff": -1.0, "pct": -50.0, "cost_breakdown": "{}"}],
    }
    assert "cost_breakdown" not in reprice._drift_report(drift)["drift"][0]
    html = reprice._live_drift_html(drift)
    assert "1 listing(s)" in html and "Sale &lt;1&gt;" in html
    assert reprice._live_drift_html(None) == ""
    assert "failed" in reprice._live_drift_html({"error": "boom"})


# --- inventory sync ----------------------------------------------------------

def _sync_service(tmp_path, monkeypatch, buyer_price):
    db = tmp_path / "s.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE collected_products (sku TEXT, listing_id TEXT, title TEXT, price REAL, shipping REAL, "
        "suggested_price REAL, cost_breakdown TEXT, status TEXT, stock INTEGER)"
    )
    conn.execute("INSERT INTO collected_products VALUES ('SKU','1','t',1,0,1,'{}','PUBLISHED',1)")
    conn.commit()
    conn.close()
    service = InventorySyncService(db_path=str(db))
    monkeypatch.setattr("src.plugins.inventory_sync.sync_service.time.sleep", lambda *_a: None)
    monkeypatch.setattr(service, "_lookup_listing_id", lambda _sku: "1")
    monkeypatch.setattr(service, "_read_live_price", lambda _sku: (225.44, True))
    trading = MagicMock()
    trading.call.return_value = _item(buyer_price)
    monkeypatch.setattr(service, "_trading_client", lambda: (trading, "0"))
    return service


def test_sync_verify_checks_the_live_listing(tmp_path, monkeypatch):
    stale = _sync_service(tmp_path, monkeypatch, "244.47")
    verified, seen = stale.verify_ebay_price("SKU", 225.44)
    assert verified is PRICE_NOT_LIVE and seen == 244.47


def test_sync_verify_passes_when_live(tmp_path, monkeypatch):
    fresh = _sync_service(tmp_path, monkeypatch, "225.44")
    assert fresh.verify_ebay_price("SKU", 225.44) == (True, 225.44)


# --- resync script -----------------------------------------------------------

@pytest.fixture
def resync(monkeypatch, tmp_path):
    from scripts import resync_live_prices as module

    monkeypatch.setattr(module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(module, "_fetch_cost_and_listing", lambda *_a: (100.0, "1"))
    return module


def _drift(sku, live, target):
    return {"sku": sku, "listing_id": "1", "title": sku, "live_price": live, "target_price": target,
            "cost_breakdown": json.dumps({"product_price": 80.0, "shipping_cost": 20.0})}


def _supplier(**changes):
    return {"price": 80.0, "shippingFee": 20.0, "skuAvailable": True, **changes}


NOW = datetime(2026, 12, 31, 12, 0)


def test_plan_lowers_raises_and_skips(resync):
    plan = resync.build_plan(
        [_drift("DOWN", 200.0, 180.0), _drift("UP", 170.0, 180.0), _drift("TEST", 200.0, 180.0),
         _drift("FLOOR", 150.0, 120.0)],
        {"TEST": "price_experiment"},
        {sku: _supplier() for sku in ("DOWN", "UP", "TEST", "FLOOR")},
        now=NOW,
    )
    by_sku = {row["sku"]: row for row in plan}
    assert by_sku["DOWN"]["action"] == "lower" and by_sku["DOWN"]["new_price"] == 180.0
    assert by_sku["UP"]["action"] == "raise"
    assert (by_sku["TEST"]["action"], by_sku["TEST"]["note"]) == ("skip", "price_experiment")
    # The guard never lets a resync go below the 10% net floor.
    assert by_sku["FLOOR"]["new_price"] > 150.0 and by_sku["FLOOR"]["action"] == "raise"
    assert all(row["net_margin_pct"] >= 9.9 for row in plan)


@pytest.mark.parametrize("info, note", [
    (_supplier(price=130.0), "supplier_cost_up"),
    (_supplier(shippingFee=40.0), "supplier_cost_up"),
    (_supplier(shippingFee=None, shippingFeeRange={"maxAmount": 40.0}), "supplier_cost_up"),
    (_supplier(price=160.0, discountedPrice=80.0, promotionTo="2027-01-01 23:59:59"), "supplier_deal_ends_soon"),
    (_supplier(promotionTo="soon"), "supplier_deal_end_unreadable"),
    (_supplier(mapPrice=185.0), "below_supplier_minimum 185.00"),
    (_supplier(skuAvailable=False), "supplier_not_selling"),
    (_supplier(price=None), "supplier_not_selling"),
    (None, "supplier_price_unread"),
])
def test_cut_is_skipped_when_the_supplier_side_changed(resync, info, note):
    plan = resync.build_plan([_drift("DOWN", 200.0, 180.0)], {}, {"DOWN": info} if info else {}, now=NOW)
    assert (plan[0]["action"], plan[0]["note"]) == ("skip", note)


def test_cut_stays_when_the_supplier_deal_runs_on(resync):
    info = _supplier(price=160.0, discountedPrice=80.0, promotionTo="2027-01-31 23:59:59", mapPrice=0)
    row = resync.build_plan([_drift("DOWN", 200.0, 180.0)], {}, {"DOWN": info}, now=NOW)[0]
    assert row["action"] == "lower"
    assert (row["supplier_cost_then"], row["supplier_cost_now"]) == (100.0, 100.0)


def test_supplier_prices_keep_what_was_read_when_one_batch_fails(resync):
    client = MagicMock()
    client.get_product_prices.side_effect = [RuntimeError("down"), [{"sku": "S200", "price": 1}]]
    prices = resync.fetch_supplier_prices([f"S{i}" for i in range(201)], client=client, sleep=lambda *_a: None)
    assert list(prices) == ["S200"]


def _run_main(resync, monkeypatch, argv, *, sale=False, channel="inventory", problem=None):
    monkeypatch.setattr(resync, "collect_price_drift", lambda *_a: {
        "published": 2, "checked": 2, "complete": True,
        "markdown_running": [{"name": "S", "end": "E"}] if sale else [],
        "drift": [_drift("DOWN", 200.0, 180.0), _drift("UP", 170.0, 180.0)],
    })
    monkeypatch.setattr(resync, "load_skip_reasons", lambda: ({}, problem))
    monkeypatch.setattr(resync, "fetch_supplier_prices", lambda skus: {sku: _supplier() for sku in skus})
    monkeypatch.setattr(resync, "reprice_write_channel", lambda *_a: channel)
    applied = []
    monkeypatch.setattr(resync, "apply_plan", lambda rows, *_a, **_k: applied.extend(rows) or [
        {**row, "status": "live"} for row in rows])
    monkeypatch.setattr("src.services.ebay_auth.EbayOAuthService", lambda *_a: MagicMock())
    return resync.main(argv), applied


def test_preview_is_the_default_and_writes_nothing(resync, monkeypatch, tmp_path):
    code, applied = _run_main(resync, monkeypatch, [])
    assert code == 0 and applied == []
    assert len(list((tmp_path / "reports").glob("live_price_resync_preview_*.csv"))) == 1


def test_apply_refuses_during_a_markdown_sale(resync, monkeypatch):
    assert _run_main(resync, monkeypatch, ["--apply"], sale=True) == (2, [])


def test_apply_refuses_when_recent_sales_are_unknown(resync, monkeypatch):
    assert _run_main(resync, monkeypatch, ["--apply"], problem="boom") == (2, [])


def test_apply_sends_cuts_only_unless_asked(resync, monkeypatch):
    _code, applied = _run_main(resync, monkeypatch, ["--apply"])
    assert [row["sku"] for row in applied] == ["DOWN"]
    _code, applied = _run_main(resync, monkeypatch, ["--apply", "--include-raises"])
    assert {row["sku"] for row in applied} == {"DOWN", "UP"}


class FakeStore:
    """Inventory behaviour seen on 2026-12-31: an unchanged offer PUT is not pushed live."""

    def __init__(self, monkeypatch, offer, live, channel="inventory", push=True):
        from scripts import batch_smart_reprice, resync_live_prices
        from src.services.repricing_guard import PriceWriteResult

        self.offer, self.live, self.writes = offer, live, []

        def write(_oauth, _sku, price, **_kwargs):
            self.writes.append(price)
            if push and price != self.offer:
                self.live = price
            self.offer = price
            return PriceWriteResult(price)

        monkeypatch.setattr(batch_smart_reprice, "update_ebay_price", write)
        monkeypatch.setattr(batch_smart_reprice, "fetch_live_offer_price", lambda *_a, **_k: self.offer)
        monkeypatch.setattr(batch_smart_reprice, "fetch_buyer_price",
                            lambda *_a, **_k: BuyerPrice(self.live, self.live))
        monkeypatch.setattr(batch_smart_reprice, "_backoff_sleep", lambda *_a, **_k: None)
        monkeypatch.setattr("src.services.repricing_guard.reprice_write_channel", lambda *_a, **_k: channel)
        monkeypatch.setattr(resync_live_prices, "reprice_write_channel", lambda *_a, **_k: channel)


def _row(sku="A", live=200.0, new=180.0):
    return {"action": "lower", "sku": sku, "listing_id": "1", "live_price": live, "new_price": new}


def test_offer_already_at_target_is_moved_one_cent_so_the_listing_updates(monkeypatch):
    from scripts.resync_live_prices import push_price

    store = FakeStore(monkeypatch, offer=180.0, live=200.0)
    result = push_price(None, _row())
    assert store.writes == [180.01, 180.0]
    assert (result["status"], result["buyer_price_after"], store.live) == ("live", 180.0, 180.0)


@pytest.mark.parametrize("offer, channel", [(200.0, "inventory"), (180.0, "trading")])
def test_one_write_is_enough_otherwise(monkeypatch, offer, channel):
    from scripts.resync_live_prices import push_price

    store = FakeStore(monkeypatch, offer=offer, live=200.0, channel=channel)
    push_price(None, _row())
    assert store.writes == [180.0]


def _price_db(tmp_path, rows):
    db = tmp_path / "p.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE collected_products (sku TEXT, suggested_price REAL, cost_breakdown TEXT)")
    conn.executemany("INSERT INTO collected_products VALUES (?,?,?)", rows)
    conn.commit()
    conn.close()
    return db


def test_apply_keeps_db_price_equal_to_the_written_price(monkeypatch, tmp_path):
    from scripts.resync_live_prices import apply_plan

    FakeStore(monkeypatch, offer=175.0, live=200.0)
    db = _price_db(tmp_path, [("A", 175.0, '{"selling_price": 175.0, "base_cost": 9}')])
    results = apply_plan([_row()], None, log_path=tmp_path / "l.json", db_path=db, sleep=lambda *_a: None)
    assert results[0]["status"] == "live"
    price, breakdown = sqlite3.connect(db).execute(
        "SELECT suggested_price, cost_breakdown FROM collected_products").fetchone()
    assert price == 180.0 and json.loads(breakdown) == {"selling_price": 180.0, "base_cost": 9}


def test_keep_approved_drops_new_rows_and_changed_prices(tmp_path):
    from scripts.resync_live_prices import keep_approved

    preview = tmp_path / "p.json"
    preview.write_text(json.dumps({"plan": [
        _row("SAME"), _row("MOVED", new=170.0), {**_row("SKIPPED"), "action": "skip"},
    ]}), encoding="utf-8")
    kept, changed = keep_approved([_row("SAME"), _row("MOVED"), _row("SKIPPED"), _row("NEW")], preview)
    assert [row["sku"] for row in kept] == ["SAME"]
    assert changed == ["MOVED", "SKIPPED", "NEW"]


@pytest.mark.parametrize("workers, expected", [(1, 3), (4, 4)])
def test_apply_stops_after_repeated_unconfirmed_writes(monkeypatch, tmp_path, workers, expected):
    from scripts.resync_live_prices import apply_plan

    FakeStore(monkeypatch, offer=200.0, live=200.0, push=False)
    db = _price_db(tmp_path, [])
    log_path = tmp_path / "log.json"
    results = apply_plan([_row(str(i)) for i in range(10)], None, log_path=log_path, workers=workers,
                         db_path=db, sleep=lambda *_a: None)
    assert [r["status"] for r in results] == ["not_live"] * expected
    assert json.loads(log_path.read_text(encoding="utf-8"))[0]["live_price"] == 200.0


def test_one_crashing_listing_does_not_lose_the_others(monkeypatch, tmp_path):
    from scripts import resync_live_prices as module

    def push(_oauth, row):
        if row["sku"] == "BAD":
            raise RuntimeError("boom")
        return {**row, "status": "live", "buyer_price_after": 180.0}

    monkeypatch.setattr(module, "push_price", push)
    results = module.apply_plan([_row("BAD"), _row("OK")], None, log_path=tmp_path / "l.json",
                                sleep=lambda *_a: None)
    assert [r["status"] for r in results] == ["error", "live"]
