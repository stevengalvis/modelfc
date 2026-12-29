"""Offline retained-report and paired team-price integration tests."""
from dataclasses import replace
from datetime import timedelta
import json
import unittest
from unittest.mock import patch

from modelfc import goal_totals, spain_italy_team_goals as wrapper, team_goal_totals
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.five_league_readiness import SavedQuotes
from modelfc.spain_italy_priced_goals import _load_frozen_report
from tests import test_spain_italy_goals as unpriced
from tests.oddspapi_inventory_fixtures import market, metadata
from tests.test_oddspapi_saved_response import saved_fixture
from tests.test_spain_italy_priced_goals import mutate

RECEIPT = unpriced.NOW + timedelta(minutes=1)
NOW = RECEIPT + timedelta(seconds=30)


def inputs(code='SP1', side='HOME', selection='OVER'):
    native, mapping, history, fixture_id = unpriced.sample(code)
    evidence, native_raw, received = unpriced.evidence(native, mapping, history)
    with patch.object(unpriced.consumer, '_now', return_value=unpriced.NOW):
        report = unpriced.run(evidence, native_raw, received, fixture_id)
    raw = encoded(report)
    pin = fingerprint(raw)
    frozen = _load_frozen_report(raw, pin, 1.5)
    fixture = frozen.fixture
    selected = team_goal_totals.forecast(frozen, team_side=side, line=1.5, selection=selection)
    row = saved_fixture({'SP1': 8, 'I1': 23}[code], 'odds-456')
    row.update(participant1Name=fixture.home, participant2Name=fixture.away,
               startTime=fixture.kickoff.isoformat())
    markets = row['bookmakerOdds']['fanduel']['markets'] = {'7': market(7), '8': market(8)}
    for book_market in markets.values():
        for index, outcome in enumerate(book_market['outcomes'].values()):
            outcome['players']['0'].update(priceAmerican=('-111', '+100')[index],
                                           changedAt=RECEIPT.isoformat())
    payload, definitions = encoded([row]), encoded(metadata())
    saved = SavedQuotes(payload, fingerprint(payload), definitions, fingerprint(definitions), RECEIPT)
    binding = encoded(dict(forecast_id=report['forecast_id'], team_forecast_id=selected.record_id,
                           competition=code, quote_fixture_id='odds-456', home=fixture.home,
                           away=fixture.away, kickoff=fixture.kickoff.isoformat(), bookmaker='fanduel'))
    return dict(forecast_raw=raw, forecast_report_sha256=pin, saved=saved, team_side=side,
                selection=selection, line=1.5, binding_raw=binding, binding_sha256=fingerprint(binding))


def consume(options, *, now=NOW, **overrides):
    with patch.object(wrapper, 'datetime') as clock:
        clock.now.return_value = now
        result = wrapper.consume(**(options | overrides))
        clock.now.assert_called_once()
    return json.loads(result)


