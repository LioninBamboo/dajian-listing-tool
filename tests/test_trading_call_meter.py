"""Trading API call meter: one line per request, never breaks the call."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import src.utils.trading_call_meter as meter  # noqa: E402
from src.clients.ebay_trading_client import EbayTradingClient  # noqa: E402

spec = importlib.util.spec_from_file_location("trading_call_report", ROOT / "scripts" / "trading_call_report.py")
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)


def _lines(tmp_path):
    files = list(tmp_path.glob("*.jsonl"))
    assert len(files) == 1
    return [json.loads(x) for x in files[0].read_text(encoding="utf-8").splitlines()]


def test_record_writes_call_and_caller(tmp_path, monkeypatch):
    monkeypatch.setattr(meter, "METER_DIR", tmp_path)

    def some_job():
        meter.record_trading_call("GetItem")

    some_job()
    (row,) = _lines(tmp_path)
    assert row["call"] == "GetItem"
    assert row["caller"] == "test_trading_call_meter.py:some_job"
    assert row["store"] == ROOT.name


def test_record_never_raises(monkeypatch):
    monkeypatch.setattr(meter, "METER_DIR", Path("Z:/no/such/drive/\0bad"))
    meter.record_trading_call("GetItem")  # must not raise


def test_trading_client_call_is_counted_with_real_caller(tmp_path, monkeypatch):
    monkeypatch.setattr(meter, "METER_DIR", tmp_path)
    ebay = MagicMock(env="production", app_id="a", dev_id="d", cert_id="c")
    ebay.get_oauth_token.return_value = "tok"
    with patch("src.clients.ebay_trading_client._create_trading_session") as mk:
        mk.return_value.post.return_value = MagicMock(text="<Ack>Success</Ack>")
        client = EbayTradingClient(ebay)

        def health_check_job():
            return client.get_item("123")

        health_check_job()
    (row,) = _lines(tmp_path)
    assert row["call"] == "GetItem"
    # Plumbing frames (get_item/call/_build_headers) are skipped.
    assert row["caller"] == "test_trading_call_meter.py:health_check_job"


def test_report_sums_across_store_roots(tmp_path):
    for store, calls in (("MainStore", ["GetItem"] * 3 + ["GetMyeBaySelling"]), ("SubStore", ["GetItem"])):
        d = tmp_path / store / "logs" / "trading_calls"
        d.mkdir(parents=True)
        d.joinpath("20261209.jsonl").write_text("".join(
            json.dumps({"call": c, "store": store, "task": "t.py", "caller": "x.py:f"}) + "\n" for c in calls
        ) + "not json\n", encoding="utf-8")
    rows = report.load_calls([tmp_path / "MainStore", tmp_path / "SubStore"], "20261209")
    s = report.summarize(rows)
    assert s["total"] == 5
    assert s["by_call"][0] == ("GetItem", 4)
    assert dict(s["by_store"]) == {"MainStore": 4, "SubStore": 1}
    assert "5 / 5000" in report.render(s)
