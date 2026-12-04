"""
eBay 性能数据服务

从 eBay Analytics API (流量) 和 Fulfillment API (订单) 获取实际表现数据:
- 展示量 (impressions)
- 浏览量 (views/clicks)
- 点击率 (CTR)
- 售出数量 (transactions)
- 销售转化率 (conversion rate)
- 实际订单详情
"""
import os
import sys
import json
import time
import sqlite3
import logging
import warnings
import requests
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections import defaultdict
from typing import Iterable, Optional

PROJECT_ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")
from src.utils.runtime_cache import get_runtime_cache_path, resolve_runtime_cache_path

logger = logging.getLogger(__name__)
warnings.filterwarnings('ignore')


PERFORMANCE_CACHE_FILE = get_runtime_cache_path('performance_cache.json')


class EbayPerformanceService:
    """eBay 性能数据获取服务"""
    
    METRICS = [
        'LISTING_IMPRESSION_TOTAL',
        'LISTING_VIEWS_TOTAL',
        'CLICK_THROUGH_RATE',
        'SALES_CONVERSION_RATE',
        'TRANSACTION',
    ]
    
    def __init__(self):
        from src.services.ebay_auth import EbayOAuthService
        self.oauth = EbayOAuthService(os.getenv('EBAY_ENVIRONMENT', 'PRODUCTION'))
        self.base = self.oauth.api_base
        self.last_traffic_fetch_meta = {
            'api_ok': False,
            'record_count': 0,
            'limit': 0,
            'is_truncated': False,
        }
    
    def _headers(self):
        token = self.oauth.get_valid_token()
        return {
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
            'X-EBAY-C-MARKETPLACE-ID': 'EBAY_US',
        }

    @staticmethod
    def _format_ebay_utc_timestamp(dt: datetime) -> str:
        """Format timezone-aware UTC timestamps in the shape expected by eBay filters."""
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc).replace(microsecond=0)
        return dt.strftime('%Y-%m-%dT%H:%M:%S.000Z')

    @staticmethod
    def _zero_traffic_entry() -> dict:
        return {
            'impressions': 0,
            'views': 0,
            'ctr': 0.0,
            'conversion_rate': 0.0,
            'transactions': 0,
        }

    @staticmethod
    def _parse_traffic_records(data: dict) -> dict[str, dict]:
        """Parse Analytics traffic_report records using response header metric keys."""
        header_metrics = data.get('header', {}).get('metrics', [])
        metric_keys = [m.get('key', '') for m in header_metrics]
        parsed: dict[str, dict] = {}
        for rec in data.get('records', []) or []:
            dims = rec.get('dimensionValues', [])
            vals = rec.get('metricValues', [])
            listing_id = str(dims[0].get('value', '') or '').strip() if dims else ''
            if not listing_id:
                continue

            entry = {}
            for i, mv in enumerate(vals):
                key = metric_keys[i] if i < len(metric_keys) else f'metric_{i}'
                val = mv.get('value', 0) if mv.get('applicable', False) else 0
                entry[key] = val

            parsed[listing_id] = {
                'impressions': int(float(entry.get('LISTING_IMPRESSION_TOTAL', 0) or 0)),
                'views': int(float(entry.get('LISTING_VIEWS_TOTAL', 0) or 0)),
                'ctr': float(entry.get('CLICK_THROUGH_RATE', 0) or 0),
                'conversion_rate': float(entry.get('SALES_CONVERSION_RATE', 0) or 0),
                'transactions': int(float(entry.get('TRANSACTION', 0) or 0)),
            }
        return parsed

    # ─── Analytics API (Traffic) ───

    def fetch_traffic_data(self, days=30, listing_ids: Optional[Iterable[str]] = None):
        """
        从 eBay Analytics API 获取 listing 的流量数据

        当传入 listing_ids 时按批次过滤拉取全量（避免无过滤 Top-200 截断）；
        未传入 listing_ids 时保持原有单次 Top-200 查询以兼容旧调用。

        Returns:
            dict: {listing_id: {impressions, views, ctr, conversion_rate, transactions}}
        """
        if listing_ids is not None:
            return self.fetch_traffic_for_listings(listing_ids, days=days)

        now_utc = datetime.now(timezone.utc).replace(microsecond=0)
        start_utc = (now_utc - timedelta(days=days)).replace(hour=0, minute=0, second=0)
        end_date = self._format_ebay_utc_timestamp(now_utc)
        start_date = self._format_ebay_utc_timestamp(start_utc)

        url = f"{self.base}/sell/analytics/v1/traffic_report"

        all_records = {}
        limit = 200
        self.last_traffic_fetch_meta = {
            'api_ok': False,
            'record_count': 0,
            'limit': limit,
            'is_truncated': False,
        }

        # eBay API 硬限制: 最多返回 200 条记录, offset 分页无效
        params = {
            'dimension': 'LISTING',
            'filter': f'date_range:[{start_date}..{end_date}]',
            'metric': ','.join(self.METRICS),
            'sort': '-LISTING_IMPRESSION_TOTAL',
            'limit': str(limit),
            'offset': '0',
        }

        try:
            logger.info("Fetching Analytics traffic data for UTC range %s -> %s", start_date, end_date)
            r = requests.get(url, headers=self._headers(), params=params,
                            timeout=60, verify=False)
            if r.status_code != 200:
                logger.error(f"Analytics API error {r.status_code}: {r.text[:300]}")
                return all_records

            data = r.json()
            records = data.get('records', [])
            self.last_traffic_fetch_meta = {
                'api_ok': True,
                'record_count': len(records),
                'limit': limit,
                'is_truncated': len(records) >= limit,
            }

            all_records.update(self._parse_traffic_records(data))
            logger.info(f"Fetched traffic data: {len(records)} records (API max 200)")

        except Exception as e:
            logger.error(f"Analytics API exception: {e}")

        logger.info(f"Total traffic records: {len(all_records)}")
        return all_records

    def fetch_traffic_for_listings(
        self,
        listing_ids: Iterable[str],
        days: int = 30,
        batch_size: int = 150,
        request_interval_sec: float = 1.2,
        max_retries_429: int = 3,
    ) -> dict[str, dict]:
        """Batch-query Analytics traffic_report by listing_ids to bypass top-200 truncation."""
        unique_ids = list(dict.fromkeys(
            str(lid).strip() for lid in listing_ids if str(lid or '').strip()
        ))
        limit = 200
        safe_batch = max(1, min(int(batch_size), limit))
        if not unique_ids:
            self.last_traffic_fetch_meta = {
                'api_ok': True,
                'record_count': 0,
                'requested_count': 0,
                'limit': limit,
                'mode': 'listing_ids_batch',
                'error_chunks': 0,
                'is_truncated': False,
            }
            return {}

        now_utc = datetime.now(timezone.utc).replace(microsecond=0)
        start_utc = (now_utc - timedelta(days=days)).replace(hour=0, minute=0, second=0)
        end_date = self._format_ebay_utc_timestamp(now_utc)
        start_date = self._format_ebay_utc_timestamp(start_utc)
        url = f"{self.base}/sell/analytics/v1/traffic_report"

        all_records: dict[str, dict] = {}
        ok_chunks = 0
        error_chunks = 0
        hit_limit = False
        total_chunks = (len(unique_ids) + safe_batch - 1) // safe_batch

        for idx, i in enumerate(range(0, len(unique_ids), safe_batch)):
            if idx > 0 and request_interval_sec > 0:
                time.sleep(request_interval_sec)
            chunk = unique_ids[i:i + safe_batch]
            params = {
                'dimension': 'LISTING',
                'filter': f"date_range:[{start_date}..{end_date}],listing_ids:{{{ '|'.join(chunk) }}}",
                'metric': ','.join(self.METRICS),
                'sort': '-LISTING_IMPRESSION_TOTAL',
                'limit': str(limit),
                'offset': '0',
            }
            r = None
            for attempt in range(max_retries_429 + 1):
                try:
                    r = requests.get(url, headers=self._headers(), params=params, timeout=60, verify=False)
                except Exception as exc:
                    r = None
                    if attempt < max_retries_429:
                        time.sleep(2.0 * (attempt + 1))
                        continue
                    logger.error("Analytics batch exception (chunk %d/%d): %s", idx + 1, total_chunks, exc)
                    break

                if r.status_code == 429 and attempt < max_retries_429:
                    retry_after = 0.0
                    try:
                        retry_after = float((getattr(r, 'headers', None) or {}).get('Retry-After') or 0)
                    except (TypeError, ValueError):
                        retry_after = 0.0
                    delay = max(retry_after, 2.0 * (2 ** attempt))
                    logger.warning("Analytics 429 on chunk %d/%d, retrying in %.1fs", idx + 1, total_chunks, delay)
                    time.sleep(delay)
                    continue
                break

            if r is None or r.status_code != 200:
                error_chunks += 1
                if r is not None:
                    logger.error(
                        "Analytics batch error %s (chunk %d/%d): %s",
                        r.status_code, idx + 1, total_chunks, r.text[:300],
                    )
                    if r.status_code == 429:
                        logger.warning("Analytics rate-limited; stopping batch loop early to avoid quota burn")
                        error_chunks += (total_chunks - (idx + 1))
                        break
                continue

            data = r.json()
            raw_records = data.get('records', []) or []
            if len(raw_records) >= limit:
                hit_limit = True
            parsed = self._parse_traffic_records(data)
            all_records.update(parsed)
            if len(raw_records) < limit:
                for lid in chunk:
                    if lid not in all_records:
                        all_records[lid] = self._zero_traffic_entry()
            ok_chunks += 1

        self.last_traffic_fetch_meta = {
            'api_ok': ok_chunks > 0,
            'record_count': len(all_records),
            'requested_count': len(unique_ids),
            'limit': limit,
            'mode': 'listing_ids_batch',
            'error_chunks': error_chunks,
            'is_truncated': bool(error_chunks > 0 or hit_limit),
        }
        logger.info(
            "Batch traffic fetched: %d/%d listings (errors=%d, truncated=%s)",
            len(all_records), len(unique_ids), error_chunks, self.last_traffic_fetch_meta['is_truncated'],
        )
        return all_records

    def fetch_traffic_for_listing(self, listing_id: str, days: int = 90):
        """Per-listing Traffic Report. Never infers zero from top-200 absence.

        Returns a metrics dict when the API responds, including verified zeros
        when the listing filter returns no rows. Returns None on API failure.
        """
        lid = str(listing_id or "").strip()
        if not lid:
            return None

        now_utc = datetime.now(timezone.utc).replace(microsecond=0)
        start_utc = (now_utc - timedelta(days=days)).replace(hour=0, minute=0, second=0)
        end_date = self._format_ebay_utc_timestamp(now_utc)
        start_date = self._format_ebay_utc_timestamp(start_utc)
        url = f"{self.base}/sell/analytics/v1/traffic_report"
        params = {
            "dimension": "LISTING",
            "filter": f"date_range:[{start_date}..{end_date}],listing_ids:{{{lid}}}",
            "metric": ",".join(self.METRICS),
            "sort": "-LISTING_IMPRESSION_TOTAL",
            "limit": "1",
            "offset": "0",
        }
        try:
            r = requests.get(url, headers=self._headers(), params=params, timeout=60, verify=False)
            if r.status_code != 200:
                logger.error(
                    "Analytics per-listing error %s for %s: %s",
                    r.status_code,
                    lid,
                    r.text[:300],
                )
                return None
            data = r.json()
            records = data.get("records") or []
            if not records:
                return self._zero_traffic_entry()
            parsed = self._parse_traffic_records(data)
            if lid in parsed:
                return parsed[lid]
            if parsed:
                return next(iter(parsed.values()))
            # The listing_ids filter pins the response to this listing, so a
            # record without dimensionValues still belongs to it.
            pinned = {**data, "records": [{**records[0], "dimensionValues": [{"value": lid}]}]}
            return self._parse_traffic_records(pinned).get(lid)
        except Exception as exc:
            logger.error("Analytics per-listing exception for %s: %s", lid, exc)
            return None


    # ─── Fulfillment API (Orders/Sales) ───
    
    def fetch_sales_data(self, days=90):
        """
        从 eBay Fulfillment API 获取订单数据，按 listing_id 和 SKU 汇总
        
        Returns:
            dict: {
                'by_listing': {listing_id: {sku, qty, revenue, orders, titles}},
                'by_sku': {sku: {qty, revenue, orders, listing_ids}},
                'total_orders': int,
                'total_revenue': float
            }
        """
        now_utc = datetime.now(timezone.utc).replace(microsecond=0)
        date_from = self._format_ebay_utc_timestamp(
            (now_utc - timedelta(days=days)).replace(hour=0, minute=0, second=0)
        )
        url = f"{self.base}/sell/fulfillment/v1/order"
        
        all_orders = []
        offset = 0
        limit = 50
        
        while True:
            params = {
                'filter': f'creationdate:[{date_from}..]',
                'limit': str(limit),
                'offset': str(offset),
            }
            
            try:
                r = requests.get(url, headers=self._headers(), params=params,
                                timeout=60, verify=False)
                if r.status_code != 200:
                    logger.error(f"Fulfillment API error {r.status_code}: {r.text[:300]}")
                    break
                
                data = r.json()
                orders = data.get('orders', [])
                total = data.get('total', 0)
                
                all_orders.extend(orders)
                
                if len(all_orders) >= total or len(orders) < limit:
                    break
                offset += limit
                
            except Exception as e:
                logger.error(f"Fulfillment API exception: {e}")
                break
        
        # Aggregate by listing_id and SKU
        by_listing = defaultdict(lambda: {
            'sku': '', 'qty': 0, 'revenue': 0.0, 'orders': 0, 'order_ids': set(), 'titles': set()
        })
        by_sku = defaultdict(lambda: {
            'qty': 0, 'revenue': 0.0, 'orders': 0, 'order_ids': set(), 'listing_ids': set()
        })
        total_revenue = 0.0

        for order in all_orders:
            order_id = order.get('orderId') or order.get('legacyOrderId') or ''
            for li in order.get('lineItems', []):
                listing_id = li.get('legacyItemId', '')
                sku = li.get('sku', '')
                qty = li.get('quantity', 0)
                price = float(li.get('lineItemCost', {}).get('value', 0))
                title = li.get('title', '')[:60]
                
                if listing_id:
                    by_listing[listing_id]['sku'] = sku
                    by_listing[listing_id]['qty'] += qty
                    by_listing[listing_id]['revenue'] += price
                    if order_id:
                        by_listing[listing_id]['order_ids'].add(order_id)
                    by_listing[listing_id]['titles'].add(title)

                if sku:
                    by_sku[sku]['qty'] += qty
                    by_sku[sku]['revenue'] += price
                    if order_id:
                        by_sku[sku]['order_ids'].add(order_id)
                    if listing_id:
                        by_sku[sku]['listing_ids'].add(listing_id)
                
                total_revenue += price
        
        # Convert sets to lists for JSON serialization
        for lid, info in by_listing.items():
            info['orders'] = len(info['order_ids'])
            del info['order_ids']
            info['titles'] = list(info['titles'])
        for sku, info in by_sku.items():
            info['orders'] = len(info['order_ids'])
            del info['order_ids']
            info['listing_ids'] = list(info['listing_ids'])
        
        result = {
            'by_listing': dict(by_listing),
            'by_sku': dict(by_sku),
            'total_orders': len(all_orders),
            'total_revenue': total_revenue,
        }
        
        logger.info(f"Total orders: {len(all_orders)}, unique listings sold: {len(by_listing)}, "
                    f"total revenue: ${total_revenue:.2f}")
        return result
    
    # ─── Combined Performance Data ───

    def fetch_all_performance(
        self,
        traffic_days=30,
        sales_days=90,
        listing_ids: Optional[Iterable[str]] = None,
        auto_discover_listings: bool = True,
    ):
        """
        获取综合性能数据: 流量 + 销售
        
        Returns:
            dict: {
                'traffic': {listing_id: {impressions, views, ctr, ...}},
                'sales': {by_listing: {...}, by_sku: {...}, ...},
                'fetched_at': ISO timestamp,
                'traffic_days': int,
                'sales_days': int,
            }
        """
        target_ids = listing_ids
        if target_ids is None and auto_discover_listings:
            discovered = load_published_listing_ids()
            if discovered:
                target_ids = discovered
        traffic = self.fetch_traffic_data(days=traffic_days, listing_ids=target_ids)
        sales = self.fetch_sales_data(days=sales_days)
        
        return {
            'traffic': traffic,
            'sales': sales,
            'traffic_meta': dict(self.last_traffic_fetch_meta),
            'fetched_at': datetime.now().isoformat(),
            'traffic_days': traffic_days,
            'sales_days': sales_days,
        }


