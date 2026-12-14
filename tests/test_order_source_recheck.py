import importlib.util
import json
import sqlite3
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

requests_stub = types.SimpleNamespace(
    get=lambda *_args, **_kwargs: None,
    post=lambda *_args, **_kwargs: None,
    Session=object,
    utils=types.SimpleNamespace(quote=lambda value: value),
    exceptions=types.SimpleNamespace(HTTPError=Exception),
)


@pytest.fixture(autouse=True, scope="module")
def stub_sys_modules():
    stubs = {
        "dotenv": types.SimpleNamespace(load_dotenv=lambda *_args, **_kwargs: None),
    }
    saved = {}
    for name, stub in stubs.items():
        if name in sys.modules:
            saved[name] = sys.modules[name]
        sys.modules[name] = stub
    yield
    for name in stubs:
        if name in saved:
            sys.modules[name] = saved[name]
        else:
            sys.modules.pop(name, None)


@pytest.fixture(scope="module")
def recheck():
    spec = importlib.util.spec_from_file_location(
        "order_source_recheck", ROOT / "scripts" / "order_source_recheck.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


NS = "urn:ebay:apis:eBLBaseComponents"

ORDERS_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<GetOrdersResponse xmlns="{NS}">
  <Ack>Success</Ack>
  <HasMoreOrders>false</HasMoreOrders>
  <OrderArray>
    <Order>
      <OrderID>110001-000001</OrderID>
      <CreatedTime>2026-07-13T01:00:00.000Z</CreatedTime>
      <TransactionArray>
        <Transaction>
          <Item>
            <ItemID>366352780987</ItemID>
            <SKU>W3636P456662</SKU>
          </Item>
        </Transaction>
      </TransactionArray>
    </Order>
    <Order>
      <OrderID>110001-000002</OrderID>
      <CreatedTime>2026-07-13T02:00:00.000Z</CreatedTime>
      <TransactionArray>
        <Transaction>
          <Item>
            <ItemID>360000000001</ItemID>
          </Item>
          <Variation>
            <SKU>W1234P000001</SKU>
          </Variation>
        </Transaction>
      </TransactionArray>
    </Order>
  </OrderArray>
</GetOrdersResponse>"""

FAILURE_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<GetOrdersResponse xmlns="{NS}">
  <Ack>Failure</Ack>
  <Errors><ShortMessage>Auth token is invalid.</ShortMessage></Errors>
</GetOrdersResponse>"""

GET_ITEM_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<GetItemResponse xmlns="{NS}">
  <Ack>Success</Ack>
  <Item>
    <ItemID>366352780987</ItemID>
    <Title>Trading Fallback Tent Title</Title>
    <Description>&lt;div&gt;Trading fallback description 177.16 x 177.16 x 110.24&lt;/div&gt;</Description>
    <ItemSpecifics>
      <NameValueList><Name>Material</Name><Value>Oxford Fabric</Value></NameValueList>
      <NameValueList><Name>Item Length</Name><Value>177.2 in</Value></NameValueList>
    </ItemSpecifics>
  </Item>
</GetItemResponse>"""


def test_parse_orders_xml_extracts_skus(recheck):
    rows, has_more = recheck.parse_orders_xml(ORDERS_XML)
    assert has_more is False
    assert rows == [
        {
            "order_id": "110001-000001",
            "sku": "W3636P456662",
            "item_id": "366352780987",
            "created": "2026-07-13T01:00:00.000Z",
        },
        {
            "order_id": "110001-000002",
            "sku": "W1234P000001",
            "item_id": "360000000001",
            "created": "2026-07-13T02:00:00.000Z",
        },
    ]


def test_parse_orders_xml_raises_on_failure_ack(recheck):
    with pytest.raises(RuntimeError, match="Auth token is invalid"):
        recheck.parse_orders_xml(FAILURE_XML)


@pytest.fixture()
def db_conn(tmp_path):
    conn = sqlite3.connect(tmp_path / "recheck.db")
    conn.execute(
        """
        CREATE TABLE collected_products (
            sku TEXT PRIMARY KEY,
            title TEXT,
            description TEXT,
            attributes TEXT,
            specs TEXT,
            videos TEXT,
            listing_id TEXT,
            logs TEXT,
            status TEXT,
            updated_at TEXT,
            optimization TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO collected_products (sku, title, description, attributes, specs, videos, listing_id, logs, status, optimization) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "W3636P456662",
            "600D Oxford Bell Tent with Stove Jack",
            "<div>600D Oxford cloth bell tent. PU Leather carry bag.</div>",
            json.dumps(
                {
                    "Assembled Length (in.)": "177.16",
                    "Assembled Width (in.)": "177.16",
                    "Assembled Height (in.)": "110.24",
                    "Product Weight (lbs.)": "65.48",
                    "Main Material": "oxford fabric",
                }
            ),
            "{}",
            "[]",
            "366352780987",
            "[]",
            "PUBLISHED",
            "{}",
        ),
    )
    conn.commit()
    yield conn
    conn.close()


