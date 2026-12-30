"""Provider-free SP1/I1 corner consumer tests with synthetic saved inputs."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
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

    def test_rejects_swapped_and_ambiguous_team_mappings(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                payload, mapping, history, fixture = sample(code)
                current = corner_csv(history)
                e, raw, at = setup(code)[:3]
                older = e.sources[:-1]
                target = next(m for m in payload['matches'] if str(m['id']) == fixture)
                home_id, away_id = str(target['homeTeam']['id']), str(target['awayTeam']['id'])

                def _with_mapping(mutated_mapping, mutated_payload=None):
                    p = payload if mutated_payload is None else mutated_payload
                    ev, r, t = evidence(p, mutated_mapping, current, now=NOW)
                    return replace(ev, sources=(*older, *ev.sources)), r, t

                def _swap_field(field):
                    m = deepcopy(mapping)
                    h = next(b for b in m['team_bindings'] if b['source_team_id'] == home_id)
                    a = next(b for b in m['team_bindings'] if b['source_team_id'] == away_id)
                    h[field], a[field] = a[field], h[field]
                    return m

                for field in ('source_team_id', 'source_name', 'history_name'):
                    ambiguous = deepcopy(mapping)
                    h = next(b for b in ambiguous['team_bindings'] if b['source_team_id'] == home_id)
                    a = next(b for b in ambiguous['team_bindings'] if b['source_team_id'] == away_id)
                    a[field] = h[field].upper()
                    with self.subTest(case='ambiguous', field=field), \
                            self.assertRaisesRegex(ValueError, 'MAPPING_AMBIGUOUS'):
                        run(*_with_mapping(ambiguous), fixture)

                for field in ('source_name', 'source_team_id'):
                    with self.subTest(case='swapped_mapping', field=field), \
                            self.assertRaisesRegex(ValueError, 'FIXTURE_MAPPING_REJECTED'):
                        run(*_with_mapping(_swap_field(field)), fixture)

                swapped_history_map = _swap_field('history_name')
                with self.subTest(case='swapped_history_name_vs_csv'), \
                        self.assertRaisesRegex(ValueError, 'HISTORY_CALENDAR_MISSING_OR_EXTRA'):
                    run(*_with_mapping(swapped_history_map), fixture)

                swapped_native_names = deepcopy(payload)
                nt = next(m for m in swapped_native_names['matches'] if str(m['id']) == fixture)
                nt['homeTeam']['name'], nt['awayTeam']['name'] = nt['awayTeam']['name'], nt['homeTeam']['name']
                with self.subTest(case='swapped_native_names'), \
                        self.assertRaisesRegex(ValueError, 'FIXTURE_MAPPING_REJECTED'):
                    run(*_with_mapping(mapping, swapped_native_names), fixture)

    def test_rejects_cross_league_fixture_and_history_substitution(self):
        for code, other in (('SP1', 'I1'), ('I1', 'SP1')):
            with self.subTest(code=code, other=other):
                e_code, raw_code, at_code, fixture_code = setup(code)
                e_other, raw_other, _, fixture_other = setup(other)
                payload_code, mapping_code, history_code, _ = sample(code)
                payload_other, mapping_other, _, _ = sample(other)
                current_code = corner_csv(history_code)

                with self.subTest(case='cross_league_native_payload'), \
                        self.assertRaisesRegex(ValueError, 'SOURCE_COMPETITION_REJECTED'):
                    ev, raw, at = evidence(payload_other, mapping_code, current_code, now=NOW)
                    run(replace(ev, sources=(*e_code.sources[:-1], *ev.sources)), raw, at, fixture_code)

                mixed_payload = deepcopy(payload_code)
                mixed_payload['matches'][0]['competition'] = deepcopy(payload_other['competition'])
                with self.subTest(case='single_cross_league_match_competition'), \
                        self.assertRaisesRegex(ValueError, 'SOURCE_COMPETITION_REJECTED'):
                    ev, raw, at = evidence(mixed_payload, mapping_code, current_code, now=NOW)
                    run(replace(ev, sources=(*e_code.sources[:-1], *ev.sources)), raw, at, fixture_code)

                cross_mapping = deepcopy(mapping_code)
                cross_mapping['source_competition_id'] = mapping_other['source_competition_id']
                with self.subTest(case='cross_league_mapping_source_id'), \
                        self.assertRaisesRegex(ValueError, 'MAPPING_SOURCE_REJECTED'):
                    ev, raw, at = evidence(payload_code, cross_mapping, current_code, now=NOW)
                    run(replace(ev, sources=(*e_code.sources[:-1], *ev.sources)), raw, at, fixture_code)

                cross_tz_mapping = deepcopy(mapping_code)
                cross_tz_mapping['timezone'] = mapping_other['timezone']
                with self.subTest(case='cross_league_mapping_timezone'), \
                        self.assertRaisesRegex(ValueError, 'MAPPING_REJECTED'):
                    ev, raw, at = evidence(payload_code, cross_tz_mapping, current_code, now=NOW)
                    run(replace(ev, sources=(*e_code.sources[:-1], *ev.sources)), raw, at, fixture_code)

                with self.subTest(case='cross_league_tournament_id'), \
                        self.assertRaisesRegex(ValueError, 'EVIDENCE_SCOPE_REJECTED'):
                    run(replace(e_code, tournament_id=e_other.tournament_id), raw_code, at_code, fixture_code)

                foreign_fixture_id = f'9{fixture_other}'
                with self.subTest(case='cross_league_fixture_id'), \
                        self.assertRaisesRegex(ValueError, 'FIXTURE_NOT_FOUND'):
                    run(e_code, raw_code, at_code, foreign_fixture_id)

                cross_csv_name = e_other.sources[-1][0]
                _, cur_data, cur_pin, cur_at = e_code.sources[-1]
                with self.subTest(case='cross_league_history_filename'), \
                        self.assertRaisesRegex(ValueError, 'HISTORY_SOURCE_REJECTED'):
                    run(replace(e_code, sources=(*e_code.sources[:-1], (cross_csv_name, cur_data, cur_pin, cur_at))),
                        raw_code, at_code, fixture_code)

                cross_div = cur_data.replace(f'{code},'.encode(), f'{other},'.encode(), 1)
                with self.subTest(case='cross_league_history_div'), \
                        self.assertRaisesRegex(ValueError, 'HISTORY_ROW_REJECTED'):
                    run(update_current(e_code, cross_div), raw_code, at_code, fixture_code)

                with self.subTest(case='cross_league_calendar_bytes'), \
                        self.assertRaisesRegex(ValueError, 'CALENDAR_BINDING_REJECTED'):
                    run(replace(e_code, calendar=e_other.calendar, calendar_sha256=e_other.calendar_sha256),
                        raw_code, at_code, fixture_code)

                self.assertNotEqual(raw_code, raw_other)

    def test_forecast_identity_binds_league_fixture_and_team_orientation(self):
        results = {}
        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                payload, mapping, history, fixture = sample(code)
                current = corner_csv(history)
                e, raw, at = evidence(payload, mapping, current, now=NOW)
                older = setup(code)[0].sources[:-1]
                e = replace(e, sources=(*older, *e.sources))
                base = run(e, raw, at, fixture)
                results[code] = base

                self.assertNotIn('forecast_id', base)
                self.assertEqual(base['fixture']['competition'], code)
                self.assertEqual(base['fixture']['provider'], 'football-data.org')
                self.assertEqual(base['fixture']['fixture_id'], fixture)
                base_pin = base['evidence_sha256']
                self.assertEqual(base_pin, fingerprint(encoded({k: v for k, v in base.items() if k != 'evidence_sha256'})))

                # Swap home/away on both the target fixture and its reverse fixture so all 380 pairs stay unique.
                swapped_payload = deepcopy(payload)
                target = next(m for m in swapped_payload['matches'] if str(m['id']) == fixture)
                rev = next(m for m in swapped_payload['matches']
                           if m['homeTeam']['id'] == target['awayTeam']['id']
                           and m['awayTeam']['id'] == target['homeTeam']['id'])
                target['homeTeam'], target['awayTeam'] = target['awayTeam'], target['homeTeam']
                rev['homeTeam'], rev['awayTeam'] = rev['awayTeam'], rev['homeTeam']
                swapped_current = current
                if rev['status'] == 'FINISHED':
                    names = {b['source_team_id']: b['history_name'] for b in mapping['team_bindings']}
                    old_h, old_a = names[str(rev['awayTeam']['id'])], names[str(rev['homeTeam']['id'])]
                    new_h, new_a = old_a, old_h
                    swapped_current = current.replace(
                        f',{old_h},{old_a},'.encode(), f',{new_h},{new_a},'.encode(), 1)
                    rev['score']['fullTime'] = {
                        'home': rev['score']['fullTime']['away'],
                        'away': rev['score']['fullTime']['home'],
                    }
                    h_g, a_g = rev['score']['fullTime']['home'], rev['score']['fullTime']['away']
                    rev['score']['winner'] = ('HOME_TEAM' if h_g > a_g else 'AWAY_TEAM' if a_g > h_g else 'DRAW')
                    swapped_current = swapped_current.replace(
                        f',{new_h},{new_a},1,0,H,'.encode(), f',{new_h},{new_a},0,1,A,'.encode(), 1)
                ev_s, raw_s, at_s = evidence(swapped_payload, mapping, swapped_current, now=NOW)
                ev_s = replace(ev_s, sources=(*older, *ev_s.sources))
                swapped = run(ev_s, raw_s, at_s, fixture)

                self.assertEqual(swapped['fixture']['fixture_id'], fixture)
                self.assertEqual(swapped['fixture']['home'], base['fixture']['away'])
                self.assertEqual(swapped['fixture']['away'], base['fixture']['home'])
                self.assertEqual(swapped['fixture']['home_id'], base['fixture']['away_id'])
                self.assertEqual(swapped['fixture']['away_id'], base['fixture']['home_id'])
                self.assertNotEqual(swapped['evidence_sha256'], base_pin)
                self.assertNotEqual(swapped['native_sha256'], base['native_sha256'])

                # Verify determinism when source ordering changes.
                reordered = run(replace(e, sources=e.sources[::-1]), raw, at, fixture)
                self.assertEqual(reordered['evidence_sha256'], base_pin)
                self.assertEqual(reordered['model_input_sha256'], base['model_input_sha256'])

        self.assertNotEqual(results['SP1']['evidence_sha256'], results['I1']['evidence_sha256'])
        self.assertNotEqual(results['SP1']['calendar_sha256'], results['I1']['calendar_sha256'])
        self.assertNotEqual(results['SP1']['mapping_sha256'], results['I1']['mapping_sha256'])
        self.assertNotEqual(results['SP1']['native_sha256'], results['I1']['native_sha256'])
        self.assertNotEqual(results['SP1']['timezone'], results['I1']['timezone'])

    def test_consistent_history_name_swap_changes_identity_without_rejection(self):
        # Documents current gap: if mapping and CSVs both swap two history_names consistently,
        # structural reconciliation passes (normalization_authenticated=False) with a new identity.
        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                payload, mapping, history, fixture = sample(code)
                current = corner_csv(history)
                e_base, raw_base, at_base = setup(code)[:3]
                base = run(e_base, raw_base, at_base, fixture)

                target = next(m for m in payload['matches'] if str(m['id']) == fixture)
                home_id, away_id = str(target['homeTeam']['id']), str(target['awayTeam']['id'])
                swapped_map = deepcopy(mapping)
                h = next(b for b in swapped_map['team_bindings'] if b['source_team_id'] == home_id)
                a = next(b for b in swapped_map['team_bindings'] if b['source_team_id'] == away_id)
                h_name, a_name = h['history_name'], a['history_name']
                h['history_name'], a['history_name'] = a_name, h_name

                def _swap_csv_names(data):
                    sentinel = b'__SWAP_SENTINEL__'
                    return (data.replace(h_name.encode(), sentinel)
                                .replace(a_name.encode(), h_name.encode())
                                .replace(sentinel, a_name.encode()))

                swapped_current = _swap_csv_names(current)
                swapped_older = tuple(
                    (name, swapped_data, fingerprint(swapped_data), receipt)
                    for name, data, _, receipt in e_base.sources[:-1]
                    for swapped_data in (_swap_csv_names(data),)
                )
                ev, raw, at = evidence(payload, swapped_map, swapped_current, now=NOW)
                swapped = run(replace(ev, sources=(*swapped_older, *ev.sources)), raw, at, fixture)

                self.assertEqual(swapped['state'], 'RESEARCH_ONLY')
                self.assertFalse(swapped['provenance_authenticated'])
                self.assertEqual(swapped['fixture']['home'], a_name)
                self.assertEqual(swapped['fixture']['away'], h_name)
                self.assertNotEqual(swapped['mapping_sha256'], base['mapping_sha256'])
                self.assertNotEqual(swapped['model_input_sha256'], base['model_input_sha256'])
                self.assertNotEqual(swapped['evidence_sha256'], base['evidence_sha256'])
