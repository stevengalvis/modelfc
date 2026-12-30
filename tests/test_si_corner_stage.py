"""Offline staging and compatibility with the pinned quality reader."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modelfc import acquisition_storage, model_performance, recurring_corner_settlement, si_corner_stage
from modelfc.acquisition_storage import encoded, fingerprint


def row(fid='1', settled=True):
    return dict(id=fid, kickoff='2025-01-01T10:00:00+00:00', expected=[5, 4],
                probabilities=[0.8, 0.6, 0.4, 0.2] * 2, actual=[5, 4] if settled else None,
                forecast_sha256='a' * 64, result_sha256='b' * 64 if settled else None)


class StageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.source = root / 'source'
        self.stage = root / 'stage'
        self.source.mkdir(mode=0o700)
        self.stage.mkdir(mode=0o700)
        self.path = self.source / 'report.json'

    def report(self, rows, *, date='2025-01-02T00:00:00+00:00', holds=None):
        def section(code, rows, holds):
            batch = dict(version=model_performance.SI_VERSION, competition=code, rows=rows)
            return dict(batch=batch, batch_sha256=fingerprint(encoded(batch)), holds=holds)
        return dict(version=recurring_corner_settlement.VERSION, state='PLANNED', as_of=date,
                    plan_sha256='c' * 64, provider_requests=0,
                    competitions=dict(E0=[], SP1=section('SP1', rows, holds or {}),
                                      I1=section('I1', [row('2')], {})))

    def save(self, report, *, inner_pin=None):
        raw = encoded(dict(report=report, sha256=inner_pin or fingerprint(encoded(report)))) + b'\n'
        self.path.write_bytes(raw)
        self.path.chmod(0o600)
        return fingerprint(raw)

    def stage_pin(self, pin, code='SP1'):
        return si_corner_stage.run(self.path, self.stage, competition=code,
                                   report_sha256=pin, enabled=True)

    def test_pins_reader_and_exact_replay(self):
        pin = self.save(self.report([row()]))
        receipt = self.stage_pin(pin)
        snapshot = self.stage / receipt['snapshot']
        payload = snapshot / 'sp1-corner-quality.json'
        digest = snapshot / 'sp1-corner-quality.sha256'
        self.assertEqual(receipt['state'], 'STAGED')
        original = payload.stat()
        self.assertEqual(digest.read_bytes(), receipt['batch_sha256'].encode('ascii'))
        self.assertEqual(receipt['batch_sha256'], fingerprint(payload.read_bytes()))
        self.assertEqual(payload.stat().st_mode & 0o777, 0o400)
        self.assertEqual(snapshot.stat().st_mode & 0o777, 0o700)

        # The installed reader requires root-owned 0440 files. Translate only
        # those install-specific attributes for this private reader fixture.
        def local_read(fd, name, limit, *, owner, mode):
            self.assertEqual((owner, mode), (0, 0o440))
            return acquisition_storage.read_file(fd, name, limit, owner=os.geteuid(), mode=0o400)

        with patch.object(model_performance, 'directory',
                          side_effect=lambda _: acquisition_storage.directory(snapshot)), \
                patch.object(model_performance, 'read_file', side_effect=local_read):
            result = model_performance._si(model_performance._si_projection('SP1'), 'SP1',
                                           datetime.now(timezone.utc))
            self.assertEqual(result[0]['competition'], 'SP1')
        self.assertEqual(self.stage_pin(pin)['state'], 'EXISTING')
        self.assertEqual(payload.stat().st_ino, original.st_ino)
        self.assertEqual(payload.stat().st_mtime_ns, original.st_mtime_ns)
        self.assertEqual(self.stage_pin(pin, 'I1')['state'], 'STAGED')

    def test_invalid_reports_leave_stage_empty(self):
        good = self.report([row()])
        cases = [
            (good, None, '0' * 64),
            (good, '0' * 64, None),
            ({**good, 'state': 'HOLD'}, None, None),
            ({**good, 'provider_requests': False}, None, None),
            ({**good, 'as_of': '2025-01-01T10:00:00Z'}, None, None),
            ({**good, 'as_of': '2025-01-02T00:00:00'}, None, None),
            ({**good, 'as_of': '9999-01-02T00:00:00Z'}, None, None),
            (self.report([row(settled=False)]), None, None),
            (self.report([row()], holds={'1': 'RESULT_HELD'}), None, None),
            (self.report([], holds={'1': 'RESULT_MISSING'}), None, None),
            (self.report([], holds={'1': 'UNKNOWN'}), None, None),
            (self.report([row(), row()]), None, None),
            (self.report([row('2'), row()]), None, None),
        ]
        swapped = deepcopy(good)
        swapped['competitions']['SP1'] = good['competitions']['I1']
        cases.append((swapped, None, None))
        bad_batch = deepcopy(good)
        bad_batch['competitions']['SP1']['batch_sha256'] = '0' * 64
        cases.append((bad_batch, None, None))
        for report, inner, outer in cases:
            with self.subTest(report=report, inner=inner, outer=outer):
                pin = self.save(report, inner_pin=inner)
                with self.assertRaises(ValueError):
                    self.stage_pin(outer or pin)
                self.assertEqual(list(self.stage.iterdir()), [])

    def test_progression_conflicts_and_league_isolation(self):
        pending = self.report([row(settled=False)], holds={'1': 'RESULT_MISSING',
                                                          '3': 'HELD_FIXTURE_CONFLICT'})
        self.stage_pin(self.save(pending))
        with self.assertRaisesRegex(ValueError, 'STALE_OR_CONFLICTING_REPORT'):
            self.stage_pin(self.save(self.report([row()])))
        cutoff = '2025-01-03T00:00:00Z'
        with self.assertRaisesRegex(ValueError, 'FORECAST_CONFLICT'):
            self.stage_pin(self.save(self.report([dict(row(), expected=[4, 4])], date=cutoff)))
        settled = self.report([row()], date=cutoff)
        self.stage_pin(self.save(settled))
        later = '2025-01-04T00:00:00Z'
        for rows, holds in (([], {}), ([row(settled=False)], {'1': 'RESULT_HELD'}),
                            ([dict(row(), result_sha256='d' * 64)], {})):
            with self.assertRaisesRegex(ValueError, 'SETTLED_ROW_CONFLICT'):
                self.stage_pin(self.save(self.report(rows, date=later, holds=holds)))
        self.stage_pin(self.save(self.report([row(), row('2')], date=later)))
        with self.assertRaisesRegex(ValueError, 'STALE_OR_CONFLICTING_REPORT'):
            self.stage_pin(self.save(settled))
        self.stage_pin(self.save(pending), 'I1')
        self.assertEqual(len(list(self.stage.iterdir())), 4)

    def test_pending_forecast_survives_omission_and_changed_reentry(self):
        pending = self.report([row(settled=False)], holds={'1': 'RESULT_MISSING'})
        self.stage_pin(self.save(pending))
        for holds in ({}, {'1': 'CAPTURE_HELD'}):
            omitted = self.report([], date='2025-01-03T00:00:00Z', holds=holds)
            with self.assertRaisesRegex(ValueError, 'PENDING_ROW_MISSING'):
                self.stage_pin(self.save(omitted))
        later = '2025-01-04T00:00:00Z'
        changed = dict(row(), forecast_sha256='c' * 64)
        with self.assertRaisesRegex(ValueError, 'FORECAST_CONFLICT'):
            self.stage_pin(self.save(self.report([changed], date=later)))
        self.assertEqual(len(list(self.stage.iterdir())), 1)
        self.assertEqual(self.stage_pin(self.save(self.report([row()], date=later)))['state'], 'STAGED')

    def test_private_paths_concurrent_replay_and_tamper(self):
        self.assertEqual(si_corner_stage.run('/missing', '/missing')['state'], 'DISABLED')
        pin = self.save(self.report([row()]))
        self.stage.chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'PRIVATE_STORE_REJECTED'):
            self.stage_pin(pin)
        self.stage.chmod(0o700)
        alias = self.source / 'alias.json'
        alias.symlink_to(self.path)
        with self.assertRaises(OSError):
            si_corner_stage.run(alias, self.stage, competition='SP1', report_sha256=pin, enabled=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            receipts = list(pool.map(self.stage_pin, [pin, pin]))
        self.assertCountEqual([receipt['state'] for receipt in receipts], ['STAGED', 'EXISTING'])
        snapshot = self.stage / receipts[0]['snapshot']
        digest = snapshot / 'sp1-corner-quality.sha256'
        digest.unlink()
        with self.assertRaises(FileNotFoundError):
            self.stage_pin(pin)

    def test_publication_failure_can_retry(self):
        pin = self.save(self.report([row()]))
        with patch.object(si_corner_stage.os, 'rename', side_effect=OSError('publish failed')):
            with self.assertRaisesRegex(OSError, 'publish failed'):
                self.stage_pin(pin)
        self.assertEqual(list(self.stage.iterdir()), [])
        self.assertEqual(self.stage_pin(pin)['state'], 'STAGED')


if __name__ == '__main__':
    unittest.main()
