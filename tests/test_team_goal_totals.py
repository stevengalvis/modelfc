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
from modelfc.five_league_readiness import SavedQuotes
from modelfc.offline_forecasts import prepare_forecast
from tests.test_goal_totals import fixture, frozen, history
from tests.test_oddspapi_saved_response import saved_fixture
from tests.test_shared_odds import known, sources
from tests.oddspapi_inventory_fixtures import NOW, market, metadata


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


def quote_inputs(f, selected):
    row = saved_fixture()
    row['fixtureId'] = 'quote'
    row['startTime'] = f.fixture.kickoff.isoformat()
    mid = 7 if selected.team_side == 'HOME' else 8
    m = market(mid)
    for index, outcome in enumerate(m['outcomes'].values()):
        outcome['players']['0']['priceAmerican'] = '-111' if index == 0 else '+100'
    row['bookmakerOdds']['fanduel']['markets'] = {str(mid): m}
    definitions = metadata()
    definitions[mid - 1]['handicap'] = selected.line
    raw, meta = json.dumps([row]).encode(), json.dumps(definitions).encode()
    saved = SavedQuotes(raw, fingerprint(raw), meta, fingerprint(meta), NOW)
    binding = json.dumps(dict(forecast_id=f.record_id, team_forecast_id=selected.record_id,
        competition=f.fixture.competition, quote_fixture_id='quote', home=f.fixture.home,
        away=f.fixture.away, kickoff=f.fixture.kickoff.isoformat(), bookmaker='fanduel')).encode()
    return saved, binding


def consume(f, selected, saved, binding, **changes):
    options = dict(forecast_id=f.record_id, team_forecast_id=selected.record_id,
                   binding_raw=binding, binding_sha256=fingerprint(binding), as_of=NOW)
    options.update(changes)
    return teams.consume(f, selected, saved, **options)


def repack(saved, rows, definitions):
    raw, meta = json.dumps(rows).encode(), json.dumps(definitions).encode()
    return replace(saved, payload=raw, payload_sha256=fingerprint(raw),
                   metadata=meta, metadata_sha256=fingerprint(meta))