class SpainItalyTeamGoalsTests(unittest.TestCase):
    def setUp(self):
        self.options = inputs()

    def test_both_leagues_sides_and_directions(self):
        for code in ('SP1', 'I1'):
            for side in ('HOME', 'AWAY'):
                for direction in ('OVER', 'UNDER'):
                    with self.subTest(code=code, side=side, direction=direction):
                        options = inputs(code, side, direction)
                        with patch.object(goal_totals, 'freeze', side_effect=AssertionError('refit')), \
                             patch('socket.socket', side_effect=AssertionError('network')):
                            output = consume(options)
                        report = json.loads(options['forecast_raw'])
                        binding = json.loads(options['binding_raw'])
                        rate = report['frozen'][side.lower() + '_rate']
                        over, under = goal_totals.probabilities(rate, 0, 1.5)
                        self.assertEqual(output['probabilities'], {'over': over, 'under': under})
                        self.assertEqual(output['team'], binding[side.lower()])
                        self.assertEqual(output['fixture']['competition'], code)
                        self.assertEqual(output['team_side'], side)
                        self.assertEqual(output['selection'], direction)
                        self.assertEqual(output['line'], 1.5)
                        self.assertEqual(set(output['prices']), {'over', 'under'})
                        self.assertEqual(output['prices']['over']['market_id'], '7' if side == 'HOME' else '8')
                        self.assertEqual(output['forecast_id'], report['forecast_id'])
                        self.assertEqual(output['team_forecast_id'], binding['team_forecast_id'])
                        for key in ('forecast_report_sha256', 'binding_sha256'):
                            self.assertEqual(output[key], options[key])
                        for key in ('payload_sha256', 'metadata_sha256'):
                            self.assertEqual(output[key], getattr(options['saved'], key))
                        self.assertEqual(output['retrieved_at'], RECEIPT.isoformat())
                        self.assertEqual(output['as_of'], NOW.isoformat())
                        self.assertEqual(output['state'], 'RESEARCH_ONLY')
                        self.assertIs(output['validated'], False)
                        self.assertIs(output['live'], False)
                        self.assertEqual(output['provider_requests'], 0)

    def test_missing_invalid_or_tampered_report_and_selection(self):
        for changes in (dict(forecast_raw=None), dict(forecast_report_sha256='0' * 64),
                        dict(line=0.5), dict(line=1), dict(team_side='home'), dict(selection='over')):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                consume(self.options, **changes)
        report = json.loads(self.options['forecast_raw'])
        for changes in (dict(forecast_id='0' * 64), dict(live=True),
                        dict(full_time_match_totals=report['full_time_match_totals'][1:]),
                        dict(full_time_match_totals=None)):
            raw = encoded(report | changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                consume(self.options, forecast_raw=raw, forecast_report_sha256=fingerprint(raw))

    def test_wrong_binding_and_missing_or_tampered_quote_inputs(self):
        binding = json.loads(self.options['binding_raw'])
        for key, value in (('quote_fixture_id', 'wrong'), ('team_forecast_id', '0' * 64),
                           ('bookmaker', 'draftkings'), ('competition', 'I1')):
            wrong = encoded(binding | {key: value})
            with self.subTest(key=key), self.assertRaises(ValueError):
                consume(self.options, binding_raw=wrong, binding_sha256=fingerprint(wrong))
        saved = self.options['saved']
        for changes in (dict(binding_raw=b''), dict(binding_sha256='0' * 64), dict(saved=None),
                        dict(saved=replace(saved, payload_sha256='0' * 64)),
                        dict(saved=replace(saved, metadata_sha256='0' * 64)),
                        dict(selection='UNDER'), dict(team_side='AWAY')):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                consume(self.options, **changes)

    def test_receipt_must_be_post_freeze_fresh_and_known_at_actual_clock(self):
        saved = self.options['saved']
        kickoff = unpriced.NOW + timedelta(minutes=30)
        for receipt, now in ((unpriced.NOW, NOW), (RECEIPT, unpriced.NOW),
                             (RECEIPT, RECEIPT + timedelta(minutes=16)), (RECEIPT, kickoff)):
            with self.subTest(receipt=receipt, now=now), self.assertRaises(ValueError):
                consume(self.options, saved=replace(saved, retrieved_at=receipt), now=now)

    def test_reject_stale_future_or_blocked_pair(self):
        saved = self.options['saved']
        for changes in (dict(changedAt=NOW.isoformat()), dict(active=False), dict(staleOdds=True),
                        dict(priceAmerican='+1000')):
            def change(rows, definitions):
                rows[0]['bookmakerOdds']['fanduel']['markets']['7']['outcomes']['71']['players']['0'].update(changes)

            with self.subTest(changes=changes), self.assertRaises(ValueError):
                consume(self.options, saved=mutate(saved, change))

        # A change timestamp records provenance. Retrieval determines freshness.
        def older_quote(rows, definitions):
            rows[0]['bookmakerOdds']['fanduel']['markets']['7']['outcomes']['71']['players']['0'].update(
                changedAt=(RECEIPT - timedelta(minutes=16)).isoformat())

        for code in ('SP1', 'I1'):
            options = inputs(code)
            old = mutate(options['saved'], older_quote)
            result = consume(options, saved=old, now=RECEIPT + timedelta(seconds=300))
            self.assertEqual(result['fixture']['competition'], code)
            with self.assertRaisesRegex(ValueError, 'QUOTES_STALE'):
                consume(options, saved=old, now=RECEIPT + timedelta(seconds=301))
