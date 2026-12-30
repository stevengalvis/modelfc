from datetime import timedelta
import json
import unittest
from unittest.mock import patch

from modelfc import model_performance as quality
from modelfc.acquisition_storage import encoded, fingerprint
from tests import test_pl_corner_research_runner as pilot, test_research_outcomes as e1
from tests.test_pl_calendar import NOW


class PerformanceTests(unittest.TestCase):
    def fixture(self, cls):
        fx = cls()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        return fx

    @patch.object(quality, 'datetime')
    def test_projection_and_settlement(self, clock):
        clock.now.return_value = NOW + timedelta(hours=9)
        f = self.fixture(pilot.ResearchRunnerTests)
        f.run_capture()
        raw = quality.project_epl(f.registry, f.authority())
        now = clock.now.return_value
        group, = quality._epl(raw, now)
        self.assertEqual(group['unique_fixtures'],8)
        self.assertEqual(group['settled_fixtures'],0)
        self.assertIsNone(group['team_corner_mae'])
        f.append(f.result())
        raw = quality.project_epl(f.registry, f.authority())
        group, = quality._epl(raw, clock.now.return_value)
        self.assertEqual(group['settled_fixtures'],1)
        self.assertEqual(group['team_count_sample_count'],2)
        self.assertEqual(group['probability_scores']['sample_count'],8)
        self.assertNotIn('fixture_id',json.dumps(group))
        data = json.loads(raw)['data']
        data['rows'].append(data['rows'][0])
        with self.assertRaises(ValueError):
            quality._epl(encoded(dict(data=data,sha256=fingerprint(encoded(data)))), clock.now.return_value)

    def test_separate_ledger_groups(self):
        f = self.fixture(e1.ResearchOutcomeTests)
        self.assertEqual(f.csv_cli()[0],0)
        before = f.snapshot()
        with patch.object(quality,'_projection',side_effect=FileNotFoundError) as projection, patch('socket.socket',side_effect=AssertionError):
            output = quality.read(f.state)
        projection.assert_not_called()
        self.assertEqual(before,f.snapshot())
        self.assertEqual([g['market'] for g in output['groups']],['CORNER','BTTS'])
        self.assertEqual(output['groups'][1]['probability_scores']['sample_count'],1)
        self.assertEqual(output['unavailable'],[['E0','CORNER','NOT_PROJECTED'],
                                                ['SP1','CORNER','NOT_PROJECTED'],
                                                ['I1','CORNER','NOT_PROJECTED']])
        self.assertNotIn('forecast_id', json.dumps(output))

    def test_cutoff_separation_and_score(self):
        row = dict(id='23', kickoff=NOW.isoformat(), probabilities=[.5]*8, next_day=True,
                   expected=[4,6], actual=[5,4])
        data = dict(version=quality.VERSION, generated_at=(NOW+timedelta(hours=3)).isoformat(),
                    rows=[row, dict(row,id='24',next_day=False,actual=None)])
        raw = encoded(dict(data=data,sha256=fingerprint(encoded(data))))
        groups = quality._epl(raw,NOW+timedelta(hours=4))
        self.assertEqual(len(groups),2)
        self.assertIsNone(groups[0]['probability_scores']['brier_score'])
        self.assertEqual(groups[1]['probability_scores']['brier_score'],.25)
        self.assertEqual(groups[1]['team_corner_mae'],1.5)
        with self.assertRaises(ValueError):
            quality._epl(raw.replace(b'"23"',b'"25"'),NOW+timedelta(hours=4))
