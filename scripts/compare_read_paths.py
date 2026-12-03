"""Shadow-compare Trading reads vs REST reads (Trading sunset P1). READ-ONLY.

Run from a store instance root (its .env / ebay_tokens.db are used):

    cd ../GrovePop_Listing_Tool
    python ../Dajian_Listing_Tool/scripts/compare_read_paths.py --sample 60 --out cmp.json

Checks
1. Active listing set: GetMyeBaySelling ActiveList vs Sell Feed report.
2. Status snapshot: GetItem vs Inventory getOffers, for a sample of live
   listings plus recently ended (DELISTED) DB rows.
3. Orders: GetOrders vs Fulfillment getOrders over --hours-back.

Exit code 0 = no unexplained diffs, 1 = diffs found, 2 = a fetch failed.
The REST module is loaded by file path from this repo, so the instance's own
``src`` package (and therefore its OAuth tokens) is what gets imported.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import random
import sqlite3
import sys
from pathlib import Path

HERE_REPO = Path(__file__).resolve().parent.parent


def _load_rest_module():
    path = HERE_REPO / "src" / "services" / "live_listing_reads.py"
    spec = importlib.util.spec_from_file_location("live_listing_reads_p1", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _snapshot_diff(t: dict | None, r: dict | None) -> list[str]:
    """Fields that disagree. Known-equivalent cases are not reported."""
    if t is None or r is None:
        return ["fetch_failed"]
    ts, rs = str(t.get("listing_status") or ""), str(r.get("listing_status") or "")
    diffs = []
    if ts.lower() in {"completed", "ended"} and rs.lower() in {"completed", "ended"}:
        pass  # Inventory cannot tell Completed from Ended; callers treat both as ended
    elif ts.lower() in {"completed", "ended"} and rs == "NOT_FOUND":
        # Old ended listing whose offer was deleted / republished under a new
        # listingId. Callers fail closed on NOT_FOUND, so this is safe.
        diffs.append("known:ended_offer_gone")
    elif ts != rs:
        diffs.append(f"status {ts}→{rs}")
    if ts.lower() == "active" and rs.lower() == "active":
        for k in ("available", "quantity_sold", "category_id"):
            if str(t.get(k)) != str(r.get(k)):
                diffs.append(f"{k} {t.get(k)}→{r.get(k)}")
    return diffs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=50)
    ap.add_argument("--ended-sample", type=int, default=15)
    ap.add_argument("--hours-back", type=float, default=72)
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    root = Path.cwd()
    sys.path.insert(0, str(root))
    from dotenv import load_dotenv
    load_dotenv(root / ".env")
    from src.services.listing_status_sync import fetch_all_active_listings as trading_active, _get_trading_client
    from src.utils.sold_through_relist import parse_trading_item_xml, trading_site_id

    rest = _load_rest_module()
    reader = rest.default_reader()
    trading = _get_trading_client()
    site = trading_site_id()
    report: dict = {"instance": root.name}
    rc = 0

    # 1. active set
    t_list, t_total, t_ok = trading_active(trading, max_pages=50)
    r_list, r_total, r_ok = rest.fetch_all_active_listings(reader)
    t_map = {l.item_id: l.sku for l in t_list}
    r_map = {l.item_id: l.sku for l in r_list}
    report["active"] = {
        "trading": len(t_map), "trading_complete": t_ok, "rest": len(r_map), "rest_complete": r_ok,
        "only_trading": sorted(set(t_map) - set(r_map))[:50],
        "only_rest": sorted(set(r_map) - set(t_map))[:50],
        "sku_mismatch": [i for i in set(t_map) & set(r_map) if t_map[i] != r_map[i]][:50],
    }
    if not (t_ok and r_ok):
        rc = 2
    elif report["active"]["only_trading"] or report["active"]["only_rest"] or report["active"]["sku_mismatch"]:
        rc = max(rc, 1)

    # 2. snapshots
    rng = random.Random(42)
    live = rng.sample(sorted(t_map.items()), min(args.sample, len(t_map)))
    ended = []
    try:
        con = sqlite3.connect(root / "ebay_collection.db")
        ended = con.execute(
            "SELECT listing_id, sku FROM collected_products WHERE status='DELISTED' "
            "AND listing_id GLOB '[0-9]*' ORDER BY rowid DESC LIMIT ?", (args.ended_sample,)).fetchall()
    except Exception as exc:
        report["ended_query_error"] = str(exc)
    snaps = []
    for item_id, sku in list(live) + [(str(a), str(b)) for a, b in ended]:
        try:
            t = parse_trading_item_xml(trading.call(
                "GetItem", f"<ItemID>{item_id}</ItemID><DetailLevel>ReturnAll</DetailLevel>", site_id=site))
        except Exception:
            t = None
        r = rest.get_listing_snapshot(item_id, sku, reader)
        d = _snapshot_diff(t, r)
        if d:
            snaps.append({"item_id": item_id, "sku": sku, "diffs": d,
                          "trading_status": (t or {}).get("listing_status"),
                          "rest_status": (r or {}).get("listing_status")})
    known = [s for s in snaps if all(d.startswith("known:") for d in s["diffs"])]
    real = [s for s in snaps if s not in known]
    report["snapshot"] = {"checked": len(live) + len(ended), "diff_count": len(real),
                          "known_count": len(known), "diffs": real[:80], "known": known[:20]}
    if real:
        rc = max(rc, 1)

    # 3. orders
    try:
        sys.path.insert(0, str(root / "scripts"))
        from order_source_recheck import fetch_recent_orders as trading_orders
        t_rows = trading_orders(trading, args.hours_back)
        r_rows = rest.fetch_recent_orders(args.hours_back, reader)
        tk = {(x["order_id"], x["sku"]) for x in t_rows}
        rk = {(x["order_id"], x["sku"]) for x in r_rows}
        report["orders"] = {"trading": len(tk), "rest": len(rk),
                            "only_trading": sorted(tk - rk)[:30], "only_rest": sorted(rk - tk)[:30]}
        if tk != rk:
            rc = max(rc, 1)
    except Exception as exc:
        report["orders"] = {"error": str(exc)}
        rc = 2

    report["exit_code"] = rc
    text = json.dumps(report, indent=1, ensure_ascii=False, default=str)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    return rc


if __name__ == "__main__":
    sys.exit(main())
