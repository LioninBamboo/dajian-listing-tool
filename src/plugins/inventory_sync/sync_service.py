"""
库存与价格同步服务

每日检查大建云仓库存和价格，同步到 eBay:
1. 无库存 → eBay 库存设为 0
2. 价格变化 → 按利润率重新计算 eBay 售价
3. 已下架商品 → 跳过不处理
"""
import sys
import os
import json
import math
import sqlite3
import logging
import time
from decimal import Decimal
from pathlib import Path
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass
from xml.sax.saxutils import escape as xml_escape

# 添加项目根目录到 path
PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")
from src.clients.dajian_client import extract_available_inventory_quantity
from src.utils.ebay_quantity import _listing_quantity_cap, assess_quantity_alignment
from src.utils.inventory_restock_hold import (
    is_restock_held,
    should_block_positive_quantity,
)
from src.utils.price_experiment import is_price_experiment_pinned
from src.utils.reprice_hold import is_manual_price_hold
from src.services.live_listing_coverage import (
    CoverageReport,
    LiveListing,
    build_coverage_report,
    load_db_listing_rows,
    sync_scope_products,
)
from src.utils.sold_through_relist import (
    completed_because_sold,
    extract_item_id,
    parse_trading_item_xml,
    trading_ack_ok,
    trading_error_summary,
    trading_site_id,
)


def pin_offer_category_fields(offer: dict) -> dict:
    """Snapshot live offer category fields so sync PUTs cannot move taxonomy."""
    listing = offer.get("listing") if isinstance(offer.get("listing"), dict) else {}
    return {
        "categoryId": offer.get("categoryId") if "categoryId" in offer else None,
        "listing_categoryId": listing.get("categoryId") if listing and "categoryId" in listing else None,
        "_had_categoryId": "categoryId" in offer,
        "_had_listing_categoryId": bool(listing) and "categoryId" in listing,
    }


def apply_pinned_offer_category(offer: dict, pinned: dict | None) -> dict:
    """Restore GET-time category fields onto an outgoing offer payload.

    If the GET had no ``categoryId``, the PUT must not add one.
    """
    if not isinstance(offer, dict) or not pinned:
        return offer
    if pinned.get("_had_categoryId"):
        if pinned.get("categoryId") is None:
            offer.pop("categoryId", None)
        else:
            offer["categoryId"] = pinned["categoryId"]
    else:
        offer.pop("categoryId", None)
    listing = offer.get("listing")
    if isinstance(listing, dict):
        if pinned.get("_had_listing_categoryId"):
            if pinned.get("listing_categoryId") is None:
                listing.pop("categoryId", None)
            else:
                listing["categoryId"] = pinned["listing_categoryId"]
        else:
            listing.pop("categoryId", None)
    return offer


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    try:
        parsed = float(value)
    except ValueError:
        return default
    return parsed if parsed >= 0 else default


# Inventory sync may write an eBay price only when the GIGA base-cost move is
# material, or when the live listing is below the existing cost floor.
# Values are USD. SYNC_PRICE_CHANGE_PCT is a percent (2 → 2%), not a ratio.
SYNC_PRICE_CHANGE_PCT = 2.0
SYNC_PRICE_CHANGE_MIN_USD = 1.0
PRICE_WRITE_BASE_COST_KEY = "price_write_base_cost"
_LISTING_PRICE_META_KEYS = (
    "selling_price",
    "market_avg_price",
    "pricing_strategy",
    "repriced_at",
    "health_repriced_at",
    PRICE_WRITE_BASE_COST_KEY,
)


def sync_price_change_pct() -> float:
    return _env_float("SYNC_PRICE_CHANGE_PCT", SYNC_PRICE_CHANGE_PCT)


def sync_price_change_min_usd() -> float:
    return _env_float("SYNC_PRICE_CHANGE_MIN_USD", SYNC_PRICE_CHANGE_MIN_USD)


