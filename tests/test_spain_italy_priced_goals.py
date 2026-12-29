"""Synthetic saved-evidence tests for the SP1/I1 offline price wrapper."""
from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from modelfc import goal_totals as totals
from modelfc import spain_italy_priced_goals as priced
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.btts_model import btts_probabilities
from modelfc.five_league_readiness import SavedQuotes
from tests.oddspapi_inventory_fixtures import NOW, metadata, market
from tests.test_goal_totals import history
from tests.test_oddspapi_saved_response import saved_fixture
from tests import test_spain_italy_goals as unpriced


def evidence(competition='SP1'):
    zone, tournament = {'SP1': ('Europe/Madrid', 8), 'I1': ('Europe/Rome', 23)}[competition]
    target = totals.GoalFixture(competition, 'football-data.org', 'native-123', 'Home', 'Away',
                                NOW + timedelta(hours=4), zone)
    rows = tuple(replace(row, fixture=replace(row.fixture, timezone=zone)) for row in history(competition))
    frozen = totals.freeze(target, rows, frozen_at=NOW - timedelta(minutes=2), cutoff=NOW.date())
    row = saved_fixture(tournament, 'odds-456')
    row['startTime'] = target.kickoff.isoformat()
    row['bookmakerOdds']['fanduel']['markets'] = {'5': market(5), '6': market(6)}
    for m in row['bookmakerOdds']['fanduel']['markets'].values():
        for i, outcome in enumerate(m['outcomes'].values()):
            outcome['players']['0']['priceAmerican'] = '-111' if i == 0 else '+100'
    definitions = metadata()
    raw, meta = json.dumps([row]).encode(), json.dumps(definitions).encode()
    saved = SavedQuotes(raw, fingerprint(raw), meta, fingerprint(meta), NOW)
    binding = json.dumps({'forecast_id': frozen.record_id, 'competition': competition,
                          'quote_fixture_id': 'odds-456', 'home': 'Home', 'away': 'Away',
                          'kickoff': target.kickoff.isoformat(), 'bookmaker': 'fanduel'}).encode()
    return frozen, saved, binding


def run(frozen, saved, binding, *, line=2.5, as_of=NOW, pin=None, now=NOW):
    with patch.object(priced, '_now', return_value=now):
        return priced.consume(frozen, saved, binding_raw=binding,
                              binding_sha256=pin or fingerprint(binding), line=line, as_of=as_of)


def mutate(saved, change):
    rows, definitions = json.loads(saved.payload), json.loads(saved.metadata)
    change(rows, definitions)
    raw, meta = json.dumps(rows).encode(), json.dumps(definitions).encode()
    return replace(saved, payload=raw, payload_sha256=fingerprint(raw),
                   metadata=meta, metadata_sha256=fingerprint(meta))