class FakeEbayClient:
    def __init__(self, product=None, raise_on_inventory=False, compatible_products=None):
        self._product = product
        self._raise_on_inventory = raise_on_inventory
        self._compatible_products = compatible_products

    def get_inventory_item(self, sku):
        if self._raise_on_inventory:
            raise RuntimeError("500 for Trading-created listing")
        if self._product is None:
            return {}
        return {"product": self._product}

    def get_product_compatibility(self, sku):
        return {"compatibleProducts": self._compatible_products or []}

    def get_item_compatibility_motors(self, item_id):
        return self._compatible_products or []


def test_recheck_clean_listing_yields_no_issues(recheck, db_conn):
    ebay = FakeEbayClient(
        product={
            "title": "600D Oxford Bell Tent with Stove Jack",
            "description": "<div>600D Oxford fabric tent, 177.2 x 177.2 x 110.2 inches, 65.48 lbs.</div>",
            "aspects": {
                "Material": ["600D Oxford Fabric"],
                "Item Length": ["177.2 in"],
                "Item Width": ["177.2 in"],
                "Item Height": ["110.2 in"],
                "Item Weight": ["65.48 lbs"],
            },
        }
    )
    issues = recheck.check_sku_against_fresh_source(db_conn, ebay, "W3636P456662")
    assert issues == []


def test_recheck_detects_measurement_drift(recheck, db_conn):
    ebay = FakeEbayClient(
        product={
            "title": "600D Oxford Bell Tent with Stove Jack",
            "description": "<div>Tent</div>",
            "aspects": {"Item Length": ["157.2 in"]},
        }
    )
    issues = recheck.check_sku_against_fresh_source(db_conn, ebay, "W3636P456662")
    drift = [i for i in issues if i["type"] == "measurement_drift"]
    assert drift and drift[0]["severity"] == "CRITICAL"
    assert "157.2" in drift[0]["detail"]


def test_recheck_detects_material_hallucination(recheck, db_conn):
    ebay = FakeEbayClient(
        product={
            "title": "Genuine Leather Bell Tent with Stove Jack",
            "description": "<div>Premium genuine leather finish.</div>",
            "aspects": {"Material": ["Genuine Leather"]},
        }
    )
    issues = recheck.check_sku_against_fresh_source(db_conn, ebay, "W3636P456662")
    assert any(i["type"] == "claim_material_upgrade" and i["severity"] == "CRITICAL" for i in issues)


def test_recheck_unknown_sku_reports_missing(recheck, db_conn):
    ebay = FakeEbayClient(product=None)
    issues = recheck.check_sku_against_fresh_source(db_conn, ebay, "W0000P000000")
    assert issues and issues[0]["type"] == "sku_not_in_db"


def test_fetch_live_content_trading_fallback(recheck, db_conn, monkeypatch):
    class FakeTradingClient:
        def get_item(self, item_id):
            assert item_id == "366352780987"
            return GET_ITEM_XML

    monkeypatch.setattr(recheck, "_make_trading_client", lambda: FakeTradingClient())

    ebay = FakeEbayClient(raise_on_inventory=True)
    live = recheck._fetch_live_content(ebay, "W3636P456662", "366352780987")
    assert live is not None
    assert live["title"] == "Trading Fallback Tent Title"
    assert live["aspects"]["Material"] == ["Oxford Fabric"]