def parse_usd(value) -> Optional[float]:
    """Parse a USD amount. None / blank / NaN / inf / non-numeric → None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def baseline_base_cost(cost_breakdown) -> Optional[float]:
    """Cost at the last eBay price write, not the last sync's refreshed cost.

    Small GIGA drifts must accumulate against this baseline. Using the cost
    stored on the previous sync would reset the delta every day and never
    cross the 2% / $1 thresholds.
    """
    if isinstance(cost_breakdown, str):
        try:
            cost_breakdown = json.loads(cost_breakdown)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
    if not isinstance(cost_breakdown, dict):
        return None
    written = parse_usd(cost_breakdown.get(PRICE_WRITE_BASE_COST_KEY))
    if written is not None and written > 0:
        return written
    stored = parse_usd(cost_breakdown.get("base_cost"))
    if stored is not None and stored > 0:
        return stored
    return None


def is_material_base_cost_change(
    old_base_cost,
    new_base_cost,
    *,
    pct_threshold: Optional[float] = None,
    min_usd: Optional[float] = None,
) -> bool:
    """True iff |Δ| / old > pct/100 AND |Δ| > min_usd. Both strictly greater."""
    old = parse_usd(old_base_cost)
    new = parse_usd(new_base_cost)
    if old is None or new is None or old <= 0 or new < 0:
        return False
    if pct_threshold is None:
        pct_threshold = sync_price_change_pct()
    if min_usd is None:
        min_usd = sync_price_change_min_usd()
    try:
        pct_threshold = float(pct_threshold)
        min_usd = float(min_usd)
    except (TypeError, ValueError):
        pct_threshold = SYNC_PRICE_CHANGE_PCT
        min_usd = SYNC_PRICE_CHANGE_MIN_USD
    if not math.isfinite(pct_threshold) or not math.isfinite(min_usd):
        pct_threshold = SYNC_PRICE_CHANGE_PCT
        min_usd = SYNC_PRICE_CHANGE_MIN_USD
    old_d = Decimal(str(old))
    new_d = Decimal(str(new))
    delta = abs(new_d - old_d)
    pct = delta / old_d
    return (
        pct > (Decimal(str(pct_threshold)) / Decimal("100"))
        and delta > Decimal(str(min_usd))
    )


def listing_price_below_cost_floor(
    live_price, product_price, shipping_cost
) -> bool:
    """True when the live listing fails the 10% sale-price net-margin floor.

    Uses ``PricingEngine.net_margin_floor_price`` (MIN_NET_MARGIN, 1-cent
    tolerance). Unknown live / cost → False (no write).
    """
    live = parse_usd(live_price)
    product = parse_usd(product_price)
    shipping = parse_usd(shipping_cost)
    if live is None or live <= 0 or product is None or product <= 0:
        return False
    if shipping is None:
        shipping = 0.0
    if shipping < 0:
        return False
    try:
        from src.services.pricing_engine import PricingEngine

        landed = PricingEngine.calculate_dajian_cost(product, shipping)[
            "total_dajian_cost"
        ]
        floor_result = PricingEngine.compute_net_margin_floor(landed)
        if not floor_result["ok"]:
            return False
        floor = float(floor_result["price"])
    except Exception:
        return False
    return live + 0.01 < floor


def resolve_current_listing_price(
    product: Optional[Dict], live_offer_price=None
) -> Optional[float]:
    """Live listing price for the floor check.

    Prefer the last price smart reprice wrote (cost_breakdown.selling_price),
    then a live eBay offer. Never use collected_products.suggested_price —
    that column is the sync 15% target and is the stale DB=$230.74 in
    ``eBay=$202.46 vs DB=$230.74``.
    """
    if isinstance(product, dict):
        injected = parse_usd(product.get("live_price"))
        if injected is not None and injected > 0:
            return injected
        breakdown = product.get("cost_breakdown")
        if isinstance(breakdown, str):
            try:
                breakdown = json.loads(breakdown)
            except (json.JSONDecodeError, TypeError, ValueError):
                breakdown = None
        if isinstance(breakdown, dict):
            selling = parse_usd(breakdown.get("selling_price"))
            if selling is not None and selling > 0:
                return selling
    live = parse_usd(live_offer_price)
    if live is not None and live > 0:
        return live
    return None


@dataclass(frozen=True)
class SyncPriceDecision:
    write: bool
    reason: str
    new_base_cost: Optional[float] = None
    baseline_base_cost: Optional[float] = None
    live_price: Optional[float] = None


def decide_sync_price_action(
    *,
    giga_product_price,
    giga_shipping_cost,
    cost_breakdown,
    live_listing_price,
    pct_threshold: Optional[float] = None,
    min_usd: Optional[float] = None,
) -> SyncPriceDecision:
    """Decide whether inventory sync may write an eBay price.

    Rule 1: material GIGA base-cost change vs last price-write baseline.
    Rule 2: live listing below the 10% sale-price net-margin floor.
    Otherwise keep the live price. Store-agnostic (main / GP / Aqua).
    """
    product = parse_usd(giga_product_price)
    if product is None or product <= 0:
        return SyncPriceDecision(False, "no_price_data")

    if giga_shipping_cost is None or (
        isinstance(giga_shipping_cost, str) and not giga_shipping_cost.strip()
    ):
        shipping = 0.0
    else:
        shipping = parse_usd(giga_shipping_cost)
        if shipping is None or shipping < 0:
            return SyncPriceDecision(False, "unknown_cost")

    new_base = product + shipping
    baseline = baseline_base_cost(cost_breakdown)
    live = parse_usd(live_listing_price)
    if live is not None and live <= 0:
        live = None

    if is_material_base_cost_change(
        baseline, new_base, pct_threshold=pct_threshold, min_usd=min_usd
    ):
        return SyncPriceDecision(
            True, "material_cost_change", new_base, baseline, live
        )

    if listing_price_below_cost_floor(live, product, shipping):
        return SyncPriceDecision(True, "below_floor", new_base, baseline, live)

    if baseline is None:
        return SyncPriceDecision(False, "unknown_cost", new_base, None, live)

    if abs(new_base - baseline) > 0:
        return SyncPriceDecision(
            False, "small_cost_change", new_base, baseline, live
        )
    return SyncPriceDecision(False, "no_change", new_base, baseline, live)


def _is_transient_dajian_connect_error(error: Exception) -> bool:
    message = str(error)
    transient_markers = (
        "NameResolutionError",
        "getaddrinfo failed",
        "Connection Error",
        "Max retries exceeded",
        "Read timed out",
        "Connection timed out",
        "API Timeout",
        "Proxy Error",
        "Temporary failure",
    )
    return any(marker in message for marker in transient_markers)


@dataclass
class SyncResult:
    """同步结果"""
    sku: str
    action: str  # 'out_of_stock', 'price_updated', 'skipped', 'error'
    old_value: str = ""
    new_value: str = ""
    message: str = ""
    supplier_in_stock: Optional[bool] = None


class InventorySyncService:
    """库存同步服务"""
    
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or str(PROJECT_ROOT / "ebay_collection.db")
        self.logger = logging.getLogger(__name__)
        self._dajian_client = None
        self._price_cache: Dict[str, Dict] = {}
        self._inventory_cache: Dict[str, Dict] = {}
        self._last_dajian_connection_error = ""
        self.last_sync_scope_count = 0
        self.last_sync_skipped_count = 0
        self.last_coverage_report: Optional[CoverageReport] = None
        self.price_writes = 0
        self.small_cost_change_skipped = 0
        self.floor_raises = 0
        self._init_sync_table()

    def _connect(self) -> sqlite3.Connection:
        """Open SQLite with a busy wait so a concurrent scheduler task does not skip OOS writes."""
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _get_dajian_client(self):
        """Lazily create a single Dajian client so one sync run can reuse HTTP sessions."""
        if self._dajian_client is not None:
            return self._dajian_client

        from src.clients.dajian_client import DaJianClient

        client_id = os.getenv("DAJIAN_API_KEY")
        client_secret = os.getenv("DAJIAN_API_SECRET")

        if not client_id or not client_secret:
            raise ValueError("Missing DAJIAN_API_KEY or DAJIAN_API_SECRET in .env")

        self._dajian_client = DaJianClient(client_id, client_secret)
        return self._dajian_client

    @property
    def last_dajian_connection_error(self) -> str:
        return getattr(self, "_last_dajian_connection_error", "")

    def test_dajian_connection(self, attempts: Optional[int] = None, delay_sec: Optional[float] = None) -> bool:
        """Test Dajian connectivity using the shared client, with high-level retries."""
        attempts = attempts if attempts is not None else _env_int("DAJIAN_CONNECT_ATTEMPTS", 6)
        delay_sec = delay_sec if delay_sec is not None else _env_float("DAJIAN_CONNECT_DELAY_SEC", 60.0)
        last_error: Optional[Exception] = None
        self._last_dajian_connection_error = ""

        for attempt in range(1, attempts + 1):
            try:
                self._get_dajian_client().get_product_list(page=1, page_size=100)
                self._last_dajian_connection_error = ""
                return True
            except Exception as e:
                last_error = e
                self._last_dajian_connection_error = str(e)
                self.logger.warning(f"Dajian connection test failed (attempt {attempt}/{attempts}): {e}")
                if not _is_transient_dajian_connect_error(e):
                    self.logger.error(f"Dajian connection test stopped on non-network API error: {e}")
                    return False

            if attempt < attempts:
                self._dajian_client = None
                sleep_for = delay_sec * attempt
                self.logger.warning(f"Dajian connection retry scheduled in {sleep_for:.0f}s")
                time.sleep(sleep_for)

        if last_error is not None:
            self.logger.error(f"Dajian connection unavailable after {attempts} attempts. Last error: {last_error}")
        return False

    def _prefetch_dajian_data(self, skus: List[str], chunk_size: int = 200) -> None:
        """Warm price/inventory caches in batches to avoid per-SKU round trips."""
        if not skus:
            return

        self._price_cache = {}
        self._inventory_cache = {}
        client = self._get_dajian_client()
        unique_skus = list(dict.fromkeys(skus))
        price_hits = 0
        inventory_hits = 0

        for start in range(0, len(unique_skus), chunk_size):
            chunk = unique_skus[start:start + chunk_size]

            try:
                for row in client.get_product_prices(chunk):
                    sku = row.get('sku')
                    if sku:
                        self._price_cache[sku] = row
                        price_hits += 1
            except Exception as e:
                self.logger.warning(
                    f"预加载价格缓存失败 [{start + 1}-{start + len(chunk)}]: {str(e)[:120]}"
                )

            try:
                for row in client.get_inventory(chunk):
                    sku = row.get('sku')
                    if sku:
                        self._inventory_cache[sku] = row
                        inventory_hits += 1
            except Exception as e:
                self.logger.warning(
                    f"预加载库存缓存失败 [{start + 1}-{start + len(chunk)}]: {str(e)[:120]}"
                )

        self.logger.info(
            f"大建缓存预加载完成: 价格 {price_hits}/{len(unique_skus)}, 库存 {inventory_hits}/{len(unique_skus)}"
        )
    
    def _init_sync_table(self):
        """初始化同步记录表"""
        conn = self._connect()
        cur = conn.cursor()
        
        cur.execute("""
            CREATE TABLE IF NOT EXISTS inventory_sync_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sku TEXT NOT NULL,
                action TEXT NOT NULL,
                old_value TEXT,
                new_value TEXT,
                message TEXT,
                synced_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(sku, synced_at)
            )
        """)
        
        conn.commit()
        conn.close()
    
    def get_last_sync_time(self, sku: str) -> Optional[str]:
        """获取 SKU 上次同步时间"""
        conn = self._connect()
        cur = conn.cursor()
        
        cur.execute("""
            SELECT MAX(synced_at) FROM inventory_sync_log 
            WHERE sku = ?
        """, (sku,))
        
        result = cur.fetchone()
        conn.close()
        
        return result[0] if result and result[0] else None
    
    def record_sync(self, result: 'SyncResult'):
        """记录同步结果"""
        conn = self._connect()
        cur = conn.cursor()
        
        cur.execute("""
            INSERT INTO inventory_sync_log (sku, action, old_value, new_value, message)
            VALUES (?, ?, ?, ?, ?)
        """, (result.sku, result.action, result.old_value, result.new_value, result.message))
        
        conn.commit()
        conn.close()
    
    def get_last_sync_action(self, sku: str) -> Optional[str]:
        """获取 SKU 上次同步的操作类型 (out_of_stock, price_updated, no_change, etc.)"""
        conn = self._connect()
        cur = conn.cursor()
        
        cur.execute("""
            SELECT action FROM inventory_sync_log 
            WHERE sku = ?
            ORDER BY synced_at DESC
            LIMIT 1
        """, (sku,))
        
        result = cur.fetchone()
        conn.close()
        
        return result[0] if result else None
    
    def _get_consecutive_skip_count(self, sku: str) -> int:
        """获取 SKU 连续 'skipped' (API 异常) 的天数"""
        conn = self._connect()
        cur = conn.cursor()
        
        cur.execute("""
            SELECT action FROM inventory_sync_log 
            WHERE sku = ?
            ORDER BY synced_at DESC
            LIMIT 5
        """, (sku,))
        
        rows = cur.fetchall()
        conn.close()
        
        count = 0
        for row in rows:
            if row[0] == 'skipped':
                count += 1
            else:
                break
        
        return count
    
    def _incr_price_counter(self, name: str) -> None:
        setattr(self, name, getattr(self, name, 0) + 1)

    def _reset_price_counters(self) -> None:
        self.price_writes = 0
        self.price_not_live = 0
        self.small_cost_change_skipped = 0
        self.floor_raises = 0

    def _load_cost_breakdown(self, sku: str) -> Dict:
        try:
            conn = self._connect()
            row = conn.execute(
                "SELECT cost_breakdown FROM collected_products WHERE sku = ?",
                (str(sku),),
            ).fetchone()
            conn.close()
        except Exception:
            return {}
        if not row or not row[0]:
            return {}
        raw = row[0]
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _merge_cost_breakdown(
        self,
        sku: str,
        new_price: float,
        shipping_cost: float,
        *,
        listing_price: Optional[float] = None,
        price_write_base: Optional[float] = None,
        refresh_write_baseline: bool = False,
    ) -> Dict:
        from src.services.pricing_engine import PricingEngine

        existing = self._load_cost_breakdown(sku)
        is_oversize = True  # 大件商品默认超大
        cost_breakdown = PricingEngine.calculate_dajian_cost(
            new_price, shipping_cost, is_oversize=is_oversize
        )
        for key in _LISTING_PRICE_META_KEYS:
            if key in existing:
                cost_breakdown[key] = existing[key]
        if listing_price is not None:
            cost_breakdown["selling_price"] = float(listing_price)
        if refresh_write_baseline and price_write_base is not None and price_write_base > 0:
            cost_breakdown[PRICE_WRITE_BASE_COST_KEY] = float(price_write_base)
        else:
            seeded = parse_usd(cost_breakdown.get(PRICE_WRITE_BASE_COST_KEY))
            if seeded is None or seeded <= 0:
                seed = parse_usd(price_write_base)
                if seed is None or seed <= 0:
                    seed = parse_usd(existing.get("base_cost"))
                if seed is not None and seed > 0:
                    cost_breakdown[PRICE_WRITE_BASE_COST_KEY] = seed
        return cost_breakdown

    def update_product_cost_in_db(self, sku: str, new_price: float, 
                                   shipping_cost: float, new_selling_price: float):
        """更新数据库中的 cost_breakdown 和 suggested_price"""
        sku = str(sku)
        product = parse_usd(new_price)
        shipping = parse_usd(shipping_cost)
        if product is None:
            product = 0.0
        if shipping is None:
            shipping = 0.0
        cost_breakdown = self._merge_cost_breakdown(
            sku,
            product,
            shipping,
            listing_price=new_selling_price,
            price_write_base=product + shipping,
            refresh_write_baseline=True,
        )

        conn = self._connect()
        cur = conn.cursor()
        cur.execute("""
            UPDATE collected_products 
            SET cost_breakdown = ?, suggested_price = ?
            WHERE sku = ?
        """, (json.dumps(cost_breakdown), new_selling_price, sku))
        
        conn.commit()
        conn.close()
        self.logger.info(f"  已更新 {sku} 数据库: 成本={json.dumps(cost_breakdown)}, 售价=${new_selling_price:.2f}")

    def update_stored_cost_fields(
        self,
        sku: str,
        new_price: float,
        shipping_cost: float,
        *,
        baseline_base_cost_value: Optional[float] = None,
        listing_price: Optional[float] = None,
    ) -> None:
        """Refresh GIGA cost fields without touching the live listing price.

        ``suggested_price`` stays at the last eBay write / 15% target.
        ``selling_price`` is kept (or recorded from a live offer read) so the
        next floor check uses the real listing price, not suggested_price.
        ``price_write_base_cost`` is seeded from the last write baseline so
        later $0.30 drifts can accumulate.
        """
        sku = str(sku)
        product = parse_usd(new_price)
        shipping = parse_usd(shipping_cost)
        if product is None:
            return
        if shipping is None:
            shipping = 0.0
        live = parse_usd(listing_price)
        cost_breakdown = self._merge_cost_breakdown(
            sku,
            product,
            shipping,
            listing_price=live if live is not None and live > 0 else None,
            price_write_base=baseline_base_cost_value,
            refresh_write_baseline=False,
        )
        conn = self._connect()
        conn.execute(
            "UPDATE collected_products SET cost_breakdown = ? WHERE sku = ?",
            (json.dumps(cost_breakdown), sku),
        )
        conn.commit()
        conn.close()

    def _get_total_cost_for_sku(self, sku: str) -> Optional[float]:
        """读取 SKU 的总到岸成本 (cost_breakdown.total_dajian_cost).

        被 update_ebay_price 守门员调用. 数据缺失返回 None, 不阻拦改价.
        """
        try:
            conn = self._connect()
            cur = conn.cursor()
            cur.execute("SELECT cost_breakdown FROM collected_products WHERE sku = ?", (sku,))
            row = cur.fetchone()
            conn.close()
            if not row or not row[0]:
                return None
            cb = json.loads(row[0])
            tc = cb.get('total_dajian_cost')
            return float(tc) if tc and float(tc) > 0 else None
        except Exception:
            return None

    def get_skus_synced_today(self) -> set:
        """获取今日已同步的 SKU 列表"""
        conn = self._connect()
        cur = conn.cursor()
        
        today = datetime.now().strftime('%Y-%m-%d')
        
        cur.execute("""
            SELECT DISTINCT sku FROM inventory_sync_log 
            WHERE date(synced_at) = ?
              AND action IN ('out_of_stock', 'price_updated', 'no_change', 'restocked', 'quantity_aligned', 'skipped', 'restock_held')
        """, (today,))
        
        skus = {row[0] for row in cur.fetchall()}
        conn.close()
        
        return skus
        
    def get_published_products(self) -> List[Dict]:
        """DB rows marked PUBLISHED.

        Cheap local read for dashboards and pre-counts. Inventory sync and the
        qty=0 stock gate must not use this alone — call
        ``load_live_sync_products`` / ``sync_all`` so coverage follows eBay.
        """
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        
        cur.execute("""
            SELECT sku, title, url, cost_breakdown, listing_id
            FROM collected_products 
            WHERE status = 'PUBLISHED'
        """)
        
        products = []
        for row in cur.fetchall():
            breakdown = {}
            raw_cost = row['cost_breakdown']
            if raw_cost:
                try:
                    parsed = json.loads(raw_cost) if isinstance(raw_cost, str) else raw_cost
                    if isinstance(parsed, dict):
                        breakdown = parsed
                except (json.JSONDecodeError, TypeError, ValueError):
                    breakdown = {}
            products.append({
                'sku': row['sku'],
                'title': row['title'],
                'source_url': row['url'],
                'cost_breakdown': breakdown,
                'ebay_listing_id': row['listing_id']
            })
        
        conn.close()
        return products

    def load_live_sync_products(
        self,
        live_listings: Optional[List[LiveListing]] = None,
        fetch_complete: Optional[bool] = None,
    ) -> List[Dict]:
        """Products the stock gate may touch: live on eBay and mapped to a DB row."""
        report = self.build_live_coverage(
            live_listings=live_listings,
            fetch_complete=fetch_complete,
        )
        return sync_scope_products(report)

    def build_live_coverage(
        self,
        live_listings: Optional[List[LiveListing]] = None,
        fetch_complete: Optional[bool] = None,
    ) -> CoverageReport:
        if live_listings is None:
            try:
                from src.services.listing_status_sync import fetch_all_active_listings

                live_listings, _api_total, fetched_complete = fetch_all_active_listings()
                if fetch_complete is None:
                    fetch_complete = fetched_complete
            except Exception as exc:
                self.logger.error(
                    "Failed to fetch eBay ActiveList for sync coverage: %s", exc
                )
                live_listings = []
                if fetch_complete is None:
                    fetch_complete = False

        if fetch_complete is None:
            fetch_complete = True

        report = build_coverage_report(
            live_listings,
            load_db_listing_rows(self.db_path),
            fetch_complete=bool(fetch_complete),
            logger_=self.logger,
        )
        self.last_coverage_report = report
        return report
    
    def check_dajian_stock(self, sku: str) -> Tuple[Optional[bool], Optional[float], Optional[float], Optional[int]]:
        """
        检查大建云仓库存和价格
        
        使用新版 API 接口:
        - /buyer/inventory/quantity/v2 获取库存
        - /buyer/product/price/v1 获取价格
        
        Returns:
            (in_stock, current_price, shipping_cost, available_quantity)
            - in_stock=False 表示无库存（包括产品已下架/不可购买）
            - in_stock=None 仅在 API 请求异常时返回
        """
        client = self._get_dajian_client()
        
        try:
            # 1. 获取价格信息（包含 skuAvailable 字段）
            price_info = self._price_cache.get(sku)
            price_api_error = None
            if price_info is None:
                try:
                    price_info = client.get_product_price(sku)
                    if price_info:
                        self._price_cache[sku] = price_info
                except Exception as e:
                    price_api_error = e
                    self.logger.warning(f"  {sku}: 价格 API 异常 ({str(e)[:60]}), 尝试其他 API...")
            
            # 检查产品是否可购买 (skuAvailable=False 表示产品已下架/不可购买)
            if price_info and price_info.get('skuAvailable') is False:
                self.logger.info(f"  {sku}: 大建标记为不可购买 (skuAvailable=False)")
                return False, None, None, 0
            
            # 2. 获取库存信息 (独立于价格 API)
            inventory = self._inventory_cache.get(sku)
            if inventory is None:
                try:
                    inventory = client.get_inventory_by_sku(sku)
                    if inventory:
                        self._inventory_cache[sku] = inventory
                except Exception as e:
                    self.logger.warning(f"  {sku}: 库存 API 异常: {e}")
            
            if not inventory and not price_info:
                # 价格和库存 API 都失败 → 尝试详情 API 作为最终回退
                try:
                    detail = client.get_product_detail_by_sku(sku)
                    if detail and detail.get('skuAvailable') is False:
                        self.logger.info(f"  {sku}: 详情 API 确认不可购买")
                        return False, None, None, 0
                    elif detail and detail.get('skuAvailable') is True:
                        # 详情 API 显示可购买但价格和库存 API 都失败
                        self.logger.warning(f"  {sku}: 详情 API 可购买但价格/库存不可用")
                        return True, None, None, None
                except Exception:
                    pass
                # 全部 API 失败 / 空数据 → 库存未知（勿当无货清零）。
                # Region restriction / 权限异常时也会走到这里；误判无货会把整店刷成 0。
                if price_api_error:
                    raise price_api_error
                self.logger.warning(f"  {sku}: 所有 API 均返回空数据，视为库存未知（保持 eBay 库存不变）")
                return None, None, None, None
            
            if not inventory:
                # 库存 API 失败但价格 API 成功 → 仅基于 skuAvailable 判断
                if price_info and price_info.get('skuAvailable') is True:
                    raw_price = (
                        price_info.get('exclusivePrice')
                        or price_info.get('discountedPrice')
                        or price_info.get('price')
                    )
                    current_price = float(raw_price) if raw_price else None
                    shipping_cost = float(price_info.get('shippingFee') or 0)
                    return True, current_price, shipping_cost, None
                # 价格有返回但不可售 / 无库存信号不明 → 未知，勿清零
                if price_info and price_info.get('skuAvailable') is False:
                    return False, None, None, 0
                self.logger.warning(f"  {sku}: 库存 API 空且无明确 skuAvailable，视为库存未知")
                return None, None, None, None

            buyer_inv = inventory.get('buyerInventoryInfo') or {}
            seller_inv = inventory.get('sellerInventoryInfo') or {}

            total_qty = extract_available_inventory_quantity(inventory)
            in_stock = total_qty > 0
            
            if not price_info:
                # 价格 API 失败但库存 API 成功 → 返回库存状态 + None 价格
                return in_stock, None, None, total_qty
            
            # 解析价格 - 优先使用专享价/折扣价，否则用原价
            raw_price = (
                price_info.get('exclusivePrice')
                or price_info.get('discountedPrice')
                or price_info.get('price')
            )
            if raw_price is None:
                # 所有价格字段都为 null
                # 幽灵产品检测: skuAvailable=True 但无价格也无库存信息
                # 典型场景: 产品在 Dajian 存在但该卖家无权限/无库存分配
                if not buyer_inv and not seller_inv:
                    self.logger.warning(
                        f"  {sku}: 幽灵产品 — skuAvailable=True 但无价格且无库存信息，视为无库存")
                    return False, None, None, 0
                # 有库存信息但无价格 → 返回库存状态 + None 价格
                self.logger.warning(f"  {sku}: 价格数据不可用 (所有价格字段为 null)")
                return in_stock, None, None, total_qty
            
            current_price = float(raw_price)
            shipping_cost = float(price_info.get('shippingFee') or 0)
            
            return in_stock, current_price, shipping_cost, total_qty
            
        except Exception as e:
            self.logger.warning(f"Failed to check Dajian stock for {sku}: {e}")
            return None, None, None, None
    
    def _lookup_listing_id(self, sku: str) -> Optional[str]:
        try:
            conn = self._connect()
            row = conn.execute(
                """
                SELECT listing_id FROM collected_products
                WHERE sku = ?
                ORDER BY CASE WHEN status = 'PUBLISHED' THEN 0 ELSE 1 END
                LIMIT 1
                """,
                (sku,),
            ).fetchone()
            conn.close()
        except Exception as exc:
            self.logger.warning(f"{sku}: 读取 listing_id 失败: {exc}")
            return None
        if not row or not row[0]:
            return None
        return str(row[0]).strip() or None

    def _persist_listing_id(self, sku: str, listing_id: str) -> None:
        conn = self._connect()
        conn.execute(
            "UPDATE collected_products SET listing_id = ? WHERE sku = ?",
            (str(listing_id), sku),
        )
        conn.commit()
        conn.close()

    def _record_sold_through_restock(
        self,
        sku: str,
        old_listing_id: str,
        new_listing_id: str,
        quantity: int,
    ) -> None:
        try:
            self.record_sync(SyncResult(
                sku=sku,
                action="restocked",
                old_value=str(old_listing_id or ""),
                new_value=f"库存恢复为{quantity}",
                message=(
                    f"售完下架已 RelistFixedPriceItem，新 ItemID {new_listing_id}，"
                    f"数量 {quantity}，SKU 保持不变"
                ),
                supplier_in_stock=True,
            ))
        except Exception as exc:
            self.logger.warning(f"{sku}: 写入 inventory_sync_log 失败: {exc}")

    def _trading_client(self):
        from src.clients.ebay_client import EbayClient
        from src.clients.ebay_trading_client import EbayTradingClient

        ebay = EbayClient(
            os.getenv("EBAY_APP_ID"),
            os.getenv("EBAY_CERT_ID"),
            os.getenv("EBAY_DEV_ID"),
            env="production",
        )
        return EbayTradingClient(ebay), trading_site_id()

    def _get_trading_snapshot(self, listing_id: str) -> Optional[dict]:
        trading, site_id = self._trading_client()
        response = trading.call(
            "GetItem",
            f"<ItemID>{xml_escape(str(listing_id))}</ItemID><DetailLevel>ReturnAll</DetailLevel>",
            site_id=site_id,
        )
        return parse_trading_item_xml(response)

    def _verify_trading_quantity(self, listing_id: str, expected_quantity: int, sku: str) -> bool:
        for attempt in range(1, 4):
            try:
                live = self._get_trading_snapshot(listing_id)
            except Exception as exc:
                self.logger.warning(f"Trading quantity verification failed for {sku}: {exc}")
                live = None
            if live:
                status = str(live.get("listing_status") or "")
                available = live.get("available")
                live_sku = str(live.get("sku") or "").strip()
                sku_ok = (not live_sku) or live_sku == sku
                if (
                    sku_ok
                    and available == expected_quantity
                    and status.lower() == "active"
                ):
                    return True
            if attempt < 3:
                time.sleep(1)
        return False

    def _update_quantity_via_trading(
        self,
        sku: str,
        quantity: int,
        known_listing_id: Optional[str] = None,
    ) -> bool:
        """Revise or relist a Trading/Motors listing that has no Inventory offer.

        RelistFixedPriceItem sends only ItemID, Quantity, and SKU. Fitment,
        item specifics, and package dimensions stay on the ended listing.
        """
        listing_id = str(known_listing_id or "").strip() or self._lookup_listing_id(sku)
        if not listing_id:
            self.logger.error(f"No Trading listing ID for {sku}")
            return False

        try:
            snapshot = self._get_trading_snapshot(listing_id)
        except Exception as exc:
            self.logger.warning(f"{sku}: Trading GetItem 失败，不视为下架: {exc}")
            return False

        if not snapshot or str(snapshot.get("listing_status") or "").upper() == "NOT_FOUND":
            self.logger.warning(f"{sku}: Trading item {listing_id} NOT_FOUND，不修改 DB 状态")
            return False

        status = snapshot.get("listing_status")
        ending_reason = snapshot.get("ending_reason")
        quantity_sold = snapshot.get("quantity_sold")
        site_id = trading_site_id()

        if quantity <= 0 and (
            completed_because_sold(status, ending_reason, quantity_sold)
            or str(status or "").lower() in {"completed", "ended"}
        ):
            self.logger.info(f"{sku}: 链接已结束且目标数量为 0，不 Relist")
            return True

        if quantity > 0 and completed_because_sold(status, ending_reason, quantity_sold):
            return self._relist_fixed_price_item(
                sku, listing_id, quantity, site_id, snapshot=snapshot
            )

        if str(status or "").lower() in {"active", "outofstock"}:
            return self._revise_trading_quantity(sku, listing_id, quantity, site_id)

        self.logger.warning(
            f"{sku}: Trading 状态 {status} / EndingReason {ending_reason or '-'}，不 Relist"
        )
        return False

    def _revise_trading_quantity(self, sku: str, listing_id: str, quantity: int, site_id: str) -> bool:
        trading, _site = self._trading_client()
        xml_body = f"""
        <InventoryStatus>
            <ItemID>{xml_escape(str(listing_id))}</ItemID>
            <Quantity>{int(quantity)}</Quantity>
            <SKU>{xml_escape(sku)}</SKU>
        </InventoryStatus>
        """
        try:
            response = trading.call("ReviseInventoryStatus", xml_body, site_id=site_id)
        except Exception as exc:
            self.logger.warning(f"Failed to update {sku} quantity via Trading API: {exc}")
            return False
        if not trading_ack_ok(response):
            self.logger.warning(f"Trading API failed for {sku}: {trading_error_summary(response)}")
            return False
        if self._verify_trading_quantity(listing_id, quantity, sku):
            self.logger.info(
                f"Updated {sku} quantity to {quantity} via ReviseInventoryStatus (site {site_id})"
            )
            return True
        self.logger.error(f"Trading quantity update for {sku} was not verified")
        return False

    def _relist_fixed_price_item(
        self,
        sku: str,
        listing_id: str,
        quantity: int,
        site_id: str,
        snapshot: Optional[dict] = None,
    ) -> bool:
        trading, _site = self._trading_client()
        snap = snapshot
        if not snap:
            try:
                snap = self._get_trading_snapshot(listing_id)
            except Exception as exc:
                self.logger.warning(f"{sku}: GetItem for relist fee gate failed: {exc}")
                snap = None
        category_id = str((snap or {}).get("category_id") or "").strip()
        category_name = str((snap or {}).get("category_name") or "").strip()
        from src.utils.publish_fee_preview import resolve_category_taxonomy_path
        from src.utils.zero_fee_gate import (
            SOURCE_VERIFY_RELIST,
            FeeGateRaw,
            ZeroFeeGateBlocked,
            assert_zero_fee_before_live,
            wrapper_reason,
        )

        category_path = resolve_category_taxonomy_path(category_id) or category_name
        # ItemID + Quantity + SKU only. Do not send fitment, specifics, or dims.
        xml_body = f"""
        <Item>
            <ItemID>{xml_escape(str(listing_id))}</ItemID>
            <Quantity>{int(quantity)}</Quantity>
            <SKU>{xml_escape(sku)}</SKU>
        </Item>
        """

        def _verify_relist():
            try:
                verify_xml = trading.call("VerifyRelistItem", xml_body, site_id=site_id)
            except Exception as exc:
                return FeeGateRaw(source=SOURCE_VERIFY_RELIST, error=exc)
            return FeeGateRaw(
                source=SOURCE_VERIFY_RELIST,
                payload=verify_xml,
                http_status=200,
            )

        fee_sink: list = []
        try:
            assert_zero_fee_before_live(
                path_name="sync_service.relist_fixed_price_item",
                sku=sku,
                category_id=category_id,
                category_path=category_path,
                category_name=category_name,
                preview=_verify_relist,
                item_id=str(listing_id),
                results_sink=fee_sink,
            )
        except ZeroFeeGateBlocked as exc:
            reason = wrapper_reason(exc.result) or exc.result.reason
            self.logger.warning(f"{sku}: relist blocked by zero-fee gate: {reason}")
            try:
                self.record_sync(SyncResult(
                    sku=sku,
                    action="relist_blocked_fee",
                    old_value=str(listing_id or ""),
                    new_value=reason or "blocked_fee",
                    message=f"RelistFixedPriceItem blocked: {reason}",
                    supplier_in_stock=True,
                ))
            except Exception as rec_exc:
                self.logger.warning(f"{sku}: 写入 relist_blocked_fee 失败: {rec_exc}")
            return False

        try:
            response = trading.call("RelistFixedPriceItem", xml_body, site_id=site_id)
        except Exception as exc:
            self.logger.warning(f"{sku}: RelistFixedPriceItem 失败: {exc}")
            return False
        if not trading_ack_ok(response):
            self.logger.warning(f"{sku}: RelistFixedPriceItem Ack 失败: {trading_error_summary(response)}")
            return False
        new_listing_id = extract_item_id(response)
        if not new_listing_id:
            self.logger.error(f"{sku}: RelistFixedPriceItem 成功但没有新 ItemID")
            return False

        # Persist before verify so a slow GetItem cannot cause a second relist.
        try:
            self._persist_listing_id(sku, new_listing_id)
        except Exception as exc:
            self.logger.warning(f"{sku}: 新 ItemID {new_listing_id} 写入 DB 失败: {exc}")

        if not self._verify_trading_quantity(new_listing_id, quantity, sku):
            self.logger.error(
                f"{sku}: Relist ItemID {new_listing_id} 未通过数量回读，DB 已指向新链接"
            )
            return False

        self._record_sold_through_restock(sku, listing_id, new_listing_id, quantity)
        self.logger.info(
            f"Relisted {sku} on site {site_id}: {listing_id} -> {new_listing_id} qty={quantity}"
        )
        return True

    def update_ebay_quantity(self, sku: str, quantity: int, known_listing_id: Optional[str] = None) -> bool:
        """更新 eBay 库存数量，并回读验证 live offer 状态。"""
        if should_block_positive_quantity(sku, quantity):
            self.logger.warning(
                f"{sku}: restock hold active, refusing quantity={quantity}"
            )
            return False

        import requests
        from src.services.ebay_auth import EbayOAuthService
        
        oauth = EbayOAuthService(os.getenv("EBAY_ENVIRONMENT", "PRODUCTION"))
        token = oauth.get_valid_token()
        
        headers = {
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
            'Content-Language': 'en-US'
        }
        
        def _select_offer(offer_list):
            if not offer_list:
                return None
            return sorted(
                offer_list,
                key=lambda o: (
                    0 if (o.get('listing') or {}).get('listingStatus') in ('ACTIVE', 'OUT_OF_STOCK') else 1,
                    0 if o.get('status') == 'PUBLISHED' else 1,
                    0 if o.get('marketplaceId') == 'EBAY_US' else 1,
                    o.get('offerId', ''),
                )
            )[0]

        def _verify_offer_quantity(expected_quantity: int) -> bool:
            def _fetch_inventory_item_quantity() -> Optional[int]:
                try:
                    inventory_resp = requests.get(
                        f"{base}/sell/inventory/v1/inventory_item/{sku}",
                        headers=headers,
                        timeout=30,
                        verify=False,
                    )
                    if inventory_resp.status_code != 200:
                        return None
                    raw_quantity = (
                        ((inventory_resp.json().get('availability') or {})
                         .get('shipToLocationAvailability') or {})
                        .get('quantity')
                    )
                    return int(float(raw_quantity)) if raw_quantity is not None else None
                except Exception:
                    return None

            for attempt in range(1, 5):
                try:
                    verify_resp = requests.get(offer_url, headers=headers, timeout=30, verify=False)
                    if verify_resp.status_code == 200:
                        live_offer = _select_offer(verify_resp.json().get('offers', []))
                        if live_offer:
                            live_available = live_offer.get('availableQuantity')
                            try:
                                live_available = int(float(live_available))
                            except Exception:
                                live_available = None
                            if live_available is None:
                                live_available = _fetch_inventory_item_quantity()
                            listing_status = (live_offer.get('listing') or {}).get('listingStatus')
                            if expected_quantity > 0:
                                if live_available == expected_quantity and listing_status == 'ACTIVE':
                                    return True
                            elif live_available == 0 or listing_status == 'OUT_OF_STOCK':
                                return True
                except Exception:
                    pass
                if attempt < 4:
                    time.sleep(3)
            return False

        def _sanitize_inventory_item_for_quantity_update(inventory_item: dict) -> dict:
            """Remove stale invalid package data that blocks quantity-only updates."""
            pkg = inventory_item.get('packageWeightAndSize')
            if not isinstance(pkg, dict):
                return inventory_item

            weight = pkg.get('weight')
            if isinstance(weight, dict):
                try:
                    value = float(weight.get('value', 0))
                except (TypeError, ValueError):
                    value = 0

                if value <= 0 or value > 2000:
                    pkg.pop('weight', None)
                    self.logger.warning(
                        f"  {sku}: removed invalid package weight before quantity update"
                    )
                else:
                    pkg['weight'] = {
                        'value': round(value, 2),
                        'unit': weight.get('unit') or 'POUND',
                    }

            return inventory_item

        def _verify_trading_available_quantity(expected_quantity: int) -> bool:
            if not listing_id:
                return False
            try:
                import xml.etree.ElementTree as ET
                from src.clients.ebay_client import EbayClient
                from src.clients.ebay_trading_client import EbayTradingClient

                ebay = EbayClient(
                    os.getenv("EBAY_APP_ID"),
                    os.getenv("EBAY_CERT_ID"),
                    os.getenv("EBAY_DEV_ID"),
                    env="production"
                )
                trading = EbayTradingClient(ebay)
                response = trading.call(
                    "GetItem",
                    f"""
                    <ItemID>{listing_id}</ItemID>
                    <DetailLevel>ReturnAll</DetailLevel>
                    """
                )
                root = ET.fromstring(response)
                ns = {'ebay': 'urn:ebay:apis:eBLBaseComponents'}
                item = root.find('.//ebay:Item', ns)
                if item is None:
                    return False

                status = item.findtext(
                    'ebay:SellingStatus/ebay:ListingStatus',
                    default='',
                    namespaces=ns,
                )
                available_text = item.findtext('ebay:QuantityAvailable', default='', namespaces=ns)
                quantity_text = item.findtext('ebay:Quantity', default='', namespaces=ns)
                sold_text = item.findtext(
                    'ebay:SellingStatus/ebay:QuantitySold',
                    default='0',
                    namespaces=ns,
                )
                if available_text not in (None, ''):
                    available = int(float(available_text))
                else:
                    available = max(0, int(float(quantity_text or 0)) - int(float(sold_text or 0)))
                return available == expected_quantity and status == 'Active'
            except Exception as e:
                self.logger.warning(f"Trading quantity verification failed for {sku}: {e}")
                return False

        # 1. 先获取 offer/listing ID。Trading/Motors 链接没有 Inventory Offer。
        base = "https://api.ebay.com"
        offer_url = f"{base}/sell/inventory/v1/offer?sku={sku}"
        resp = requests.get(offer_url, headers=headers, timeout=30, verify=False)

        offers = []
        if resp.status_code == 200:
            try:
                offers = resp.json().get('offers') or []
            except Exception:
                offers = []
        if resp.status_code != 200 or not offers:
            self.logger.warning(
                f"Inventory offer missing for {sku} ({resp.status_code}); "
                f"using Trading ReviseInventoryStatus/RelistFixedPriceItem"
            )
            return self._update_quantity_via_trading(
                sku,
                quantity,
                known_listing_id=known_listing_id,
            )

        offer = _select_offer(offers)
        offer_id = offer.get('offerId') if offer else None
        listing_id = (offer or {}).get('listing', {}).get('listingId')
        listing_status = (offer or {}).get('listing', {}).get('listingStatus')
        if not listing_id:
            self.logger.error(f"No listing ID for {sku}")
            return False

        # 2. 更新 Sell Inventory 的库存源
        inventory_ok = False
        try:
            inventory_url = f"{base}/sell/inventory/v1/inventory_item/{sku}"
            inv_resp = requests.get(inventory_url, headers=headers, timeout=30, verify=False)
            if inv_resp.status_code == 200:
                inventory_item = inv_resp.json()
                inventory_item.setdefault('availability', {}).setdefault(
                    'shipToLocationAvailability', {}
                )['quantity'] = quantity
                inventory_item = _sanitize_inventory_item_for_quantity_update(inventory_item)
                put_resp = requests.put(
                    inventory_url,
                    headers=headers,
                    json=inventory_item,
                    timeout=60,
                    verify=False,
                )
                inventory_ok = put_resp.status_code in (200, 204)
                if not inventory_ok:
                    self.logger.warning(
                        f"Inventory item quantity update failed for {sku}: "
                        f"{put_resp.status_code} {put_resp.text[:200]}"
                    )
            else:
                self.logger.warning(f"Failed to get inventory item for {sku}: {inv_resp.status_code}")
        except Exception as e:
            self.logger.warning(f"Inventory item quantity update exception for {sku}: {e}")

        # 3. 更新 offer 的 availableQuantity。仅改 Inventory item 对已售罄刊登不一定会解除 OUT_OF_STOCK。
        offer_ok = False
        if offer_id:
            try:
                pinned_category = pin_offer_category_fields(offer)
                offer['availableQuantity'] = quantity
                apply_pinned_offer_category(offer, pinned_category)
                put_offer = requests.put(
                    f"{base}/sell/inventory/v1/offer/{offer_id}",
                    headers=headers,
                    json=offer,
                    timeout=60,
                    verify=False,
                )
                offer_ok = put_offer.status_code in (200, 204)
                if not offer_ok:
                    self.logger.warning(
                        f"Offer quantity update failed for {sku}: "
                        f"{put_offer.status_code} {put_offer.text[:200]}"
                    )
            except Exception as e:
                self.logger.warning(f"Offer quantity update exception for {sku}: {e}")

        # 4. 同步 Trading 数量，确保传统 listing quantity/sold 视图也一致。
        trading_ok = None
        trading_sync_enabled = str(os.getenv("EBAY_ENABLE_TRADING_QUANTITY_SYNC", "") or "").strip().lower() in {
            "1", "true", "yes", "on",
        }
        # Sold-through listings can keep Trading Quantity == QuantitySold even after
        # Sell Inventory accepts a positive availableQuantity. In that state eBay
        # leaves the listing OUT_OF_STOCK until ReviseInventoryStatus is called.
        force_trading_restock = quantity > 0 and listing_status == 'OUT_OF_STOCK'
        if trading_sync_enabled or force_trading_restock:
            try:
                from src.clients.ebay_client import EbayClient
                from src.clients.ebay_trading_client import EbayTradingClient

                ebay = EbayClient(
                    os.getenv("EBAY_APP_ID"),
                    os.getenv("EBAY_CERT_ID"),
                    os.getenv("EBAY_DEV_ID"),
                    env="production"
                )
                trading = EbayTradingClient(ebay)

                xml_body = f"""
                <InventoryStatus>
                    <ItemID>{listing_id}</ItemID>
                    <Quantity>{quantity}</Quantity>
                </InventoryStatus>
                """

                response = trading.call("ReviseInventoryStatus", xml_body)

                if '<Ack>Success</Ack>' in response or '<Ack>Warning</Ack>' in response:
                    trading_ok = True
                else:
                    trading_ok = False
                    self.logger.warning(f"Trading API failed for {sku}: {trading_error_summary(response)}")

            except Exception as e:
                trading_ok = False
                self.logger.warning(f"Failed to update {sku} quantity via Trading API: {e}")

        if _verify_offer_quantity(quantity):
            self.logger.info(
                f"Updated {sku} quantity to {quantity} "
                f"(inventory={inventory_ok}, offer={offer_ok}, trading={trading_ok})"
            )
            return True

        if quantity > 0 and trading_ok and _verify_trading_available_quantity(quantity):
            self.logger.info(
                f"Updated {sku} quantity to {quantity}; Sell offer status is still catching up "
                f"(inventory={inventory_ok}, offer={offer_ok}, trading={trading_ok})"
            )
            return True

        self.logger.error(
            f"Quantity update for {sku} was not verified "
            f"(inventory={inventory_ok}, offer={offer_ok}, trading={trading_ok})"
        )
        return False
    
    def update_ebay_price(self, sku: str, new_price: float) -> bool:
        """更新 eBay 售价 (支持自动处理促销阻止 + 触底自动关广告).

        🛡️ 安全护栏: 写出前走 repricing_guard.precheck_price.
        售价口径: 标价必须至少留下 10% 净利 (含 5% 折扣 + 13.6% FVF + 1.3% 国际费 + 广告 + $0.40 + 10% 税垫).
        低于该底则抬到 10% 净利底再写出; 成本未知则拒绝.

        🎯 广告决策: 目标价带广告低于 10% 时标记 pause_ad.
        真正关广告仅 opt-in; 未关广告时按带广告地板抬价.
        """
        listing_id = self._lookup_listing_id(sku)
        # ── 守门员: 死线 + 广告自适应 (统一逻辑见 src/services/repricing_guard.py) ──
        try:
            from src.services.repricing_guard import (
                PriceWriteResult,
                precheck_price,
                reprice_write_channel,
            )
            decision = precheck_price(
                sku=sku, new_price=new_price,
                db_path=self.db_path, listing_id=listing_id, allow_ad_disable=True,
            )
            ok = decision.ok if hasattr(decision, "ok") else decision[0]
            if not ok:
                # precheck_price 已写过详细 ERROR 日志, 这里直接拒绝
                return False
            adjusted = getattr(decision, "adjusted_price", None)
            if adjusted is not None:
                new_price = float(adjusted)
        except Exception as guard_exc:
            # 守门员自身异常 → fail-closed: 跳过该 SKU, 不调任何 eBay 改价 API
            self.logger.error(
                f"🚫 [PRICE GUARD] {sku}: 守门员异常, 拒绝改价 (fail-closed): {guard_exc}"
            )
            return False

        if reprice_write_channel(listing_id) == "trading":
            return self._update_price_via_trading(
                sku, new_price, known_listing_id=listing_id
            )

        import requests
        from src.services.ebay_auth import EbayOAuthService
        
        oauth = EbayOAuthService(os.getenv("EBAY_ENVIRONMENT", "PRODUCTION"))
        token = oauth.get_valid_token()
        
        headers = {
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
            'Content-Language': 'en-US',
        }
        
        # 获取 offer
        url = f"https://api.ebay.com/sell/inventory/v1/offer?sku={sku}"
        resp = requests.get(url, headers=headers, timeout=30, verify=False)
        
        if resp.status_code != 200:
            return False
        
        offers = resp.json().get('offers', [])
        if not offers:
            return False
        
        offer = offers[0]
        offer_id = offer['offerId']
        pinned_category = pin_offer_category_fields(offer)

        # 更新价格 (migrated/legacy offers may arrive with pricingSummary={})
        pricing_summary = offer.get('pricingSummary')
        if not isinstance(pricing_summary, dict):
            pricing_summary = {}
            offer['pricingSummary'] = pricing_summary
        price_obj = pricing_summary.get('price')
        had_offer_price = isinstance(price_obj, dict) and price_obj.get('value') is not None
        if not isinstance(price_obj, dict):
            price_obj = {'currency': 'USD'}
            pricing_summary['price'] = price_obj
        elif not price_obj.get('currency'):
            price_obj['currency'] = 'USD'
        price_obj['value'] = str(round(new_price, 2))
        apply_pinned_offer_category(offer, pinned_category)

        url = f"https://api.ebay.com/sell/inventory/v1/offer/{offer_id}"
        resp = requests.put(url, headers=headers, json=offer, timeout=30, verify=False)

        if resp.status_code in [200, 204]:
            self.logger.info(f"Updated {sku} price to ${new_price:.2f}")
            return PriceWriteResult(new_price)
        else:
            # 检查是否被促销阻止
            err_msg = ''
            try:
                err_data = resp.json()
                err_msg = err_data.get('errors', [{}])[0].get('message', '')
            except Exception:
                pass

            is_promo_block = ('sale' in err_msg.lower()
                             or 'promotion' in err_msg.lower()
                             or 'markdown' in err_msg.lower())

            if is_promo_block:
                self.logger.warning(f"{sku}: 促销阻止改价, 尝试 promotion-aware 更新...")
                try:
                    from src.services.ebay_discount_service import EbayDiscountService
                    disc_svc = EbayDiscountService()
                    pa_result = disc_svc.update_price_through_promotion(sku, new_price)
                    if pa_result.get('price_updated'):
                        promo_status = '已恢复' if pa_result.get('promotion_restored') else '需手动恢复'
                        self.logger.info(
                            f"✅ {sku}: 促销模式改价成功 ${new_price:.2f} (促销{promo_status})")
                        return PriceWriteResult(new_price)
                    else:
                        self.logger.error(
                            f"❌ {sku}: 促销模式改价失败: {pa_result.get('error', '?')}")
                        return False
                except Exception as e:
                    self.logger.error(f"❌ {sku}: promotion-aware 更新异常: {e}")
                    return False
            elif not had_offer_price:
                self.logger.warning(
                    f"{sku}: migrated offer PUT failed ({resp.status_code}); "
                    f"falling back to Trading ReviseFixedPriceItem"
                )
                return self._update_price_via_trading(
                    sku, new_price, known_listing_id=listing_id
                )
            else:
                self.logger.error(f"Failed to update {sku} price: {resp.status_code} - {err_msg[:150]}")
            return False

    def _update_price_via_trading(
        self,
        sku: str,
        new_price: float,
        known_listing_id: Optional[str] = None,
    ):
        """Update a Trading/Motors listing price via ReviseFixedPriceItem."""
        from src.services.repricing_guard import PriceWriteResult

        listing_id = str(known_listing_id or "").strip() or self._lookup_listing_id(sku)
        if not listing_id:
            self.logger.error(f"  {sku}: Trading 改价缺少 listing_id，拒绝写入")
            return False
        try:
            trading, site_id = self._trading_client()
            xml_body = (
                f"<Item>"
                f"<ItemID>{xml_escape(str(listing_id))}</ItemID>"
                f"<StartPrice>{float(new_price):.2f}</StartPrice>"
                f"</Item>"
            )
            response = trading.call("ReviseFixedPriceItem", xml_body, site_id=site_id)
        except Exception as exc:
            self.logger.error(f"  {sku}: Trading ReviseFixedPriceItem 异常: {exc}")
            return False
        if trading_ack_ok(response):
            self.logger.info(
                f"Updated {sku} price via Trading ReviseFixedPriceItem to ${float(new_price):.2f}"
            )
            return PriceWriteResult(float(new_price))
        self.logger.error(
            f"Failed to update {sku} price via Trading API: {trading_error_summary(response)}"
        )
        return False

    def _get_trading_price(
        self,
        sku: str,
        known_listing_id: Optional[str] = None,
    ) -> Optional[float]:
        """Read current live price for a Trading/Motors listing via GetItem."""
        from src.services.motors_trading import parse_trading_item_price

        listing_id = str(known_listing_id or "").strip() or self._lookup_listing_id(sku)
        if not listing_id:
            return None
        try:
            trading, site_id = self._trading_client()
            response = trading.call(
                "GetItem",
                f"<ItemID>{xml_escape(str(listing_id))}</ItemID>",
                site_id=site_id,
            )
        except Exception as exc:
            self.logger.warning(f"  {sku}: Trading GetItem 读取现价失败: {exc}")
            return None
        return parse_trading_item_price(response)

    def get_live_offer_price(self, sku: str) -> Optional[float]:
        """读取当前 eBay offer 的实时售价。"""
        return self._read_live_price(sku)[0]

    def _read_live_price(self, sku: str) -> Tuple[Optional[float], bool]:
        """(price, from_offer). ``from_offer`` means the live listing was not read."""
        from src.services.repricing_guard import reprice_write_channel

        listing_id = self._lookup_listing_id(sku)
        if reprice_write_channel(listing_id) == "trading":
            return self._get_trading_price(sku, known_listing_id=listing_id), False

        import requests
        from src.services.ebay_auth import EbayOAuthService

        oauth = EbayOAuthService(os.getenv("EBAY_ENVIRONMENT", "PRODUCTION"))
        token = oauth.get_valid_token()

        headers = {
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
        }

        url = f"https://api.ebay.com/sell/inventory/v1/offer?sku={sku}"
        resp = requests.get(url, headers=headers, timeout=30, verify=False)
        if resp.status_code != 200:
            return None, True

        offers = resp.json().get('offers', [])
        if not offers:
            return None, True

        price_value = offers[0].get('pricingSummary', {}).get('price', {}).get('value')
        if price_value is not None:
            return float(price_value), True
        return self._get_trading_price(sku, known_listing_id=listing_id), False

    def _get_buyer_price(self, sku: str):
        """Price on the live listing itself (GetItem). None if unreadable."""
        from src.services.live_price_check import parse_buyer_price

        listing_id = self._lookup_listing_id(sku)
        if not listing_id:
            return None
        try:
            trading, site_id = self._trading_client()
            response = trading.call(
                "GetItem",
                f"<ItemID>{xml_escape(str(listing_id))}</ItemID>",
                site_id=site_id,
            )
        except Exception as exc:
            self.logger.warning(f"  {sku}: 买家侧价格读取失败: {exc}")
            return None
        return parse_buyer_price(response)

    def verify_ebay_price(self, sku: str, expected_price: float, tolerance: float = 0.05) -> Tuple[bool, Optional[float]]:
        """确认买家看到的价格已经反映最新改价。

        offer 已更新但 live listing 仍是旧价(或读不到)时返回
        ``(PRICE_NOT_LIVE, 买家价)``: 假值, 但表示写入本身已成功。
        """
        from src.services.live_price_check import PRICE_NOT_LIVE

        live_price = None
        from_offer = False
        for attempt in range(1, 3):
            live_price, from_offer = self._read_live_price(sku)
            if live_price is not None and abs(live_price - expected_price) <= tolerance:
                break
            if attempt < 2:
                time.sleep(1.0)
        else:
            return False, live_price
        if not from_offer:
            return True, live_price

        buyer = None
        for attempt in range(1, 3):
            buyer = self._get_buyer_price(sku)
            if buyer is not None and buyer.matches(expected_price, tolerance):
                return True, buyer.current
            if attempt < 2:
                time.sleep(1.0)
        return PRICE_NOT_LIVE, (buyer.current if buyer is not None else None)
    
    def check_ebay_listing_status(self, sku: str) -> str:
        """
        检查 eBay 商品状态
        
        Returns:
            'ACTIVE', 'ENDED', 'OUT_OF_STOCK', 'NOT_FOUND'
        """
        import requests
        from src.services.ebay_auth import EbayOAuthService
        
        oauth = EbayOAuthService(os.getenv("EBAY_ENVIRONMENT", "PRODUCTION"))
        token = oauth.get_valid_token()
        
        headers = {
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
        }
        
        # 检查 offer 状态
        url = f"https://api.ebay.com/sell/inventory/v1/offer?sku={sku}"
        resp = requests.get(url, headers=headers, timeout=30, verify=False)
        
        if resp.status_code != 200:
            return 'NOT_FOUND'
        
        offers = resp.json().get('offers', [])
        if not offers:
            return 'NOT_FOUND'
        
        offer = offers[0]
        status = offer.get('status', 'UNKNOWN')
        
        return status
    
    def calculate_new_price(self, product_price: float, shipping_cost: float, 
                           target_margin: float = 0.15) -> float:
        """
        根据大建成本计算新售价
        
        Args:
            product_price: 大建产品价格
            shipping_cost: 大建运费
            target_margin: 目标利润率 (默认 15%)
        
        Returns:
            建议售价
        """
        from src.services.pricing_engine import PricingEngine
        
        cost_breakdown = PricingEngine.calculate_dajian_cost(product_price, shipping_cost)
        total_cost = cost_breakdown['total_dajian_cost']
        
        selling_price = PricingEngine.calculate_selling_price(
            total_cost, 
            target_margin=target_margin
        )
        
        return selling_price['selling_price']
    
    @staticmethod
    def _loses_money(live_price, product_price, shipping_cost) -> bool:
        """True when selling at ``live_price`` loses money at the current cost, or that is unknown."""
        from src.services.pricing_engine import PricingEngine

        try:
            cost = PricingEngine.calculate_dajian_cost(float(product_price), float(shipping_cost or 0))
            margin = PricingEngine.net_margin_at_price(live_price, cost['total_dajian_cost'])
        except (TypeError, ValueError, KeyError):
            return True
        return margin is None or margin < 0

    def _resolve_listing_price(self, sku: str, product: Optional[Dict]) -> Optional[float]:
        resolved = resolve_current_listing_price(product, live_offer_price=None)
        if resolved is not None:
            return resolved
        try:
            offer = self.get_live_offer_price(str(sku))
        except Exception as exc:
            self.logger.debug("%s: live offer price unavailable: %s", sku, exc)
            return None
        return resolve_current_listing_price(product, live_offer_price=offer)

    def _refresh_stored_cost_on_skip(
        self,
        sku: str,
        current_price,
        shipping_cost,
        decision: SyncPriceDecision,
    ) -> None:
        if decision.new_base_cost is None or parse_usd(current_price) is None:
            return
        try:
            self.update_stored_cost_fields(
                sku,
                current_price,
                shipping_cost if shipping_cost is not None else 0,
                baseline_base_cost_value=decision.baseline_base_cost,
                listing_price=decision.live_price,
            )
        except Exception as exc:
            self.logger.warning(f"  {sku}: stored cost refresh failed: {exc}")

    def _check_and_update_price(
        self,
        sku: str,
        product: Dict,
        current_price: Optional[float],
        shipping_cost: Optional[float],
        dry_run: bool,
    ) -> Optional[float]:
        """
        检查大建价格是否变化，仅在成本实质变动或现价低于成本底时改 eBay。

        Returns:
            新售价（float）如果更新了，否则 None。
        """
        sku = str(sku) if sku is not None else sku
        live_price = self._resolve_listing_price(sku, product)
        decision = decide_sync_price_action(
            giga_product_price=current_price,
            giga_shipping_cost=shipping_cost,
            cost_breakdown=(product or {}).get("cost_breakdown"),
            live_listing_price=live_price,
            pct_threshold=sync_price_change_pct(),
            min_usd=sync_price_change_min_usd(),
        )

        if decision.reason == "small_cost_change":
            baseline = decision.baseline_base_cost or 0.0
            new_base = decision.new_base_cost or 0.0
            self.logger.debug(
                f"  {sku}: small cost change skipped "
                f"(baseline=${baseline:.2f} new=${new_base:.2f} "
                f"Δ=${abs(new_base - baseline):.2f})"
            )
            self._incr_price_counter("small_cost_change_skipped")

        cost_dropped = (
            decision.reason == "material_cost_change"
            and decision.new_base_cost is not None
            and decision.baseline_base_cost is not None
            and decision.new_base_cost < decision.baseline_base_cost
        )
        if decision.write and cost_dropped and is_price_experiment_pinned(sku):
            # A cheaper cost only widens the test price's margin. The stored
            # baseline is left alone, so the change is picked up normally once
            # the pin expires. A cost increase still reprices.
            self.logger.info(
                f"  {sku}: price-experiment pin, cost drop "
                f"${decision.baseline_base_cost:.2f} -> ${decision.new_base_cost:.2f} not repriced"
            )
            self._incr_price_counter("experiment_cost_drop_skipped")
            return None

        if (
            decision.write
            and decision.reason == "below_floor"
            and is_price_experiment_pinned(sku)
        ):
            # Deliberately below the floor for a price experiment; a material
            # cost increase still reprices (that branch has its own reason).
            self.logger.info(f"  {sku}: price-experiment pin, below-floor raise skipped")
            self._incr_price_counter("experiment_floor_skipped")
            return None

        if (
            decision.write
            and is_manual_price_hold(sku)
            and not self._loses_money(live_price, current_price, shipping_cost)
        ):
            # The stored cost baseline is left alone, so the change is picked
            # up normally once the hold is removed.
            self.logger.info(f"  {sku}: manual price hold, {decision.reason} not repriced")
            self._incr_price_counter("manual_hold_skipped")
            return None

        if not decision.write:
            if not dry_run:
                self._refresh_stored_cost_on_skip(
                    sku, current_price, shipping_cost, decision
                )
            return None

        product_price = parse_usd(current_price)
        ship = parse_usd(shipping_cost) or 0.0
        if product_price is None:
            return None
        new_selling_price = self.calculate_new_price(product_price, ship)

        if not dry_run:
            from src.services.live_price_check import PRICE_NOT_LIVE
            from src.services.repricing_guard import price_committed_on_ebay

            ebay_ok = self.update_ebay_price(sku, new_selling_price)
            if ebay_ok:
                written_price = price_committed_on_ebay(ebay_ok, new_selling_price)
                verified, live_price = self.verify_ebay_price(sku, written_price)
                if verified is PRICE_NOT_LIVE:
                    # The offer holds the new price, so the DB must follow it.
                    self._incr_price_counter("price_not_live")
                    self.logger.warning(
                        f"  {sku}: offer 已改为 ${written_price:.2f}，但买家仍看到 {live_price}"
                    )
                if verified or verified is PRICE_NOT_LIVE:
                    self.update_product_cost_in_db(
                        sku, product_price, ship, written_price
                    )
                    new_selling_price = written_price
                    self._incr_price_counter("price_writes")
                    if decision.reason == "below_floor":
                        self._incr_price_counter("floor_raises")
                else:
                    self.logger.warning(
                        f"  {sku}: eBay 改价返回成功但未通过 live 校验 "
                        f"(live={live_price}, expected={written_price:.2f})"
                    )
                    raise RuntimeError(f"eBay price verification failed for {sku}")
            else:
                self.logger.warning(f"  {sku}: eBay 改价失败，跳过 DB 更新以保持数据一致")
                raise RuntimeError(f"eBay price update failed for {sku}")
        else:
            self._incr_price_counter("price_writes")
            if decision.reason == "below_floor":
                self._incr_price_counter("floor_raises")

        return new_selling_price
    
    def _load_favorites_set(self) -> set:
        """加载大建收藏夹全量SKU集合，用于交叉验证产品是否存在"""
        try:
            client = self._get_dajian_client()
            favorites = client.get_favorites(page_size=1000, max_pages=50)
            fav_skus = {r['sku'] for r in favorites}
            self.logger.info(f"收藏夹已加载: {len(fav_skus)} 个 SKU")
            return fav_skus
        except ValueError:
            self.logger.warning("无法加载收藏夹: 缺少 DAJIAN API 凭证")
            return set()
        except Exception as e:
            self.logger.warning(f"加载收藏夹失败: {e}")
            return set()
    
    def sync_all(self, dry_run: bool = False, skip_ebay_check: bool = True, 
                 limit: int = 0, skip_synced_today: bool = True,
                 live_listings: Optional[List[LiveListing]] = None,
                 fetch_complete: Optional[bool] = None) -> List[SyncResult]:
        """
        同步 eBay 实际在售、且能映射到本地行的产品。

        Coverage comes from ActiveList (or an injected live snapshot), not from
        DB status='PUBLISHED' alone. Live+ENDED rows are included. Live listings
        missing from the DB are logged as orphans and never invented. DB
        PUBLISHED rows that are not live are flagged and not zeroed.
        
        Args:
            dry_run: 是否为测试模式（不实际更新）
            skip_ebay_check: 跳过eBay状态检查（加速同步）
            limit: 限制同步数量，0=全部
            skip_synced_today: 跳过今日已同步的SKU
            live_listings: optional injected ActiveList snapshot (tests)
            fetch_complete: optional completeness flag for the snapshot
        
        Returns:
            同步结果列表
        """
        results = []
        self._reset_price_counters()
        products = self.load_live_sync_products(
            live_listings=live_listings,
            fetch_complete=fetch_complete,
        )
        report = self.last_coverage_report
        self.last_sync_scope_count = len(products)
        self.last_sync_skipped_count = 0
        if report and report.orphans:
            self.logger.warning(
                "Live orphans (in eBay ActiveList, missing from DB): %d",
                len(report.orphans),
            )
        if report and report.published_not_live and report.fetch_complete:
            for row in report.published_not_live:
                results.append(SyncResult(
                    sku=row.sku,
                    action='ebay_ended_flagged',
                    old_value=row.listing_id,
                    message=(
                        'DB PUBLISHED but listing is not active on eBay; '
                        'skipped quantity write'
                    ),
                ))
        
        # 过滤今日已同步的 SKU
        skipped_count = 0
        if skip_synced_today:
            already_synced = self.get_skus_synced_today()
            if already_synced:
                original_count = len(products)
                products = [p for p in products if p['sku'] not in already_synced]
                skipped_count = original_count - len(products)
                self.last_sync_skipped_count = skipped_count
                self.logger.info(f"跳过今日已同步的 {skipped_count} 个产品")
        
        if limit > 0:
            products = products[:limit]
        
        self.logger.info(
            f"开始同步 {len(products)} 个 eBay 在售(已映射)产品 "
            f"(skip_ebay_check={skip_ebay_check}, 跳过今日已同步={skipped_count})..."
        )
        
        # 预加载收藏夹SKU集合 — 用于交叉验证产品是否仍存在于平台
        favorites_set = self._load_favorites_set()
        try:
            self._prefetch_dajian_data([p['sku'] for p in products])
        except Exception as e:
            self.logger.warning(f"预加载大建缓存失败，将回退到单 SKU 查询: {e}")
        
        for i, product in enumerate(products):
            sku = product['sku']
            try:
                result = self._sync_single_product(product, dry_run, skip_ebay_check, favorites_set)
                results.append(result)
                
                # 记录同步结果到数据库
                if not dry_run and result.action in ('out_of_stock', 'price_updated', 'no_change', 'restocked', 'quantity_aligned', 'skipped', 'data_missing', 'restock_held'):
                    self.record_sync(result)
                
                # 每10个产品记录一次进度
                if (i + 1) % 10 == 0:
                    self.logger.info(f"  进度: {i+1}/{len(products)}")
            except Exception as e:
                self.logger.error(f"同步 {sku} 出错: {e}")
                results.append(SyncResult(sku=sku, action='error', message=str(e)))

        self.logger.info(
            f"price_writes={getattr(self, 'price_writes', 0)} "
            f"small_cost_change_skipped={getattr(self, 'small_cost_change_skipped', 0)} "
            f"floor_raises={getattr(self, 'floor_raises', 0)} "
            f"price_not_live={getattr(self, 'price_not_live', 0)}"
        )
        return results
    
    def _confirm_live_quantity(self, listing_id) -> Optional[int]:
        """Buyer-visible quantity via Browse/Trading; None when undetermined."""
        if not listing_id:
            return None
        from src.services.buyer_purchasability import is_buyer_purchasable

        result = is_buyer_purchasable(str(listing_id))
        if result.purchasable is None:
            return None
        if result.purchasable is False:
            return 0
        return result.quantity

    def _align_live_quantity(self, sku: str, product: Dict, available_quantity,
                             dry_run: bool) -> Tuple[str, bool]:
        """Top up / trim an in-stock listing to min(supplier, cap).

        Uses the ActiveList ``live_quantity`` already on the product (no extra
        API call). Returns (note, failed); an empty note means nothing to do.
        Zero targets are left to the out-of-stock path.
        """
        live = product.get('live_quantity')
        if live is None or available_quantity is None:
            return "", False
        decision = assess_quantity_alignment(live, available_quantity)
        target = decision.desired_quantity
        if not decision.should_update or not target:
            return "", False
        # ActiveList QuantityAvailable can lag after a write on listings with
        # sales (seen 2026-12-07: ActiveList 1, GetItem 3-1=2, Browse 2).
        # Re-read the buyer view before writing; unconfirmed still writes.
        confirmed = self._confirm_live_quantity(product.get('listing_id'))
        if confirmed is not None and confirmed == target:
            return "", False
        if dry_run:
            return f"数量 {decision.live_quantity} → {target} (dry run)", False
        if self.update_ebay_quantity(
            sku, target, known_listing_id=product.get('listing_id') or None
        ):
            return f"数量 {decision.live_quantity} → {target}", False
        return f"数量对齐失败 ({decision.live_quantity} → {target})", True

    def _sync_single_product(self, product: Dict, dry_run: bool, 
                              skip_ebay_check: bool = True,
                              favorites_set: set = None) -> SyncResult:
        """同步单个产品"""
        sku = product['sku']

        def _set_ebay_quantity_zero() -> bool:
            """Return whether the requested zero-quantity write succeeded."""
            return dry_run or bool(self.update_ebay_quantity(sku, 0))
        
        try:
            # 1. 可选：检查 eBay 状态（跳过可加速同步）
            if not skip_ebay_check:
                ebay_status = self.check_ebay_listing_status(sku)
                
                if ebay_status == 'ENDED':
                    return SyncResult(
                        sku=sku,
                        action='skipped',
                        message='eBay 链接已下架'
                    )
                
                if ebay_status == 'NOT_FOUND':
                    return SyncResult(
                        sku=sku,
                        action='skipped',
                        message='eBay 未找到 offer'
                    )
            
            # 2. 检查大建库存和价格
            in_stock, current_price, shipping_cost, available_quantity = self.check_dajian_stock(sku)

            if is_restock_held(sku):
                if not _set_ebay_quantity_zero():
                    return SyncResult(
                        sku=sku,
                        action='error',
                        message='restock hold 生效中，但 eBay 库存保持为 0 失败',
                        supplier_in_stock=in_stock,
                    )
                return SyncResult(
                    sku=sku,
                    action='restock_held',
                    old_value='库存不为0' if in_stock else '库存为0',
                    new_value='库存保持为0',
                    message='restock hold 生效中，eBay 库存保持为 0，不补为 1',
                    supplier_in_stock=in_stock,
                )
            
            if in_stock is None:
                # API 请求异常 — 用收藏夹交叉验证产品是否存在
                if favorites_set and sku not in favorites_set:
                    # 产品不在收藏夹 → 已下架/停产，确认无库存
                    self.logger.warning(f"  {sku}: API异常且不在收藏夹 → 产品已停产，下架")
                    if not _set_ebay_quantity_zero():
                        return SyncResult(
                            sku=sku,
                            action='error',
                            message='产品已从大建平台下架，但 eBay 库存归零失败',
                            supplier_in_stock=None,
                        )
                    return SyncResult(
                        sku=sku,
                        action='out_of_stock',
                        old_value='有库存',
                        new_value='库存设为0',
                        message='产品已从大建平台下架 (不在收藏夹中)',
                        supplier_in_stock=None,
                    )
                
                # 产品在收藏夹中但API异常 → 短暂故障 / Region restriction。
                # 连续失败也不清零：区域限制会让全店 API 连续失败，清零会误伤整店。
                consecutive_skips = self._get_consecutive_skip_count(sku)
                return SyncResult(
                    sku=sku,
                    action='skipped',
                    message=(
                        f'无法获取大建库存信息 (连续第 {consecutive_skips+1} 次，'
                        f'保持 eBay 库存不变)'
                    ),
                    supplier_in_stock=None,
                )
            
            # 3. 处理无库存情况
            if not in_stock:
                if not _set_ebay_quantity_zero():
                    return SyncResult(
                        sku=sku,
                        action='error',
                        message='大建无库存，但 eBay 库存归零失败',
                        supplier_in_stock=False,
                    )
                
                return SyncResult(
                    sku=sku,
                    action='out_of_stock',
                    old_value='有库存',
                    new_value='库存设为0',
                    message='大建无库存，已将 eBay 库存设为 0',
                    supplier_in_stock=False,
                )
            
            # Incomplete ActiveList extras: zero if GIGA is OOS, never restock
            # or revise a listing we did not see as live in this snapshot.
            if product.get('sync_mode') == 'zero_only' and in_stock:
                return SyncResult(
                    sku=sku,
                    action='skipped',
                    message='ActiveList incomplete; skipped restock/revise for unconfirmed listing',
                    supplier_in_stock=True,
                )

            # 3.5 检查是否从缺货恢复 → 自动重新上架
            last_action = self.get_last_sync_action(sku)
            if last_action in ('out_of_stock', 'restock_held') and in_stock:
                self.logger.info(f"  {sku}: 从缺货恢复，重新上架")
                cap = _listing_quantity_cap()
                restore_quantity = cap if isinstance(cap, int) and cap > 0 else 1
                if available_quantity is not None:
                    try:
                        available = max(0, int(available_quantity))
                    except (TypeError, ValueError):
                        available = None
                    else:
                        restore_quantity = min(restore_quantity, available)
                if restore_quantity <= 0:
                    if not _set_ebay_quantity_zero():
                        return SyncResult(
                            sku=sku,
                            action='error',
                            message='大建库存不足以恢复，但 eBay 库存归零失败',
                            supplier_in_stock=False,
                        )
                    return SyncResult(
                        sku=sku,
                        action='out_of_stock',
                        old_value='有库存',
                        new_value='库存设为0',
                        message='大建可售数量为 0，已将 eBay 库存设为 0',
                        supplier_in_stock=False,
                    )
                restored = True
                if not dry_run:
                    restored = bool(self.update_ebay_quantity(sku, restore_quantity))
                if not restored:
                    return SyncResult(
                        sku=sku,
                        action='error',
                        message='大建已补货，但 eBay 库存恢复失败',
                        supplier_in_stock=True,
                    )
                
                # 同时检查价格是否有变化
                price_msg = ""
                price_result = self._check_and_update_price(
                    sku, product, current_price, shipping_cost, dry_run
                )
                if price_result:
                    price_msg = f"，价格已更新为${price_result:.2f}"
                
                return SyncResult(
                    sku=sku,
                    action='restocked',
                    old_value='库存为0',
                    new_value=f'库存恢复为{restore_quantity}',
                    message=f'大建已补货，eBay 库存已恢复为 {restore_quantity}{price_msg}',
                    supplier_in_stock=True,
                )
            
            # 4. 检查是否只有库存但无价格数据 (幽灵/异常状态)
            if current_price is None and in_stock:
                self.logger.warning(
                    f"  {sku}: 有库存但价格数据不可用，标记为 data_missing")
                return SyncResult(
                    sku=sku,
                    action='data_missing',
                    message='大建有库存但价格数据不可用，请人工检查',
                    supplier_in_stock=True,
                )

            # 4.5 数量对齐：一直有货的链接卖掉一件后会停在 1（或供应商只剩 1 件时仍挂 2），
            # 之前只在断货/恢复时写数量，这里按 ActiveList 的实时数量补齐/下调。
            qty_note, qty_failed = self._align_live_quantity(
                sku, product, available_quantity, dry_run
            )

            # 5. 检查价格变化
            price_result = self._check_and_update_price(
                sku, product, current_price, shipping_cost, dry_run
            )
            if price_result:
                old_cost = product.get('cost_breakdown', {})
                old_base_cost = old_cost.get('base_cost', 0) or 0
                new_base_cost = (current_price or 0) + (shipping_cost or 0)
                return SyncResult(
                    sku=sku,
                    action='price_updated',
                    old_value=f'成本${old_base_cost:.2f} (商品${old_cost.get("product_price", 0):.2f}+运费${old_cost.get("shipping_cost", 0):.2f})',
                    new_value=f'成本${new_base_cost:.2f} (商品${current_price:.2f}+运费${shipping_cost or 0:.2f}), 新售价${price_result:.2f}',
                    message='大建价格变化，已更新 eBay 售价' + (f'；{qty_note}' if qty_note else ''),
                    supplier_in_stock=True,
                )

            if qty_failed:
                return SyncResult(
                    sku=sku,
                    action='error',
                    message=qty_note,
                    supplier_in_stock=True,
                )
            if qty_note:
                return SyncResult(
                    sku=sku,
                    action='quantity_aligned',
                    old_value=f"数量{product.get('live_quantity')}",
                    new_value=qty_note,
                    message=qty_note,
                    supplier_in_stock=True,
                )
            
            # 6. 无变化
            return SyncResult(
                sku=sku,
                action='no_change',
                message='库存正常，价格无变化',
                supplier_in_stock=True,
            )
            
        except Exception as e:
            return SyncResult(
                sku=sku,
                action='error',
                message=str(e),
                supplier_in_stock=None,
            )