class TeamGoalSavedOddsTests(unittest.TestCase):
    def setUp(self):
        self.frozen = frozen()
        self.selected = teams.forecast(self.frozen, team_side='HOME', line=1.5, selection='OVER')
        self.saved, self.binding = quote_inputs(self.frozen, self.selected)

    def test_exact_pair_for_each_orientation_and_selection_with_source_pins(self):
        for side in ('HOME', 'AWAY'):
            for selection in ('OVER', 'UNDER'):
                with self.subTest(side=side, selection=selection):
                    selected = teams.forecast(self.frozen, team_side=side, line=1.5, selection=selection)
                    saved, binding = quote_inputs(self.frozen, selected)
                    with patch.object(teams, 'snapshot_from_bytes', wraps=teams.snapshot_from_bytes) as snapshot, \
                         patch.object(goals, 'freeze', side_effect=AssertionError('refit')), \
                         patch('modelfc.ledger_storage.write_new_record', side_effect=AssertionError('write')), \
                         patch('socket.socket', side_effect=AssertionError('network')):
                        raw = consume(self.frozen, selected, saved, binding)
                    self.assertEqual(snapshot.call_count, 1)
                    self.assertIsInstance(raw, bytes)
                    self.assertEqual(raw, consume(self.frozen, selected, saved, binding))
                    result = json.loads(raw)
                    self.assertEqual(result['team_side'], side)
                    self.assertEqual(result['team'], 'Home' if side == 'HOME' else 'Away')
                    self.assertEqual(result['selection'], selection)
                    self.assertEqual(result['forecast_id'], self.frozen.record_id)
                    self.assertEqual(result['team_forecast_id'], selected.record_id)
                    self.assertEqual(result['fixture'], goals._wire(asdict(self.frozen.fixture)))
                    self.assertEqual(result['probabilities'], {'over': selected.over_probability,
                                                               'under': selected.under_probability})
                    self.assertEqual([(result['prices'][k]['decimal_odds'], result['prices'][k]['american_odds'])
                                      for k in ('over', 'under')], [(1.9, '-111'), (2.0, '+100')])
                    self.assertEqual(result['payload_sha256'], saved.payload_sha256)
                    self.assertEqual(result['metadata_sha256'], saved.metadata_sha256)
                    self.assertEqual(result['binding_sha256'], fingerprint(binding))
                    self.assertEqual(result['quote_fixture_id'], 'quote')
                    self.assertEqual((result['state'], result['qualified'], result['live']),
                                     ('RESEARCH_ONLY', False, False))
                    self.assertFalse({'ev', 'value', 'recommendation'} & result.keys())

    def test_forecast_and_binding_identity_rejections(self):
        for field, value in (('forecast_id', 'a'*64), ('team_forecast_id', 'a'*64),
                             ('competition', 'E0'), ('quote_fixture_id', 'other'),
                             ('home', 'Away'), ('away', 'Home'), ('kickoff', NOW.isoformat()),
                             ('bookmaker', 'draftkings')):
            binding = json.loads(self.binding); binding[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                consume(self.frozen, self.selected, self.saved, json.dumps(binding).encode())
        for options in ({'forecast_id': 'a'*64}, {'team_forecast_id': 'a'*64},
                        {'binding_sha256': 'a'*64}, {'binding_raw': b'{}'}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                consume(self.frozen, self.selected, self.saved, self.binding, **options)
        for change in ({'team': 'Away'}, {'team_side': 'AWAY'}, {'line': 2.5},
                       {'selection': 'UNDER'}, {'over_probability': .1}, {'qualified': True}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                consume(self.frozen, replace(self.selected, **change), self.saved, self.binding,
                        team_forecast_id=self.selected.record_id)
        for field in ('payload_sha256', 'metadata_sha256'):
            with self.subTest(field=field), self.assertRaises(ValueError):
                consume(self.frozen, self.selected, replace(self.saved, **{field: 'a'*64}), self.binding)

    def test_fixture_market_and_price_fail_closed(self):
        variants = ('competition', 'id', 'home', 'away', 'swapped', 'kickoff', 'side', 'line', 'period',
                    'playerprop', 'player', 'missing', 'stale', 'inactive', 'suspended', 'future',
                    'old', 'book_old', 'book_future', 'undated', 'missing_decimal', 'missing_american', 'contradiction',
                    'unknown_outcome', 'duplicate', 'empty_duplicate', 'extra_player')
        for variant in variants:
            rows, definitions = json.loads(self.saved.payload), json.loads(self.saved.metadata)
            row = rows[0]; book = row['bookmakerOdds']['fanduel']; m = book['markets']['7']
            player = m['outcomes']['70']['players']['0']
            if variant == 'competition': row['tournamentId'] = 17
            if variant == 'id': row['fixtureId'] = 'other'
            if variant == 'home': row['participant1Name'] = 'Other'
            if variant == 'away': row['participant2Name'] = 'Other'
            if variant == 'swapped': row['participant1Name'], row['participant2Name'] = 'Away', 'Home'
            if variant == 'kickoff': row['startTime'] = NOW.isoformat()
            if variant == 'side': definitions[6]['marketType'] = 'teamtotals-team2'
            if variant == 'line': definitions[6]['handicap'] = 2.5
            if variant == 'period': definitions[6]['period'] = 'p1'
            if variant == 'playerprop': definitions[6]['playerProp'] = True
            if variant == 'player': m['outcomes']['70']['players'] = {'1': player}
            if variant == 'missing': del m['outcomes']['71']
            if variant == 'stale': player['staleOdds'] = True
            if variant == 'inactive': m['marketActive'] = False
            if variant == 'suspended': book['suspended'] = True
            if variant == 'future': player['changedAt'] = (NOW + timedelta(seconds=1)).isoformat()
            if variant == 'old': player['changedAt'] = (NOW - timedelta(minutes=16)).isoformat()
            if variant == 'book_old': player['bookmakerChangedAt'] = (NOW - timedelta(minutes=16)).isoformat()
            if variant == 'book_future': player['bookmakerChangedAt'] = (NOW + timedelta(seconds=1)).isoformat()
            if variant == 'undated': del player['changedAt']
            if variant == 'missing_decimal': del player['price']
            if variant == 'missing_american': del player['priceAmerican']
            if variant == 'contradiction': player['priceAmerican'] = '+1000'
            if variant == 'unknown_outcome': m['outcomes']['999'] = m['outcomes']['70']
            if variant in ('duplicate', 'empty_duplicate'):
                definitions.append(dict(definitions[6], marketId=9))
                book['markets']['9'] = json.loads(json.dumps(m))
                if variant == 'empty_duplicate': book['markets']['9']['outcomes'] = {}
            if variant == 'extra_player': m['outcomes']['70']['players']['1'] = dict(player)
            saved = repack(self.saved, rows, definitions)
            if variant in ('old', 'book_old'):
                self.assertTrue(consume(self.frozen, self.selected, saved, self.binding))
                continue
            with self.subTest(variant=variant), self.assertRaises(ValueError):
                consume(self.frozen, self.selected, saved, self.binding)

    def test_other_lines_and_opposite_team_do_not_create_ambiguity(self):
        rows, definitions = json.loads(self.saved.payload), json.loads(self.saved.metadata)
        definitions.append(dict(definitions[6], marketId=9, handicap=2.5))
        book = rows[0]['bookmakerOdds']['fanduel']['markets']
        book['9'] = json.loads(json.dumps(book['7']))
        book['8'] = market(8)
        saved = repack(self.saved, rows, definitions)
        result = json.loads(consume(self.frozen, self.selected, saved, self.binding))
        self.assertEqual(result['prices']['over']['market_id'], '7')

    def test_chronology_and_freshness_boundaries(self):
        consume(self.frozen, self.selected, self.saved, self.binding,
                as_of=NOW + timedelta(minutes=5))  # quotes changed one minute before retrieval
        cases = ((self.saved, NOW - timedelta(microseconds=1)),
                 (replace(self.saved, retrieved_at=self.frozen.frozen_at), NOW),
                 (self.saved, NOW + timedelta(minutes=5, microseconds=1)),
                 (self.saved, self.frozen.fixture.kickoff))
        for saved, as_of in cases:
            with self.subTest(as_of=as_of, retrieved=saved.retrieved_at), self.assertRaises(ValueError):
                consume(self.frozen, self.selected, saved, self.binding, as_of=as_of)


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
