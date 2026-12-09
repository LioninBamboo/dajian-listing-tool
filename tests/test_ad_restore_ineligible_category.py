"""ad_restore_audit: skip categories eBay rejects for Promoted Listings.

2026-12-07: three main-store listings in category 88433 failed create_ad every
day with HTTP 409 errorId 35052 ("not supported by the Promoted Listing
service for multi-quantity listings").
"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "ad_restore_audit_category", ROOT / "scripts" / "ad_restore_audit.py"
)
ara = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ara)


def _offer(listing_id: str, category_id: str) -> dict:
    return {
        'marketplaceId': 'EBAY_US',
        'status': 'PUBLISHED',
        'listingId': listing_id,
        'categoryId': category_id,
        'pricingSummary': {'price': {'value': '150.00'}},
    }


class IneligibleCategoryTests(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.log_dir = Path(self.tmpdir.name)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_live_state_carries_category_id(self):
        oauth = MagicMock()
        oauth.get_valid_token.return_value = 'tok'
        with patch.object(ara.requests, 'get') as mock_get:
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {'offers': [_offer('L1', '88433')]}
            state = ara.fetch_live_listing_state(oauth, 'SKU-1', expected_listing_id='L1')
        self.assertEqual(state['state'], 'live')
        self.assertEqual(state['category_id'], '88433')

    def test_run_audit_skips_ineligible_category_without_create(self):
        fake_ad_svc = MagicMock()
        fake_ad_svc.fetch_campaigns.return_value = [{'campaignId': 'C1', 'campaignName': 'Test'}]
        fake_ad_svc.fetch_campaign_ads.return_value = []
        fake_ad_svc.create_ad_safe.return_value = {'success': True}

        candidates = [
            {'sku': 'CUSH', 'title': 'Cushion', 'listing_id': 'L1', 'total_cost': 50.0},
            {'sku': 'SOFA', 'title': 'Sofa', 'listing_id': 'L2', 'total_cost': 50.0},
        ]
        offers = {'CUSH': _offer('L1', '88433'), 'SOFA': _offer('L2', '38208')}

        def fake_get(url, **kwargs):
            sku = url.split('sku=')[-1]
            r = MagicMock()
            r.status_code = 200
            r.json.return_value = {'offers': [offers[sku]]}
            return r

        with patch.object(ara, 'LOG_DIR', self.log_dir), \
             patch.object(ara, 'load_published_skus', return_value=candidates), \
             patch.object(ara, '_build_trading_client', return_value=None), \
             patch.object(ara.time, 'sleep'), \
             patch('src.services.ebay_auth.EbayOAuthService') as mock_oauth, \
             patch('src.services.ebay_ad_service.EbayAdService', return_value=fake_ad_svc), \
             patch.object(ara.requests, 'get', side_effect=fake_get):
            mock_oauth.return_value.get_valid_token.return_value = 'tok'
            report = ara.run_audit(apply_changes=True, send_email=False,
                                   target_bid=5.0, safety_margin=0.05)

        self.assertEqual(report['totals']['skip_ineligible_category'], 1)
        self.assertEqual(report['totals']['should_restore'], 1)
        self.assertEqual(report['totals']['restore_failed'], 0)
        called = [c.args[1] for c in fake_ad_svc.create_ad_safe.call_args_list]
        self.assertEqual(called, ['L2'])

    def test_nested_listing_id_matches_without_trading(self):
        # Real Inventory API shape (2026-12-08): id only under offer.listing.
        offer = _offer('', '88433')
        offer.pop('listingId')
        offer['listing'] = {'listingId': 'L1', 'listingStatus': 'ACTIVE'}
        oauth = MagicMock()
        oauth.get_valid_token.return_value = 'tok'
        trading = MagicMock()
        with patch.object(ara.requests, 'get') as mock_get,              patch.object(ara, '_trading_live_state') as mock_trading:
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {'offers': [offer]}
            state = ara.fetch_live_listing_state(oauth, 'SKU-1', expected_listing_id='L1',
                                                 trading=trading)
        mock_trading.assert_not_called()
        self.assertEqual(state['state'], 'live')
        self.assertEqual(state['listing_id'], 'L1')
        self.assertEqual(state['category_id'], '88433')

    def test_trading_fallback_keeps_offer_category(self):
        offer = _offer('', '88433')
        offer.pop('listingId')
        oauth = MagicMock()
        oauth.get_valid_token.return_value = 'tok'
        live = {'state': 'live', 'listing_id': 'L1', 'live_price': 150.0}
        with patch.object(ara.requests, 'get') as mock_get,              patch.object(ara, '_trading_live_state', return_value=live):
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {'offers': [offer]}
            state = ara.fetch_live_listing_state(oauth, 'SKU-1', expected_listing_id='L1',
                                                 trading=MagicMock())
        self.assertEqual(state['category_id'], '88433')


if __name__ == '__main__':
    unittest.main()
