"""Re-send prices that never reached the live listing.

Preview (default) reads every active listing, compares the price buyers see
with the price we last set, and writes a CSV and a JSON under ``reports/``.
Nothing is written to eBay::

    python scripts/resync_live_prices.py

Each cut is checked against the supplier's price right now. It is skipped when
the cost has gone up since, the supplier's deal ends within two days, the item
is no longer sold, or the price would be under the supplier's minimum retail
price (MAP).

Apply re-sends the listed cuts through the normal guarded price write and
confirms each one on the live listing. Start with a few SKUs::

    python scripts/resync_live_prices.py --apply --limit 3

``--approved PREVIEW.json`` writes only rows whose SKU and price match that
preview::

    python scripts/resync_live_prices.py --apply --approved reports/live_price_resync_preview_X.json

For Inventory stores apply refuses to run while a markdown sale is running,
because eBay resets the price again when that sale ends
(see ``src/services/live_price_check.py``).
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import sqlite3
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.services.live_price_check import PRICE_NOT_LIVE, collect_price_drift  # noqa: E402
from src.services.repricing_guard import (  # noqa: E402
    _fetch_cost_and_listing,
    precheck_price,
    price_committed_on_ebay,
    reprice_write_channel,
)
from src.utils.smart_reprice_budget import normalize_sku  # noqa: E402

log = logging.getLogger("resync_live_prices")

DB_PATH = PROJECT_ROOT / "ebay_collection.db"
MAX_CONSECUTIVE_FAILURES = 3
MIN_CHANGE = 0.50
COST_TOLERANCE = 0.50
DEAL_MARGIN = timedelta(days=2)
CSV_FIELDS = [
    "action", "sku", "listing_id", "title", "live_price", "new_price", "diff", "pct",
    "landed_cost", "net_margin_pct", "supplier_cost_then", "supplier_cost_now",
    "supplier_deal_ends", "note",
]


def load_skip_reasons() -> tuple[dict[str, str], str | None]:
    """SKUs the regular reprice run also leaves alone, with the reason.

    The second value is a problem description when recent sales could not be read.
    """
    from scripts.batch_smart_reprice import load_manual_hold_skus
    from src.utils.price_experiment import active_price_experiment_skus
    from src.utils.reprice_sales_cooldown import SALES_COOLDOWN_DAYS, load_sales_cooldown

    reasons = {_key(sku): "manual_hold" for sku in load_manual_hold_skus()}
    reasons.update({_key(sku): "price_experiment" for sku in active_price_experiment_skus()})
    if SALES_COOLDOWN_DAYS <= 0:
        return reasons, None
    sold, meta = load_sales_cooldown()
    reasons.update({_key(sku): "sold_recently" for sku in sold})
    problem = None if meta.get("available") else f"recent sales unreadable: {meta.get('error')}"
    return reasons, problem


def _key(sku) -> str:
    return normalize_sku(sku) or str(sku)


def fetch_supplier_prices(skus: list[str], *, client=None, sleep=time.sleep) -> dict[str, dict]:
    """Current supplier price rows by SKU. A SKU that is missing was not read."""
    if client is None:
        from src.plugins.inventory_sync.sync_service import InventorySyncService

        client = InventorySyncService(db_path=str(DB_PATH))._get_dajian_client()
    prices: dict[str, dict] = {}
    for start in range(0, len(skus), 200):
        if start:
            sleep(1.5)
        try:
            rows = client.get_product_prices(skus[start:start + 200])
        except Exception as exc:
            log.warning("supplier prices %d+ unreadable: %s", start, str(exc)[:160])
            continue
        prices.update({str(row["sku"]): row for row in rows if row.get("sku")})
    return prices


def supplier_check(item: dict, new_price: float, info: dict | None, now: datetime) -> dict:
    """Compare the cost behind a cut with the supplier's price now.

    ``problem`` is empty when the cut is still safe.
    """
    from src.clients.dajian_client import resolve_supplier_unit_prices

    breakdown = item.get("cost_breakdown") or {}
    if isinstance(breakdown, str):
        try:
            breakdown = json.loads(breakdown)
        except ValueError:
            breakdown = {}
    then = _money(breakdown.get("product_price")) + _money(breakdown.get("shipping_cost"))
    result = {"then": round(then, 2) or None, "now": None, "deal_ends": None, "problem": ""}
    unit = resolve_supplier_unit_prices(info)["effective_price"]
    if not info or info.get("skuAvailable") is False or unit is None:
        result["problem"] = "supplier_not_selling" if info else "supplier_price_unread"
        return result
    freight = _money(info.get("shippingFee")) or _money((info.get("shippingFeeRange") or {}).get("maxAmount"))
    result["now"] = round(unit + freight, 2)
    result["deal_ends"] = info.get("promotionTo") or None
    minimum = _money(info.get("mapPrice"))
    if then <= 0:
        result["problem"] = "cost_unknown"
    elif result["now"] > then + COST_TOLERANCE:
        result["problem"] = "supplier_cost_up"
    elif minimum and new_price < minimum:
        result["problem"] = f"below_supplier_minimum {minimum:.2f}"
    elif result["deal_ends"]:
        try:
            ends = datetime.strptime(str(result["deal_ends"])[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            result["problem"] = "supplier_deal_end_unreadable"
        else:
            if ends < now + DEAL_MARGIN:
                result["problem"] = "supplier_deal_ends_soon"
    return result


def _money(value) -> float:
    try:
        return max(0.0, float(value or 0))
    except (TypeError, ValueError):
        return 0.0


def build_plan(drift: list[dict], skip_reasons: dict[str, str], supplier_prices: dict[str, dict],
               *, db_path=DB_PATH, now: datetime | None = None) -> list[dict]:
    """One row per drifted listing: ``lower``, ``raise`` or ``skip`` with a note."""
    from src.services.pricing_engine import PricingEngine

    now = now or datetime.now()
    plan = []
    for item in drift:
        sku = str(item["sku"])
        live = float(item["live_price"])
        cost, _ = _fetch_cost_and_listing(str(db_path), sku)
        guard = precheck_price(
            sku=sku, new_price=item["target_price"], db_path=str(db_path),
            total_cost=cost, listing_id=str(item["listing_id"]), dry_run=True,
        )
        new_price = round(float(guard.adjusted_price or item["target_price"]), 2)
        note = ""
        if _key(sku) in skip_reasons:
            action, note = "skip", skip_reasons[_key(sku)]
        elif not guard.ok:
            action, note = "skip", f"guard: {guard.reason}"
        elif abs(new_price - live) < MIN_CHANGE:
            action, note = "skip", "change_too_small"
        else:
            action = "lower" if new_price < live else "raise"
            if abs(new_price - item["target_price"]) >= 0.01:
                note = f"guard moved {item['target_price']:.2f} to {new_price:.2f}"
        supplier = supplier_check(item, new_price, supplier_prices.get(sku), now)
        if action == "lower" and supplier["problem"]:
            action, note = "skip", supplier["problem"]
        margin = PricingEngine.net_margin_at_price(new_price, cost) if cost else None
        plan.append({
            "action": action,
            "sku": sku,
            "listing_id": str(item["listing_id"]),
            "title": str(item.get("title") or "")[:90],
            "live_price": live,
            "new_price": new_price,
            "diff": round(new_price - live, 2),
            "pct": round((new_price / live - 1) * 100, 1),
            "landed_cost": round(cost, 2) if cost else None,
            "net_margin_pct": round(float(margin) * 100, 1) if margin is not None else None,
            "supplier_cost_then": supplier["then"],
            "supplier_cost_now": supplier["now"],
            "supplier_deal_ends": supplier["deal_ends"],
            "note": note,
        })
    order = {"lower": 0, "raise": 1, "skip": 2}
    return sorted(plan, key=lambda row: (order[row["action"]], row["pct"]))


def write_preview(plan: list[dict], check: dict, reports_dir: Path) -> tuple[Path, Path]:
    reports_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = reports_dir / f"live_price_resync_preview_{stamp}.csv"
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(plan)
    json_path = csv_path.with_suffix(".json")
    json_path.write_text(json.dumps({
        "created": datetime.now().isoformat(),
        **{k: check[k] for k in ("published", "checked", "complete", "markdown_running")},
        "plan": plan,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return csv_path, json_path


def push_price(oauth, row: dict, write=None) -> dict:
    """Write one price and read it back from the live listing.

    When the Inventory offer already holds the price, sending it again returns
    HTTP 200 but leaves the live listing alone. Such an offer is moved by one
    cent first, so the second write is a real change and reaches the listing.
    """
    from scripts.batch_smart_reprice import (
        fetch_live_offer_price,
        update_ebay_price,
        verify_ebay_price_update,
    )

    write = write or update_ebay_price
    sku, listing_id, price = row["sku"], row["listing_id"], row["new_price"]
    if reprice_write_channel(listing_id) == "inventory":
        offer = fetch_live_offer_price(oauth, sku, expected_listing_id=listing_id)
        if offer is not None and abs(offer - price) < 0.005:
            if not write(oauth, sku, round(price + 0.01, 2), expected_listing_id=listing_id):
                return {**row, "status": "write_failed", "buyer_price_after": None}
    written = write(oauth, sku, price, expected_listing_id=listing_id)
    if not written:
        return {**row, "status": "write_failed", "buyer_price_after": None}
    landed = price_committed_on_ebay(written, price)
    # Tight tolerance: the one-cent step must not pass as the final price.
    verified, seen = verify_ebay_price_update(
        oauth, sku, landed, expected_listing_id=listing_id, attempts=3, tolerance=0.004
    )
    status = "live" if verified else ("not_live" if verified is PRICE_NOT_LIVE else "unverified")
    return {**row, "status": status, "written_price": landed, "buyer_price_after": seen}


def save_written_price(sku: str, price: float, db_path=DB_PATH) -> None:
    """Keep the DB price equal to the price now on eBay (the guard may have moved it)."""
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        found = conn.execute(
            "SELECT suggested_price, cost_breakdown FROM collected_products WHERE sku = ?", (sku,)
        ).fetchone()
        if not found or abs(float(found[0] or 0) - price) < 0.005:
            return
        breakdown = json.loads(found[1] or "{}")
        breakdown["selling_price"] = price
        conn.execute(
            "UPDATE collected_products SET suggested_price = ?, cost_breakdown = ? WHERE sku = ?",
            (price, json.dumps(breakdown), sku),
        )
        conn.commit()
    finally:
        conn.close()


def apply_plan(rows: list[dict], oauth, *, log_path: Path, workers: int = 1,
               db_path=DB_PATH, sleep=time.sleep, write=None) -> list[dict]:
    """Write each row and confirm it on the live listing.

    Stops after ``MAX_CONSECUTIVE_FAILURES`` rows in a row that are not
    confirmed. The log keeps ``live_price`` per row, so prices can be put back.
    """
    results: list[dict] = []
    streak = 0

    def push(row: dict) -> dict:
        try:
            return push_price(oauth, row, write) if write else push_price(oauth, row)
        except Exception as exc:  # one listing must not lose the log of the others
            return {**row, "status": "error", "error": str(exc)[:200], "buyer_price_after": None}

    workers = max(1, workers)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for start in range(0, len(rows), workers):
            for result in pool.map(push, rows[start:start + workers]):
                results.append(result)
                if result.get("written_price"):
                    save_written_price(result["sku"], result["written_price"], db_path)
                log.info("[%d/%d] %s %.2f -> %.2f: %s", len(results), len(rows), result["sku"],
                         result["live_price"], result["new_price"], result["status"])
                streak = 0 if result["status"] == "live" else streak + 1
            log_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
            if streak >= MAX_CONSECUTIVE_FAILURES:
                log.error("Stopped: %d listings in a row were not confirmed", streak)
                break
            sleep(1.0)
    return results


def keep_approved(rows: list[dict], preview_path: Path) -> tuple[list[dict], list[str]]:
    """Rows whose SKU and price match an approved preview, and the SKUs left out."""
    approved = {
        row["sku"]: row for row in json.loads(preview_path.read_text(encoding="utf-8"))["plan"]
        if row["action"] in {"lower", "raise"}
    }
    kept, changed = [], []
    for row in rows:
        ok = approved.get(row["sku"])
        same = ok and ok["action"] == row["action"] and abs(ok["new_price"] - row["new_price"]) < 0.005
        if same:
            kept.append(row)
        else:
            changed.append(row["sku"])
    return kept, changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write to eBay (default: preview only)")
    parser.add_argument("--limit", type=int, default=0, help="only the first N rows")
    parser.add_argument("--skus", default="", help="comma-separated SKUs")
    parser.add_argument("--include-raises", action="store_true",
                        help="also re-send price increases (default: cuts only)")
    parser.add_argument("--approved", type=Path, help="only write rows that match this preview JSON")
    parser.add_argument("--workers", type=int, default=1, help="listings written at the same time")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("src.services.repricing_guard").setLevel(logging.WARNING)

    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")
    check = collect_price_drift(DB_PATH)
    skip_reasons, problem = load_skip_reasons()
    if problem:
        log.warning("%s", problem)
    supplier_prices = fetch_supplier_prices([str(row["sku"]) for row in check["drift"]])
    plan = build_plan(check["drift"], skip_reasons, supplier_prices)
    csv_path, _json_path = write_preview(plan, check, PROJECT_ROOT / "reports")
    counts = {name: sum(row["action"] == name for row in plan) for name in ("lower", "raise", "skip")}
    print(f"Published {check['published']}, read live {check['checked']}, "
          f"complete={check['complete']}, differ {len(plan)}: {counts}")
    skipped = Counter(row["note"].split(" ")[0] for row in plan if row["action"] == "skip")
    if skipped:
        print(f"Skipped: {dict(skipped.most_common())}")
    for sale in check["markdown_running"]:
        print(f"Markdown sale running until {sale['end']}: {sale['name']}")
    print(f"Preview: {csv_path}")
    if not args.apply:
        return 0

    if problem:
        print("Refused: cannot tell which SKUs sold recently.")
        return 2
    if check["markdown_running"] and reprice_write_channel() == "inventory":
        print("Refused: eBay would undo these prices when the running markdown sale ends.")
        return 2
    actions = {"lower", "raise"} if args.include_raises else {"lower"}
    rows = [row for row in plan if row["action"] in actions]
    wanted = {sku.strip() for sku in args.skus.split(",") if sku.strip()}
    if wanted:
        rows = [row for row in rows if row["sku"] in wanted]
    if args.approved:
        rows, changed = keep_approved(rows, args.approved)
        print(f"Match the approved preview: {len(rows)}. Left out: {len(changed)} {changed[:20]}")
    if args.limit > 0:
        rows = rows[: args.limit]

    from src.services.ebay_auth import EbayOAuthService

    log_path = csv_path.with_name(csv_path.name.replace("_preview_", "_apply_")).with_suffix(".json")
    results = apply_plan(rows, EbayOAuthService("PRODUCTION"), log_path=log_path,
                         workers=args.workers)
    live = sum(row["status"] == "live" for row in results)
    print(f"Applied {len(results)} of {len(rows)}, confirmed live {live}. Log: {log_path}")
    return 0 if live == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