def load_published_listing_ids(db_path: Optional[Path] = None) -> list[str]:
    """Read PUBLISHED listing_ids from ebay_collection.db in read-only mode."""
    target = Path(db_path) if db_path else (PROJECT_ROOT / "ebay_collection.db")
    if not target.is_file():
        return []
    try:
        conn = sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT DISTINCT listing_id FROM collected_products "
                "WHERE status = 'PUBLISHED' AND listing_id IS NOT NULL AND TRIM(listing_id) != ''"
            ).fetchall()
            return [str(r[0]).strip() for r in rows if r and r[0]]
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("Failed to load published listing_ids from %s: %s", target, exc)
        return []


def get_performance_cache_path():
    """获取性能数据缓存路径"""
    return PERFORMANCE_CACHE_FILE


def save_performance_cache(data):
    """保存性能数据到缓存文件（api_ok=False 时不覆盖已有健康缓存）"""
    cache_path = get_performance_cache_path()
    api_ok = bool(((data or {}).get('traffic_meta') or {}).get('api_ok'))
    if not api_ok and cache_path.exists():
        logger.warning(
            "Skipping save_performance_cache: traffic_meta.api_ok is False; keeping existing %s",
            cache_path,
        )
        return
    # Convert defaultdicts and sets for JSON
    with open(cache_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)
    logger.info(f"Saved performance cache to {cache_path}")


