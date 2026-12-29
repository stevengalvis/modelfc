from datetime import datetime, timedelta, timezone
import unittest
from modelfc import quote_freshness as policy


class FreshnessTests(unittest.TestCase):
    def test_clock_boundaries(self):
        at = datetime(2026, 12, 29, 18, tzinfo=timezone.utc)
        for seconds, valid in ((-1, False), (0, True), (300, True), (300.000001, False)):
            self.assertEqual(policy.fresh(at, at + timedelta(seconds=seconds)), valid)
        self.assertTrue(policy.valid_change(at-timedelta(days=1), at))
        self.assertFalse(policy.valid_change(at+timedelta(microseconds=1), at))

    def test_publication_at_expiry_is_closed(self):
        from unittest.mock import patch
        from modelfc import pl_product_source as product
        at = datetime(2026, 12, 29, 18, tzinfo=timezone.utc)
        record = dict(offer=dict(retrieved_at_utc=at.isoformat()), epl_evidence=dict(observation_id='a'))
        with patch.object(product, '_get', return_value={}), patch.object(product, '_offers', return_value=[]):
            with self.assertRaisesRegex(ValueError, 'EPL_PUBLICATION_WINDOW_CLOSED'):
                product.publication_window(None, record, at + timedelta(seconds=300))
            product._offers.assert_not_called()
