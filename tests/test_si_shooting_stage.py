import tempfile
import unittest
from pathlib import Path
from datetime import timedelta
from unittest.mock import patch

from modelfc import si_shooting_stage as stage
from modelfc.acquisition_storage import fingerprint
from tests.test_recent_shooting_mcp import NOW, row, raw


class StageTest(unittest.TestCase):
    def setUp(self):
        self.source = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'projection.json'
        self.target = Path(self.enterContext(tempfile.TemporaryDirectory()))
        clock = self.enterContext(patch.object(stage, 'datetime'))
        clock.now.return_value = NOW + timedelta(days=1)
        self.enterContext(patch('socket.socket', side_effect=AssertionError('network')))

    def run_stage(self, data, code='SP1', pin=None):
        self.source.write_bytes(data)
        self.source.chmod(0o600)
        return stage.run(self.source, self.target, code, pin or fingerprint(data), enabled=True)

    def test_separate_readback_and_replay(self):
        self.assertEqual(stage.run()['state'], 'DISABLED')
        for league in ('SP1', 'I1'):
            data = raw(row(competition=league), competition=league)
            receipt = self.run_stage(data, league)
            self.assertEqual(receipt['state'], 'STAGED')
            self.assertEqual(self.run_stage(data, league)['state'], 'EXISTING')
            folder = self.target / receipt['snapshot']
            def reader(code):
                return (folder / (code.lower() + '-recent-shooting.json')).read_bytes()
            result = stage.shooting_quality.report(reader, NOW)['prospective']
            self.assertEqual(next(r for r in result if r['competition'] == league)['paired_fixtures'], 1)
            self.assertEqual((folder / (league.lower() + '-recent-shooting.sha256')).read_text(),
                             fingerprint(data))

    def test_rejections_preserve_rows(self):
        first = raw(row())
        more = row(fixture_id='two', receipt_sha256='c'*64, result_sha256='d'*64)
        self.run_stage(first)
        later = (NOW + timedelta(hours=1)).isoformat()
        for invalid in (raw(), raw(row(), row()), raw(more, as_of=later),
                        raw(row(), more), raw(row(receipt_sha256='e'*64), as_of=later),
                        raw(row(), as_of=(NOW + timedelta(days=2)).isoformat())):
            with self.assertRaises(ValueError):
                self.run_stage(invalid)
        with self.assertRaises(ValueError):
            self.run_stage(first, 'I1')
        with self.assertRaises(ValueError):
            self.run_stage(first, pin='e'*64)
        self.assertEqual(len(list(self.target.iterdir())), 1)
        self.assertEqual(self.run_stage(raw(row(), more, as_of=later))['paired_fixtures'], 2)
        with self.assertRaises(ValueError):
            self.run_stage(first)
