from datetime import timedelta
import json
import math
import unittest
from unittest.mock import patch

from modelfc import bookmaker_performance as b
from tests import test_pick_strategies as picks, test_published_btts as btts


class BookTests(unittest.TestCase):
    def fixture(self, cls):
        case = cls()
        case.setUp()
        self.addCleanup(case.doCleanups)
        return case

    def test_matching_and_deltas(self):
        score = b._scores([(.7, .5, 1), (.3, .5, 0)])
        self.assertAlmostEqual(score['model_brier'], .09)
        self.assertAlmostEqual(score['book_brier'], .25)
        self.assertAlmostEqual(score['brier_improvement'], .16)
        self.assertAlmostEqual(score['log_loss_improvement'], math.log(1.4))
        self.assertIsNone(b._scores([]))

    def test_corners_isolation_and_results(self):
        f = self.fixture(picks.StrategyTests)
        f.publish()
        f.independent()
        report = b.read(f.state)
        self.assertFalse(report['unavailable'])
        self.assertIn('published', [r['strategy'] for r in report['groups']])
        self.assertIn('best_value', [r['strategy'] for r in report['groups']])
        for r in report['groups']:
            self.assertIsNone(r['roi'])
            self.assertIsNone(r['scores'])
        result = f.fx.write_result(away=3)
        f.now = b.pub._time(result['recorded_at_utc']) + timedelta(seconds=1)
        before = f.fx.state_bytes()
        with patch('socket.socket', side_effect=AssertionError):
            report = b.read(f.state)
        self.assertEqual(f.fx.state_bytes(), before)
        self.assertFalse(report['unavailable'])
        self.assertNotIn('prediction_id', json.dumps(report))
        for r in report['groups']:
            self.assertEqual(r['scored'], r['wins']+r['losses'])
            self.assertGreater(r['scored'], 0)
            self.assertAlmostEqual(r['roi'], r['profit_units']/r['settled'])
            self.assertIsNone(r['mean_clv_proxy'])
        with patch.object(b, '_later', side_effect=ValueError('/secret')):
            partial = b.read(f.state)
        self.assertNotIn('/secret', json.dumps(partial))
        for item, original in zip(partial['groups'], report['groups'], strict=True):
            self.assertEqual(item['later_status'], 'READ_FAILED')
            self.assertIsNone(item['later_pairs'])
            self.assertEqual(item['scores'], original['scores'])
            self.assertEqual(item['roi'], original['roi'])
        next((f.state/b.pick_strategies.DIRECTORY).glob('*.json')).write_text('{}')
        report = b.read(f.state)
        self.assertEqual(report['unavailable'], [['strategy','READ_FAILED']])
        self.assertEqual([r['strategy'] for r in report['groups']], ['published'])

    def test_btts_later_same_book_only(self):
        f = self.fixture(btts.PublishedBttsTests)
        f.capture()
        f.publish()
        offer = f.report()['publications'][0]['offer']
        f.capture(retrieved=f.now+timedelta(seconds=10), prices={'draftkings': (2., 2.)}, snapshot='later')
        f.now = b.pub._time(f.forecast.fixture.kickoff_utc)
        report = b.read(f.state)
        group, = report['groups']
        self.assertEqual(group['later_pairs'], 1)
        self.assertAlmostEqual(group['mean_clv_proxy'], (1+b.american_odds_terms(offer['american_odds'])[0])*.5-1)
        f.capture(retrieved=btts.NOW+timedelta(seconds=55), prices={'fanduel': (2., 2.)}, snapshot='other')
        group, = b.read(f.state)['groups']
        self.assertEqual(group['later_pairs'], 0)

    def test_no_picks_and_void_push_accounting(self):
        f = self.fixture(btts.PublishedBttsTests)
        self.assertEqual(b.read(f.state)['groups'], [])
        f.capture()
        f.publish()
        row = f.report()['publications'][0]
        rows = [dict(row, result=r, profit_units=u) for r,u in
                [('PUSH',0),('SIMULATION_VOID',None),('PENDING',None),('LOSS',-1)]]
        group = b._group(rows, f.now, {}, f.state)
        self.assertEqual(group['scored'],1)
        self.assertEqual(group['roi'],-.5)
        self.assertEqual(group['voids'],1)
