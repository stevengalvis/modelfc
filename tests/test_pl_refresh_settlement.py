"""Offline E0 delivery through private projection, with one synthetic HTTP response."""
from datetime import datetime, timedelta
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from modelfc import pl_refresh_settlement as bridge, pl_refresh_evidence
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.history_coverage import timestamp
from tests import test_pl_observed_settlement as observed
from tests.test_pl_refresh_evidence import CornerDataConfig, response, refresh


class BridgeTests(unittest.TestCase):
    def setUp(self):
        case = self.case = observed.ObservedSettlementTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        f = self.f = case.harness.fixture
        self.at = case.at + timedelta(hours=5)
        f.clock.return_value = self.at
        self.state = f.root / 'data/corner-refresh'
        self.output = f.root / 'quality.json'
        for target, name, value in (
            (bridge, 'STATE', self.state), (bridge, 'OUTPUT', self.output),
            (bridge.grp, 'getgrnam', lambda name: SimpleNamespace(gr_gid=os.getegid())),
        ):
            change = patch.object(target, name, value)
            change.start()
            self.addCleanup(change.stop)
        with patch.object(bridge.quality, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = case.at
            raw = bridge.quality.project_epl(f.registry, f.authority())
        self.output.write_bytes(raw)
        self.output.chmod(0o440)
        self.original = raw
        plan = dict(case.plan, state=str(self.state))
        del plan['refresh_sha256']
        self.control = dict(plan=plan, expires_at=(self.at + timedelta(hours=2)).isoformat(),
                            projection_sha256=fingerprint(raw))

    def deliver(self, count=8):
        intent = next(self.f.registry.glob('intent-*'))
        fixtures = json.loads(intent.read_bytes())['record']['fixtures']
        rows = []
        for item in fixtures[:count]:
            kickoff = timestamp(item['kickoff_utc']).astimezone(observed.observed.LONDON)
            rows.append(dict(self.case.row, HomeTeam=item['home_team'], AwayTeam=item['away_team'],
                             Time=kickoff.strftime('%H:%M')))
        self.case.source(*rows)
        _, raw = self.case.loader.load.return_value
        with patch.object(refresh, 'urlopen', return_value=response(raw)) as request, \
                patch.object(refresh, 'datetime', wraps=datetime) as clock, \
                patch.object(pl_refresh_evidence, 'datetime', wraps=datetime) as evidence_clock:
            clock.now.return_value = evidence_clock.now.return_value = self.at
            refresh.refresh_data(CornerDataConfig(self.f.root, ('E0',), 14), self.at.date(),
                                 retain_pl_result_evidence=True)
            request.assert_called_once()
        info = self.state.stat()
        self.control['refresh_identity'] = [info.st_dev, info.st_ino, info.st_uid]

    def execute(self):
        path = self.case.harness.inbox / 'control.json'
        raw = encoded(self.control)
        path.write_bytes(raw)
        path.chmod(0o600)
        with patch('modelfc.pl_refresh_evidence', pl_refresh_evidence):
            return bridge.run(path.parent, fingerprint(raw), enabled=True)

    def test_delivery_and_replay(self):
        self.deliver()
        self.assertEqual(self.execute()['state'], 'INSTALLED')
        new = self.output.read_bytes()
        self.assertEqual(bridge.quality._epl(new, self.at)[0]['settled_fixtures'], 8)
        self.assertEqual(self.execute()['state'], 'EXISTING')
        self.assertEqual(self.output.read_bytes(), new)
        self.assertEqual(len(list(self.f.registry.glob('event-*.json'))), 8)

    def test_missing_final_holds_whole_batch(self):
        self.deliver(7)
        with self.assertRaisesRegex(ValueError, 'INCOMPLETE_REFRESH'):
            self.execute()
        self.assertEqual(self.output.read_bytes(), self.original)
        self.assertFalse(self.f.inspect()['events'])

    def test_interrupted_projection_replay(self):
        self.deliver()
        with patch.object(bridge, '_install', side_effect=OSError), self.assertRaises(OSError):
            self.execute()
        self.assertEqual(self.output.read_bytes(), self.original)
        self.assertEqual(self.execute()['state'], 'INSTALLED')
        self.assertEqual(len(list(self.f.registry.glob('event-*.json'))), 8)

    def test_unauthorized_and_experiment(self):
        self.assertEqual(bridge.run(None, None)['state'], 'DISABLED')
        self.deliver()
        self.control['projection_sha256'] = '0' * 64
        with self.assertRaises(ValueError):
            self.execute()
        self.control['projection_sha256'] = fingerprint(self.original)
        self.control['plan']['selected_day'] = '2026-12-30'
        with self.assertRaises(ValueError):
            self.execute()
        self.assertFalse(self.f.inspect()['events'])

    def test_skipped_delivery_and_expired_source(self):
        self.deliver()
        self.f.clock.return_value += timedelta(minutes=61)
        with self.assertRaises(ValueError):
            self.execute()
        self.f.clock.return_value = self.at
        path = self.state / 'status.json'
        data = json.loads(path.read_bytes())
        data['invocation'][0]['status'] = 'NOT_SELECTED'
        path.write_bytes(encoded(data))
        with self.assertRaises(ValueError):
            self.execute()
        self.assertFalse(self.f.inspect()['events'])
