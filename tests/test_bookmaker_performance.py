from datetime import timedelta
import json
import math
import unittest
from unittest.mock import patch

from modelfc import bookmaker_performance as b, pl_public_evidence, pl_product_source
from tests import test_pick_strategies as picks, test_published_btts as btts
from tests import test_pl_product as epl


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
            self.assertEqual(sum(band['pending'] for band in r['by_no_vig_edge_pp'].values()), r['picks'])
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
            bands = r['by_no_vig_edge_pp'].values()
            self.assertEqual(sum(band['settled'] for band in bands), r['settled'])
            self.assertAlmostEqual(sum(band['profit_units'] or 0 for band in bands), r['profit_units'])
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

    def test_corner_edge_boundaries_and_settlement(self):
        f = self.fixture(picks.StrategyTests)
        f.publish()
        row = b.pub.read(f.state)['publications'][0]
        cases = [
            (math.nextafter(0, -1), 'LOSS', -1),
            (0, 'PENDING', None),
            (math.nextafter(.05, 0), 'SIMULATION_VOID', None),
            (.05, 'WIN', 1.2),
            (math.nextafter(.10, 0), 'PUSH', 0),
            (.10, 'PENDING', None),
        ]
        rows = [dict(row, result=result, profit_units=units,
                     offer=dict(row['offer'], no_vig_probability_edge=edge))
                for edge, result, units in cases]
        bands = b._group(rows, f.now, {}, f.state)['by_no_vig_edge_pp']
        self.assertEqual([band['picks'] for band in bands.values()], [1, 2, 2, 1])
        self.assertEqual(bands['below_0']['losses'], 1)
        self.assertEqual(bands['0_to_below_5']['voids'], 1)
        self.assertEqual(bands['0_to_below_5']['pending'], 1)
        middle = bands['5_to_below_10']
        self.assertEqual((middle['wins'], middle['pushes'], middle['settled']), (1, 1, 2))
        self.assertEqual((middle['win_rate'], middle['profit_units'], middle['roi']), (1, 1.2, .6))
        pending = bands['10_plus']
        self.assertEqual((pending['pending'], pending['win_rate'], pending['profit_units'], pending['roi']),
                         (1, None, None, None))

    def test_unreported_edge_is_never_counted_as_zero(self):
        from tests.test_corner_trial import pick
        rows = [pick(1), pick(2, no_vig_probability_edge=0)]
        with patch.object(b, '_later', return_value=None):
            bands = b._group(rows, b.CORNER_START, {}, None)['by_no_vig_edge_pp']
        self.assertEqual(bands['unavailable']['picks'], 1)
        self.assertEqual(bands['0_to_below_5']['picks'], 1)
        self.assertIsNone(bands['unavailable']['roi'])
        with self.assertRaises(ValueError):
            b._edge_band(dict(no_vig_probability_edge=float('nan')))

    def test_epl_corner_replay_and_missing_certificate(self):
        f = self.fixture(epl.EPLResultTests)
        identity = f.freeze('TEAM_TOTAL')
        f.time += timedelta(seconds=2)
        f.observe(identity)
        self.assertEqual(f.publish(), 1)
        pending_at = f.time
        pending, = b.read(f.state)['groups']
        self.assertEqual((pending['competition'], pending['later_status']), ('E0', 'UNSUPPORTED'))
        self.assertIsNone(pending['later_pairs'])
        band, = [name for name, stats in pending['by_no_vig_edge_pp'].items() if stats['picks']]
        self.assertEqual(pending['by_no_vig_edge_pp'][band]['pending'], 1)

        f.time = epl.replay.NOW + timedelta(hours=8)
        raw, pin = f.result(identity, home_corners=6)
        pl_product_source.record_result(f.state, identity, raw, result_sha256=pin, enabled=True)
        settled, = b.read(f.state)['groups']
        self.assertEqual(settled['by_no_vig_edge_pp'][band]['settled'], 1)
        with patch.object(b.pub, '_now', return_value=pending_at):
            self.assertEqual(b.read(f.state)['groups'], [pending])
        certificate = next(r for r in pl_public_evidence.records(f.state) if r['kind'] == 'publication')
        (f.state / pl_public_evidence.DIRECTORY / (certificate['record_hash'] + '.json')).unlink()
        missing = b.read(f.state)
        self.assertEqual(missing['groups'], [])
        self.assertIn(['published', 'READ_FAILED'], missing['unavailable'])

    def test_btts_later_same_book_only(self):
        f = self.fixture(btts.PublishedBttsTests)
        f.capture()
        f.publish()
        offer = f.report()['publications'][0]['offer']
        f.capture(retrieved=f.now+timedelta(seconds=10), prices={'draftkings': (2., 2.)}, snapshot='later')
        f.now = b.pub._time(f.forecast.fixture.kickoff_utc)
        report = b.read(f.state)
        group, = report['groups']
        self.assertNotIn('by_no_vig_edge_pp', group)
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

    def test_prospective_boundaries_and_overlap(self):
        start = b.TRIAL_START
        def pick(p, strategy="best_value", market="TEAM_TOTAL", league="E1", seconds=0):
            return dict(strategy=strategy, published_at_utc=(start+timedelta(seconds=seconds)).isoformat(),
                        result="PENDING", profit_units=None,
                        offer=dict(competition=league, provider="synthetic", provider_fixture_id=str(p),
                                   kickoff_utc=(start+timedelta(days=2)).isoformat(), market_type=market,
                                   model_probability=p if market == "BTTS" else p*.9,
                                   decisive_model_probability=p, no_vig_market_probability=.4,
                                   no_vig_probability_edge=p-.4))
        rows = [pick(.4999), pick(.5), pick(.64999), pick(.65), pick(.7, "higher_probability"),
                pick(.61, market="BTTS"), pick(.55, seconds=-1), pick(.56, seconds=1), pick(.59, league="E0")]
        with patch('socket.socket', side_effect=AssertionError):
            groups = b._trial(rows, start, {}, None)
        self.assertEqual([r["picks"] for r in groups], [4,1,2,1,0,1])
        self.assertTrue(all(r["roi"] is None and r["calibration"] is None for r in groups))
        self.assertEqual(groups[2]["strategy"], "best_value_50_to_below_65")
        rows[1].update(result="WIN", profit_units=1.2)
        rows[2].update(result="PUSH", profit_units=0)
        arm = b._trial(rows, start, {}, None)[2]
        self.assertEqual(arm["roi"], .6)
        self.assertEqual(arm["scored"], 1)
        self.assertEqual(arm["calibration"]["model"], .5)
        self.assertEqual(arm["calibration"]["overprediction_pp"], -50)

    def test_forward_reader_and_missing_evidence(self):
        f = self.fixture(picks.StrategyTests)
        f.independent()
        before = f.fx.state_bytes()
        self.assertEqual(b.read(f.state)["prospective_trial"]["status"], "SCHEDULED")
        with patch.object(b, "TRIAL_START", f.now):
            trial = b.read(f.state)["prospective_trial"]
            self.assertEqual(trial["status"], "TRACKING")
            self.assertGreater(trial["groups"][0]["picks"], 0)
        self.assertEqual(before, f.fx.state_bytes())
        with patch.object(b.pub, "read", side_effect=ValueError("secret")):
            trial = b.read(f.state)["prospective_trial"]
        self.assertEqual(trial["status"], "READ_FAILED")
        self.assertEqual(trial["groups"], [])

    def test_price_decomposition_and_calibration(self):
        detail = b._price_diagnostics([(-.06, 3600, 0, -.06), (-.1, 3601, -.02, -.06)])
        self.assertEqual(detail["final_hour"]["mean_fair_change_pp"], 0)
        self.assertEqual(detail["earlier"]["mean_fair_change_pp"], -2)
        self.assertAlmostEqual(detail["all_matched"]["mean_later_proxy"], -.08)
        self.assertAlmostEqual(detail["all_matched"]["mean_entry_proxy"], -.06)
        self.assertIsNone(b._price_diagnostics([])["all_matched"]["mean_fair_change_pp"])
        actual = b._calibration([(.7,.6,1),(.8,.65,0)])
        self.assertEqual(actual["overprediction_pp"],25)
        self.assertEqual(actual["bookmaker"],.625)
