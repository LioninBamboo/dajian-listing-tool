import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import fix_template_default_contradictions as fixer  # noqa: E402


@pytest.mark.parametrize("html, expected", [
    ("<li>Crafted from fine- wood, this dresser</li>", ["e- w"]),
    ("<p>this 3 drawer dresser is ed to hold everything</p>", ["is ed"]),
    ("<p>a scratch- and heat-resistant top, wall- or floor-mounted, 2- to 3-seat</p>", []),
    ("<p>This is educational and designed to hold 30 lbs</p>", []),
])
def test_supplier_word_gaps(html, expected):
    assert fixer._supplier_word_gaps(html) == expected


def test_identity_moves_use_single_room_and_fix_every_gap():
    for _store, sku, move in fixer.IDENTITY_MOVES:
        room = move.get("set", {}).get("Room")
        # eBay rejects more than one Room value in Dressers/Vanities even though taxonomy says MULTI.
        assert room is None or len(room) == 1, sku
        for gap, fix in move.get("desc_fixes", []):
            assert not fixer._supplier_word_gaps(fix), (sku, fix)
