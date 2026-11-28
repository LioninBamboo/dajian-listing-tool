"""Traffic report: top-200 truncation vs per-listing filter."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from src.services.ebay_performance import EbayPerformanceService


def _fake_response(records, status=200):
    r = MagicMock()
    r.status_code = status
    r.text = ""
    r.json.return_value = {
        "header": {
            "metrics": [
                {"key": "LISTING_IMPRESSION_TOTAL"},
                {"key": "LISTING_VIEWS_TOTAL"},
                {"key": "CLICK_THROUGH_RATE"},
                {"key": "SALES_CONVERSION_RATE"},
                {"key": "TRANSACTION"},
            ]
        },
        "records": records,
    }
    return r


def _rec(listing_id, imp=10, views=1):
    return {
        "dimensionValues": [{"value": str(listing_id)}],
        "metricValues": [
            {"value": imp, "applicable": True},
            {"value": views, "applicable": True},
            {"value": views / imp if imp else 0, "applicable": True},
            {"value": 0, "applicable": True},
            {"value": 0, "applicable": True},
        ],
    }


@patch("src.services.ebay_performance.requests.get")
@patch.object(EbayPerformanceService, "_headers", return_value={})
def test_fetch_traffic_top_n_marks_truncated(mock_headers, mock_get):
    svc = EbayPerformanceService.__new__(EbayPerformanceService)
    svc.base = "https://api.ebay.com"
    svc.oauth = MagicMock()
    # Exactly 200 records => truncated (API hard max)
    mock_get.return_value = _fake_response([_rec(i) for i in range(200)])
    out = svc.fetch_traffic_data(days=15)
    assert len(out) == 200
    assert svc.last_traffic_fetch_meta["api_ok"] is True
    assert svc.last_traffic_fetch_meta["is_truncated"] is True
    assert svc.last_traffic_fetch_meta["limit"] == 200
    assert svc.last_traffic_fetch_meta["record_count"] == 200
    params = mock_get.call_args.kwargs.get("params") or mock_get.call_args[1].get("params")
    assert "listing_ids" not in params["filter"]


@patch("src.services.ebay_performance.requests.get")
@patch.object(EbayPerformanceService, "_headers", return_value={})
def test_fetch_traffic_top_n_under_limit_not_truncated(mock_headers, mock_get):
    svc = EbayPerformanceService.__new__(EbayPerformanceService)
    svc.base = "https://api.ebay.com"
    svc.oauth = MagicMock()
    mock_get.return_value = _fake_response([_rec(i) for i in range(50)])
    out = svc.fetch_traffic_data(days=15)
    assert len(out) == 50
    assert svc.last_traffic_fetch_meta["is_truncated"] is False


@patch("src.services.ebay_performance.requests.get")
@patch.object(EbayPerformanceService, "_headers", return_value={})
def test_fetch_traffic_for_listing_uses_listing_ids_filter(mock_headers, mock_get):
    svc = EbayPerformanceService.__new__(EbayPerformanceService)
    svc.base = "https://api.ebay.com"
    svc.oauth = MagicMock()
    mock_get.return_value = _fake_response([_rec("L99", imp=7, views=2)])

    out = svc.fetch_traffic_for_listing("L99", days=15)

    assert out["impressions"] == 7
    assert out["views"] == 2
    params = mock_get.call_args.kwargs.get("params") or mock_get.call_args[1].get("params")
    assert "listing_ids:{L99}" in params["filter"]


@patch("src.services.ebay_performance.requests.get")
@patch.object(EbayPerformanceService, "_headers", return_value={})
def test_fetch_traffic_for_listing_empty_records_are_verified_zeros(mock_headers, mock_get):
    svc = EbayPerformanceService.__new__(EbayPerformanceService)
    svc.base = "https://api.ebay.com"
    svc.oauth = MagicMock()
    mock_get.return_value = _fake_response([])

    out = svc.fetch_traffic_for_listing("L0", days=90)

    assert out == {
        "impressions": 0,
        "views": 0,
        "ctr": 0.0,
        "conversion_rate": 0.0,
        "transactions": 0,
    }


@patch("src.services.ebay_performance.requests.get")
@patch.object(EbayPerformanceService, "_headers", return_value={})
def test_fetch_traffic_for_listing_api_error_returns_none(mock_headers, mock_get):
    svc = EbayPerformanceService.__new__(EbayPerformanceService)
    svc.base = "https://api.ebay.com"
    svc.oauth = MagicMock()
    mock_get.return_value = _fake_response([], status=500)

    assert svc.fetch_traffic_for_listing("L1", days=15) is None


@patch("src.services.ebay_performance.requests.get")
@patch.object(EbayPerformanceService, "_headers", return_value={})
def test_fetch_traffic_for_listings_batches_and_fills_verified_zeros(mock_headers, mock_get):
    svc = EbayPerformanceService.__new__(EbayPerformanceService)
    svc.base = "https://api.ebay.com"
    svc.oauth = MagicMock()

    # Chunk 1 returns L1 only (L2 omitted => verified zero); Chunk 2 returns L3 only.
    mock_get.side_effect = [
        _fake_response([_rec("L1", imp=120, views=0)]),
        _fake_response([_rec("L3", imp=45, views=2)]),
    ]

    with patch("src.services.ebay_performance.time.sleep"):
        out = svc.fetch_traffic_for_listings(["L1", "L2", "L3"], days=30, batch_size=2)

    assert mock_get.call_count == 2
    assert set(out.keys()) == {"L1", "L2", "L3"}
    assert out["L1"]["impressions"] == 120
    assert out["L1"]["views"] == 0
    assert out["L2"] == {
        "impressions": 0,
        "views": 0,
        "ctr": 0.0,
        "conversion_rate": 0.0,
        "transactions": 0,
    }
    assert out["L3"]["views"] == 2
    assert svc.last_traffic_fetch_meta["api_ok"] is True
    assert svc.last_traffic_fetch_meta["is_truncated"] is False
    assert svc.last_traffic_fetch_meta["mode"] == "listing_ids_batch"


@patch("src.services.ebay_performance.requests.get")
@patch.object(EbayPerformanceService, "_headers", return_value={})
def test_fetch_traffic_for_listings_chunk_error_marks_truncated_and_keeps_missing_absent(mock_headers, mock_get):
    svc = EbayPerformanceService.__new__(EbayPerformanceService)
    svc.base = "https://api.ebay.com"
    svc.oauth = MagicMock()

    mock_get.side_effect = [
        _fake_response([_rec("L1", imp=10, views=1)]),
        _fake_response([], status=500),
    ]

    with patch("src.services.ebay_performance.time.sleep"):
        out = svc.fetch_traffic_for_listings(["L1", "L2", "L3"], days=30, batch_size=2)

    assert "L1" in out
    assert "L2" in out  # from successful chunk 1
    assert "L3" not in out  # failed chunk 2 must NOT be faked as zero
    assert svc.last_traffic_fetch_meta["api_ok"] is True
    assert svc.last_traffic_fetch_meta["error_chunks"] == 1
    assert svc.last_traffic_fetch_meta["is_truncated"] is True


@patch("src.services.ebay_performance.load_published_listing_ids", return_value=["L10", "L20"])
@patch.object(EbayPerformanceService, "fetch_sales_data", return_value={"total_orders": 0, "total_revenue": 0.0, "by_listing": {}, "by_sku": {}})
@patch.object(EbayPerformanceService, "fetch_traffic_data", return_value={"L10": {"impressions": 5, "views": 0}})
def test_fetch_all_performance_auto_discovers_published_listings(mock_traffic, mock_sales, mock_discover):
    svc = EbayPerformanceService.__new__(EbayPerformanceService)
    svc.last_traffic_fetch_meta = {"api_ok": True, "is_truncated": False}

    res = svc.fetch_all_performance(traffic_days=30, sales_days=90)

    mock_discover.assert_called_once()
    mock_traffic.assert_called_once_with(days=30, listing_ids=["L10", "L20"])
    assert res["traffic_meta"]["is_truncated"] is False


@patch("src.services.ebay_performance.requests.get")
@patch.object(EbayPerformanceService, "_headers", return_value={})
def test_fetch_traffic_for_listings_retries_on_429(mock_headers, mock_get):
    svc = EbayPerformanceService.__new__(EbayPerformanceService)
    svc.base = "https://api.ebay.com"
    svc.oauth = MagicMock()

    mock_get.side_effect = [
        _fake_response([], status=429),
        _fake_response([_rec("L1", imp=25, views=1)]),
    ]

    with patch("src.services.ebay_performance.time.sleep"):
        out = svc.fetch_traffic_for_listings(["L1"], days=30, batch_size=10, max_retries_429=2)

    assert mock_get.call_count == 2
    assert out["L1"]["impressions"] == 25
    assert svc.last_traffic_fetch_meta["error_chunks"] == 0
    assert svc.last_traffic_fetch_meta["is_truncated"] is False


@patch("src.services.ebay_performance.requests.get")
@patch.object(EbayPerformanceService, "_headers", return_value={})
def test_fetch_traffic_for_listings_stops_early_on_persistent_429(mock_headers, mock_get):
    svc = EbayPerformanceService.__new__(EbayPerformanceService)
    svc.base = "https://api.ebay.com"
    svc.oauth = MagicMock()
    mock_get.return_value = _fake_response([], status=429)

    with patch("src.services.ebay_performance.time.sleep"):
        out = svc.fetch_traffic_for_listings(["L1", "L2", "L3", "L4"], days=30, batch_size=2, max_retries_429=1)

    assert out == {}
    # Chunk 1 tried 1 + 1 retry = 2 calls, then broke early without touching chunk 2
    assert mock_get.call_count == 2
    assert svc.last_traffic_fetch_meta["api_ok"] is False
    assert svc.last_traffic_fetch_meta["error_chunks"] == 2


def test_save_performance_cache_refuses_to_overwrite_healthy_cache_when_api_failed(tmp_path, monkeypatch):
    import src.services.ebay_performance as ep

    cache_file = tmp_path / "performance_cache.json"
    cache_file.write_text('{"traffic": {"L1": {"impressions": 10}}, "traffic_meta": {"api_ok": true}}', encoding="utf-8")
    monkeypatch.setattr(ep, "PERFORMANCE_CACHE_FILE", cache_file)

    ep.save_performance_cache({"traffic": {}, "traffic_meta": {"api_ok": False}})

    assert '"L1"' in cache_file.read_text(encoding="utf-8")


def test_load_performance_cache_handles_tz_aware_fetched_at(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import src.services.ebay_performance as ep

    cache_file = tmp_path / "performance_cache.json"
    cache_file.write_text(
        f'{{"traffic": {{"L1": {{"impressions": 5}}}}, "fetched_at": "{datetime.now(timezone.utc).isoformat()}"}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(ep, "resolve_runtime_cache_path", lambda *a, **k: cache_file)

    loaded = ep.load_performance_cache(max_age_hours=4)
    assert loaded is not None
    assert loaded["traffic"]["L1"]["impressions"] == 5
