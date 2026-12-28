"""Synthetic full-season responses. No genuine provider records or receipts."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import date, timedelta
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from modelfc.acquisition_storage import fingerprint
from modelfc.five_league_readiness import report
from modelfc.providers.football_data_org_saved import main, normalize
from modelfc.spain_italy_readiness import CalendarRejected
from tests.test_pl_calendar import NOW, synthetic


def inputs(code):
    seed, payload = synthetic()
    native_code, native_id, zone = {
        'SP1': ('PD', 2014, 'Europe/Madrid'),
        'I1': ('SA', 2019, 'Europe/Rome'),
    }[code]
    payload['competition'].update(code=native_code, id=native_id)
    for row in payload['matches']:
        row['competition'].update(code=native_code, id=native_id)
        row['season']['id'] = 900001
        row['score'].update(duration='REGULAR', winner=None)
        if row['homeTeam']['id'] == 1000:
            row['homeTeam']['name'] = 'Synthetic Córdoba'
        if row['awayTeam']['id'] == 1000:
            row['awayTeam']['name'] = 'Synthetic Córdoba'
    match = payload['matches'][0]
    match.update(utcDate='2026-10-15T23:30:00Z', status='FINISHED')
    match['score'].update(fullTime={'home': 2, 'away': 1}, winner='HOME_TEAM')
    payload['resultSet']['played'] = 1
    seed['team_bindings'][0]['source_name'] = 'Synthetic Córdoba'
    mapping = {
        'version': 1, 'competition': code, 'source': 'football-data.org',
        'source_competition_id': str(native_id), 'source_season_id': '900001',
        'season_year': 2026, 'timezone': zone,
        'team_bindings': [{**team, 'source_team_id': str(team['source_team_id'])}
                          for team in seed['team_bindings']],
    }
    return payload, mapping


def wire(payload):
    return json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8') + b'\n'


def convert(code='SP1', *, payload=None, mapping=None, **overrides):
    default_payload, default_mapping = inputs(code)
    payload = default_payload if payload is None else payload
    mapping = default_mapping if mapping is None else mapping
    raw = payload if isinstance(payload, bytes) else wire(payload)
    mapping = mapping if isinstance(mapping, bytes) else wire(mapping)
    args = dict(source_sha256=fingerprint(raw), retrieved_at=NOW, mapping=mapping,
                mapping_sha256=fingerprint(mapping), competition=code, season_year=2026,
                selected_day=date(2026, 10, 16), as_of=NOW, provenance='SYNTHETIC')
    args.update(overrides)
    return normalize(raw, **args)


def markets(e):
    result = report({e.competition: e}, as_of=NOW, spain_italy=True)
    return next(row['markets'] for row in result['leagues'] if row['competition'] == e.competition)


def calendar_gate(e):
    return markets(e)['btts']['gates']['calendar']


class NativeSavedTests(TestCase):
    def test_exact_native_projection_into_readiness_for_both_competitions(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code), patch('socket.socket', side_effect=AssertionError('network')):
                raw, mapping = map(wire, inputs(code))
                e = convert(code, payload=raw, mapping=mapping)
                self.assertEqual(e, convert(code, payload=raw, mapping=mapping))
                bundle = json.loads(e.calendar)
                self.assertEqual(bundle['source_payload'].encode('utf-8'), raw)
                self.assertEqual(bundle['source_sha256'], fingerprint(raw))
                self.assertEqual(e.calendar_sha256, fingerprint(e.calendar))
                self.assertEqual(e.mapping, mapping)
                self.assertEqual(e.mapping_sha256, fingerprint(mapping))
                self.assertEqual(bundle['retrieved_at'], NOW.isoformat())
                self.assertEqual((bundle['season_start'], bundle['season_end']), ('2026-08-01', '2027-05-31'))
                self.assertEqual(len(bundle['matches']), 380)
                self.assertEqual(bundle['matches'][0], {
                    'fixture_id': '2000', 'kickoff': '2026-10-15T23:30:00Z', 'matchday': 1,
                    'home_id': '1000', 'away_id': '1019', 'home_name': 'Synthetic Córdoba',
                    'away_name': 'Synthetic Provider 19', 'status': 'FT', 'goals': [2, 1],
                })
                self.assertIsNone(bundle['matches'][1]['goals'])
                for market in markets(e).values():
                    cal = market['gates']['calendar']
                    self.assertEqual(cal['state'], 'VALID')
                    self.assertEqual(cal['selected_count'], 1)
                    self.assertFalse(cal['normalization_authenticated'])
                    self.assertFalse(market['validated'])
                    self.assertFalse(market['live'])
                    self.assertEqual(market['input_state'], 'UNSUPPORTED')
                    self.assertEqual(market['capability'], 'UNQUALIFIED')

    def test_receipt_is_required_as_an_argument_and_unknown_or_old_stays_gated(self):
        with self.assertRaises(TypeError):
            normalize(b'{}', source_sha256='', mapping=b'{}', mapping_sha256='',
                      competition='SP1', season_year=2026, selected_day=NOW.date(), as_of=NOW)
        for receipt, state in ((None, 'UNKNOWN'), (NOW - timedelta(hours=7), 'STALE')):
            with self.subTest(state=state):
                e = convert(retrieved_at=receipt)
                self.assertEqual(json.loads(e.calendar)['retrieved_at'], receipt and receipt.isoformat())
                self.assertEqual(calendar_gate(e)['state'], state)
        self.assertEqual(calendar_gate(convert(provenance='UNKNOWN'))['state'], 'UNKNOWN')
        with self.assertRaisesRegex(CalendarRejected, '^CALENDAR_FUTURE$'):
            convert(retrieved_at=NOW + timedelta(seconds=1))
        with self.assertRaises(CalendarRejected):
            convert(retrieved_at=NOW - timedelta(days=3))

    def test_invalid_pins_encoding_and_scope(self):
        for options in (
            {'source_sha256': '0' * 64}, {'mapping_sha256': '0' * 64},
            {'payload': b'\xff'}, {'payload': '{}'.encode('utf-16')},
            {'mapping': b'{"version":1,"version":1}'},
            {'mapping': b'x' * 20_001}, {'payload': b'x' * 2_000_001},
            {'payload': b'{"matches":[],"matches":[]}'},
            {'competition': 'E0'}, {'season_year': True},
            {'selected_day': NOW}, {'selected_day': date(2025, 10, 16)},
            {'as_of': NOW.replace(tzinfo=None)}, {'retrieved_at': NOW.replace(tzinfo=None)},
        ):
            with self.subTest(field=next(iter(options))), self.assertRaises(CalendarRejected):
                convert(**options)

    def test_native_scope_completeness_and_exact_mapping(self):
        for case in ('root_code', 'fixture_competition', 'filter', 'pagination', 'partial',
                     'count', 'played', 'season_id', 'season_dates', 'stage', 'group',
                     'team_id', 'team_name', 'mapping_source', 'mapping_timezone',
                     'mapping_alias', 'duplicate_id', 'duplicate_pair', 'same_team', 'round'):
            payload, mapping = inputs('SP1')
            row, second = payload['matches'][:2]
            mutations = {
                'root_code': (payload['competition'], 'code', 'SA'),
                'fixture_competition': (row['competition'], 'id', 2019),
                'filter': (payload['filters'], 'matchday', 1),
                'pagination': (payload, 'pagination', {}),
                'partial': (payload, 'matches', payload['matches'][:-1]),
                'count': (payload['resultSet'], 'count', 379),
                'played': (payload['resultSet'], 'played', 2),
                'season_id': (row['season'], 'id', 900002),
                'season_dates': (row['season'], 'startDate', '2026-08-02'),
                'stage': (row, 'stage', 'PLAYOFFS'), 'group': (row, 'group', 'A'),
                'team_id': (row['homeTeam'], 'id', True),
                'team_name': (row['homeTeam'], 'name', 'Synthetic Alias'),
                'mapping_source': (mapping, 'source', 'sportmonks'),
                'mapping_timezone': (mapping, 'timezone', 'Europe/Rome'),
                'mapping_alias': (mapping['team_bindings'][1], 'history_name', 'Synthetic History 0'),
                'duplicate_id': (row, 'id', second['id']),
                'duplicate_pair': (row, 'homeTeam', second['homeTeam']),
                'same_team': (row, 'awayTeam', row['homeTeam']),
                'round': (row, 'matchday', 2),
            }
            obj, key, value = mutations[case]
            obj[key] = value
            if case == 'duplicate_pair':
                row['awayTeam'] = second['awayTeam']
            with self.subTest(case=case), self.assertRaises(CalendarRejected):
                convert(payload=payload, mapping=mapping)

    def test_only_consistent_regulation_final_scores_are_accepted(self):
        payload, _ = inputs('SP1')
        for change in (
            {'duration': 'EXTRA_TIME'}, {'duration': 'PENALTY_SHOOTOUT'}, {'duration': None},
            {'winner': 'AWAY_TEAM'}, {'winner': None}, {'fullTime': {'home': True, 'away': 1}},
            {'fullTime': {'home': 2, 'away': None}}, {'fullTime': {'home': -1, 'away': 1}},
            {'halfTime': {'home': 3, 'away': 0}},
        ):
            candidate = deepcopy(payload)
            candidate['matches'][0]['score'].update(change)
            with self.subTest(change=change), self.assertRaises(CalendarRejected):
                convert(payload=candidate)
        for status in ('TIMED', 'SCHEDULED', 'POSTPONED', 'IN_PLAY', 'AWARDED'):
            candidate = deepcopy(payload)
            candidate['matches'][0]['status'] = status
            candidate['resultSet']['played'] = 0
            with self.subTest(status=status), self.assertRaises(CalendarRejected):
                convert(payload=candidate)

    def test_cancelled_placeholder_requires_separate_quarantine(self):
        payload, mapping = inputs('SP1')
        row = payload['matches'][0]
        row.update(id=564698, status='CANCELLED')
        row['score'].update(fullTime={'home': 0, 'away': 0}, winner='DRAW')
        payload['resultSet']['played'] = 0
        with self.assertRaisesRegex(CalendarRejected, '^UNFINISHED_SCORE_REJECTED$'):
            convert(payload=payload, mapping=mapping)

        row['score'].update(fullTime={'home': None, 'away': None}, winner=None)
        e = convert(payload=payload, mapping=mapping)
        result = json.loads(e.calendar)['matches'][0]
        self.assertEqual(result['status'], 'CANCELLED')
        self.assertIsNone(result['goals'])
        self.assertEqual(calendar_gate(e)['reason'], 'CALENDAR_PRIOR_UNRESOLVED')

    def test_season_bounds_use_local_day_and_preserve_declared_dates(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                payload, _ = inputs(code)
                match = payload['matches'][0]
                match['utcDate'] = '2026-07-31T22:00:00Z'
                e = convert(code, payload=payload, selected_day=date(2026, 8, 1))
                self.assertEqual(calendar_gate(e)['selected_count'], 1)
                self.assertEqual(json.loads(e.calendar)['season_start'], '2026-08-01')
                match['utcDate'] = '2026-07-31T21:59:59Z'
                with self.assertRaisesRegex(CalendarRejected, '^FIXTURE_TIME_REJECTED$'):
                    convert(code, payload=payload)


class NativeSavedCommandTests(TestCase):
    def invoke(self, code='SP1', *, receipt=NOW.isoformat(), source_pin=None,
               mapping_pin=None, source_bytes=None, omit_receipt=False):
        raw, mapping = map(wire, inputs(code))
        if source_bytes is not None:
            raw = source_bytes
        with TemporaryDirectory() as directory:
            source_path, mapping_path = Path(directory) / 'response.bin', Path(directory) / 'mapping.json'
            source_path.write_bytes(raw)
            mapping_path.write_bytes(mapping)
            args = ['--source', str(source_path), '--source-sha256', source_pin or fingerprint(raw),
                    '--mapping', str(mapping_path), '--mapping-sha256', mapping_pin or fingerprint(mapping),
                    '--competition', code, '--season-year', '2026',
                    '--selected-day', '2026-10-16', '--as-of', NOW.isoformat(),
                    '--provenance', 'SYNTHETIC']
            if not omit_receipt:
                args.extend(['--retrieved-at', receipt])
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err), patch('socket.socket', side_effect=AssertionError('network')):
                if omit_receipt:
                    with self.assertRaises(SystemExit) as raised:
                        main(args)
                    return raised.exception.code, out.getvalue(), err.getvalue()
                status = main(args)
            self.assertEqual(source_path.read_bytes(), raw)
            self.assertEqual(mapping_path.read_bytes(), mapping)
            self.assertEqual(set(Path(directory).iterdir()), {source_path, mapping_path})
            return status, out.getvalue(), err.getvalue()

    def test_cli_matches_offline_report_for_both_leagues(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                status, out, err = self.invoke(code)
                self.assertEqual((status, err), (0, ''))
                result = json.loads(out)
                e = convert(code)
                self.assertEqual(result, report({code: e}, as_of=NOW, spain_italy=True))
                self.assertEqual(result['provider_requests'], 0)
                self.assertFalse(result['live'])
                self.assertFalse(result['validated'])
                row = next(row for row in result['leagues'] if row['competition'] == code)
                self.assertEqual(row['markets']['btts']['gates']['calendar']['state'], 'VALID')
                self.assertFalse(row['markets']['btts']['gates']['calendar']['normalization_authenticated'])

    def test_cli_unknown_old_and_missing_receipts(self):
        for receipt, expected in (('unknown', 'UNKNOWN'),
                                  ((NOW - timedelta(hours=7)).isoformat(), 'STALE')):
            with self.subTest(receipt=receipt):
                status, out, err = self.invoke(receipt=receipt)
                self.assertEqual((status, err), (0, ''))
                row = next(row for row in json.loads(out)['leagues'] if row['competition'] == 'SP1')
                self.assertEqual(row['markets']['btts']['gates']['calendar']['state'], expected)
        status, out, err = self.invoke(omit_receipt=True)
        self.assertEqual((status, out), (2, ''))
        self.assertIn('--retrieved-at', err)

    def test_cli_rejects_pins_future_naive_and_oversized_inputs(self):
        for options, reason in (
            ({'source_pin': '0' * 64}, 'SOURCE_PIN_REJECTED'),
            ({'mapping_pin': '0' * 64}, 'MAPPING_PIN_REJECTED'),
            ({'receipt': (NOW + timedelta(seconds=1)).isoformat()}, 'CALENDAR_FUTURE'),
            ({'receipt': NOW.replace(tzinfo=None).isoformat()}, 'SAVED_READINESS_REJECTED'),
            ({'source_bytes': b'x' * 2_000_001}, 'SAVED_FILE_SIZE_REJECTED'),
        ):
            with self.subTest(reason=reason):
                status, out, err = self.invoke(**options)
                self.assertEqual((status, out), (1, ''))
                self.assertEqual(json.loads(err), {'status': 'REJECTED', 'provider_requests': 0,
                                                   'reason': reason})