def test_ensure_and_dedupe_recheck_table(recheck, db_conn):
    recheck.ensure_recheck_table(db_conn)
    assert not recheck.already_checked(db_conn, "110001-000001", "W3636P456662")
    db_conn.execute(
        "INSERT INTO order_recheck_log (order_id, sku, issues_json, alerted) VALUES (?, ?, ?, ?)",
        ("110001-000001", "W3636P456662", "[]", 0),
    )
    db_conn.commit()
    assert recheck.already_checked(db_conn, "110001-000001", "W3636P456662")


class TestCleanRunIsVisiblyClean:
    """2026-07-27..29 出了 3 单,一封邮件都没收到。三个原因叠加:
    一次调度漏跑、一次 DNS 失败、剩下那单干净所以按设计静默。
    静默同时代表"查过没问题""从没查过""任务挂了",运营无法分辨。"""

    def test_clean_html_lists_every_checked_order(self, recheck):
        html = recheck.build_clean_html(
            [
                {"order_id": "06-14965-44302", "sku": "W2263P412380"},
                {"order_id": "17-14946-06631", "sku": "W2699P504459"},
            ]
        )
        assert "06-14965-44302" in html and "W2263P412380" in html
        assert "17-14946-06631" in html and "W2699P504459" in html
        assert "2" in html

    def test_clean_html_states_no_conflict_found(self, recheck):
        html = recheck.build_clean_html([{"order_id": "X", "sku": "Y"}])
        assert "未发现" in html

    def test_clean_html_handles_missing_fields(self, recheck):
        html = recheck.build_clean_html([{}])
        assert "<table" in html


def test_motors_fitment_missing_on_live_is_critical(recheck, db_conn, monkeypatch):
    monkeypatch.setattr(recheck, "resolve_qc_profile", lambda explicit=None: "motors")
    db_conn.execute(
        "INSERT INTO collected_products (sku, title, description, attributes, specs, listing_id, optimization) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "MOTOR-SKU-1",
            "Trailer Hitch",
            "<div>Hitch</div>",
            "{}",
            "{}",
            "188732319492",
            json.dumps(
                {
                    "motorsCompatibility": {
                        "compatibleProducts": [
                            {
                                "compatibilityProperties": [
                                    {"name": "Year", "value": "2020"},
                                    {"name": "Make", "value": "Ford"},
                                    {"name": "Model", "value": "Ranger"},
                                ]
                            }
                        ]
                    }
                }
            ),
        ),
    )
    db_conn.commit()

    ebay = FakeEbayClient(
        product={"title": "Trailer Hitch", "description": "<div>Hitch</div>", "aspects": {}},
        compatible_products=[],
    )
    issues = recheck.check_sku_against_fresh_source(db_conn, ebay, "MOTOR-SKU-1")
    assert any(i["type"] == "fitment_missing_live" and i["severity"] == "CRITICAL" for i in issues)


def test_arttoy_skips_furniture_measurement_checks(recheck, db_conn, monkeypatch):
    monkeypatch.setattr(recheck, "resolve_qc_profile", lambda explicit=None: "arttoy")
    ebay = FakeEbayClient(
        product={
            "title": "600D Oxford Bell Tent with Stove Jack",
            "description": "<div>Tent</div>",
            "aspects": {"Item Length": ["157.2 in"]},
        }
    )
    issues = recheck.check_sku_against_fresh_source(db_conn, ebay, "W3636P456662")
    assert not any(i["type"] == "measurement_drift" for i in issues)


