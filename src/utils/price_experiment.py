"""Per-SKU price-experiment pins.

A price experiment lists a SKU below the usual 10% net-margin floor on
purpose, for a fixed window. While a pin is active:

- inventory sync does not raise the price back to the floor (``below_floor``);
- inventory sync does not reprice on a material GIGA cost drop; a material
  cost increase still reprices as usual, so loss protection stays;
- batch_smart_reprice skips the SKU entirely.

Pins live in ``config/price_experiment_pins.json`` (local operator state)::

    {"pins": [{"sku": "W5230P450590", "until": "2027-01-17",
               "price": 148.99, "reason": "cro price test 2026-12-20"}]}

``until`` is inclusive. An expired or malformed pin is ignored, so the floor
rules come back on their own when the window ends.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PINS_PATH = PROJECT_ROOT / "config" / "price_experiment_pins.json"


def _as_date(value: Any) -> Optional[date]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def load_price_experiment_pins(path: Optional[Path] = None) -> list[dict[str, Any]]:
    pins_path = Path(path) if path is not None else DEFAULT_PINS_PATH
    if not pins_path.is_file():
        return []
    try:
        payload = json.loads(pins_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    rows = payload.get("pins") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return []
    pins: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        sku = str(row.get("sku") or "").strip()
        until = _as_date(row.get("until"))
        if not sku or until is None:
            continue
        pins.append({"sku": sku, "until": until, "reason": str(row.get("reason") or "").strip()})
    return pins


def active_price_experiment_skus(
    *, now: Optional[datetime] = None, path: Optional[Path] = None
) -> set[str]:
    today = (now if isinstance(now, datetime) else datetime.now()).date()
    return {p["sku"] for p in load_price_experiment_pins(path) if today <= p["until"]}


def is_price_experiment_pinned(
    sku: str, *, now: Optional[datetime] = None, path: Optional[Path] = None
) -> bool:
    wanted = str(sku or "").strip()
    return bool(wanted) and wanted in active_price_experiment_skus(now=now, path=path)
