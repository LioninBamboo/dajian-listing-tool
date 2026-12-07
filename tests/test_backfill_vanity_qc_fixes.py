import json
import sqlite3

import pytest

import scripts.backfill_vanity_qc_fixes as bf
import src.services.live_listing_writes as llw

SOURCE = {
    "source_title": "24 inch Bathroom Vanity with Ceramic Sink",
    "source_description": 'Faucet Mount: 4" Centerset faucet will fit (faucet not include). Assembly Required: Yes',
    "attributes": {"Assembled Length (in.)": "24.0", "Assembled Width (in.)": "18.1", "Assembled Height (in.)": "34.0"},
    "specs": {},
}
ASPECTS = {"Item Length": ["24.0 in"], "Item Width": ["18.1 in"], "Item Height": ["34.0 in"], "Item Depth": ["24.0 in"]}
LIVE_DESC = "<li>Easy cleaning - no separate faucet cutouts or complex installation.</li>"


def test_plan_fix_rewrites_claim_and_depth():
    plan = bf.plan_fix("N710P190503F", "READY", "", SOURCE, "Vanity", {"description": LIVE_DESC}, ASPECTS, "all")
    assert plan["problems"] == []
    assert "faucet sold separately" in plan["new_descriptions"]["description"]
    assert "no separate faucet cutouts" not in plan["new_descriptions"]["description"]
    assert plan["new_aspects"]["Item Depth"] == ["18.1 in"]


def test_plan_fix_reports_missing_text_instead_of_guessing():
    plan = bf.plan_fix("N710P190503F", "READY", "", SOURCE, "Vanity", {"description": "<p>other copy</p>"}, ASPECTS, "claims")
    assert plan["changes"] == []
    assert any("text not found" in p for p in plan["problems"])


def test_plan_fix_uses_offer_description_as_primary():
    plan = bf.plan_fix(
        "N710P190503F", "PUBLISHED", "1", SOURCE, "Vanity",
        {"description": "<p>short inventory copy</p>", "offer_description": LIVE_DESC}, ASPECTS, "claims",
    )
    assert plan["problems"] == []
    assert "faucet sold separately" in plan["new_descriptions"]["offer_description"]


def test_plan_fix_skips_depth_for_excluded_sku(monkeypatch):
    monkeypatch.setattr(bf, "DEPTH_EXCLUDED", {"X1"})
    plan = bf.plan_fix("X1", "PUBLISHED", "1", SOURCE, "Sofa", {"description": "<p>x</p>"}, ASPECTS, "depth")
    assert plan["changes"] == []
    assert plan["new_aspects"]["Item Depth"] == ["24.0 in"]


def test_plan_fix_removes_depth_without_reliable_source():
    plan = bf.plan_fix("W5571P440912", "PUBLISHED", "1", SOURCE, "Sofa", {"description": "<p>x</p>"}, ASPECTS, "depth")
    assert plan["problems"] == []
    assert "Item Depth" not in plan["new_aspects"]
    assert plan["new_aspects"]["Item Width"] == ["18.1 in"]


class _Resp:
    status_code = 204
    text = ""


class FakeEbay:
    def __init__(self, fail_publish_once=True):
        self.inventory = {"sku": "N710P190503F", "product": {"title": "Vanity", "description": "", "aspects": dict(ASPECTS)}}
        self.offer = {"offerId": "O1", "listingDescription": LIVE_DESC, "listing": {"listingId": "L1"}}
        self.fail_publish_once = fail_publish_once
        self.inventory_puts = []


def _install_fake(monkeypatch, fake):
    monkeypatch.setattr(llw, "_fetch_live_listing_context",
                        lambda e, sku, expected_listing_id=None: (json.loads(json.dumps(fake.inventory)), dict(fake.offer)))

    def put(e, sku, payload):
        fake.inventory_puts.append(payload)
        fake.inventory = json.loads(json.dumps(payload))
        return _Resp()

    def offer_desc(e, offer_id, desc):
        fake.offer["listingDescription"] = desc

    def publish(e, offer_id):
        if fake.fail_publish_once:
            fake.fail_publish_once = False
            raise RuntimeError("publish failed")
        return {"listingId": "L1"}

    monkeypatch.setattr(llw, "_put_inventory_snapshot", put)
    monkeypatch.setattr(llw, "_update_offer_description_only", offer_desc)
    monkeypatch.setattr(llw, "_publish_offer_checked", publish)