class PricedGoalsTests(unittest.TestCase):
    def test_both_leagues_pair_probabilities_pins_and_no_side_effects(self):
        for competition in ('SP1', 'I1'):
            with self.subTest(competition=competition):
                f, s, b = evidence(competition)
                with patch('socket.socket', side_effect=AssertionError('network')), \
                     patch('builtins.open', side_effect=AssertionError('write or read')), \
                     patch('os.open', side_effect=AssertionError('write or read')), \
                     patch.object(totals, 'freeze', side_effect=AssertionError('refit')):
                    raw = run(f, s, b)
                self.assertIsInstance(raw, bytes)
                self.assertEqual(raw, run(f, s, b))
                value = json.loads(raw)
                self.assertEqual(value['state'], 'RESEARCH_ONLY')
                self.assertFalse(value['validated']); self.assertFalse(value['live'])
                self.assertEqual(value['provider_requests'], 0)
                self.assertEqual((value['forecast_id'], value['payload_sha256'], value['metadata_sha256'],
                                  value['binding_sha256']),
                                 (f.record_id, s.payload_sha256, s.metadata_sha256, fingerprint(b)))
                yes, no = btts_probabilities(f.home_rate, f.away_rate)
                self.assertEqual(value['btts']['probabilities'], {'yes': yes, 'no': no})
                over, under = totals.probabilities(f.home_rate, f.away_rate, 2.5)
                self.assertEqual(value['full_time_match_total']['probabilities'], {'over': over, 'under': under})
                self.assertEqual({q['outcome'] for q in value['btts']['quotes']}, {'Yes', 'No'})
                self.assertEqual({q['outcome'] for q in value['full_time_match_total']['quotes']}, {'Over', 'Under'})
                self.assertNotIn('recommendation', value)

    def test_binding_identity_and_original_pins(self):
        f, s, b = evidence()
        for key, value in (('forecast_id', 'f'*64), ('competition', 'I1'), ('quote_fixture_id', 'other'),
                           ('home', 'Away'), ('away', 'Home'), ('bookmaker', 'draftkings'),
                           ('kickoff', (f.fixture.kickoff + timedelta(seconds=1)).isoformat())):
            with self.subTest(key=key):
                binding = json.loads(b); binding[key] = value
                with self.assertRaises(ValueError): run(f, s, json.dumps(binding).encode())
        for wrong in (replace(s, payload_sha256='0'*64), replace(s, metadata_sha256='0'*64)):
            with self.assertRaises(ValueError): run(f, wrong, b)
        with self.assertRaises(ValueError): run(f, s, b, pin='0'*64)
        for key, value in (('participant1Name', 'Away'), ('participant2Name', 'Home'),
                           ('fixtureId', 'wrong'), ('tournamentId', 23),
                           ('startTime', (f.fixture.kickoff + timedelta(seconds=1)).isoformat())):
            with self.subTest(field=key):
                changed = mutate(s, lambda rows, defs: rows[0].__setitem__(key, value))
                with self.assertRaises(ValueError): run(f, changed, b)

    def test_chronology_and_real_clock(self):
        f, s, b = evidence()
        cases = [(replace(s, retrieved_at=f.frozen_at), NOW, NOW),
                 (replace(s, retrieved_at=NOW+timedelta(seconds=1)), NOW, NOW),
                 (s, NOW-timedelta(seconds=1), NOW),
                 (s, NOW+timedelta(seconds=1), NOW),
                 (s, NOW, NOW+timedelta(minutes=16)),
                 (s, NOW, f.fixture.kickoff)]
        for saved, as_of, now in cases:
            with self.subTest(as_of=as_of, now=now), self.assertRaises(ValueError):
                run(f, saved, b, as_of=as_of, now=now)
        self.assertTrue(run(f, s, b, as_of=NOW, now=NOW+timedelta(minutes=5)))

    def test_market_line_pair_status_and_metadata_rejections(self):
        f, s, b = evidence()
        markets = lambda rows: rows[0]['bookmakerOdds']['fanduel']['markets']
        variants = {
            'missing total': lambda r, d: markets(r)['6']['outcomes'].pop('61'),
            'missing btts': lambda r, d: markets(r)['5']['outcomes'].pop('51'),
            'inactive btts': lambda r, d: markets(r)['5'].__setitem__('marketActive', False),
            'inactive total': lambda r, d: markets(r)['6']['outcomes']['60']['players']['0'].__setitem__('active', False),
            'stale btts': lambda r, d: markets(r)['5']['outcomes']['50']['players']['0'].__setitem__('changedAt', (NOW-timedelta(minutes=16)).isoformat()),
            'undated btts': lambda r, d: markets(r)['5']['outcomes']['50']['players']['0'].pop('changedAt'),
            'future btts': lambda r, d: markets(r)['5']['outcomes']['50']['players']['0'].__setitem__('changedAt', (NOW+timedelta(seconds=1)).isoformat()),
            'stale bookmaker time': lambda r, d: markets(r)['5']['outcomes']['51']['players']['0'].__setitem__('bookmakerChangedAt', (NOW-timedelta(minutes=16)).isoformat()),
            'btts price contradiction': lambda r, d: markets(r)['5']['outcomes']['50']['players']['0'].__setitem__('priceAmerican', '+1000'),
            'total price contradiction': lambda r, d: markets(r)['6']['outcomes']['60']['players']['0'].__setitem__('priceAmerican', '+1000'),
            'btts wrong period': lambda r, d: d[4].__setitem__('period', 'p1'),
            'total team side': lambda r, d: d[5].__setitem__('marketType', 'teamtotals-team1'),
            'wrong line': lambda r, d: d[5].__setitem__('handicap', 3.5),
            'unknown btts outcome': lambda r, d: markets(r)['5']['outcomes'].__setitem__('999', deepcopy(markets(r)['5']['outcomes']['50'])),
            'extra player btts': lambda r, d: markets(r)['5']['outcomes']['50']['players'].__setitem__('1', deepcopy(markets(r)['5']['outcomes']['50']['players']['0'])),
            'extra player total': lambda r, d: markets(r)['6']['outcomes']['60']['players'].__setitem__('1', deepcopy(markets(r)['6']['outcomes']['60']['players']['0'])),
            'swapped btts labels': lambda r, d: d[4]['outcomes'][0].__setitem__('outcomeName', 'No'),
            'mixed total main line': lambda r, d: markets(r)['6']['outcomes']['60']['players']['0'].__setitem__('mainLine', False),
        }
        for label in ('stale btts', 'stale bookmaker time'):
            self.assertTrue(run(f, mutate(s, variants.pop(label)), b))
        for label, change in variants.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                run(f, mutate(s, change), b)
        with self.assertRaises(ValueError): run(f, s, b, line=3.5)
        with self.assertRaises(ValueError): run(f, s, b, line=2)

    def test_ambiguous_markets_and_duplicate_fixture(self):
        f, s, b = evidence()
        def duplicate_btts(rows, defs):
            definition = deepcopy(defs[4]); definition['marketId'] = 104
            definition['outcomes'] = [{'outcomeId': 1040, 'outcomeName': 'Yes'},
                                      {'outcomeId': 1041, 'outcomeName': 'No'}]
            defs.append(definition)
            rows[0]['bookmakerOdds']['fanduel']['markets']['104'] = market(104)
        for change in (duplicate_btts, lambda r, d: r.append(deepcopy(r[0]))):
            with self.assertRaises(ValueError): run(f, mutate(s, change), b)


    def test_operator_command_consumes_retained_unpriced_report(self):
        for code, tournament in (('SP1', 8), ('I1', 23)):
            with self.subTest(code=code), TemporaryDirectory() as tmp:
                root = Path(tmp)
                native, mapping, history_raw, fixture_id = unpriced.sample(code)
                ev, raw, at = unpriced.evidence(native, mapping, history_raw)
                with patch.object(unpriced.consumer, '_now', return_value=unpriced.NOW):
                    report = unpriced.run(ev, raw, at, fixture_id)
                report_raw = encoded(report)
                f = report['frozen']['fixture']
                retrieved = unpriced.NOW + timedelta(minutes=1)
                row = saved_fixture(tournament, 'odds-456')
                row.update(participant1Name=f['home'], participant2Name=f['away'],
                           startTime=f['kickoff'])
                row['bookmakerOdds']['fanduel']['markets'] = {'5': market(5), '6': market(6)}
                for m in row['bookmakerOdds']['fanduel']['markets'].values():
                    for i, outcome in enumerate(m['outcomes'].values()):
                        outcome['players']['0'].update(priceAmerican='-111' if i == 0 else '+100',
                                                        changedAt=retrieved.isoformat())
                binding = encoded({'forecast_id': report['forecast_id'], 'competition': code,
                                   'quote_fixture_id': 'odds-456', 'home': f['home'], 'away': f['away'],
                                   'kickoff': f['kickoff'], 'bookmaker': 'fanduel'})
                args = ['--enabled', '--retrieved-at', retrieved.isoformat(), '--line', '2.5']
                data = {'forecast': report_raw, 'payload': encoded([row]),
                        'metadata': encoded(metadata()), 'binding': binding}
                for name, content in data.items():
                    path = root / (name + '.json')
                    path.write_bytes(content)
                    args.extend(['--' + name, str(path), '--' + name + '-sha256', fingerprint(content)])
                before = {p: p.read_bytes() for p in root.iterdir()}
                out, err = StringIO(), StringIO()
                with patch.object(priced, '_now', return_value=retrieved), \
                     patch.object(totals, 'freeze', side_effect=AssertionError('refit')), \
                     patch('socket.socket', side_effect=AssertionError('network')), \
                     redirect_stdout(out), redirect_stderr(err):
                    self.assertEqual(priced.main(args), 0, err.getvalue())
                value = json.loads(out.getvalue())
                self.assertEqual(value['forecast_id'], report['forecast_id'])
                self.assertEqual(value['forecast_report_sha256'], fingerprint(report_raw))
                self.assertEqual(value['btts']['probabilities'], report['btts'])
                self.assertFalse(value['live'])
                self.assertEqual(err.getvalue(), '')
                self.assertEqual({p: p.read_bytes() for p in root.iterdir()}, before)

                # An incorrect pin, stale receipt, or non-frozen line fails closed.
                for option, replacement in (('--forecast-sha256', '0'*64),
                                            ('--retrieved-at', unpriced.NOW.isoformat()),
                                            ('--line', '4.5')):
                    bad = args.copy()
                    bad[bad.index(option)+1] = replacement
                    out, err = StringIO(), StringIO()
                    with patch.object(priced, '_now', return_value=retrieved), \
                         redirect_stdout(out), redirect_stderr(err):
                        self.assertEqual(priced.main(bad), 1)
                    self.assertEqual(out.getvalue(), '')
                    self.assertEqual(err.getvalue().strip(), 'PRICED_GOALS_CONSUMER_REJECTED')

                for changed in (dict(report, forecast_id='0'*64),
                                dict(report, live=True),
                                dict(report, btts={'yes': 0.0, 'no': 1.0}),
                                dict(report, frozen=dict(report['frozen'], implementation_sha256='0'*64))):
                    tampered = encoded(changed)
                    with self.assertRaises(ValueError):
                        priced._load_frozen_report(tampered, fingerprint(tampered), 2.5)

    def test_operator_command_rejects_repinned_contradictory_reports(self):
        for code, tournament in (('SP1', 8), ('I1', 23)):
            with self.subTest(code=code), TemporaryDirectory() as tmp:
                root = Path(tmp)
                native, mapping, history_raw, fixture_id = unpriced.sample(code)
                ev, raw, at = unpriced.evidence(native, mapping, history_raw)
                with patch.object(unpriced.consumer, '_now', return_value=unpriced.NOW):
                    report = unpriced.run(ev, raw, at, fixture_id)
                f = report['frozen']['fixture']
                retrieved = unpriced.NOW + timedelta(minutes=1)
                row = saved_fixture(tournament, 'odds-456')
                row.update(participant1Name=f['home'], participant2Name=f['away'],
                           startTime=f['kickoff'])
                row['bookmakerOdds']['fanduel']['markets'] = {'5': market(5), '6': market(6)}
                for m in row['bookmakerOdds']['fanduel']['markets'].values():
                    for i, outcome in enumerate(m['outcomes'].values()):
                        outcome['players']['0'].update(priceAmerican='-111' if i == 0 else '+100',
                                                        changedAt=retrieved.isoformat())
                binding = encoded({'forecast_id': report['forecast_id'], 'competition': code,
                                   'quote_fixture_id': 'odds-456', 'home': f['home'], 'away': f['away'],
                                   'kickoff': f['kickoff'], 'bookmaker': 'fanduel'})
                base_args = ['--enabled', '--retrieved-at', retrieved.isoformat(), '--line', '2.5']
                for name, content in (('payload', encoded([row])),
                                      ('metadata', encoded(metadata())),
                                      ('binding', binding)):
                    path = root / (name + '.json')
                    path.write_bytes(content)
                    base_args.extend(['--' + name, str(path), '--' + name + '-sha256', fingerprint(content)])
                other_code = 'I1' if code == 'SP1' else 'SP1'
                after_freeze = (priced.timestamp(report['frozen']['frozen_at']) + timedelta(seconds=1)).isoformat()

                def wrong_history_filename(r):
                    r['history_sources'][0]['filename'] = other_code + r['history_sources'][0]['filename'][len(code):]

                def wrong_history_sha(r):
                    r['history_sources'][0]['sha256'] = '0' * 64

                def wrong_native_sha(r):
                    r['native_sha256'] = '0' * 64

                def wrong_mapping_sha(r):
                    r['mapping_sha256'] = '0' * 64

                def native_after_freeze(r):
                    r['native_retrieved_at'] = after_freeze

                def history_after_freeze(r):
                    r['history_sources'][0]['retrieved_at'] = after_freeze

                def contradictory_total(r):
                    for item in r['full_time_match_totals']:
                        if item['line'] == 2.5:
                            item.update(over=0.0, under=1.0)

                def duplicate_total(r):
                    match = next(item for item in r['full_time_match_totals'] if item['line'] == 2.5)
                    r['full_time_match_totals'].append(deepcopy(match))

                cases = {
                    'wrong history filename': wrong_history_filename,
                    'wrong history sha256': wrong_history_sha,
                    'wrong native sha256': wrong_native_sha,
                    'wrong mapping sha256': wrong_mapping_sha,
                    'native receipt after freeze': native_after_freeze,
                    'history receipt after freeze': history_after_freeze,
                    'contradictory match total': contradictory_total,
                    'duplicate match total': duplicate_total,
                }
                tampered_path = root / 'tampered_forecast.json'
                for label, mutate_report in cases.items():
                    with self.subTest(label=label):
                        changed = deepcopy(report)
                        mutate_report(changed)
                        tampered = encoded(changed)
                        tampered_path.write_bytes(tampered)
                        cli_args = base_args + ['--forecast', str(tampered_path),
                                                '--forecast-sha256', fingerprint(tampered)]
                        out, err = StringIO(), StringIO()
                        with patch.object(priced, '_now', return_value=retrieved), \
                             redirect_stdout(out), redirect_stderr(err):
                            self.assertEqual(priced.main(cli_args), 1)
                        self.assertEqual(out.getvalue(), '')
                        self.assertEqual(err.getvalue().strip(), 'PRICED_GOALS_CONSUMER_REJECTED')


if __name__ == '__main__':
    unittest.main()
