"""SKUs an operator froze out of automatic repricing.

``config/reprice_hold_skus.txt`` has one SKU per line; ``#`` starts a comment.
The regular reprice run, the CRO queue, the sales health auto-fix, the price
resync script and inventory sync all leave a held SKU alone. Inventory sync
still raises the price when the held price would lose money.
"""
from __future__ import annotations

import os
from pathlib import Path

from src.utils.smart_reprice_budget import normalize_sku

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MANUAL_HOLD_FILE_ENV = 'REPRICE_HOLD_FILE'


def manual_hold_path() -> Path:
    override = os.environ.get(MANUAL_HOLD_FILE_ENV)
    return Path(override) if override else PROJECT_ROOT / 'config' / 'reprice_hold_skus.txt'


def load_manual_hold_skus(path: Path | None = None) -> set[str]:
    """Held SKUs. A missing file means no holds."""
    path = path or manual_hold_path()
    try:
        text = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return set()
    held: set[str] = set()
    for line in text.splitlines():
        sku = line.split('#', 1)[0].strip()
        if sku:
            held.add(normalize_sku(sku) or sku)
    return held


def is_manual_price_hold(sku) -> bool:
    text = str(sku or '').strip()
    return bool(text) and (normalize_sku(text) or text) in load_manual_hold_skus()
