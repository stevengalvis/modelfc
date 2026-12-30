import unittest
from unittest.mock import patch

from modelfc import pl_recurring_refresh as recurring, pl_refresh_evidence
from modelfc.acquisition_storage import encoded, fingerprint
from tests import test_pl_refresh_settlement as harness


class RecurringTests(unittest.TestCase):
    def setUp(self):
        h = self.h = harness.BridgeTests()
        h.setUp()
        self.addCleanup(h.doCleanups)

    def execute(self, **changes):
        control = dict(self.h.control)
        plan = control.pop('plan')
        control.update(version=recurring.VERSION, plans=[plan])
        control.update(changes)
        path = self.h.case.harness.inbox / 'recurring.json'
        data = encoded(control)
        path.write_bytes(data)
        path.chmod(0o600)
        with patch('modelfc.pl_refresh_evidence', pl_refresh_evidence):
            return recurring.run(path.parent, fingerprint(data), enabled=True)

    def test_install_and_replay(self):
        self.assertEqual(recurring.run()['state'], 'DISABLED')
        self.h.deliver()
        result = self.execute()
        self.assertEqual(result['operations'], {'one': 'RECORDED'})
        self.assertEqual(result['state'], 'INSTALLED')
        self.assertEqual(self.execute()['state'], 'EXISTING')
        self.assertEqual(len(self.h.f.inspect()['events']), 1)
        self.assertEqual(len(list(self.h.f.registry.glob('event-*'))), 8)

    def test_missing_results_hold_whole_operation(self):
        self.h.deliver(7)
        with self.assertRaises(ValueError):
            self.execute(projection_sha256='e' * 64)
        self.assertEqual(self.execute()['operations'], {'one': 'HELD'})
        self.assertEqual(self.h.output.read_bytes(), self.h.original)
        self.assertFalse(self.h.f.inspect()['events'])

    def test_duplicate_excluded_expired_and_unpinned(self):
        self.h.deliver()
        plan = self.h.control['plan']
        for changes in (dict(plans=[plan, plan]), dict(plans=[]),
                        dict(plans=[dict(plan, selected_day='2026-12-30')]),
                        dict(projection_sha256='f'*64), dict(expires_at=self.h.at.isoformat())):
            with self.assertRaises(ValueError):
                self.execute(**changes)
        self.assertFalse(self.h.f.inspect()['events'])

    def test_recover_interrupted_install_without_duplicate_records(self):
        self.h.deliver()
        with patch.object(harness.bridge, '_install', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                self.execute()
        self.assertEqual(self.h.output.read_bytes(), self.h.original)
        self.assertEqual(self.execute()['state'], 'INSTALLED')
        self.assertEqual(len(list(self.h.f.registry.glob('event-*'))), 8)

    def test_multiple_operations_preserve_unresolved_neighbors(self):
        import json
        from tests.test_pl_calendar import NOW
        from modelfc import pl_corner_research_capture as capture
        self.h.deliver()
        f = self.h.f
        f.clock.return_value = NOW
        for i, match in enumerate(f.data.payload['matches'][:10]):
            match['utcDate'] = '2027-05-01T14:00:00Z' if i < 8 else '2026-10-17T14:00:00Z'
        result = f.run_capture('two', f.b)
        self.assertEqual(result['capture_state'], 'PAYLOAD_DURABLE_PRE_KICKOFF')
        f.clock.return_value = self.h.at
        receipt = json.loads((f.b / capture.RECEIPT).read_bytes())['record']
        one = self.h.control['plan']
        two = dict(one, operation_id='two', candidate_sha256=result['candidate_sha256'],
                   durability_sha256=fingerprint(encoded(receipt)))
        with patch.object(harness.bridge.quality, 'datetime') as clock:
            clock.now.return_value = self.h.case.at
            view = harness.bridge.quality.project_epl(f.registry, f.authority())
        self.h.output.chmod(0o600)
        self.h.output.write_bytes(view)
        self.h.output.chmod(0o440)
        outcome = self.execute(plans=[two, one], projection_sha256=fingerprint(view))
        self.assertEqual(outcome['operations'], {'one': 'RECORDED', 'two': 'HELD'})
        rows = json.loads(self.h.output.read_bytes())['data']['rows']
        self.assertEqual(len(rows), 10)
        self.assertEqual(sum(row['actual'] is not None for row in rows), 8)
