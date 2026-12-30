"""Saved-evidence tests for the offline SP1/I1 projection command."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from io import BytesIO, StringIO, TextIOWrapper
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modelfc import recent_shooting, shooting_quality, si_shooting_settlement as command
from modelfc.acquisition_storage import Store, encoded, fingerprint
from tests import test_recent_shooting, test_si_shooting_capture
from tests.test_spain_italy_goals import NOW


class ShootingSettlementTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.store = self.root / 'private'
        self.store.mkdir(mode=0o700)
        self.manifest = self.root / 'manifest.json'
        self.now = NOW + timedelta(hours=5)
        clock = patch.object(command, 'datetime', wraps=datetime)
        clock.start().now.return_value = self.now
        self.addCleanup(clock.stop)
        for mock in (
            patch('socket.socket', side_effect=AssertionError('network')),
            patch.object(recent_shooting.outcomes, '_now', return_value=self.now),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def evidence(self, code, *, synthetic=False):
        if synthetic:
            capture = test_recent_shooting.freeze(self.store, test_recent_shooting.inputs(code))
        else:
            helper = test_si_shooting_capture.ShootingCaptureTests
            status, capture = helper.invoke(self, helper.args(self, code))
            self.assertEqual(status, 0)
        receipt = capture['receipt']
        pair = json.loads((self.store / f"shotpair-{receipt['key']}.json").read_bytes())['record']
        fixture = pair['baseline']['frozen']['fixture']
        kickoff = recent_shooting.timestamp(fixture['kickoff'])
        result = dict(fixture=fixture, period='REGULATION', status='FT', home_goals=2,
                      away_goals=1, completed_at=(kickoff + timedelta(hours=2)).isoformat(),
                      retrieved_at=(kickoff + timedelta(hours=3)).isoformat(), source_sha256='c' * 64)
        entry = dict(fixture_id=fixture['fixture_id'], season_year=2026, receipt=receipt,
                     receipt_sha256=capture['receipt_sha256'])
        return result, self.save_final(entry, result, f'{code}.json')

    def save_final(self, entry, result, name):
        raw = encoded(result)
        (self.root / name).write_bytes(raw)
        return dict(entry, result_file=name, result_sha256=fingerprint(raw))

    def args(self, code, entries, *, as_of=None):
        raw = encoded(dict(competition=code, as_of=as_of or self.now.isoformat(), entries=entries))
        self.manifest.write_bytes(raw)
        return ['--enabled', '--store', str(self.store), '--manifest', str(self.manifest),
                '--manifest-sha256', fingerprint(raw)]

    def invoke(self, args):
        out, err = BytesIO(), StringIO()
        with TextIOWrapper(out) as stdout, redirect_stdout(stdout), redirect_stderr(err):
            status = command.main(args)
            return status, out.getvalue(), err.getvalue()

    def assert_held(self, args):
        status, out, err = self.invoke(args)
        self.assertEqual((status, out, json.loads(err)),
                         (1, b'', dict(state='HELD', provider_requests=0)))

    def test_disabled_and_missing_enabled_inputs(self):
        with patch.object(command, 'directory', side_effect=AssertionError('disabled reads')):
            status, raw, err = self.invoke(['--manifest', '/absent'])
            self.assertEqual((status, json.loads(raw), err),
                             (0, dict(state='DISABLED', provider_requests=0), ''))
        self.assert_held(['--enabled'])

    def test_both_leagues_emit_canonical_projection_and_replay_without_writes(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                result, entry = self.evidence(code)
                args = self.args(code, [entry, entry])
                before = {path.name: path.read_bytes() for path in self.store.iterdir()}
                with patch.object(Store, 'put', side_effect=AssertionError('write')), patch.object(
                    recent_shooting.goals, 'consume', side_effect=AssertionError('refit')
                ):
                    status, raw, err = self.invoke(args)
                    self.assertEqual((status, err), (0, ''))
                    self.assertEqual(self.invoke(args), (0, raw, ''))
                row = recent_shooting.settle(
                    self.store, entry['receipt'], entry['receipt_sha256'], encoded(result),
                    result_sha256=entry['result_sha256'], season=2026, enabled=True,
                )
                self.assertEqual(raw, encoded(dict(version=recent_shooting.VERSION,
                                                  competition=code, as_of=self.now.isoformat(),
                                                  rows=[row])))
                self.assertEqual(shooting_quality._prospective(raw, code, self.now)['paired_fixtures'], 1)
                self.assertEqual(before, {path.name: path.read_bytes() for path in self.store.iterdir()})

    def test_missing_bad_or_cross_fixture_evidence_holds_batch(self):
        result, entry = self.evidence('SP1')
        for change in (
            dict(result_file='absent.json'), dict(result_file='../SP1.json'),
            dict(result_sha256='0' * 64), dict(receipt_sha256='0' * 64),
            dict(receipt=dict(entry['receipt'], key='0' * 64)),
            dict(fixture_id='different'), dict(season_year=2025),
        ):
            with self.subTest(change=change):
                self.assert_held(self.args('SP1', [entry, dict(entry, **change)]))
        for field in ('completed_at', 'retrieved_at'):
            with self.subTest(missing=field):
                incomplete = dict(result)
                del incomplete[field]
                self.assert_held(self.args('SP1', [self.save_final(entry, incomplete, 'missing.json')]))
        for changes in (dict(period='EXTRA_TIME'), dict(status='SCHEDULED'),
                        dict(completed_at=result['fixture']['kickoff'])):
            with self.subTest(changes=changes):
                invalid = self.save_final(entry, dict(result, **changes), 'invalid.json')
                self.assert_held(self.args('SP1', [invalid]))
        self.assert_held(self.args('I1', [entry]))
        self.assert_held(self.args('E1', [entry]))
        self.assert_held(self.args('SP1', []))
        self.assert_held(self.args('SP1', [entry], as_of=result['completed_at']))
        self.assert_held(self.args('SP1', [entry], as_of=(self.now + timedelta(seconds=1)).isoformat()))
        self.assert_held(self.args('SP1', [entry]) + ['--manifest-sha256', '0' * 64])
        # The manifest identity is unchanged, but the result names another opponent.
        swapped = dict(result, fixture=dict(result['fixture'], away='Other'))
        self.assert_held(self.args('SP1', [self.save_final(entry, swapped, 'other.json')]))

    def test_two_valid_finals_for_one_fixture_are_held_in_either_order(self):
        result, entry = self.evidence('SP1')
        conflict = self.save_final(entry, dict(result, home_goals=0), 'conflict.json')
        self.assert_held(self.args('SP1', [entry, conflict]))
        self.assert_held(self.args('SP1', [conflict, entry]))

    def test_synthetic_and_incomplete_capture_are_excluded(self):
        _, synthetic = self.evidence('I1', synthetic=True)
        self.assert_held(self.args('I1', [synthetic]))
        _, entry = self.evidence('SP1')
        key = entry['receipt']['key']
        args = self.args('SP1', [entry])
        (self.store / f'shotcomplete-{key}.json').unlink()
        self.assert_held(args)
