"""Synthetic saved-input coverage of the private shooting capture command."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modelfc import si_shooting_capture as command
from modelfc.acquisition_storage import Store, encoded, fingerprint, private_store
from tests.test_recent_shooting import inputs, score
from tests.test_spain_italy_goals import NOW


class ShootingCaptureTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.store = self.root / 'private'
        self.store.mkdir(mode=0o700)
        network = patch('socket.socket', side_effect=AssertionError('network'))
        network.start()
        self.addCleanup(network.stop)

    def args(self, code='SP1', change=None):
        evidence, key, native = inputs(code, change)
        history_name, history, _, history_at = evidence.sources[0]
        calendar = json.loads(evidence.calendar)
        fixture = next(row for row in calendar['matches'] if row['fixture_id'] == key)
        names = {row['source_team_id']: row['history_name']
                 for row in json.loads(evidence.mapping)['team_bindings']}
        args = [
            '--enabled', '--store', str(self.store), '--competition', code,
            '--provenance', 'SUPPLIED', '--season-year', str(evidence.season_year),
            '--selected-day', evidence.selected_day.isoformat(), '--fixture-id', key,
            '--home', names[fixture['home_id']], '--away', names[fixture['away_id']],
            '--kickoff', fixture['kickoff'],
            '--native-retrieved-at', native['native_retrieved_at'].isoformat(),
            '--history-retrieved-at', history_at.isoformat(),
        ]
        for option, name, raw in (
            ('native', 'native.json', native['native']),
            ('calendar', 'calendar.json', evidence.calendar),
            ('mapping', 'mapping.json', evidence.mapping),
            ('history', history_name, history),
        ):
            path = self.root / name
            path.write_bytes(raw)
            args.extend(['--' + option, str(path), '--' + option + '-sha256', fingerprint(raw)])
        return args

    def invoke(self, args, *, at=NOW, times=None):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch.object(
            command.recent_shooting.goals, '_now', return_value=at, side_effect=times
        ):
            status = command.main(args)
        return status, json.loads(out.getvalue() or err.getvalue())

    def assert_held(self, args, **kwargs):
        self.assertEqual(self.invoke(args, **kwargs),
                         (1, {'state': 'HELD', 'provider_requests': 0}))

    def test_disabled_does_not_read_inputs_or_open_store(self):
        with patch.object(command, '_capture', side_effect=AssertionError('disabled')):
            self.assertEqual(self.invoke([]), (0, {'state': 'DISABLED', 'provider_requests': 0}))

    def test_both_leagues_capture_and_verified_replay_after_kickoff(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                args = self.args(code)
                status, result = self.invoke(args)
                self.assertEqual(status, 0)
                self.assertEqual(result['state'], 'RECORDED')
                self.assertEqual(result['provenance'], 'SUPPLIED')
                self.assertEqual(result['provider_requests'], 0)
                self.assertEqual(set(result['forecasts']), {'goals', 'recent'})
                self.assertEqual(result['receipt_sha256'], fingerprint(encoded(result['receipt'])))
                with patch.object(command.recent_shooting, 'capture',
                                  side_effect=AssertionError('refit')), patch.object(
                    Store, 'put', side_effect=AssertionError('rewrite')
                ):
                    self.assertEqual(self.invoke(args, at=NOW + timedelta(days=1)), (0, result))

    def test_rejects_bad_pins_provenance_identity_and_store(self):
        args = self.args()
        for option, value in (
            ('--calendar-sha256', '0' * 64), ('--native-sha256', '0' * 64),
            ('--mapping-sha256', '0' * 64), ('--history-sha256', '0' * 64),
            ('--provenance', 'SYNTHETIC'), ('--home', 'Unreviewed'), ('--fixture-id', '9999'),
            ('--kickoff', (NOW + timedelta(minutes=31)).isoformat()),
            ('--native-retrieved-at', '2026-10-22T11:50:00'),
        ):
            with self.subTest(option=option):
                self.assert_held(args + [option, value])
                self.assertFalse(list(self.store.iterdir()))
        self.store.chmod(0o755)
        self.assert_held(args)
        self.assertFalse(list(self.store.iterdir()))

    def test_conflicting_inputs_and_corrupt_pair_are_held_without_refit(self):
        args = self.args()
        status, result = self.invoke(args)
        self.assertEqual(status, 0)
        pair_path = self.store / ('shotpair-' + result['receipt']['key'] + '.json')
        original = pair_path.read_bytes()
        with patch.object(command.recent_shooting, 'capture', side_effect=AssertionError('refit')):
            self.assert_held(args + ['--history-retrieved-at', NOW.isoformat()])
            self.assertEqual(pair_path.read_bytes(), original)
            # Even a valid storage envelope cannot replace the pair covered by the receipt.
            pair = json.loads(original)['record']
            pair['forecasts']['recent']['home'] = 10
            pair_path.write_bytes(encoded(dict(record=pair, sha256=fingerprint(encoded(pair)))))
            self.assert_held(args)

    def test_missed_cutoff_and_late_receipt_are_held(self):
        args = self.args()
        kickoff = NOW + timedelta(minutes=30)
        self.assert_held(args, at=kickoff)
        self.assertFalse(list(self.store.iterdir()))
        # Preflight, freeze, goal recheck, pair write, pair observation, receipt observation.
        self.assert_held(args, times=[NOW] * 5 + [kickoff])
        self.assertTrue(list(self.store.glob('shotreceipt-*')))
        self.assertFalse(list(self.store.glob('shotcomplete-*')))
        receipt = json.loads(next(self.store.glob('shotreceipt-*')).read_bytes())['record']
        with self.assertRaisesRegex(ValueError, 'CAPTURE_INCOMPLETE'):
            score(self.store, dict(receipt=receipt, receipt_sha256=fingerprint(encoded(receipt))))
        with patch.object(command.recent_shooting, 'capture', side_effect=AssertionError('refit')):
            self.assert_held(args)

    def test_missing_completion_or_claim_never_reconstructed(self):
        args = self.args()
        status, result = self.invoke(args)
        self.assertEqual(status, 0)
        key = result['receipt']['key']
        self.assertEqual(score(self.store, result)['state'], 'RESEARCH_ONLY')
        (self.store / f'shotcomplete-{key}.json').unlink()
        with self.assertRaisesRegex(ValueError, 'CAPTURE_INCOMPLETE'):
            score(self.store, result)
        with patch.object(command.recent_shooting, 'capture', side_effect=AssertionError('refit')):
            self.assert_held(args)
            (self.store / f'shotclaim-{key}.json').unlink()
            with self.assertRaisesRegex(ValueError, 'CAPTURE_INCOMPLETE'):
                score(self.store, result)
            self.assert_held(args)
        self.assertTrue((self.store / f'shotreceipt-{key}.json').exists())

    def test_uncertain_completion_is_held_even_if_visible(self):
        args = self.args()
        put = Store.put

        def fail_after_completion(ledger, name, record):
            result = put(ledger, name, record)
            if name.startswith('shotcomplete-'):
                raise OSError('simulated failure after link')
            return result

        with patch.object(Store, 'put', fail_after_completion):
            self.assert_held(args)
        self.assertTrue(list(self.store.glob('shotcomplete-*')))
        self.assertTrue(list(self.store.glob('shothold-*')))
        receipt = json.loads(next(self.store.glob('shotreceipt-*')).read_bytes())['record']
        with self.assertRaisesRegex(ValueError, 'CAPTURE_INCOMPLETE'):
            score(self.store, dict(receipt=receipt, receipt_sha256=fingerprint(encoded(receipt))))
        with patch.object(command.recent_shooting, 'capture', side_effect=AssertionError('refit')):
            self.assert_held(args)

    def test_invalid_shots_and_busy_store(self):
        args = self.args(change=lambda lines: lines.__setitem__(1, lines[1][:-1] + '99'))
        with private_store(self.store) as ledger:
            command.fcntl.flock(ledger.fd, command.fcntl.LOCK_EX | command.fcntl.LOCK_NB)
            self.assert_held(args)
            self.assertFalse(list(self.store.iterdir()))
        self.assert_held(args)
        self.assertFalse(list(self.store.glob('shotpair-*')))
        self.assertTrue(list(self.store.glob('shotclaim-*')))