def test_recheck_blocks_n710p293309c_faucet_assembly_and_item_depth_defects(recheck, db_conn, monkeypatch):
    monkeypatch.setattr(recheck, "resolve_qc_profile", lambda explicit=None: "furniture")
    db_conn.execute(
        "INSERT INTO collected_products (sku, title, description, attributes, specs, listing_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            "N710P293309C",
            '24" Bathroom Vanity with Ceramic Sink',
            '<p>4" Centerset faucet will fit (faucet not include). Assembly Required: Yes.</p>',
            json.dumps(
                {
                    "Assembled Length (in.)": "24.0",
                    "Assembled Width (in.)": "18.1",
                    "Assembled Height (in.)": "34.0",
                    "Product Weight (lbs.)": "83.78",
                    "Assembly Required": "Yes",
                }
            ),
            json.dumps({"Faucet Mount": '4" Centerset'}),
            "366689594999",
        ),
    )
    db_conn.commit()

    broken_ebay = FakeEbayClient(
        product={
            "title": '24" Bathroom Vanity with Ceramic Sink',
            "description": (
                "<div>Pre-drilled top: no separate faucet cutouts needed. "
                "Easy to follow setup with no assembly headaches or compromises on finish or function.</div>"
            ),
            "aspects": {
                "Item Length": ["24.0 in"],
                "Item Width": ["18.1 in"],
                "Item Height": ["34.0 in"],
                "Item Depth": ["24.0 in"],
                "Item Weight": ["83.78 lbs"],
                "Assembly Required": ["Yes"],
            },
        }
    )
    issues = recheck.check_sku_against_fresh_source(db_conn, broken_ebay, "N710P293309C")
    issue_types = {i["type"] for i in issues}
    assert "claim_faucet_cutout_contradiction" in issue_types
    assert "claim_assembly_contradiction" in issue_types
    assert any(i["type"] == "measurement_drift" and "Item Depth" in i["detail"] for i in issues)

    clean_ebay = FakeEbayClient(
        product={
            "title": '24" Bathroom Vanity with Ceramic Sink',
            "description": (
                '<div>Pre-drilled for a 4" centerset faucet (faucet not included). '
                "Assembly required with included hardware and manual.</div>"
            ),
            "aspects": {
                "Item Length": ["24.0 in"],
                "Item Width": ["18.1 in"],
                "Item Height": ["34.0 in"],
                "Item Depth": ["18.1 in"],
                "Item Weight": ["83.78 lbs"],
                "Assembly Required": ["Yes"],
            },
        }
    )
    assert recheck.check_sku_against_fresh_source(db_conn, clean_ebay, "N710P293309C") == []


def test_branded_email_subject_includes_store_name(recheck, monkeypatch):
    from src.utils import store_profile as sp
    from src.utils.store_profile import StoreProfile

    monkeypatch.setattr(recheck, "get_store_profile", lambda: StoreProfile(brand_name="GrovePop"))
    assert recheck._branded_email_subject("出单源复核") == "[GrovePop] 出单源复核"


def test_recheck_flags_wrong_but_sourced_bed_values_from_offer_description(recheck, db_conn):
    """Item 366682630928: inventory description empty, offer description carries
    a raw attribute row; aspects narrow California King to King and put Foam in
    Frame Material. Every word is in the source, so only consistency rules catch it."""
    td = '<td style="padding:12px">'
    db_conn.execute(
        "INSERT INTO collected_products (sku, title, description, attributes, specs, videos, listing_id, logs, status, optimization) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "W1820P510295",
            "California King Upholstered Platform Bed Frame, Corduroy Padded, Metal Slat",
            f"<table><tr>{td}Size</td>{td}California King Size</td></tr>"
            f"<tr>{td}Material</td>{td}Steel, High-Density Foam, Corduroy</td></tr></table>",
            json.dumps({"Material": "Foam", "Main Material": "Foam"}),
            "{}",
            "[]",
            "366682630928",
            "[]",
            "PUBLISHED",
            "{}",
        ),
    )

    class OfferDescClient(FakeEbayClient):
        def get_offers_by_sku(self, sku):
            return [{"listingDescription": "<ul><li>Assembled Length (in.): 93.70</li></ul>"}]

    ebay = OfferDescClient(
        product={
            "title": "California King Upholstered Bed",
            "description": "",
            "aspects": {"Compatible Mattress Size": ["King"], "Frame Material": ["Foam"], "Material": ["Foam"]},
        }
    )
    issues = {i["type"]: i["severity"] for i in recheck.check_sku_against_fresh_source(db_conn, ebay, "W1820P510295")}
    assert issues["bed_size_mismatch"] == "CRITICAL"
    assert issues["frame_material_soft"] == "CRITICAL"
    assert issues["source_material_conflict"] == "HIGH"
    assert issues["raw_attribute_row_in_bullets"] == "HIGH"


PAGE_XML_FRAME_FOAM = f"""<?xml version="1.0" encoding="UTF-8"?>
<GetItemResponse xmlns="{NS}">
  <Ack>Success</Ack>
  <Item>
    <ItemID>366352780987</ItemID>
    <Title>600D Oxford Bell Tent with Stove Jack</Title>
    <Description>&lt;div&gt;Tent&lt;/div&gt;</Description>
    <ItemSpecifics>
      <NameValueList><Name>Frame Material</Name><Value>Foam</Value><Source>ItemSpecific</Source></NameValueList>
    </ItemSpecifics>
  </Item>
</GetItemResponse>"""