def load_performance_cache(max_age_hours=4):
    """
    从缓存加载性能数据。如果缓存超过 max_age_hours 小时则返回 None
    
    Returns:
        dict or None
    """
    cache_path = resolve_runtime_cache_path(
        'performance_cache.json',
        legacy_filename='_performance_cache.json',
    )
    if not cache_path.exists():
        return None
    
    try:
        with open(cache_path, encoding='utf-8') as f:
            data = json.load(f)
        
        fetched_at = data.get('fetched_at', '')
        if fetched_at:
            dt = datetime.fromisoformat(str(fetched_at).replace('Z', '+00:00'))
            now = datetime.now(dt.tzinfo) if dt.tzinfo is not None else datetime.now()
            age = now - dt
            if age.total_seconds() > max_age_hours * 3600:
                logger.info(f"Performance cache expired ({age})")
                return None
        
        return data
    except Exception as e:
        logger.warning(f"Failed to load performance cache: {e}")
        return None


# ─── CLI: 直接运行获取并缓存数据 ───

if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    
    print("=" * 60)
    print("Fetching eBay performance data...")
    print("=" * 60)
    
    svc = EbayPerformanceService()
    data = svc.fetch_all_performance(traffic_days=30, sales_days=90)
    
    # Summary
    traffic = data['traffic']
    sales = data['sales']
    
    print(f"\n--- Traffic (last 30 days) ---")
    print(f"Listings with traffic data: {len(traffic)}")
    if traffic:
        total_imp = sum(v['impressions'] for v in traffic.values())
        total_views = sum(v['views'] for v in traffic.values())
        total_tx = sum(v['transactions'] for v in traffic.values())
        print(f"Total impressions: {total_imp:,}")
        print(f"Total views: {total_views:,}")
        print(f"Total transactions: {total_tx}")
        
        # Top 10
        top = sorted(traffic.items(), key=lambda x: x[1]['impressions'], reverse=True)[:10]
        print(f"\nTop 10 by impressions:")
        for lid, info in top:
            print(f"  {lid}: {info['impressions']:,} imp | {info['views']} views | {info['transactions']} tx | CTR {info['ctr']:.1%}")
    
    print(f"\n--- Sales (last 90 days) ---")
    print(f"Total orders: {sales['total_orders']}")
    print(f"Total revenue: ${sales['total_revenue']:,.2f}")
    print(f"Unique listings sold: {len(sales['by_listing'])}")
    print(f"Unique SKUs sold: {len(sales['by_sku'])}")
    
    if sales['by_sku']:
        print(f"\nSales by SKU:")
        for sku, info in sorted(sales['by_sku'].items(), key=lambda x: x[1]['qty'], reverse=True):
            print(f"  {sku}: {info['qty']} sold, ${info['revenue']:,.2f}")
    
    # Save cache
    save_performance_cache(data)
    print(f"\nCache saved to {get_performance_cache_path()}")
