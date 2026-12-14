"""READ-ONLY scan for the 2026-12-13 source-spec consistency rules.

Runs ``find_source_spec_consistency_issues`` (bed size mismatch, soft Frame
Material, source Material conflict, raw attribute rows in bullets) over
PUBLISHED / READY / PENDING rows of ebay_collection.db.  The DB is opened
read-only.

With ``--live`` every PUBLISHED hit is re-checked against the live listing
(inventory aspects + offer listingDescription, Trading GetItem fallback) so
the report tells DB-only drift from buyer-visible defects.  Nothing is
written to eBay or to the DB.

Usage:
    python scripts/scan_source_spec_consistency.py [--live] [--out reports/source_spec_scan_20261213]
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.utils.source_spec_consistency import find_source_spec_consistency_issues  # noqa: E402

STATUSES = ("PUBLISHED", "READY", "PENDING")


def _json(value):
    try:
        data = json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _issues(candidate: dict, source_title: str, source_description: str, attributes: dict):
    return find_source_spec_consistency_issues(
        description=str(candidate.get("description") or ""),
        aspects=candidate.get("aspects") if isinstance(candidate.get("aspects"), dict) else {},
        source_title=source_title or "",
        source_description=source_description or "",
        attributes=attributes,
    )


def _load_recheck_module():
    spec = importlib.util.spec_from_file_location("order_source_recheck", ROOT / "scripts" / "order_source_recheck.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=str(ROOT / "ebay_collection.db"))
    parser.add_argument("--out", default=str(ROOT / "reports" / "source_spec_scan_20261213"))
    parser.add_argument("--live", action="store_true", help="re-check PUBLISHED hits against the live listing")
    args = parser.parse_args()

    conn = sqlite3.connect(f"file:{Path(args.db).as_posix()}?mode=ro", uri=True)
    rows = conn.execute(
        f"SELECT sku, status, listing_id, title, description, attributes, optimization FROM collected_products "
        f"WHERE status IN ({','.join('?' * len(STATUSES))})",
        STATUSES,
    ).fetchall()

    ebay = recheck = None
    if args.live:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env", override=True)
        from src.clients.real_ebay_client import create_real_ebay_client

        ebay = create_real_ebay_client("PRODUCTION")
        recheck = _load_recheck_module()

    records = []
    scanned = Counter()
    for sku, status, listing_id, title, description, attributes_json, optimization_json in rows:
        scanned[status] += 1
        attributes = _json(attributes_json)
        opt = _json(optimization_json)
        db_issues = _issues(opt, title, description, attributes)
        if not db_issues:
            continue
        live_codes = None
        if args.live and status == "PUBLISHED":
            live = recheck._fetch_live_content(ebay, sku, listing_id)
            live_codes = (
                "LIVE_FETCH_FAILED"
                if live is None
                else ";".join(i.code for i in _issues(live, title, description, attributes))
            )
        for issue in db_issues:
            records.append(
                {
                    "sku": sku,
                    "status": status,
                    "listing_id": listing_id or "",
                    "code": issue.code,
                    "severity": issue.severity,
                    "message": issue.message,
                    "live_codes": "" if live_codes is None else live_codes,
                }
            )

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    csv_path = out.with_suffix(".csv")
    with csv_path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(records[0].keys()) if records else ["sku"])
        writer.writeheader()
        writer.writerows(records)

    by_code = Counter((r["code"], r["status"]) for r in records)
    skus = {r["sku"] for r in records}
    live_confirmed = Counter(
        r["code"] for r in records if r["status"] == "PUBLISHED" and r["code"] in r["live_codes"].split(";")
    )
    summary = {
        "scanned": dict(scanned),
        "skus_with_issues": len(skus),
        "issues_by_code_status": {f"{c}|{s}": n for (c, s), n in sorted(by_code.items())},
        "live_confirmed_published": dict(live_confirmed) if args.live else None,
        "live_fetch_failed": sum(1 for r in records if r["live_codes"] == "LIVE_FETCH_FAILED") if args.live else None,
        "csv": str(csv_path),
    }
    out.with_suffix(".json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
