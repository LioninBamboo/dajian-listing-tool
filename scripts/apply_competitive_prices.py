"""Write owner-approved competitive prices that sit below the usual 10% floor.

Input is a JSON list of approved rows (``sku``, ``listing_id``, ``live``,
``price``, ``ad`` = ad rate in percent). Preview is the default::

    python scripts/apply_competitive_prices.py reports/approved.json
    python scripts/apply_competitive_prices.py reports/approved.json --apply --skus A,B

Before writing, each row is checked again: the live price must still be the one
in the approved row, and the approved price must keep 5% net at the supplier
cost of this moment. The 5% store sale is not reserved for, so a store with a
running markdown sale is refused.

Each price is pinned first (``config/price_experiment_pins.json``), so the
regular jobs do not raise it back while the pin is active. A pin whose write
did not go live is removed again.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.resync_live_prices import _key, _money, apply_plan, fetch_supplier_prices  # noqa: E402

log = logging.getLogger("apply_competitive_prices")

MIN_NET = 0.05
PINS_PATH = PROJECT_ROOT / "config" / "price_experiment_pins.json"


def landed_cost(info: dict | None) -> float | None:
    """Full cost at the supplier's price now, or None when it cannot be told."""
    from src.clients.dajian_client import resolve_supplier_unit_prices
    from src.services.pricing_engine import PricingEngine

    unit = resolve_supplier_unit_prices(info)["effective_price"]
    if not info or info.get("skuAvailable") is False or unit is None:
        return None
    freight = _money(info.get("shippingFee")) or _money((info.get("shippingFeeRange") or {}).get("maxAmount"))
    if freight <= 0:
        return None
    return float(PricingEngine.resolve_landed_cost({"product_price": unit, "shipping_cost": freight}))


def net_without_sale(price: float, cost: float, ad_rate: float) -> float:
    """Net margin when the item is not in the 5% store sale."""
    from src.services.pricing_engine import PricingEngine

    keep = float(PricingEngine._discount_denom(ad_rate)) / (1 - float(PricingEngine.STORE_DISCOUNT_RATE))
    return keep - (cost + float(PricingEngine.FIXED_FEE)) / price


def check_rows(rows: list[dict], live: dict[str, float], suppliers: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    """Split into rows that are still safe to write and rows left out, with a reason."""
    from src.utils.reprice_hold import is_manual_price_hold

    ready, left_out = [], []
    for row in rows:
        price, now = float(row["price"]), live.get(str(row["listing_id"]))
        cost = landed_cost(suppliers.get(row["sku"]))
        net = net_without_sale(price, cost, _money(row.get("ad")) / 100) if cost else None
        problem = ""
        if is_manual_price_hold(row["sku"]):
            problem = "price is on hold"
        elif now is None:
            problem = "listing is not active"
        elif abs(now - price) < 0.005:
            problem = "already at this price"
        elif abs(now - float(row["live"])) > 0.05:
            problem = f"live price is now {now:.2f}, approved at {float(row['live']):.2f}"
        elif net is None:
            problem = "supplier cost unreadable or item not sold"
        elif net < MIN_NET - 0.0005:
            problem = f"net would be {net:.1%} at cost {cost:.2f}"
        checked = {
            "sku": row["sku"], "listing_id": str(row["listing_id"]), "live_price": now,
            "new_price": price, "landed_cost": cost, "net": net, "problem": problem,
        }
        (left_out if problem else ready).append(checked)
    return ready, left_out


def _read_pins(path: Path) -> dict:
    if not path.is_file():
        return {"pins": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {"pins": data}


def _write_pins(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def add_pins(rows: list[dict], until: date, reason: str, path: Path) -> None:
    data = _read_pins(path)
    new = {_key(row["sku"]) for row in rows}
    data["pins"] = [pin for pin in data["pins"] if _key(pin.get("sku")) not in new] + [
        {"sku": row["sku"], "until": until.isoformat(), "price": row["new_price"],
         "before": row["live_price"], "reason": reason}
        for row in rows
    ]
    _write_pins(path, data)


def remove_pins(skus: set[str], path: Path) -> None:
    data = _read_pins(path)
    gone = {_key(sku) for sku in skus}
    data["pins"] = [pin for pin in data["pins"] if _key(pin.get("sku")) not in gone]
    _write_pins(path, data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("approved", type=Path, help="JSON list of approved rows")
    parser.add_argument("--apply", action="store_true", help="write to eBay (default: preview only)")
    parser.add_argument("--skus", default="", help="comma-separated SKUs")
    parser.add_argument("--days", type=int, default=28, help="how long the price stays pinned")
    parser.add_argument("--workers", type=int, default=1, help="listings written at the same time")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")
    from scripts.batch_smart_reprice import write_listing_price
    from src.services.ebay_auth import EbayOAuthService
    from src.services.listing_status_sync import fetch_all_active_listings
    from src.services.live_price_check import running_markdown_sales

    rows = json.loads(args.approved.read_text(encoding="utf-8"))
    wanted = {sku.strip() for sku in args.skus.split(",") if sku.strip()}
    if wanted:
        rows = [row for row in rows if row["sku"] in wanted]
    listings, _total, complete = fetch_all_active_listings()
    live = {item.item_id: item.base_price or item.price for item in listings if item.price}
    ready, left_out = check_rows(rows, live, fetch_supplier_prices([row["sku"] for row in rows]))
    print(f"Approved {len(rows)}, active list complete={complete}, ready {len(ready)}, left out {len(left_out)}")
    for row in ready:
        print(f"  {row['sku']}: {row['live_price']:.2f} -> {row['new_price']:.2f}, net {row['net']:.1%}")
    for row in left_out:
        print(f"  LEFT OUT {row['sku']}: {row['problem']}")
    if not args.apply:
        return 0
    sales = running_markdown_sales()
    if sales:
        print(f"Refused: markdown sale running until {sales[0]['end']}.")
        return 2

    until = date.today() + timedelta(days=args.days)
    add_pins(ready, until, f"competitive price {date.today().isoformat()}", PINS_PATH)
    log_path = PROJECT_ROOT / "reports" / f"competitive_price_apply_{datetime.now():%Y%m%d_%H%M%S}.json"
    results = apply_plan(ready, EbayOAuthService("PRODUCTION"), log_path=log_path,
                         workers=args.workers, write=write_listing_price)
    confirmed = {row["sku"] for row in results if row["status"] == "live"}
    failed = {row["sku"] for row in ready} - confirmed
    if failed:
        remove_pins(failed, PINS_PATH)
    print(f"Confirmed live {len(confirmed)} of {len(ready)}, pinned until {until}. Log: {log_path}")
    if failed:
        print(f"Not confirmed, pin removed: {sorted(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
