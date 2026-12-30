"""Synthetic, provider-free tests for independently pinned corner quality."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modelfc import model_performance as quality
from modelfc.acquisition_storage import encoded, fingerprint


NOW = datetime(2026, 10, 23, 12, tzinfo=timezone.utc)


def row(**changes):
    value = dict(id='fixture-1', kickoff=(NOW-timedelta(hours=3)).isoformat(),
                 expected=[4.0, 6.0], probabilities=[.8, .7, .6, .5, .4, .3, .2, .1],
                 actual=[5, 4], forecast_sha256='a'*64, result_sha256='b'*64)
    value.update(changes)
    return value


def document(competition='SP1', rows=None):
    return dict(version=quality.SI_VERSION, competition=competition,
                rows=[row()] if rows is None else rows)


class SpainItalyCornerQualityTests(unittest.TestCase):
    def test_scoring_and_counts_for_each_league(self):
        for competition in ('SP1', 'I1'):
            with self.subTest(competition=competition):
                pending = row(id='fixture-2', actual=None, result_sha256=None)
                upcoming = row(id='fixture-3', kickoff=(NOW+timedelta(days=1)).isoformat(),
                               actual=None, result_sha256=None)
                group, = quality._si(encoded(document(competition, [row(), pending, upcoming])), competition, NOW)
                self.assertEqual((group['unique_fixtures'], group['settled_fixtures'],
                                  group['unresolved_fixtures'], group['upcoming_fixtures']), (3, 1, 1, 1))
                self.assertEqual(group['saved_probability_targets'], 24)
                self.assertEqual(group['probability_scores']['sample_count'], 8)
                self.assertAlmostEqual(group['probability_scores']['brier_score'],
                                       sum((p-y)**2 for p, y in zip(row()['probabilities'], [1, 1, 0, 0, 1, 0, 0, 0]))/8)
                self.assertAlmostEqual(group['probability_scores']['log_loss'],
                                       -sum(math.log(p if y else 1-p) for p, y in
                                            zip(row()['probabilities'], [1, 1, 0, 0, 1, 0, 0, 0]))/8)
                self.assertEqual(group['team_count_sample_count'], 2)
                self.assertEqual(group['team_corner_mae'], 1.5)
                self.assertAlmostEqual(group['team_corner_rmse'], math.sqrt(2.5))
                self.assertEqual(group['competition'], competition)
                self.assertNotIn('fixture-1', json.dumps(group))
                self.assertNotIn('sha256', json.dumps(group))

    def test_unsettled_empty_and_probability_boundaries(self):
        pending = row(actual=None, result_sha256=None)
        group, = quality._si(encoded(document(rows=[pending])), 'SP1', NOW)
        self.assertIsNone(group['probability_scores']['brier_score'])
        self.assertIsNone(group['probability_scores']['log_loss'])
        self.assertIsNone(group['team_corner_mae'])
        self.assertIsNone(group['team_corner_rmse'])
        self.assertEqual(quality._si(encoded(document(rows=[])), 'SP1', NOW), [])
        group, = quality._si(encoded(document(rows=[row(probabilities=[1, 1, 0, 0]*2)])), 'SP1', NOW)
        self.assertTrue(math.isfinite(group['probability_scores']['log_loss']))

    def test_rejects_invalid_or_noncanonical_data(self):
        invalid_rows = [
            row(id=''), row(id=1), row(kickoff='2026-10-23'),
            row(kickoff='2026-10-23T09:00:00+01:00'), row(kickoff='2026-02-30T09:00:00Z'),
            row(kickoff=NOW.isoformat()), row(kickoff=(NOW+timedelta(seconds=1)).isoformat()),
            row(expected=[True, 4]), row(expected=[-1, 4]), row(expected=[1001, 4]),
            row(expected=[4]), row(probabilities=[.5]*7), row(probabilities=[.5]*7+[1.1]),
            row(probabilities=[.1, .2, .1, .1, .5, .4, .3, .2]),
            row(probabilities=[.5, .4, .3, .2, .1, .2, .1, .1]),
            row(probabilities=[.5]*7+[True]), row(actual=[1, False]), row(actual=[1, -1]),
            row(actual=[1, 1001]), row(actual=[1, 2.0]), row(forecast_sha256='A'*64),
            row(forecast_sha256=None), row(result_sha256=None),
            row(actual=None, result_sha256='b'*64), row(extra=1),
        ]
        missing = row()
        del missing['actual']
        invalid_rows.append(missing)
        for invalid in invalid_rows:
            with self.subTest(invalid=invalid):
                with self.assertRaises(Exception):
                    quality._si(encoded(document(rows=[invalid])), 'SP1', NOW)
        bad_documents = [dict(document(), version='wrong'), dict(document(), competition='I1'),
                         dict(document(), extra=True), dict(document(), rows={}),
                         document(rows=[row(), row()])]
        for value in bad_documents:
            with self.subTest(value=value), self.assertRaises(Exception):
                quality._si(encoded(value), 'SP1', NOW)
        for raw in (encoded(document())+b'\n', b'{"competition":"SP1","competition":"SP1"}',
                    b'{"bad":NaN}', b'[]'):
            with self.subTest(raw=raw), self.assertRaises(Exception):
                quality._si(raw, 'SP1', NOW)
        self.assertEqual(len(quality._si(encoded(document(rows=[row(kickoff='2026-10-23T09:00:00Z')])), 'SP1', NOW)), 1)

    def test_pinned_files_require_both_exact_valid_bytes(self):
        raw = encoded(document())
        pin = fingerprint(raw).encode()
        for files, expected in (({}, FileNotFoundError),
                                ({'sp1-corner-quality.json': raw}, ValueError),
                                ({'sp1-corner-quality.sha256': pin}, ValueError),
                                ({'sp1-corner-quality.json': raw, 'sp1-corner-quality.sha256': b'0'*64}, ValueError),
                                ({'sp1-corner-quality.json': raw, 'sp1-corner-quality.sha256': pin+b'\n'}, ValueError)):
            def read_file(fd, name, limit, *, owner, mode):
                self.assertEqual((owner, mode), (0, 0o440))
                if name not in files:
                    raise FileNotFoundError
                return files[name]
            with self.subTest(files=files), patch.object(quality, 'directory', return_value=123), \
                    patch.object(quality.os, 'close') as close, patch.object(quality, 'read_file', side_effect=read_file):
                with self.assertRaises(expected):
                    quality._si_projection('SP1')
                close.assert_called_once_with(123)
        files = {'sp1-corner-quality.json': raw, 'sp1-corner-quality.sha256': pin}
        with patch.object(quality, 'directory', return_value=123), patch.object(quality.os, 'close'), \
                patch.object(quality, 'read_file', side_effect=lambda fd, name, limit, **kw: files[name]):
            self.assertEqual(quality._si_projection('SP1'), raw)

    def test_storage_rejects_unsafe_files(self):
        raw = encoded(document())
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder)
            payload = parent / 'sp1-corner-quality.json'
            pin = parent / 'sp1-corner-quality.sha256'
            payload.write_bytes(raw)
            pin.write_bytes(fingerprint(raw).encode())
            payload.chmod(0o440)
            pin.chmod(0o440)
            actual_directory = quality.directory
            actual_read_file = quality.read_file
            def local_read(fd, name, limit, *, owner, mode):
                self.assertEqual(owner, 0)
                return actual_read_file(fd, name, limit, owner=os.geteuid(), mode=mode)
            with patch.object(quality, 'directory', side_effect=lambda path: actual_directory(parent)), \
                    patch.object(quality, 'read_file', side_effect=local_read):
                self.assertEqual(quality._si_projection('SP1'), raw)
                payload.chmod(0o660)
                with self.assertRaises(ValueError):
                    quality._si_projection('SP1')
                payload.unlink()
                payload.symlink_to(pin)
                with self.assertRaises(OSError):
                    quality._si_projection('SP1')

    def test_read_isolated_failures_and_existing_groups(self):
        existing = dict(market='CORNER', unique_fixtures=1)
        report = dict(forecasts=[dict(competition='E1')], markets=[existing])
        def source(code):
            return encoded(document('I1'))
        with patch.object(quality.performance, 'read', return_value=deepcopy(report)), \
                patch.object(quality, '_projection', side_effect=FileNotFoundError), \
                patch.object(quality, '_si_projection', side_effect=source), \
                patch.object(quality, 'datetime') as clock, \
                patch('socket.socket', side_effect=AssertionError):
            clock.now.return_value = NOW
            output = quality.read('/var/lib/modelfc/state')
        self.assertEqual([g['competition'] for g in output['groups']], ['E1', 'E1', 'I1'])
        self.assertIn(['SP1', 'CORNER', 'READ_FAILED'], output['unavailable'])
        self.assertIn(['E0', 'CORNER', 'NOT_PROJECTED'], output['unavailable'])
        self.assertNotIn(['I1', 'CORNER', 'READ_FAILED'], output['unavailable'])

    def test_read_missing_and_empty_are_separate(self):
        with patch.object(quality.performance, 'read', side_effect=ValueError), \
                patch.object(quality, '_projection', side_effect=FileNotFoundError), \
                patch.object(quality, '_si_projection', side_effect=[FileNotFoundError, encoded(document('I1', []))]):
            output = quality.read('/var/lib/modelfc/state')
        self.assertIn(['SP1', 'CORNER', 'NOT_PROJECTED'], output['unavailable'])
        self.assertIn(['I1', 'CORNER', 'NO_EVIDENCE'], output['unavailable'])
        self.assertIn(['E1', 'CORNER', 'READ_FAILED'], output['unavailable'])


if __name__ == '__main__':
    unittest.main()
