"""Count eBay Trading API calls per caller.

All stores share one eBay application, whose Trading quota is 5,000 calls a
day across every call name. On 2026-12-08 GetItem alone reached 6,670 and
every Trading call failed until the midnight (Pacific) reset, with nothing in
the logs saying who spent it. Each Trading request records one JSON line in
``logs/trading_calls/YYYYMMDD.jsonl``; ``scripts/trading_call_report.py``
sums them.

Recording never raises: a failure here must not break the API call.
"""
from __future__ import annotations

import json
import os
import sys
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
METER_DIR = ROOT / "logs" / "trading_calls"

# Frames in these files are plumbing; the caller is the first frame outside them.
_PLUMBING = (
    os.sep + "trading_call_meter.py",
    os.sep + "ebay_trading_client.py",
    os.sep + "real_ebay_client.py",
)


def _store() -> str:
    return ROOT.name


def _task() -> str:
    """Process entry point, e.g. ``daily_tasks.py`` or ``ad_restore_audit.py``."""
    argv0 = sys.argv[0] if sys.argv and sys.argv[0] else "python"
    name = os.path.basename(argv0)
    if name in ("-m", "-c", "") and len(sys.argv) > 1:
        name = sys.argv[1]
    return name


def _caller() -> str:
    """``module.py:function`` of the first frame outside the Trading plumbing."""
    for frame in reversed(traceback.extract_stack(limit=25)[:-1]):
        filename = frame.filename or ""
        if filename.endswith(_PLUMBING):
            continue
        return f"{os.path.basename(filename)}:{frame.name}"
    return "?"


def record_trading_call(call_name: str, *, caller: str | None = None) -> None:
    """Append one line for a Trading API request about to be sent."""
    try:
        now = datetime.now()
        METER_DIR.mkdir(parents=True, exist_ok=True)
        line = json.dumps({
            "ts": now.isoformat(timespec="seconds"),
            "call": str(call_name),
            "store": _store(),
            "task": _task(),
            "caller": caller or _caller(),
            "pid": os.getpid(),
        }, ensure_ascii=False)
        with open(METER_DIR / f"{now:%Y%m%d}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass
