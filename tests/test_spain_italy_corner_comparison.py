"""Synthetic, offline SP1/I1 corner comparison contracts."""
from datetime import timedelta
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.spain_italy_corner_comparison import LIMITS, compare
from tests.oddspapi_inventory_fixtures import market, metadata
from tests.test_spain_italy_odds_binding import NOW, sample

RETRIEVED = NOW + timedelta(seconds=1)
EVALUATED = RETRIEVED + timedelta(seconds=300)


def evidence(code='SP1'):
    capture, discovered, review = sample(code)
    tournament, slug = (8, 'laliga') if code == 'SP1' else (23, 'serie-a')
    for item in (discovered, review):
        key, name = ('tournamentId', 'tournamentSlug') if item is discovered else ('tournament_id', 'slug')
        item.update({key: tournament, name: slug})
    markets, definitions = {}, []
    for template in metadata()[1:3]:
        for offset, line in enumerate((3.5, 4.5, 5.5, 6.5)):
            mid = template['marketId'] * 10 + offset
            definitions.append(dict(template, marketId=mid, handicap=line, outcomes=[
                dict(outcome, outcomeId=mid * 10 + i)
                for i, outcome in enumerate(template['outcomes'])
            ]))
            markets[str(mid)] = market(mid)
            for i, outcome in enumerate(markets[str(mid)]['outcomes'].values()):
                outcome['players']['0'].update(price=(1.8, 2.2)[i], priceAmerican=None,
                                               changedAt=(NOW - timedelta(days=1)).isoformat())
    response = dict(discovered, hasOdds=True, bookmakerOdds={
        'fanduel': dict(bookmakerIsActive=True, suspended=False, markets=markets),
    })
    return capture, [discovered], review, response, definitions


def run(inputs, *, evaluated=EVALUATED, retrieved=RETRIEVED, enabled=True, bad_pin=None):
    raw = list(map(encoded, inputs))
    pins = dict(zip(LIMITS, map(fingerprint, raw)))
    if bad_pin is not None:
        pins[bad_pin] = '0' * 64
    return compare(*raw, pins=pins, retrieved_at=retrieved, as_of=evaluated, enabled=enabled)


class ComparisonTests(unittest.TestCase):
    def assert_hold(self, result):
        self.assertEqual(result['state'], 'HOLD')
        self.assertNotIn('rows', result)

    def test_both_leagues_complete_and_deterministic(self):
        for league in ('SP1', 'I1'):
            with self.subTest(league=league), patch('socket.socket', side_effect=AssertionError):
                inputs = evidence(league)
                result = run(inputs)
                self.assertEqual(result['state'], 'RESEARCH_ONLY', result)
                self.assertEqual(encoded(result), encoded(run(inputs)))
                self.assertEqual(result['competition'], league)
                self.assertEqual(result['bookmaker'], 'fanduel')
                self.assertEqual(result['quote_fixture_id'], 'id123')
                self.assertEqual(result['provider_requests'], 0)
                self.assertFalse(result['live'])
                self.assertFalse(result['publication_allowed'])
                self.assertEqual(result['source_pins'], dict(zip(LIMITS, map(
                    lambda source: fingerprint(encoded(source)), inputs))))
                self.assertEqual(len(result['rows']), 16)
                for index in range(0, 16, 2):
                    over, under = result['rows'][index:index+2]
                    side = 'home' if index < 8 else 'away'
                    prediction = inputs[0]['forecast']['prediction'][side]['lines'][index // 2 % 4]
                    self.assertEqual((over['direction'], under['direction']), ('over', 'under'))
                    for row, expected in ((over, .55), (under, .45)):
                        self.assertEqual(row['team_side'], side)
                        self.assertEqual(row['line'], prediction['line'])
                        p = prediction[row['direction']]
                        self.assertEqual(row['model_probability'], p)
                        self.assertAlmostEqual(row['no_vig_market_probability'], expected)
                        self.assertAlmostEqual(row['no_vig_probability_difference'], p - expected)

    def test_opt_in_pins_and_chronology(self):
        self.assertEqual(compare(None, None, None, None, None, pins=None,
                                 retrieved_at=None, as_of=None)['state'], 'DISABLED')
        inputs = evidence()
        for name in LIMITS:
            with self.subTest(pin=name):
                self.assert_hold(run(inputs, bad_pin=name))
        for clocks in (
            dict(evaluated=EVALUATED + timedelta(microseconds=1)),
            dict(evaluated=NOW),
            dict(retrieved=NOW),
            dict(evaluated=NOW + timedelta(minutes=30), retrieved=NOW + timedelta(minutes=29)),
        ):
            with self.subTest(clocks=clocks):
                self.assert_hold(run(inputs, **clocks))
        inputs[0]['completion']['receipt_sha256'] = '0' * 64
        self.assert_hold(run(inputs))

    def test_inconsistent_frozen_evidence(self):
        for change in ('late', 'live', 'probability'):
            with self.subTest(change=change):
                inputs = evidence()
                saved = inputs[0]
                forecast = saved['forecast']
                if change == 'late':
                    saved['state'] = 'LATE_EXCLUDED'
                elif change == 'live':
                    forecast['live'] = True
                else:
                    forecast['prediction']['home']['lines'][0]['equal'] = 0.1
                del forecast['evidence_sha256']
                forecast['evidence_sha256'] = fingerprint(encoded(forecast))
                saved['forecast_sha256'] = fingerprint(encoded(forecast))
                self.assert_hold(run(inputs))

    def test_fixture_identity_and_flags(self):
        for changes in (
            dict(fixtureId='other'), dict(participant1Id=9999), dict(participant2Name='Other'),
            dict(startTime=EVALUATED.isoformat()), dict(tournamentId=23),
            dict(statusId=1), dict(hasOdds=False), dict(staleOdds=True), dict(staleOdds=0),
            dict(updatedAt=EVALUATED.isoformat()), dict(bookmakerOdds={}),
            dict(bookmakerOdds={'draftkings': {}}),
        ):
            with self.subTest(changes=changes):
                inputs = evidence()
                inputs[3].update(changes)
                self.assert_hold(run(inputs))
        inputs = evidence()
        inputs[1].append(dict(inputs[1][0], fixtureId='second-match'))
        self.assert_hold(run(inputs))

    def test_pair_identity_and_flags(self):
        for changes in (
            dict(active=False), dict(staleOdds=True), dict(price=1), dict(priceAmerican='+220'),
            dict(changedAt=None), dict(bookmakerChangedAt=EVALUATED.isoformat()),
            dict(mainLine=False),
        ):
            with self.subTest(changes=changes):
                inputs = evidence()
                book = inputs[3]['bookmakerOdds']['fanduel']
                book['markets']['20']['outcomes']['200']['players']['0'].update(changes)
                self.assert_hold(run(inputs))
        for change in ('missing', 'duplicate', 'side', 'line', 'player', 'inactive', 'suspended'):
            with self.subTest(change=change):
                inputs = evidence()
                book = inputs[3]['bookmakerOdds']['fanduel']
                markets = book['markets']
                if change == 'missing':
                    del markets['20']['outcomes']['201']
                elif change == 'duplicate':
                    inputs[4].append(dict(inputs[4][0], marketId=98))
                    markets['98'] = dict(marketActive=True, outcomes={})
                elif change == 'side':
                    inputs[4][0]['marketType'] = 'teamtotals-corners-team2'
                elif change == 'line':
                    inputs[4][0]['handicap'] = 7.5
                elif change == 'player':
                    players = markets['20']['outcomes']['200']['players']
                    players['1'] = players.pop('0')
                elif change == 'inactive':
                    markets['20']['marketActive'] = False
                else:
                    book['suspended'] = True
                self.assert_hold(run(inputs))

    def test_cli_pinned_files(self):
        command = [sys.executable, '-B', '-m', 'modelfc.spain_italy_corner_comparison']
        with TemporaryDirectory() as directory:
            inputs = evidence()
            args = ['--enabled', '--retrieved-at', RETRIEVED.isoformat(), '--as-of', EVALUATED.isoformat()]
            for name, value in zip(LIMITS, inputs):
                path = Path(directory) / (name + '.json')
                raw = encoded(value)
                path.write_bytes(raw)
                args.extend(['--' + name, str(path), '--' + name + '-sha256', fingerprint(raw)])
            for flags, status, code in (([], 'DISABLED', 0), (args, 'RESEARCH_ONLY', 0),
                                        (args[:-1] + ['0' * 64], 'HOLD', 1)):
                with self.subTest(status=status):
                    result = subprocess.run(command + flags, capture_output=True, check=False)
                    self.assertEqual(result.returncode, code, result.stderr)
                    self.assertEqual(json.loads(result.stdout)['state'], status)
