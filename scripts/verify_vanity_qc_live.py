"""Read-only check of live listings revised by backfill_vanity_qc_fixes.py.

Compares each SKU in a backup folder with its current live state: the listing
must be the same ACTIVE listing, price / quantity / title unchanged, aspects
changed only where the run log says, and no QC violation left.

  python scripts/verify_vanity_qc_live.py logs/repair_backups/vanity_qc_<ts>
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

for _n in ("stdout", "stderr"):
    _s = getattr(sys, _n)
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from scripts.backfill_vanity_qc_fixes import _source_of  # noqa: E402
from scripts.dryrun_vanity_qc_backfill import _claims  # noqa: E402
from src.utils.claim_diff_engine import build_source_constraints  # noqa: E402
from src.utils.dimension_helpers import validate_optional_item_depth_aspect  # noqa: E402


def status_transition(before, now, listing_id, qty, *, checker=None) -> tuple[list, list]:
    """(issues, notes) for an offer listingStatus change across the backfill.

    ACTIVE -> OUT_OF_STOCK is only an issue when the buyer view does not
    confirm the listing is still purchasable (the Sell flag can be stale).
    """
    issues, notes = [], []
    if before == "ACTIVE" and now != "ACTIVE":
        if now == "OUT_OF_STOCK":
            if checker is None:
                from src.services.buyer_purchasability import is_buyer_purchasable as checker
            r = checker(str(listing_id or ""))
            if r.purchasable is True:
                notes.append(f"status ACTIVE -> OUT_OF_STOCK but {r.source} says purchasable "
                             f"({r.status}, qty {r.quantity})")
                return issues, notes
        issues.append(f"status ACTIVE -> {now}")
    elif before != now:
        # e.g. stale OUT_OF_STOCK with quantity > 0 refreshed by publish.
        notes.append(f"status {before} -> {now} (qty {qty})")
    return issues, notes


def main(backup_dir: str) -> int:
    from src.clients.real_ebay_client import create_real_ebay_client
    from src.services.live_listing_writes import _fetch_live_listing_context

    ebay = create_real_ebay_client(os.getenv("EBAY_ENVIRONMENT", "PRODUCTION"))
    conn = sqlite3.connect(f"file:{(ROOT / 'ebay_collection.db').as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    bad = 0
    files = sorted(Path(backup_dir).glob("*.live.json"))
    for f in files:
        sku = f.name[: -len(".live.json")]
        old = json.loads(f.read_text(encoding="utf-8"))
        o_inv, o_off = old["inventory"], old["offer"]
        inv, off = _fetch_live_listing_context(ebay, sku)
        issues = []
        lid = lambda o: (o.get("listing") or {}).get("listingId")
        if lid(off) != lid(o_off):
            issues.append(f"listing {lid(o_off)} -> {lid(off)}")
        before_status = (o_off.get("listing") or {}).get("listingStatus")
        now_status = (off.get("listing") or {}).get("listingStatus")
        s_issues, notes = status_transition(before_status, now_status, lid(off), off.get("availableQuantity"))
        issues.extend(s_issues)
        for key in ("pricingSummary", "availableQuantity", "categoryId"):
            if json.dumps(o_off.get(key), sort_keys=True) != json.dumps(off.get(key), sort_keys=True):
                issues.append(f"{key} changed")
        op, np_ = o_inv.get("product") or {}, inv.get("product") or {}
        if op.get("title") != np_.get("title"):
            issues.append("title changed")
        oa, na = op.get("aspects") or {}, np_.get("aspects") or {}
        changed = sorted(k for k in set(oa) | set(na) if oa.get(k) != na.get(k))
        row = conn.execute("select * from collected_products where sku=?", (sku,)).fetchone()
        src = _source_of(row)
        cons = build_source_constraints(attrs=src["attributes"], specs=src["specs"],
                                        source_description=src["source_description"], source_title=src["source_title"])
        viol = [v.claim_text for v in _claims(np_.get("title", ""), off.get("listingDescription") or np_.get("description") or "", na, cons)]
        depth = validate_optional_item_depth_aspect(na, **{k: src[k] for k in ("attributes", "specs", "source_title", "source_description")})
        if set(changed) - {"Item Depth"}:
            issues.append(f"unexpected aspect changes {sorted(set(changed) - {'Item Depth'})}")
        if viol:
            issues.append(f"violations {viol}")
        if depth:
            issues.append(f"depth {depth[0]}")
        bad += bool(issues)
        verdict = "OK" if not issues else issues
        print(f"{sku} {lid(off)} Item Depth {oa.get('Item Depth')} -> {na.get('Item Depth')}: {verdict}"
              + (f"  [note: {'; '.join(notes)}]" if notes else ""))
    print(f"\nchecked {len(files)}, problems {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
