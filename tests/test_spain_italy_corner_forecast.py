"""Provider-free SP1/I1 corner consumer tests with synthetic saved inputs."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import timedelta
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from modelfc import spain_italy_corner_forecast as consumer
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.corner_forecasts import corner_line_probabilities
from tests.test_spain_italy_goals import NOW, evidence, sample


def corner_csv(history):
    header, *rows = history.splitlines()
    return b'\n'.join([header + b',HC,AC', *(row + b',6,4' for row in rows)]) + b'\n'


def setup(code='SP1', *, count=200, older_rows=True, now=NOW):
    payload, mapping, history, fixture = sample(code, now=now, count=count)
    current = corner_csv(history)
    e, raw, at = evidence(payload, mapping, current, now=now)
    header, *rows = current.splitlines()
    older = []
    for year in range(e.season_year-4, e.season_year):
        season_rows = [row.replace(str(e.season_year).encode() + b',', str(year).encode() + b',', 1)
                       for row in rows] if older_rows else []
        data = b'\n'.join([header, *season_rows]) + b'\n'
        older.append((f'{code}_{year%100:02d}{(year+1)%100:02d}.csv', data, fingerprint(data), at))
    return replace(e, sources=(*older, *e.sources)), raw, at, fixture


def run(e, raw, at, fixture, **kwargs):
    return consumer.consume(e, fixture, native=raw, native_sha256=fingerprint(raw),
                            native_retrieved_at=at, **{'enabled': True, **kwargs})


def update_current(e, data, at=None):
    name, _, _, original_at = e.sources[-1]
    return replace(e, sources=(*e.sources[:-1], (name, data, fingerprint(data), at or original_at)))


class CornerForecastTests(unittest.TestCase):
    def setUp(self):
        clock = patch.object(consumer, '_now', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def test_both_leagues_use_shared_model_and_deterministic_pins(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                e, raw, at, fixture = setup(code)
                with patch('socket.socket', side_effect=AssertionError('network')), \
                        patch.object(Path, 'write_bytes', side_effect=AssertionError('write')):
                    result = run(e, raw, at, fixture)
                    self.assertEqual(result, run(replace(e, sources=e.sources[::-1]), raw, at, fixture))
                self.assertEqual(result['state'], 'RESEARCH_ONLY')
                self.assertEqual(result['provider_requests'], 0)
                self.assertFalse(result['validated'])
                self.assertFalse(result['live'])
                self.assertEqual(result['fixture']['competition'], code)
                self.assertEqual(result['fixture']['fixture_id'], fixture)
                self.assertEqual(result['prior_matches_reconciled'], 200)
                self.assertEqual(result['model_observation_count'], 2000)
                self.assertEqual([x['sha256'] for x in result['history_sources']], [x[2] for x in e.sources])
                self.assertEqual(result['calendar_sha256'], e.calendar_sha256)
                self.assertEqual(result['mapping_sha256'], e.mapping_sha256)
                self.assertEqual(result['native_sha256'], fingerprint(raw))
                self.assertEqual(result['implementation_sha256']['corner_forecasts.py'],
                                 fingerprint(Path(consumer.predict_corner_fixture.__code__.co_filename).read_bytes()))
                prediction = result['prediction']
                for side in ('home', 'away'):
                    self.assertEqual([line['line'] for line in prediction[side]['lines']], [3.5, 4.5, 5.5, 6.5])
                    for line in prediction[side]['lines']:
                        expected = corner_line_probabilities(prediction[side]['expected_corners'],
                                                             line['line'], prediction['dispersion_size'])
                        self.assertEqual(line['over'], expected.over)
                        self.assertAlmostEqual(line['over'] + line['under'], 1.0)
                        self.assertEqual(line['equal'], 0)
                self.assertNotIn('total', prediction)
                pin = result.pop('evidence_sha256')
                self.assertEqual(pin, fingerprint(encoded(result)))

    def test_opt_in_and_calendar_provenance(self):
        e, raw, at, fixture = setup()
        with self.assertRaisesRegex(ValueError, 'OPT_IN_REQUIRED'):
            run(e, raw, at, fixture, enabled=False)
        with self.assertRaisesRegex(ValueError, 'NATIVE_RECEIPT_REQUIRED'):
            run(e, raw, None, fixture)
        with self.assertRaisesRegex(ValueError, 'FIXTURE_NOT_FOUND'):
            run(e, raw, at, 'unknown')
        with self.assertRaisesRegex(ValueError, 'SOURCE_PIN_REJECTED'):
            consumer.consume(e, fixture, native=raw, native_sha256='0'*64,
                             native_retrieved_at=at, enabled=True)
        for changes in (dict(provenance='UNKNOWN'), dict(tournament_id=0), dict(mapping_sha256='0'*64),
                        dict(calendar_sha256='0'*64), dict(selected_day=e.selected_day - timedelta(days=1))):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                run(replace(e, **changes), raw, at, fixture)
        with self.assertRaises(ValueError):
            run(e, raw, at - timedelta(seconds=1), fixture)

    def test_kickoff_at_entry_and_after_calculation(self):
        e, raw, at, fixture = setup()
        kickoff = NOW + timedelta(minutes=30)
        with patch.object(consumer, '_now', return_value=kickoff), self.assertRaises(ValueError):
            run(e, raw, at, fixture)
        for end in (kickoff, NOW - timedelta(seconds=1)):
            with patch.object(consumer, '_now', side_effect=[NOW, end]), \
                    self.assertRaisesRegex(ValueError, 'FIXTURE_NOT_PREMATCH'):
                run(e, raw, at, fixture)

    def test_history_source_identity_and_receipts(self):
        e, raw, at, fixture = setup()
        name, data, pin, _ = e.sources[0]
        for sources in (e.sources[:-1], e.sources[:-1] + (e.sources[0],),
                        *((entry,) + e.sources[1:] for entry in (
                            ('SP1_2122.csv', data, pin, at), (name, data, '0'*64, at),
                            (name, data, pin, None), (name, data, pin, NOW + timedelta(seconds=1)),
                            (name, data, pin, NOW.replace(tzinfo=None)),
                            (name, e.sources[-1][1], e.sources[-1][2], at)))):
            with self.assertRaises(ValueError):
                run(replace(e, sources=sources), raw, at, fixture)
        current = e.sources[-1][1]
        with self.assertRaisesRegex(ValueError, 'CURRENT_HISTORY_STALE'):
            run(update_current(e, current, NOW - timedelta(days=15)), raw, at, fixture)
        # Receipt at the exact kickoff of the last prior result on its local day.
        with self.assertRaisesRegex(ValueError, 'CURRENT_HISTORY_BEFORE_PRIOR_KICKOFF'):
            run(update_current(e, current, NOW - timedelta(days=3)), raw, at, fixture)

    def test_reconciles_identity_scores_and_corner_coverage(self):
        e, raw, at, fixture = setup()
        current = e.sources[-1][1]
        rows = current.splitlines(keepends=True)
        for data, reason in (
            (b''.join(rows[:-1]), 'HISTORY_CALENDAR_MISSING_OR_EXTRA'),
            (current.replace(b',1,0,H', b',2,0,H', 1), 'HISTORY_CALENDAR_SCORE_CONFLICT'),
            (current.replace(b',H,6,4', b',H,,4', 1), 'CALENDAR_CORNER_HISTORY_GAP'),
            (current + rows[-1], 'HISTORY_IDENTITY_OR_DATE_REJECTED'),
            (current.replace(b'SP1,', b'I1,', 1), 'HISTORY_ROW_REJECTED'),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                run(update_current(e, data), raw, at, fixture)

    def test_league_local_day_excludes_same_day_rows(self):
        # UTC Oct 22, Madrid Oct 23. Include a same-local-day CSV row.
        now = NOW.replace(hour=22, minute=30)
        e, raw, at, fixture = setup(now=now)
        data = e.sources[-1][1] + b'SP1,23/10/2026,Other Home,Other Away,1,0,H,99,99\n'
        with patch.object(consumer, '_now', return_value=now):
            baseline = run(e, raw, at, fixture)
            result = run(update_current(e, data), raw, at, fixture)
        self.assertEqual(result['history_before_exclusive'], '2026-10-23')
        self.assertEqual(result['prediction'], baseline['prediction'])
        self.assertEqual(result['model_input_sha256'], baseline['model_input_sha256'])
        self.assertNotEqual(result['evidence_sha256'], baseline['evidence_sha256'])

    def test_skips_league_or_venue_shortfalls_without_model_call(self):
        # The shared sample selects an eligible fixture whenever possible.
        # Repeat sparse seasons to meet the league minimum with a missing venue.
        for count, older, reason in ((10, False, 'LEAGUE_HISTORY_INSUFFICIENT'),
                                     (11, True, 'HOME_VENUE_HISTORY_INSUFFICIENT'),
                                     (19, True, 'AWAY_VENUE_HISTORY_INSUFFICIENT')):
            with self.subTest(count=count):
                e, raw, at, fixture = setup(count=count, older_rows=older)
                with patch.object(consumer, 'predict_corner_fixture', side_effect=AssertionError('model called')):
                    result = run(e, raw, at, fixture)
                self.assertEqual(result['state'], 'SKIPPED')
                self.assertIn(reason, result['skip_reasons'])
                if older:
                    self.assertNotIn('LEAGUE_HISTORY_INSUFFICIENT', result['skip_reasons'])
                self.assertNotIn('prediction', result)

    def test_exact_league_and_venue_minimums_are_eligible(self):
        result = run(*setup(count=50, older_rows=False))
        self.assertEqual(result['model_observation_count'], 100)
        self.assertEqual(result['venue_observation_counts'], {'home': 5, 'away': 5})
        self.assertEqual(result['state'], 'RESEARCH_ONLY')
        self.assertIn('prediction', result)

    def test_cli_prints_only_private_json_and_fails_closed(self):
        e, raw, at, fixture = setup()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = ['--enabled', '--competition', 'SP1', '--season-year', str(e.season_year),
                    '--selected-day', str(e.selected_day), '--fixture-id', fixture,
                    '--native-retrieved-at', at.isoformat(), '--provenance', 'SYNTHETIC']
            originals = {}
            for name, data in (('native', raw), ('calendar', e.calendar), ('mapping', e.mapping)):
                path = root / (name + '.json')
                originals[path] = data
                args.extend(['--'+name, str(path), '--'+name+'-sha256', fingerprint(data)])
            for name, data, pin, receipt in e.sources:
                path = root / name
                originals[path] = data
                args.extend(['--source', str(path), pin, receipt.isoformat()])
            for path, data in originals.items():
                path.write_bytes(data)
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(consumer.main(args), 0)
            self.assertEqual(err.getvalue(), '')
            self.assertEqual(json.loads(out.getvalue())['state'], 'RESEARCH_ONLY')
            self.assertEqual({p: p.read_bytes() for p in root.iterdir()}, originals)
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(consumer.main(args[:-4]), 1)
            self.assertEqual(out.getvalue(), '')
            self.assertEqual(err.getvalue(), 'CORNER_FORECAST_REJECTED\n')