class FakePageTrading:
    def __init__(self, xml=None, fail=False):
        self.xml, self.fail, self.calls = xml, fail, []

    def call(self, name, body):
        self.calls.append((name, body))
        if self.fail:
            raise RuntimeError("Trading down")
        return self.xml


def test_recheck_reads_buyer_page_over_inventory(recheck, db_conn):
    """2026-12-13: inventory had no Frame Material while the page still showed
    Foam (eBay maps inventory Material onto it). The recheck must see the page."""
    ebay = FakeEbayClient(product={"title": "600D Oxford Bell Tent", "description": "<div>Tent</div>", "aspects": {}})
    trading = FakePageTrading(PAGE_XML_FRAME_FOAM)
    live = recheck._fetch_live_content(ebay, "W3636P456662", "366352780987", trading=trading)
    assert live["source"] == "page" and live["aspects"]["Frame Material"] == ["Foam"]
    assert "<IncludeItemSpecifics>true</IncludeItemSpecifics>" in trading.calls[0][1]
    issues = recheck.check_sku_against_fresh_source(db_conn, ebay, "W3636P456662", trading=trading)
    assert any(i["type"].startswith("frame_material_soft") for i in issues)


def test_recheck_falls_back_to_inventory_when_page_fails(recheck, db_conn):
    ebay = FakeEbayClient(product={"title": "600D Oxford Bell Tent", "description": "<div>Tent</div>", "aspects": {}})
    live = recheck._fetch_live_content(ebay, "W3636P456662", "366352780987", trading=FakePageTrading(fail=True))
    assert live["source"] == "inventory" and live["title"] == "600D Oxford Bell Tent"


def _insert_sofa(conn, sku, title):
    conn.execute(
        "INSERT INTO collected_products (sku, title, description, attributes, specs, videos, listing_id, logs, status, optimization) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            sku,
            title,
            "<div>Cloud couch.</div>",
            json.dumps({"Assembled Length (in.)": "39.60", "Assembled Width (in.)": "15.10",
                        "Assembled Height (in.)": "14.50", "Product Weight (lbs.)": "64.0"}),
            json.dumps({"Package Length (in.)": "39.6", "Package Width (in.)": "15.1", "Package Height (in.)": "14.5"}),
            "[]", "366682630999", "[]", "PUBLISHED", "{}",
        ),
    )
    conn.commit()


def test_recheck_skips_dims_when_source_assembled_is_the_carton(recheck, db_conn):
    """W5571P440913 (2026-12-13): a source refresh filled carton dims into the
    assembled fields of a 71" sofa. The live 71 x 36 x 16 is right."""
    _insert_sofa(db_conn, "W5571TEST", '71" Corduroy Deep Seat Sofa, No Assembly')
    ebay = FakeEbayClient(product={"title": '71" Corduroy Deep Seat Sofa', "description": "<div>Sofa</div>",
                                   "aspects": {"Item Length": ["71.0 in"], "Item Width": ["36.0 in"],
                                               "Item Height": ["16.0 in"], "Item Weight": ["64 lbs"]}})
    issues = recheck.check_sku_against_fresh_source(db_conn, ebay, "W5571TEST")
    assert not any(i["type"] == "measurement_drift" for i in issues)
    assert any(i["type"] == "suspect_source_dimensions" and i["severity"] == "HIGH" for i in issues)


def test_recheck_box_dims_guard_without_title_claim(recheck, db_conn):
    """W834P514621 (2026-12-13): carton 15x15x43 in the assembled fields, no
    inch figure in the title; the supplier diagram says 88 x 33 x 29."""
    _insert_sofa(db_conn, "W5571CTRL", "Corduroy Deep Seat Sofa, No Assembly")
    ebay = FakeEbayClient(product={"title": "Corduroy Deep Seat Sofa", "description": "<div>Sofa</div>",
                                   "aspects": {"Item Length": ["88.0 in"]}})
    issues = recheck.check_sku_against_fresh_source(db_conn, ebay, "W5571CTRL")
    assert not any(i["type"] == "measurement_drift" for i in issues)
    assert any(i["type"] == "suspect_source_dimensions" for i in issues)
