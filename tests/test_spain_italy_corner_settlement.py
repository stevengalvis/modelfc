"""Provider-free settlement of real capture records built from synthetic inputs."""
from dataclasses import replace
from datetime import timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from modelfc import spain_italy_corner_capture as capture
from modelfc import spain_italy_corner_forecast as forecast
from modelfc import spain_italy_corner_settlement as settlement
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.pl_calendar import _time
from tests.test_spain_italy_corner_forecast import NOW, setup


class SettlementTests(unittest.TestCase):
    def make_capture(self, code='SP1', *, late=False, skip=False, now=NOW):
        # Use private tmpfs fixtures for real O_TMPFILE publication on rootless
        # runners whose overlay-backed default temp directory lacks support.
        parent = '/dev/shm' if os.access('/dev/shm', os.W_OK | os.X_OK) else None
        temp = TemporaryDirectory(dir=parent)
        self.addCleanup(temp.cleanup)
        path = Path(temp.name)
        kwargs = dict(count=10, older_rows=False) if skip else {}
        evidence, native, received, fixture_id = setup(code, now=now, **kwargs)
        completed = now + timedelta(minutes=30) if late else now
        with patch.object(forecast, '_now', return_value=now), \
                patch.object(capture, '_now', side_effect=[now, now, completed]):
            saved = capture.capture(path, evidence, fixture_id, native=native,
                                    native_sha256=fingerprint(native), native_retrieved_at=received,
                                    enabled=True)
        record = saved['forecast']
        kickoff = _time(record['fixture']['kickoff'])
        result = dict(fixture=record['fixture'], season_year=record['season_year'],
                      local_date=record['history_before_exclusive'], status='FINISHED',
                      period='REGULATION', completed_at=(kickoff + timedelta(hours=2)).isoformat(),
                      retrieved_at=(kickoff + timedelta(hours=3)).isoformat(),
                      corners={'home': 0, 'away': 7})
        return settlement.SettlementInput(fixture_id, path, saved['forecast_sha256']), record, result

    def settle(self, *entries, code='SP1', **kwargs):
        return settlement.settle(code, entries, **{
            'enabled': True, 'as_of': NOW + timedelta(days=1), **kwargs,
        })

    @staticmethod
    def pin(value):
        raw = encoded(value)
        return raw, fingerprint(raw)

    def test_exact_canonical_output_and_read_only_replay(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                entry, record, result = self.make_capture(code)
                prior = {p.name: p.read_bytes() for p in entry.store_dir.iterdir()}
                evidence = self.pin(result)
                with patch('socket.socket', side_effect=AssertionError('network')), \
                        patch.object(forecast, 'consume', side_effect=AssertionError('refit')), \
                        patch.object(capture, '_now', side_effect=AssertionError('clock')):
                    batch = self.settle(replace(entry, results=(evidence,)), code=code)
                    self.assertEqual(batch, self.settle(
                        replace(entry, results=(evidence, evidence)), code=code))
                home, away = (record['prediction'][side] for side in ('home', 'away'))
                expected = encoded(dict(version='si-corners-v1', competition=code, rows=[dict(
                    id=entry.fixture_id, kickoff=record['fixture']['kickoff'],
                    expected=[home['expected_corners'], away['expected_corners']],
                    probabilities=[line['over'] for team in (home, away) for line in team['lines']],
                    actual=[0, 7], forecast_sha256=entry.forecast_sha256,
                    result_sha256=evidence[1],
                )]))
                self.assertEqual(batch, settlement.SettlementBatch(expected, fingerprint(expected), ()))
                self.assertEqual(prior, {p.name: p.read_bytes() for p in entry.store_dir.iterdir()})

    def test_local_date_and_utc_normalization_with_held_neighbor(self):
        now = NOW.replace(hour=22, minute=15)
        entry, record, result = self.make_capture(now=now)
        kickoff = _time(record['fixture']['kickoff'])
        self.assertNotEqual(kickoff.date().isoformat(), result['local_date'])
        offset = timezone(timedelta(hours=2))
        result['fixture'] = {**result['fixture'], 'kickoff': kickoff.astimezone(offset).isoformat()}
        entry = replace(entry, results=(self.pin(result),))
        missing = replace(entry, fixture_id='missing')
        batch = self.settle(missing, entry)
        self.assertEqual(batch, self.settle(entry, missing))
        row, = json.loads(batch.raw)['rows']
        self.assertEqual(row['kickoff'], kickoff.isoformat())
        self.assertEqual(row['actual'], [result['corners'][s] for s in ('home', 'away')])
        self.assertEqual(batch.holds, (('missing', 'CAPTURE_HELD'),))

    def test_missing_conflicting_and_invalid_results_stay_pending(self):
        entry, _, result = self.make_capture()
        valid = self.pin(result)
        for candidates in ((), ((valid[0], '0' * 64),), (valid, (valid[0], '0' * 64)),
                           (valid, self.pin({**result, 'corners': {'home': 1, 'away': 2}})),
                           ((valid[0] + b' ', fingerprint(valid[0] + b' ')),),
                           ((b'{"status":1,"status":2}', fingerprint(b'{"status":1,"status":2}')),)):
            with self.subTest(candidates=candidates):
                batch = self.settle(replace(entry, results=candidates))
                row, = json.loads(batch.raw)['rows']
                self.assertIsNone(row['actual'])
                self.assertIsNone(row['result_sha256'])
                self.assertEqual(batch.holds, ((entry.fixture_id,
                    'RESULT_HELD' if candidates else 'RESULT_MISSING'),))

    def test_result_validation(self):
        entry, _, result = self.make_capture()
        fixture = result['fixture']
        for field, value in (
            ('fixture', {**fixture, 'competition': 'I1'}),
            ('fixture', {**fixture, 'fixture_id': 'other'}),
            ('fixture', {**fixture, 'provider': 'other'}),
            ('fixture', {**fixture, 'home': fixture['away'], 'away': fixture['home']}),
            ('fixture', {**fixture, 'away_id': '99999'}),
            ('fixture', {**fixture, 'kickoff': NOW.isoformat()}),
            ('local_date', (NOW.date() - timedelta(days=1)).isoformat()),
            ('season_year', result['season_year'] - 1),
            ('status', 'IN_PLAY'), ('period', 'EXTRA_TIME'),
            ('completed_at', fixture['kickoff']),
            ('completed_at', result['completed_at'].split('+')[0]),
            ('retrieved_at', NOW.isoformat()),
            ('retrieved_at', (NOW + timedelta(days=2)).isoformat()),
            ('corners', {'home': -1, 'away': 1}), ('corners', {'home': True, 'away': 1}),
            ('corners', {'home': 2.0, 'away': 1}), ('corners', {'home': 2}),
        ):
            with self.subTest(field=field, value=value):
                batch = self.settle(replace(entry, results=(self.pin({**result, field: value}),)))
                self.assertEqual(batch.holds, ((entry.fixture_id, 'RESULT_HELD'),))
                self.assertIsNone(json.loads(batch.raw)['rows'][0]['actual'])

    def test_missing_tampered_late_skipped_and_unpinned_captures_held(self):
        entry, _, _ = self.make_capture()
        late, _, _ = self.make_capture(late=True)
        skipped, _, _ = self.make_capture(skip=True)
        for candidate in (late, skipped, replace(entry, store_dir=entry.store_dir / 'missing'),
                          replace(entry, forecast_sha256='0' * 64),
                          replace(entry, fixture_id='different')):
            with self.subTest(candidate=candidate):
                batch = self.settle(candidate)
                self.assertEqual(json.loads(batch.raw)['rows'], [])
                self.assertEqual(batch.holds, ((candidate.fixture_id, 'CAPTURE_HELD'),))
        self.assertEqual(self.settle(entry, code='I1').holds, ((entry.fixture_id, 'CAPTURE_HELD'),))
        self.assertEqual(self.settle(entry, as_of=NOW - timedelta(seconds=1)).holds,
                         ((entry.fixture_id, 'CAPTURE_HELD'),))
        completion = entry.store_dir / capture.COMPLETION
        completion.unlink()
        self.assertEqual(self.settle(entry).holds, ((entry.fixture_id, 'CAPTURE_HELD'),))
        completion.write_bytes(b'{}')
        completion.chmod(0o600)
        self.assertEqual(self.settle(entry).holds, ((entry.fixture_id, 'CAPTURE_HELD'),))

    def test_disabled_unsupported_and_duplicate_inputs_stop_before_reads(self):
        entry = settlement.SettlementInput('id', Path('/missing'), '0' * 64)
        with patch.object(settlement, 'private_store', side_effect=AssertionError('store read')):
            for kwargs, error in (({'enabled': False}, 'OPT_IN_REQUIRED'),
                                  ({'code': 'E1'}, 'COMPETITION_REJECTED')):
                with self.assertRaisesRegex(ValueError, error):
                    self.settle(entry, **kwargs)
            with self.assertRaisesRegex(ValueError, 'DUPLICATE_FIXTURE'):
                self.settle(entry, entry)
