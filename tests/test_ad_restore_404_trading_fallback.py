"""ad_restore_audit: Inventory offer 404 must fall back to Trading GetItem.

2026-12-07 AquaRides audit: every unpromoted listing is Trading-listed, so
GET /sell/inventory/v1/offer?sku= returns 404 (errorId 25713). That used to
be state='error' with no Trading fallback, so 24 listings never got an ad.
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "ad_restore_audit_404", ROOT / "scripts" / "ad_restore_audit.py"
)
ara = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ara)

_NS = 'urn:ebay:apis:eBLBaseComponents'


def _get_item_xml(status: str, price: str = '99.50') -> str:
    return (f'<GetItemResponse xmlns="{_NS}"><Item>'
            f'<SellingStatus><ListingStatus>{status}</ListingStatus>'
            f'<CurrentPrice currencyID="USD">{price}</CurrentPrice>'
            f'</SellingStatus></Item></GetItemResponse>')


def _resp(code: int):
    r = MagicMock()
    r.status_code = code
    r.json.return_value = {'errors': [{'errorId': 25713}]}
    return r


class Offer404FallbackTests(unittest.TestCase):
    def _call(self, code, trading=None, listing_id='189063211766'):
        oauth = MagicMock()
        oauth.get_valid_token.return_value = 'tok'
        with patch.object(ara.requests, 'get', return_value=_resp(code)):
            return ara.fetch_live_listing_state(
                oauth, 'W2680P518198', expected_listing_id=listing_id, trading=trading)

    def test_404_with_active_trading_listing_is_live(self):
        trading = MagicMock()
        trading.call.return_value = _get_item_xml('Active')
        state = self._call(404, trading)
        self.assertEqual(state['state'], 'live')
        self.assertEqual(state['live_price'], 99.50)
        self.assertEqual(state['channel'], 'trading_api')

    def test_404_with_ended_trading_listing_is_not_live(self):
        trading = MagicMock()
        trading.call.return_value = _get_item_xml('Completed')
        self.assertEqual(self._call(404, trading)['state'], 'not_live')

    def test_404_without_trading_client_stays_error(self):
        self.assertEqual(self._call(404)['state'], 'error')

    def test_other_http_errors_do_not_fall_back(self):
        trading = MagicMock()
        state = self._call(500, trading)
        self.assertEqual(state['state'], 'error')
        trading.call.assert_not_called()


if __name__ == '__main__':
    unittest.main()
