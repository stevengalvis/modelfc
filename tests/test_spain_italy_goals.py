"""Synthetic native calendars and CSVs; no genuine provider acceptance."""
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from modelfc import goal_totals, spain_italy_goals as consumer
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.providers.football_data_org_saved import normalize
from tests.test_football_data_org_saved import cancellation_inputs, inputs as native_inputs, wire
from tests.test_five_league_readiness import e0, e1
from modelfc.five_league_readiness import report

NOW = datetime(2026, 10, 22, 12, tzinfo=timezone.utc)


def sample(code='SP1', now=NOW, count=200, *, quarantine=False):
    if quarantine:
        payload, mapping, _ = cancellation_inputs(code)
    else:
        payload, mapping = native_inputs(code)
    year = now.year if now.month >= 7 else now.year - 1
    mapping['season_year'] = year
    payload['filters']['season'] = str(year)
    names = {int(t['source_team_id']): t['history_name'] for t in mapping['team_bindings']}
    for row in payload['matches']:
        row['season']['startDate'] = f'{year}-08-01'
        row['season']['endDate'] = f'{year + 1}-05-31'
        row['utcDate'] = (now + timedelta(days=1)).isoformat()
    scheduled = [row for row in payload['matches'] if row['status'] != 'CANCELLED']
    played = scheduled[:count]
    lines = ['Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR']
    for i, row in enumerate(played):
        kickoff = now - timedelta(days=22 - i // 10)
        row.update(utcDate=kickoff.isoformat(), status='FINISHED')
        row['score'].update(fullTime={'home': 1, 'away': 0}, winner='HOME_TEAM')
        local = kickoff.astimezone(ZoneInfo(mapping['timezone'])).date()
        lines.append(f"{code},{local:%d/%m/%Y},{names[row['homeTeam']['id']]},{names[row['awayTeam']['id']]},1,0,H")
    payload['resultSet']['played'] = count
    homes = Counter(r['homeTeam']['id'] for r in played)
    aways = Counter(r['awayTeam']['id'] for r in played)
    target = next((r for r in scheduled[count:]
                   if homes[r['homeTeam']['id']] >= 5 and aways[r['awayTeam']['id']] >= 5), scheduled[count])
    target['utcDate'] = (now + timedelta(minutes=30)).isoformat()
    return payload, mapping, ('\n'.join(lines) + '\n').encode(), str(target['id'])


def evidence(payload, mapping, history, now=NOW, *, native_at=None, csv_at=None,
             provenance='SYNTHETIC', quarantine=False):
    native_at = now - timedelta(minutes=10) if native_at is None else native_at
    csv_at = now - timedelta(minutes=5) if csv_at is None else csv_at
    code, year = mapping['competition'], mapping['season_year']
    raw, contract = wire(payload), wire(mapping)
    source = (f'{code}_{year % 100:02d}{(year + 1) % 100:02d}.csv', history, fingerprint(history), csv_at)
    day = now.astimezone(ZoneInfo(mapping['timezone'])).date()
    e = normalize(raw, source_sha256=fingerprint(raw), retrieved_at=native_at,
        mapping=contract, mapping_sha256=fingerprint(contract), competition=code,
        season_year=year, selected_day=day, as_of=now, sources=(source,), provenance=provenance,
        quarantine_rayo_athletic=quarantine)
    return e, raw, native_at


def run(e, raw, at, fixture, **kwargs):
    return consumer.consume(e, fixture, native=raw, native_sha256=fingerprint(raw),
                            native_retrieved_at=at, lines=[1.5, 2.5, 3.5], enabled=True, **kwargs)


class ConsumerTests(unittest.TestCase):
    def setUp(self):
        self.clock = patch.object(consumer, '_now', return_value=NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def test_both_leagues_offline_and_shared_model(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                payload, mapping, history, fixture = sample(code)
                e, raw, at = evidence(payload, mapping, history)
                with patch('socket.socket', side_effect=AssertionError('network')), patch.object(Path, 'write_bytes', side_effect=AssertionError('write')):
                    result = run(e, raw, at, fixture)
                    frozen = consumer.prepare(e, fixture, native=raw, native_sha256=fingerprint(raw), native_retrieved_at=at, enabled=True)
                self.assertEqual(result['forecast_id'], frozen.record_id)
                self.assertEqual(result['frozen']['aggregates']['history_matches'], 200)
                self.assertEqual(result['frozen']['history_sha256'], frozen.history_sha256)
                self.assertEqual(set(result['frozen']['sources']), {fingerprint(raw), fingerprint(history), e.mapping_sha256})
                self.assertEqual(result['calendar_sha256'], e.calendar_sha256)
                self.assertEqual(result['market_qualification'], 'UNQUALIFIED')
                self.assertFalse(result['validated']); self.assertFalse(result['live']); self.assertFalse(result['provenance_authenticated'])
                self.assertEqual(result['provider_requests'], 0)
                self.assertAlmostEqual(sum(result['btts'].values()), 1)
                for market in result['full_time_match_totals']:
                    self.assertEqual((market['over'], market['under']), goal_totals.probabilities(frozen.home_rate, frozen.away_rate, market['line']))
                self.assertNotIn('prices', result)

    def test_opt_in_identity_and_bound_evidence(self):
        payload, mapping, history, fixture = sample()
        e, raw, at = evidence(payload, mapping, history)
        for changed in (replace(e, provenance='UNKNOWN'), replace(e, tournament_id=23),
                        replace(e, stage='PLAYOFF'), replace(e, selected_day=e.selected_day - timedelta(days=1)),
                        replace(e, calendar_sha256='0'*64), replace(e, mapping_sha256='0'*64),
                        replace(e, calendar=None), replace(e, sources=()),
                        replace(e, sources=((e.sources[0][0], history, '0'*64, e.sources[0][3]),))):
            with self.subTest(changed=changed), self.assertRaises(ValueError): run(changed, raw, at, fixture)
        with self.assertRaises(ValueError): consumer.prepare(e, fixture, native=raw, native_sha256=fingerprint(raw), native_retrieved_at=at)
        with self.assertRaises(ValueError): run(e, raw, at, 'unknown')
        with self.assertRaises(ValueError): consumer.prepare(e, fixture, native=raw, native_sha256='0'*64, native_retrieved_at=at, enabled=True)
        with self.assertRaisesRegex(ValueError, 'FIXTURE_NOT_PREMATCH'):
            run(e, raw, at, str(payload['matches'][0]['id']))
        altered = json.loads(e.calendar); altered['matches'][0]['goals'] = [5, 0]
        altered = encoded(altered)
        with self.assertRaises(ValueError): run(replace(e, calendar=altered, calendar_sha256=fingerprint(altered)), raw, at, fixture)

    def test_quarantine_binds_exact_reviewed_evidence(self):
        payload, mapping, history, fixture = sample(quarantine=True)
        e, raw, at = evidence(payload, mapping, history, quarantine=True)
        with self.assertRaisesRegex(ValueError, '^UNFINISHED_SCORE_REJECTED$'):
            run(e, raw, at, fixture)
        with self.assertRaisesRegex(ValueError, '^QUARANTINE_OPT_IN_REJECTED$'):
            run(e, raw, at, fixture, quarantine_rayo_athletic=1)
        result = run(e, raw, at, fixture, quarantine_rayo_athletic=True)
        self.assertEqual(result['frozen']['aggregates']['history_matches'], 200)
        self.assertEqual(result['calendar_sha256'], e.calendar_sha256)
        changed_raw = raw + b'\n'
        for source, pin, receipt, error in (
            (changed_raw, fingerprint(changed_raw), at, 'CALENDAR_BINDING_REJECTED'),
            (raw, fingerprint(raw), at - timedelta(seconds=1), 'CALENDAR_BINDING_REJECTED'),
            (raw, '0' * 64, at, 'SOURCE_PIN_REJECTED'),
        ):
            with self.subTest(error=error, receipt=receipt), self.assertRaisesRegex(ValueError, error):
                consumer.prepare(e, fixture, native=source, native_sha256=pin, native_retrieved_at=receipt,
                                 enabled=True, quarantine_rayo_athletic=True)
        with self.assertRaisesRegex(ValueError, 'CALENDAR_BINDING_REJECTED'):
            run(replace(e, calendar_sha256='0' * 64), raw, at, fixture, quarantine_rayo_athletic=True)

    def test_quarantine_keeps_prior_cancellation_unresolved(self):
        payload, mapping, history, fixture = sample(quarantine=True)
        row = next(row for row in payload['matches'] if row['id'] == 564698)
        row['utcDate'] = '2026-10-10T18:00:00Z'
        e, raw, at = evidence(payload, mapping, history, quarantine=True)
        gate, _, _ = consumer.calendar(e, NOW)
        self.assertEqual(gate['reason'], 'CALENDAR_PRIOR_UNRESOLVED')
        with patch.object(goal_totals, 'freeze', side_effect=AssertionError('unexpected freeze')):
            with self.assertRaisesRegex(ValueError, '^CALENDAR_NOT_ELIGIBLE$'):
                run(e, raw, at, fixture, quarantine_rayo_athletic=True)

    def test_chronology_receipts_and_freshness(self):
        payload, mapping, history, fixture = sample()
        e, raw, at = evidence(payload, mapping, history)
        for receipt in (None, NOW + timedelta(seconds=1), NOW.replace(tzinfo=None), NOW - timedelta(days=15)):
            entry = (*e.sources[0][:3], receipt)
            with self.subTest(receipt=receipt), self.assertRaises((ValueError, TypeError)):
                run(replace(e, sources=(entry,)), raw, at, fixture)
        for receipt in (None, NOW + timedelta(seconds=1), NOW.replace(tzinfo=None), NOW - timedelta(hours=7)):
            with self.subTest(receipt=receipt), self.assertRaises((ValueError, TypeError)):
                run(e, raw, receipt, fixture)
        stale_e, stale_raw, stale_at = evidence(payload, mapping, history, native_at=NOW - timedelta(hours=7))
        with self.assertRaisesRegex(ValueError, 'CALENDAR_NOT_ELIGIBLE'):
            run(stale_e, stale_raw, stale_at, fixture)
        with patch.object(consumer, '_now', return_value=NOW + timedelta(hours=1)), self.assertRaises(ValueError):
            run(e, raw, at, fixture)
        with patch.object(consumer, '_now', side_effect=(NOW, NOW + timedelta(hours=1))), self.assertRaisesRegex(ValueError, 'FIXTURE_NOT_PREMATCH'):
            run(e, raw, at, fixture)
        # The CSV receipt must be after each fixture kickoff even on the same local day.
        entry = (*e.sources[0][:3], NOW - timedelta(days=10))
        with self.assertRaises(ValueError): run(replace(e, sources=(entry,)), raw, at, fixture)
        with self.assertRaises(ValueError):
            evidence(payload, mapping, history, native_at=NOW - timedelta(days=10))

    def test_stale_results_cannot_be_refreshed_by_new_receipts(self):
        payload, mapping, history, fixture = sample()
        for row in payload['matches'][:200]:
            row['utcDate'] = (datetime.fromisoformat(row['utcDate']) - timedelta(days=20)).isoformat()
        lines = history.decode().splitlines()
        for index in range(1, len(lines)):
            fields = lines[index].split(',')
            fields[1] = (datetime.strptime(fields[1], '%d/%m/%Y') - timedelta(days=20)).strftime('%d/%m/%Y')
            lines[index] = ','.join(fields)
        history = ('\n'.join(lines) + '\n').encode()
        e, raw, at = evidence(payload, mapping, history)
        with self.assertRaisesRegex(ValueError, 'GOAL_HISTORY_STALE'):
            run(e, raw, at, fixture)

    def test_reconciliation_duplicates_coverage_and_scores(self):
        payload, mapping, history, fixture = sample()
        lines = history.splitlines(keepends=True)
        bad_histories = [b''.join(lines[:-1]), history + lines[-1],
                         history.replace(b',1,0,H', b',0,1,A', 1),
                         history.replace(b'SP1,', b'I1,', 1),
                         history.replace(b',1,0,H', b',1,0,A', 1),
                         history + lines[-1].replace(b'2026,', b'2025,', 1)]
        for bad in bad_histories:
            e, raw, at = evidence(payload, mapping, bad)
            with self.subTest(bad=bad[-80:]), self.assertRaises(ValueError): run(e, raw, at, fixture)
        bad = deepcopy(payload)
        bad['matches'][0]['homeTeam'], bad['matches'][0]['awayTeam'] = bad['matches'][0]['awayTeam'], bad['matches'][0]['homeTeam']
        # Strict native/calendar pair validation rejects the altered identity.
        with self.assertRaises(ValueError): evidence(bad, mapping, history)
        bad = deepcopy(payload); bad['matches'][0].update(status='POSTPONED')
        bad['matches'][0]['score'].update(fullTime={'home': None, 'away': None}, winner=None)
        bad['resultSet']['played'] -= 1
        e, raw, at = evidence(bad, mapping, history)
        with self.assertRaises(ValueError): run(e, raw, at, fixture)

    def test_cold_start_and_bad_lines(self):
        payload, mapping, history, fixture = sample(count=30)
        e, raw, at = evidence(payload, mapping, history)
        with self.assertRaises(ValueError): run(e, raw, at, fixture)
        payload, mapping, history, _ = sample(count=100)
        played = payload['matches'][:100]
        homes = Counter(r['homeTeam']['id'] for r in played)
        aways = Counter(r['awayTeam']['id'] for r in played)
        target = next(r for r in payload['matches'][100:]
                      if homes[r['homeTeam']['id']] < 5 or aways[r['awayTeam']['id']] < 5)
        target['utcDate'] = (NOW + timedelta(minutes=30)).isoformat()
        e, raw, at = evidence(payload, mapping, history)
        with self.assertRaisesRegex(ValueError, 'VENUE_HISTORY'):
            run(e, raw, at, str(target['id']))
        payload, mapping, history, fixture = sample()
        e, raw, at = evidence(payload, mapping, history)
        for lines in ([], [2], [2.5, 2.5], [float('nan')], [2.5]*21):
            with self.subTest(lines=lines), self.assertRaises(ValueError):
                consumer.consume(e, fixture, native=raw, native_sha256=fingerprint(raw), native_retrieved_at=at, lines=lines, enabled=True)

    def test_frozen_forecast_rejects_tampered_fields(self):
        payload, mapping, history, fixture = sample()
        e, raw, at = evidence(payload, mapping, history)
        frozen = consumer.prepare(e, fixture, native=raw, native_sha256=fingerprint(raw),
                                  native_retrieved_at=at, enabled=True)
        tampered = (
            ({'home_rate': frozen.home_rate + 1e-6}, '^FROZEN_RATE_CONFLICT$'),
            ({'inputs_sha256': '0' * 64}, '^FROZEN_INPUT_HASH_CONFLICT$'),
            ({'history_sha256': '0' * 64}, '^FROZEN_INPUT_HASH_CONFLICT$'),
            ({'sources': tuple(reversed(frozen.sources))}, '^SOURCES_REJECTED$'),
            ({'version': 'invalid-version'}, '^MODEL_VERSION_REJECTED$'),
            ({'origin_record': '{}'}, '^FREEZE_CUTOFF_REJECTED$'),
            ({'frozen_at': frozen.fixture.kickoff}, '^FREEZE_CUTOFF_REJECTED$'),
        )
        for changes, error in tampered:
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, error):
                replace(frozen, **changes)

    def test_e1_e0_readiness_unchanged(self):
        pl, now = e0(); values = {'E0': pl, 'E1': e1()}
        baseline = report(values, as_of=now)
        enabled = report(values, as_of=now, spain_italy=True)
        for code in ('E0', 'E1'):
            self.assertEqual(next(r for r in baseline['leagues'] if r['competition'] == code),
                             next(r for r in enabled['leagues'] if r['competition'] == code))

    def test_public_command_and_rejection(self):
        for code, quarantine in (('SP1', False), ('I1', False), ('SP1', True)):
            payload, mapping, history, fixture = sample(code, quarantine=quarantine)
            e, raw, at = evidence(payload, mapping, history, quarantine=quarantine)
            with TemporaryDirectory() as tmp:
                root = Path(tmp)
                paths = [root / 'native.json', root / 'calendar.json', root / 'mapping.json', root / e.sources[0][0]]
                for path, data in zip(paths, (raw, e.calendar, e.mapping, history)): path.write_bytes(data)
                args = ['--enabled', '--competition', code, '--season-year', '2026', '--selected-day', str(e.selected_day),
                        '--fixture-id', fixture, '--native-retrieved-at', at.isoformat(),
                        '--history-retrieved-at', e.sources[0][3].isoformat(), '--provenance', 'SYNTHETIC', '--line', '2.5']
                for name, path, pin in zip(('native', 'calendar', 'mapping', 'history'), paths,
                                            (fingerprint(raw), e.calendar_sha256, e.mapping_sha256, fingerprint(history))):
                    args.extend(['--'+name, str(path), '--'+name+'-sha256', pin])
                if quarantine:
                    out, err = StringIO(), StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        self.assertEqual(consumer.main(args), 1)
                    self.assertEqual(out.getvalue(), '')
                    self.assertEqual(err.getvalue(), 'GOALS_CONSUMER_REJECTED\n')
                    args.append('--quarantine-rayo-athletic')
                before = {p: p.read_bytes() for p in paths}
                out, err = StringIO(), StringIO()
                with redirect_stdout(out), redirect_stderr(err), patch('socket.socket', side_effect=AssertionError('network')):
                    self.assertEqual(consumer.main(args), 0)
                self.assertEqual(err.getvalue(), '')
                self.assertFalse(json.loads(out.getvalue())['validated'])
                self.assertEqual({p: p.read_bytes() for p in paths}, before)
                self.assertEqual(set(root.iterdir()), set(paths))
                args[args.index('--calendar-sha256')+1] = '0'*64
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()): self.assertEqual(consumer.main(args), 1)

    def test_python_module_command(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        local = now.astimezone(ZoneInfo('Europe/Madrid'))
        year = local.year if local.month >= 7 else local.year - 1
        if not date(year, 8, 24) <= local.date() <= date(year + 1, 5, 29) or local.hour == 23:
            self.skipTest('synthetic current-day fixture is outside the normal-season test window')
        payload, mapping, history, fixture = sample(now=now)
        e, raw, at = evidence(payload, mapping, history, now)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = [root / 'native.json', root / 'calendar.json', root / 'mapping.json', root / e.sources[0][0]]
            for path, data in zip(paths, (raw, e.calendar, e.mapping, history)):
                path.write_bytes(data)
            args = [sys.executable, '-B', '-m', 'modelfc.spain_italy_goals', '--enabled',
                    '--competition', 'SP1', '--season-year', str(year), '--selected-day', str(e.selected_day),
                    '--fixture-id', fixture, '--native-retrieved-at', at.isoformat(),
                    '--history-retrieved-at', e.sources[0][3].isoformat(), '--provenance', 'SYNTHETIC', '--line', '2.5']
            for name, path, pin in zip(('native', 'calendar', 'mapping', 'history'), paths,
                                        (fingerprint(raw), e.calendar_sha256, e.mapping_sha256, fingerprint(history))):
                args.extend(['--'+name, str(path), '--'+name+'-sha256', pin])
            before = {p: p.read_bytes() for p in paths}
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
            proc = subprocess.run(args, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(json.loads(proc.stdout)['live'])
            self.assertEqual({p: p.read_bytes() for p in paths}, before)
            self.assertEqual(set(root.iterdir()), set(paths))


if __name__ == '__main__':
    unittest.main()
