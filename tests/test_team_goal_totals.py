"""Offline synthetic team totals and pinned regulation settlement."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError, asdict, replace
import io
from datetime import timedelta
import json
import math
import sys
import unittest
from unittest.mock import patch

from modelfc import goal_totals as goals
from modelfc import team_goal_totals as teams
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.offline_forecasts import prepare_forecast
from tests.test_goal_totals import fixture, frozen, history
from tests.test_shared_odds import known, sources
from tests.oddspapi_inventory_fixtures import NOW


def pin(result):
    return fingerprint(encoded(goals._wire(asdict(result))))


def observation(f, home=3, away=1):
    kickoff = f.fixture.kickoff
    return goals.GoalObservation(f.fixture, home, away, kickoff + timedelta(hours=2),
                                 kickoff + timedelta(hours=3), 'd' * 64)


def settle(f, selected, result, **changes):
    options = {'team_forecast_id': selected.record_id, 'result_sha256': pin(result),
               'as_of': result.retrieved_at}
    options.update(changes)
    return teams.settle(f, selected, result, **options)


class TeamGoalTotalsTests(unittest.TestCase):
    def setUp(self):
        self.frozen = frozen()
        self.result = observation(self.frozen)

    def test_selected_rate_and_orientation_use_existing_poisson(self):
        self.assertNotEqual(self.frozen.home_rate, self.frozen.away_rate)
        for side, rate, name in (('HOME', self.frozen.home_rate, 'Home'),
                                 ('AWAY', self.frozen.away_rate, 'Away')):
            for selection in ('OVER', 'UNDER'):
                with self.subTest(side=side, selection=selection):
                    value = teams.forecast(self.frozen, team_side=side, line=1.5,
                                           selection=selection)
                    self.assertEqual((value.over_probability, value.under_probability),
                                     goals.probabilities(rate, 0, 1.5))
                    self.assertEqual(value.team, name)
                    self.assertEqual(value.forecast_id, self.frozen.record_id)
                    self.assertEqual(value.fixture, self.frozen.fixture)
                    self.assertEqual(value.model_version, self.frozen.version)
                    self.assertEqual(value.implementation_sha256, self.frozen.implementation_sha256)
                    self.assertEqual((value.state, value.qualified, value.live),
                                     ('RESEARCH_ONLY', False, False))
        self.assertNotEqual(teams.forecast(self.frozen, team_side='HOME', line=1.5, selection='OVER').over_probability,
                            teams.forecast(self.frozen, team_side='AWAY', line=1.5, selection='OVER').over_probability)

    def test_stable_tails_and_no_refit_or_future_input(self):
        zero_rows = tuple(replace(row, home_goals=0, away_goals=0) for row in history())
        f = goals.freeze(fixture(), zero_rows, frozen_at=NOW-timedelta(minutes=1), cutoff=NOW.date())
        with patch.object(goals, 'freeze', side_effect=AssertionError('refit')), \
             patch('socket.socket', side_effect=AssertionError('network')):
            tiny = teams.forecast(f, team_side='HOME', line=.5, selection='OVER')
            self.assertAlmostEqual(tiny.over_probability / -math.expm1(-f.home_rate), 1, places=12)
            tail = teams.forecast(self.frozen, team_side='AWAY', line=30.5, selection='OVER')
            self.assertGreater(tail.over_probability, 0)
            self.assertEqual(tail.over_probability + tail.under_probability, 1)
            extreme = teams.forecast(self.frozen, team_side='AWAY', line=1e12+.5, selection='UNDER')
            self.assertEqual((extreme.over_probability, extreme.under_probability), (0, 1))
        self.assertEqual(tiny, teams.forecast(f, team_side='HOME', line=.5, selection='OVER'))

    def test_invalid_selection_and_line_are_rejected(self):
        for side in ('home', 'TEAM1', '', None, [], True):
            with self.subTest(side=side), self.assertRaises(ValueError):
                teams.forecast(self.frozen, team_side=side, line=1.5, selection='OVER')
        for selection in ('over', 'PUSH', '', None, [], True):
            with self.subTest(selection=selection), self.assertRaises(ValueError):
                teams.forecast(self.frozen, team_side='HOME', line=1.5, selection=selection)
        for line in (True, -0.5, 0, 1, 1.25, 1.75, float('inf'), float('nan'), '1.5'):
            with self.subTest(line=line), self.assertRaises(ValueError):
                teams.forecast(self.frozen, team_side='HOME', line=line, selection='OVER')
        with self.assertRaises(ValueError):
            teams.forecast(None, team_side='HOME', line=.5, selection='OVER')

    def test_settlement_uses_only_selected_team_and_half_goal_boundaries(self):
        cases = [
            ('HOME', 0, 9, .5, 'OVER', 'LOSS'),
            ('HOME', 0, 9, .5, 'UNDER', 'WIN'),
            ('HOME', 1, 9, .5, 'OVER', 'WIN'),
            ('HOME', 1, 9, 1.5, 'OVER', 'LOSS'),
            ('HOME', 2, 0, 1.5, 'OVER', 'WIN'),
            ('AWAY', 9, 0, .5, 'UNDER', 'WIN'),
            ('AWAY', 9, 1, .5, 'UNDER', 'LOSS'),
            ('AWAY', 0, 1, 1.5, 'UNDER', 'WIN'),
            ('AWAY', 0, 2, 1.5, 'UNDER', 'LOSS'),
            ('AWAY', 0, 0, .5, 'OVER', 'LOSS'),
        ]
        for side, home, away, line, selection, outcome in cases:
            with self.subTest(side=side, home=home, away=away, selection=selection):
                selected = teams.forecast(self.frozen, team_side=side, line=line, selection=selection)
                result = observation(self.frozen, home, away)
                record = json.loads(settle(self.frozen, selected, result))
                self.assertEqual(record['outcome'], outcome)
                self.assertEqual(record['team_goals'], home if side == 'HOME' else away)
                self.assertEqual(record['line'], line)
                self.assertEqual(record['selection'], selection)
                self.assertEqual(record['team_side'], side)

    def test_record_is_deterministic_immutable_and_has_provenance(self):
        selected = teams.forecast(self.frozen, team_side='HOME', line=2.5, selection='OVER')
        raw = settle(self.frozen, selected, self.result)
        self.assertIsInstance(raw, bytes)
        self.assertEqual(raw, settle(self.frozen, selected, self.result))
        record = json.loads(raw)
        self.assertEqual(record['forecast_id'], self.frozen.record_id)
        self.assertEqual(record['team_forecast_id'], selected.record_id)
        self.assertEqual(record['model_version'], self.frozen.version)
        self.assertEqual(record['implementation_sha256'], self.frozen.implementation_sha256)
        self.assertEqual(record['competition'], self.frozen.fixture.competition)
        self.assertEqual(record['fixture'], goals._wire(asdict(self.frozen.fixture)))
        self.assertEqual(record['team'], 'Home')
        self.assertEqual(record['result'], goals._wire(asdict(self.result)))
        self.assertEqual(record['result_sha256'], pin(self.result))
        self.assertEqual((record['period'], record['state'], record['qualified'], record['live']),
                         ('REGULATION', 'RESEARCH_ONLY', False, False))
        self.assertFalse({'odds', 'prices', 'priced_return', 'recommendation'} & record.keys())
        with self.assertRaises(FrozenInstanceError):
            selected.team = 'Away'

    def test_identity_and_selection_pins_reject_mismatches(self):
        selected = teams.forecast(self.frozen, team_side='HOME', line=1.5, selection='OVER')
        fixture0 = self.frozen.fixture
        mismatches = (
            replace(fixture0, competition='E0'), replace(fixture0, provider='other'),
            replace(fixture0, fixture_id='other'), replace(fixture0, kickoff=fixture0.kickoff+timedelta(minutes=1)),
            replace(fixture0, home=fixture0.away, away=fixture0.home),
            replace(fixture0, timezone='UTC'),
        )
        for value in mismatches:
            with self.subTest(fixture=value), self.assertRaisesRegex(ValueError, 'IDENTITY'):
                settle(self.frozen, selected, replace(self.result, fixture=value))
        other_frozen = frozen('E0')
        with self.assertRaisesRegex(ValueError, 'FORECAST'):
            settle(other_frozen, selected, observation(other_frozen))
        for change in ({'team': 'Away'}, {'team_side': 'AWAY'}, {'line': 2.5},
                       {'selection': 'UNDER'}, {'forecast_id': 'a'*64},
                       {'model_version': 'other'}, {'implementation_sha256': 'a'*64},
                       {'over_probability': 0.1}, {'qualified': True}, {'live': True}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'FORECAST'):
                settle(self.frozen, replace(selected, **change), self.result,
                       team_forecast_id=selected.record_id)
        alternate = teams.forecast(self.frozen, team_side='AWAY', line=1.5, selection='OVER')
        with self.assertRaisesRegex(ValueError, 'FORECAST'):
            settle(self.frozen, alternate, self.result, team_forecast_id=selected.record_id)

    def test_invalid_untrusted_or_not_yet_known_result_rejected(self):
        selected = teams.forecast(self.frozen, team_side='HOME', line=.5, selection='UNDER')
        for value in (None, {}, 'result'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'RESULT'):
                teams.settle(self.frozen, selected, value, team_forecast_id=selected.record_id,
                             result_sha256='a'*64, as_of=self.result.retrieved_at)
        with self.assertRaisesRegex(ValueError, 'PIN'):
            settle(self.frozen, selected, self.result, result_sha256='a'*64)
        with self.assertRaises(ValueError):
            settle(self.frozen, selected, self.result, result_sha256='not-a-hash')
        with self.assertRaisesRegex(ValueError, 'NOT_YET_KNOWN'):
            settle(self.frozen, selected, self.result, as_of=self.result.retrieved_at-timedelta(microseconds=1))
        for field, value in (('home_goals', None), ('away_goals', -1), ('period', 'EXTRA_TIME'),
                             ('status', 'AET'), ('completed_at', self.frozen.fixture.kickoff),
                             ('retrieved_at', self.result.completed_at-timedelta(seconds=1)),
                             ('source_sha256', 'untrusted')):
            corrupt = observation(self.frozen)
            object.__setattr__(corrupt, field, value)
            with self.subTest(field=field), self.assertRaises(ValueError):
                settle(self.frozen, selected, corrupt)


class TeamGoalResearchCommandTests(unittest.TestCase):
    def setUp(self):
        self.old = prepare_forecast(known(), sources(), frozen_at=NOW-timedelta(seconds=1),
                                    cutoff=NOW.date()).btts
        self.raw = self.old.model_dump_json().encode('utf-8')

    def invoke(self, raw, *, sha=None, line='1.5'):
        cli = ['--forecast-sha256', sha if sha is not None else fingerprint(raw),
               '--team-side', 'AWAY', '--line', line, '--selection', 'UNDER']
        stdout, stderr = io.StringIO(), io.StringIO()
        with io.TextIOWrapper(io.BytesIO(raw), encoding='utf-8') as stream, \
             patch.object(sys, 'stdin', stream), redirect_stdout(stdout), redirect_stderr(stderr), \
             patch.object(goals, 'freeze', side_effect=AssertionError('refit')), \
             patch('socket.socket', side_effect=AssertionError('network')):
            code = teams.main(cli)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_reviewed_btts_to_exact_team_forecast(self):
        code, stdout, stderr = self.invoke(self.raw)
        self.assertEqual((code, stderr), (0, ''))
        output = json.loads(stdout)
        f = goals.from_btts(self.old)
        expected = teams.forecast(f, team_side='AWAY', line=1.5, selection='UNDER')
        self.assertEqual(output['source_btts_sha256'], fingerprint(self.raw))
        self.assertEqual(output['team_forecast_id'], expected.record_id)
        self.assertEqual(output['selected'], goals._wire(asdict(expected)))
        self.assertEqual(output['frozen_at_utc'], f.frozen_at.isoformat())
        self.assertEqual((output['state'], output['qualified'], output['live']),
                         ('RESEARCH_ONLY', False, False))
        self.assertEqual(self.invoke(self.raw), (code, stdout, stderr))

    def test_reject_unpinned_malformed_oversized_and_bad_line(self):
        cases = ((self.raw, {'sha': 'a'*64}), (b'{}', {}),
                 (b'x' * (teams.MAX_FORECAST_BYTES + 1), {}),
                 (self.raw, {'line': '1'}), (self.raw, {'line': 'nan'}))
        for raw, options in cases:
            with self.subTest(options=options, size=len(raw)):
                code, stdout, stderr = self.invoke(raw, **options)
                self.assertEqual((code, stdout), (1, ''))
                self.assertEqual(json.loads(stderr)['reason'], 'INVALID_RESEARCH_INPUT')


if __name__ == '__main__':
    unittest.main()
