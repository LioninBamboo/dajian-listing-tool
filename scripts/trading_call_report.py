"""Sum the Trading API call log written by src/utils/trading_call_meter.py.

All stores share one eBay app whose Trading quota is 5,000 calls a day, reset
at midnight Pacific. Pass each store's root to see the shared total:

  python scripts/trading_call_report.py
  python scripts/trading_call_report.py --date 20261209 --root ..\\GrovePop_Listing_Tool --root ..\\AutoParts_Listing_Tool
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DAILY_LIMIT = 5000


def load_calls(roots, date: str) -> list[dict]:
    rows = []
    for root in roots:
        path = Path(root) / "logs" / "trading_calls" / f"{date}.jsonl"
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def summarize(rows: list[dict], top: int = 15) -> dict:
    return {
        "total": len(rows),
        "limit": DAILY_LIMIT,
        "by_call": Counter(r.get("call", "?") for r in rows).most_common(top),
        "by_store": Counter(r.get("store", "?") for r in rows).most_common(),
        "by_task": Counter(f"{r.get('store', '?')} {r.get('task', '?')}" for r in rows).most_common(top),
        "by_caller": Counter(
            f"{r.get('call', '?')} {r.get('task', '?')} {r.get('caller', '?')}" for r in rows
        ).most_common(top),
    }


def render(summary: dict) -> str:
    out = [f"Trading calls: {summary['total']} / {summary['limit']} daily limit"]
    for key, title in (("by_store", "by store"), ("by_call", "by call"),
                       ("by_task", "by task"), ("by_caller", "by call + task + caller")):
        out.append(f"\n{title}:")
        out.extend(f"  {n:6d}  {name}" for name, n in summary[key])
    return "\n".join(out)


def main(argv=None) -> int:
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default=datetime.now().strftime("%Y%m%d"))
    parser.add_argument("--root", action="append", default=[],
                        help="extra store root (this repo is always included)")
    parser.add_argument("--top", type=int, default=15)
    args = parser.parse_args(argv)
    roots = [ROOT, *[Path(r).resolve() for r in args.root]]
    print(render(summarize(load_calls(roots, args.date), top=args.top)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
