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
from tests.test_spain_italy_corner_forecast import NOW, corner_csv, setup
from tests.test_spain_italy_goals import evidence as build_evidence, sample


class SettlementTests(unittest.TestCase):
    def make_capture(self, code='SP1', *, late=False, skip=False, now=NOW, fixture_id=None,
                     corners=None):
        # Use private tmpfs fixtures for real O_TMPFILE publication on rootless
        # runners whose overlay-backed default temp directory lacks support.
        parent = '/dev/shm' if os.access('/dev/shm', os.W_OK | os.X_OK) else None
        temp = TemporaryDirectory(dir=parent)
        self.addCleanup(temp.cleanup)
        path = Path(temp.name)
        kwargs = dict(count=10, older_rows=False) if skip else {}
        if fixture_id is None:
            evidence, native, received, fixture_id = setup(code, now=now, **kwargs)
        else:
            payload, mapping, history, orig_id = sample(code, now=now, count=10 if skip else 200)
            target_int = int(fixture_id)
            for row in payload['matches']:
                if str(row['id']) == orig_id:
                    row['id'] = target_int
                    break
            current = corner_csv(history)
            base_evidence, native, received = build_evidence(payload, mapping, current, now=now)
            header, *rows = current.splitlines()
            older = []
            for year in range(base_evidence.season_year - 4, base_evidence.season_year):
                season_rows = [
                    row.replace(str(base_evidence.season_year).encode() + b',',
                                str(year).encode() + b',', 1)
                    for row in rows
                ] if not skip else []
                data = b'\n'.join([header, *season_rows]) + b'\n'
                older.append((f'{code}_{year % 100:02d}{(year + 1) % 100:02d}.csv',
                              data, fingerprint(data), received))
            evidence = replace(base_evidence, sources=(*older, *base_evidence.sources))
            fixture_id = str(target_int)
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
                      corners={'home': 0, 'away': 7} if corners is None else corners)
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

    def test_identical_fixture_ids_across_leagues_and_cross_league_isolation(self):
        shared_id = '990001'
        sp_entry, _, sp_result = self.make_capture(
            'SP1', fixture_id=shared_id, corners={'home': 4, 'away': 3})
        it_entry, _, it_result = self.make_capture(
            'I1', fixture_id=shared_id, corners={'home': 1, 'away': 6})
        sp_neighbor, _, sp_n_result = self.make_capture(
            'SP1', fixture_id='990002', corners={'home': 5, 'away': 2})
        it_neighbor, _, it_n_result = self.make_capture(
            'I1', fixture_id='990003', corners={'home': 3, 'away': 5})
        sp_ev, it_ev = self.pin(sp_result), self.pin(it_result)
        sp_n_ev, it_n_ev = self.pin(sp_n_result), self.pin(it_n_result)

        for code, target, ev, neighbor, n_ev, expected_corners, other_target, other_ev in (
            ('SP1', sp_entry, sp_ev, sp_neighbor, sp_n_ev, [4, 3], it_entry, it_ev),
            ('I1', it_entry, it_ev, it_neighbor, it_n_ev, [1, 6], sp_entry, sp_ev),
        ):
            with self.subTest(code=code):
                batch = self.settle(
                    replace(target, results=(ev,)),
                    replace(neighbor, results=(n_ev,)),
                    code=code,
                )
                self.assertEqual(batch.holds, ())
                rows = json.loads(batch.raw)['rows']
                self.assertEqual([r['id'] for r in rows], [shared_id, neighbor.fixture_id])
                self.assertEqual(rows[0]['actual'], expected_corners)
                self.assertEqual(rows[0]['result_sha256'], ev[1])
                self.assertEqual(rows[1]['result_sha256'], n_ev[1])

                cross = self.settle(
                    replace(other_target, results=(other_ev,)),
                    replace(neighbor, results=(n_ev,)),
                    code=code,
                )
                self.assertEqual(cross.holds, ((shared_id, 'CAPTURE_HELD'),))
                cross_rows = json.loads(cross.raw)['rows']
                self.assertEqual([r['id'] for r in cross_rows], [neighbor.fixture_id])
                self.assertEqual(cross_rows[0], rows[1])

                with patch.object(settlement, 'private_store',
                                  side_effect=AssertionError('store read')):
                    with self.assertRaisesRegex(ValueError, 'DUPLICATE_FIXTURE'):
                        self.settle(
                            replace(target, results=(ev,)),
                            replace(other_target, results=(other_ev,)),
                            code=code,
                        )

    def test_repinned_wrong_league_finals_hold_only_target(self):
        shared_id = '990001'
        fixtures = {
            'SP1': self.make_capture('SP1', fixture_id=shared_id, corners={'home': 4, 'away': 3}),
            'I1': self.make_capture('I1', fixture_id=shared_id, corners={'home': 1, 'away': 6}),
        }
        neighbors = {
            'SP1': self.make_capture('SP1', fixture_id='990002', corners={'home': 5, 'away': 2}),
            'I1': self.make_capture('I1', fixture_id='990003', corners={'home': 3, 'away': 5}),
        }
        for code, other in (('SP1', 'I1'), ('I1', 'SP1')):
            entry, _, result = fixtures[code]
            _, _, other_result = fixtures[other]
            neighbor, _, n_result = neighbors[code]
            n_ev = self.pin(n_result)
            baseline_neighbor = json.loads(
                self.settle(replace(neighbor, results=(n_ev,)), code=code).raw)['rows'][0]

            wrong_finals = (
                ('genuine_other_league', self.pin(other_result)),
                ('flipped_competition', self.pin({
                    **result,
                    'fixture': {**result['fixture'], 'competition': other},
                })),
            )
            for label, bad_ev in wrong_finals:
                with self.subTest(code=code, case=label):
                    a = replace(entry, results=(bad_ev,))
                    b = replace(neighbor, results=(n_ev,))
                    batch = self.settle(a, b, code=code)
                    self.assertEqual(batch, self.settle(b, a, code=code))
                    self.assertEqual(batch.holds, ((shared_id, 'RESULT_HELD'),))
                    rows = json.loads(batch.raw)['rows']
                    self.assertEqual([r['id'] for r in rows], [shared_id, neighbor.fixture_id])
                    self.assertIsNone(rows[0]['actual'])
                    self.assertIsNone(rows[0]['result_sha256'])
                    self.assertEqual(rows[1], baseline_neighbor)

    def test_duplicate_evidence_no_double_counting_and_duplicate_entries_rejected(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                entry, _, result = self.make_capture(code, fixture_id='990001',
                                                     corners={'home': 2, 'away': 4})
                neighbor, _, n_result = self.make_capture(code, fixture_id='990002',
                                                          corners={'home': 6, 'away': 1})
                ev, n_ev = self.pin(result), self.pin(n_result)
                single = self.settle(replace(entry, results=(ev,)),
                                     replace(neighbor, results=(n_ev,)), code=code)
                duplicated = self.settle(replace(entry, results=(ev, ev, ev)),
                                         replace(neighbor, results=(n_ev, n_ev)), code=code)
                self.assertEqual(duplicated, single)
                self.assertEqual(duplicated.holds, ())
                rows = json.loads(duplicated.raw)['rows']
                self.assertEqual([r['id'] for r in rows], ['990001', '990002'])
                self.assertEqual([r['actual'] for r in rows], [[2, 4], [6, 1]])

                alt_store = replace(entry, store_dir=neighbor.store_dir, results=(ev,))
                with patch.object(settlement, 'private_store',
                                  side_effect=AssertionError('store read')):
                    with self.assertRaisesRegex(ValueError, 'DUPLICATE_FIXTURE'):
                        self.settle(replace(entry, results=(ev,)),
                                    replace(entry, results=(ev,)), code=code)
                    with self.assertRaisesRegex(ValueError, 'DUPLICATE_FIXTURE'):
                        self.settle(replace(entry, results=(ev,)), alt_store, code=code)

    def test_conflicting_replay_preserves_neighbor_and_store_integrity(self):
        shared_id = '990001'
        fixtures = {
            'SP1': self.make_capture('SP1', fixture_id=shared_id, corners={'home': 4, 'away': 3}),
            'I1': self.make_capture('I1', fixture_id=shared_id, corners={'home': 1, 'away': 6}),
        }
        neighbors = {
            'SP1': self.make_capture('SP1', fixture_id='990002', corners={'home': 5, 'away': 2}),
            'I1': self.make_capture('I1', fixture_id='990003', corners={'home': 3, 'away': 5}),
        }
        for code, other in (('SP1', 'I1'), ('I1', 'SP1')):
            entry, _, result = fixtures[code]
            _, _, other_result = fixtures[other]
            neighbor, _, n_result = neighbors[code]
            ev, n_ev = self.pin(result), self.pin(n_result)
            prior_entry = {p.name: p.read_bytes() for p in entry.store_dir.iterdir()}
            prior_neighbor = {p.name: p.read_bytes() for p in neighbor.store_dir.iterdir()}

            clean = self.settle(replace(entry, results=(ev,)),
                                replace(neighbor, results=(n_ev,)), code=code)
            self.assertEqual(clean.holds, ())
            clean_neighbor = json.loads(clean.raw)['rows'][1]

            conflicts = (
                ('different_corners', self.pin({**result, 'corners': {'home': 8, 'away': 9}})),
                ('other_league_same_id', self.pin(other_result)),
                ('mismatched_pin', (ev[0], '0' * 64)),
            )
            for label, conflicting in conflicts:
                with self.subTest(code=code, conflict=label):
                    with patch('socket.socket', side_effect=AssertionError('network')), \
                            patch.object(forecast, 'consume', side_effect=AssertionError('refit')), \
                            patch.object(capture, '_now', side_effect=AssertionError('clock')):
                        t1 = replace(entry, results=(ev, conflicting))
                        t2 = replace(entry, results=(conflicting, ev))
                        nb = replace(neighbor, results=(n_ev,))
                        batch = self.settle(t1, nb, code=code)
                        self.assertEqual(batch, self.settle(nb, t1, code=code))
                        self.assertEqual(batch, self.settle(t2, nb, code=code))
                    self.assertEqual(batch.holds, ((shared_id, 'RESULT_HELD'),))
                    rows = json.loads(batch.raw)['rows']
                    self.assertEqual([r['id'] for r in rows], [shared_id, neighbor.fixture_id])
                    self.assertIsNone(rows[0]['actual'])
                    self.assertIsNone(rows[0]['result_sha256'])
                    self.assertEqual(rows[1], clean_neighbor)
                    self.assertEqual(prior_entry,
                                     {p.name: p.read_bytes() for p in entry.store_dir.iterdir()})
                    self.assertEqual(prior_neighbor,
                                     {p.name: p.read_bytes() for p in neighbor.store_dir.iterdir()})