def _db(tmp_path):
    conn = sqlite3.connect(tmp_path / "t.db")
    conn.row_factory = sqlite3.Row
    conn.execute("create table collected_products (sku text, status text, listing_id text, title text, description text,"
                 " attributes text, specs text, optimization text, logs text, updated_at text)")
    conn.execute("insert into collected_products values (?,?,?,?,?,?,?,?,?,?)", (
        "N710P190503F", "PUBLISHED", "L1", SOURCE["source_title"], SOURCE["source_description"],
        json.dumps(SOURCE["attributes"]), "{}",
        json.dumps({"title": "Vanity", "description": LIVE_DESC, "aspects": ASPECTS}), "[]", None))
    conn.commit()
    return conn


def test_run_live_rolls_back_when_publish_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(bf, "BACKUP_DIR", tmp_path / "bk")
    fake = FakeEbay(fail_publish_once=True)
    _install_fake(monkeypatch, fake)
    conn = _db(tmp_path)
    row = conn.execute("select * from collected_products").fetchone()

    rec = bf.run_live(conn, object(), row, "all", apply=True)

    assert rec["result"] == "ROLLED_BACK"
    assert fake.offer["listingDescription"] == LIVE_DESC
    assert fake.inventory["product"]["aspects"]["Item Depth"] == ["24.0 in"]
    # DB untouched on failure.
    opt = json.loads(conn.execute("select optimization from collected_products").fetchone()[0])
    assert opt["aspects"]["Item Depth"] == ["24.0 in"]


def test_run_live_applies_and_syncs_db(monkeypatch, tmp_path):
    monkeypatch.setattr(bf, "BACKUP_DIR", tmp_path / "bk")
    fake = FakeEbay(fail_publish_once=False)
    _install_fake(monkeypatch, fake)
    conn = _db(tmp_path)
    row = conn.execute("select * from collected_products").fetchone()

    rec = bf.run_live(conn, object(), row, "all", apply=True)

    assert rec["result"] == "DONE", rec
    assert "faucet sold separately" in fake.offer["listingDescription"]
    assert fake.inventory["product"]["aspects"]["Item Depth"] == ["18.1 in"]
    # Empty inventory product description stays untouched.
    assert fake.inventory["product"]["description"] == ""
    opt = json.loads(conn.execute("select optimization from collected_products").fetchone()[0])
    assert opt["aspects"]["Item Depth"] == ["18.1 in"]
    assert "faucet sold separately" in opt["description"]
    assert (tmp_path / "bk" / "N710P190503F.live.json").exists()


def test_dry_run_writes_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(bf, "BACKUP_DIR", tmp_path / "bk")
    fake = FakeEbay(fail_publish_once=False)
    _install_fake(monkeypatch, fake)
    conn = _db(tmp_path)
    row = conn.execute("select * from collected_products").fetchone()

    rec = bf.run_live(conn, object(), row, "all", apply=False)

    assert rec["result"] == "DRY_OK"
    assert fake.inventory_puts == []
    assert not (tmp_path / "bk").exists()


def test_plan_fix_is_idempotent_after_apply():
    first = bf.plan_fix("N710P190503F", "READY", "", SOURCE, "Vanity", {"description": LIVE_DESC}, ASPECTS, "all")
    again = bf.plan_fix("N710P190503F", "READY", "", SOURCE, "Vanity",
                        first["new_descriptions"], first["new_aspects"], "all")
    assert again["changes"] == [] and again["problems"] == []


def test_sanitize_inventory_payload_drops_invalid_weight():
    zero = bf.sanitize_inventory_payload({"packageWeightAndSize": {"weight": {"value": 0.0, "unit": "POUND"}, "shippingIrregular": False}})
    assert zero["packageWeightAndSize"] == {"shippingIrregular": False}
    ok = bf.sanitize_inventory_payload({"packageWeightAndSize": {"weight": {"value": "52.914", "unit": "POUND"}}})
    assert ok["packageWeightAndSize"]["weight"] == {"value": 52.91, "unit": "POUND"}
    assert bf.sanitize_inventory_payload({"product": {}}) == {"product": {}}
