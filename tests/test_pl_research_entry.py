"""Disposable inputs for the installed EPL research application boundary."""
from datetime import timedelta
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from modelfc.__main__ import inspect_readiness
from modelfc.acquisition_storage import encoded, fingerprint
from tests import test_pl_history_readiness as fixtures
from tests.test_pl_calendar import NOW


# Run the same module entrypoint in a fresh process with a synthetic clock.
# Faults are injected only here, after a successful real store write or after
# the runner has reserved the operation and entered the capture primitive.
SYNTHETIC_PROCESS = """
import runpy
import sys
from unittest.mock import patch

from modelfc import pl_corner_research_capture as capture, pl_corner_research_runner as runner
from modelfc.acquisition_storage import Store
from modelfc.history_coverage import timestamp

clock, fault = sys.argv[1:3]
del sys.argv[1:3]
real_put = Store.put

def put(store, name, record):
    result = real_put(store, name, record)
    if name.startswith(fault + '-'):
        raise OSError('private uncertainty sentinel')
    return result

if fault == 'capture':
    capture.capture = lambda *args, **kwargs: runner.require(False, 'private post-intent sentinel')

with patch.object(runner, 'now', return_value=timestamp(clock)), \\
     patch.object(capture, 'now', return_value=timestamp(clock)), \\
     patch.object(Store, 'put', put), \\
     patch('socket.socket', side_effect=AssertionError('network forbidden')):
    runpy.run_module('modelfc', run_name='__main__', alter_sys=True)
"""


class ResearchEntryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.registry = self.root / 'registry'
        self.destination = self.root / 'capture'
        for folder in (self.registry, self.destination):
            folder.mkdir(mode=0o700)
        info = self.registry.stat()
        self.common = dict(version=1, operation_id='original', registry=dict(
            path=str(self.registry), device=info.st_dev, inode=info.st_ino, owner=info.st_uid))
        self.fixture = fixtures.PLHistoryTests()
        self.fixture.setUp()

    def save(self, name, raw):
        target = self.root / name
        target.write_bytes(raw)
        target.chmod(0o600)
        return dict(path=str(target), sha256=fingerprint(raw))

    def capture_job(self):
        raw, options = self.fixture.options()
        return dict(self.common, action='capture', enabled=True, store_dir=str(self.destination),
                    calendar=self.save('calendar.json', raw), options=dict(
                        contract=self.save('contract.json', options['contract_raw']),
                        competition='E0', season_year=2026, selected_day=NOW.date().isoformat()),
                    sources=[dict(self.save(name, data), name=name, retrieved_at=at.isoformat())
                             for name, data, _, at in self.fixture.sources])

    def invoke(self, job, *, status=0, clock=None, fault='', digest=None):
        ref = self.save('job.json', encoded(job))
        command = ([sys.executable, '-c', SYNTHETIC_PROCESS, clock.isoformat(), fault]
                   if clock else [sys.executable, '-m', 'modelfc'])
        process = subprocess.run([*command, ref['path'], digest or ref['sha256']],
                                 text=True, capture_output=True, timeout=30)
        self.assertEqual(process.returncode, status, (process.stdout, process.stderr))
        self.assertEqual(process.stderr, '')
        self.assertLess(len(process.stdout), 2048)
        self.assertNotIn(str(self.root), process.stdout)
        result = json.loads(process.stdout)
        self.assertEqual(result['provider_requests'], 0)
        self.assertEqual(result['version'], 1)
        return result

    def inspect(self, **options):
        return self.invoke(dict(self.common, action='inspect', **options))

    def artifacts(self):
        return {p: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino)
                for folder in (self.registry, self.destination) for p in folder.iterdir()}

    def test_module_inspects_empty_registry_and_rejects_identity_drift(self):
        inspected = self.inspect()
        self.assertEqual(inspected['state'], 'NO_RESERVATION')
        self.assertEqual(inspected['readiness'], dict(
            reservation='MISSING', candidate='MISSING', durability_receipt='MISSING',
            runner_completion='MISSING', fixture_result='UNKNOWN', expected_event='UNKNOWN'))
        self.assertEqual(self.artifacts(), {})
        job = dict(self.common, action='inspect')
        job['registry'] = dict(job['registry'], inode=job['registry']['inode'] + 1)
        rejected = self.invoke(job, status=2)
        self.assertEqual(rejected['reason'], 'REGISTRY_REJECTED')
        self.assertNotIn('readiness', rejected)
        self.registry.rmdir()
        job['registry'] = self.common['registry']
        self.assertEqual(self.invoke(job, status=2)['reason'], 'REGISTRY_MISSING')
        self.assertFalse(self.registry.exists())

    def test_disabled_invalid_and_hash_mismatch_do_not_write(self):
        job = self.capture_job()
        self.assertEqual(self.invoke(dict(job, enabled=False), status=2)['state'], 'DISABLED')
        self.assertEqual(self.invoke(dict(job, enabled=1), status=2)['reason'], 'INVALID_JOB')
        self.assertEqual(self.invoke(dict(job, module='other'), status=2)['reason'], 'INVALID_JOB')
        self.assertEqual(self.invoke(job, status=2, digest='0' * 64)['reason'], 'JOB_HASH_MISMATCH')
        target = Path(job['sources'][0]['path'])
        alias = self.root / 'alias.csv'
        alias.symlink_to(target)
        original_sources = job['sources']
        linked_sources = [dict(original_sources[0], path=str(alias)), *original_sources[1:]]
        self.assertEqual(self.invoke(dict(job, sources=linked_sources), status=2)['reason'], 'INPUT_UNREADABLE')
        target.write_bytes(b'different')
        self.assertEqual(self.invoke(job, status=2)['reason'], 'INPUT_HASH_MISMATCH')
        self.assertEqual(self.artifacts(), {})

    def test_capture_repeats_and_read_only_inspect_reports_missing_result(self):
        job = self.capture_job()
        created = self.invoke(job, clock=NOW)
        self.assertEqual(created['state'], 'RECORDED')
        self.assertEqual(created['capture_state'], 'PAYLOAD_DURABLE_PRE_KICKOFF')
        self.assertNotIn('readiness', created)
        before = self.artifacts()
        repeated = self.invoke(job, clock=NOW + timedelta(days=2))
        self.assertEqual(repeated['state'], 'EXISTING')
        self.assertEqual(repeated['candidate_sha256'], created['candidate_sha256'])
        inspected = self.inspect(fixture_id=str(self.fixture.payload['matches'][0]['id']))
        self.assertEqual((inspected['state'], inspected['event_count']), ('MISSING_RESULT', 0))
        self.assertEqual(inspected['readiness'], dict(
            reservation='PRESENT', candidate='PRESENT', durability_receipt='PRESENT',
            runner_completion='PRESENT', fixture_result='MISSING', expected_event='UNKNOWN'))
        reconciliation = self.inspect()
        self.assertEqual(reconciliation['state'], 'RECORDS_PRESENT')
        self.assertEqual(reconciliation['candidate_sha256'], created['candidate_sha256'])
        self.assertEqual(reconciliation['readiness'], dict(inspected['readiness'], fixture_result='UNKNOWN'))
        self.assertEqual(before, self.artifacts())

    def test_capture_failure_after_reservation_holds_original_operation(self):
        job = self.capture_job()
        failure = self.invoke(job, clock=NOW, fault='capture', status=3)
        self.assertEqual(failure['state'], 'UNCERTAIN')
        before = self.artifacts()
        repeated = self.invoke(job, clock=NOW, status=3)
        self.assertEqual(repeated['state'], 'INCOMPLETE')
        inspected = self.inspect()
        self.assertEqual(inspected['artifact_state'], 'RESERVATION_ONLY')
        self.assertEqual(inspected['readiness'], dict(
            reservation='PRESENT', candidate='MISSING', durability_receipt='MISSING',
            runner_completion='PENDING', fixture_result='UNKNOWN', expected_event='UNKNOWN'))
        fixture_id = str(self.fixture.payload['matches'][0]['id'])
        self.assertEqual(self.inspect(fixture_id=fixture_id)['readiness'], dict(
            inspected['readiness'], candidate='UNKNOWN', durability_receipt='UNKNOWN'))
        self.assertEqual(before, self.artifacts())

    def test_uncertain_append_reconciles_and_preserves_original_event(self):
        self.check_append_inspection(None, None, 'PENDING', 'PENDING')

    def test_calendar_update_preserves_latest_retained_result_readiness(self):
        calendar = dict(state='PENDING', transition=dict(kind='calendar'))
        final = dict(state='FINAL', transition=dict(kind='result'))
        pending = dict(state='PENDING', transition=dict(kind='result'))
        for events, expected in (
            ([calendar], 'MISSING'),
            ([final, calendar], 'PRESENT'),
            ([pending, calendar], 'PENDING'),
            ([final, pending, calendar], 'PENDING'),
        ):
            with self.subTest(events=events):
                report = dict(state='PENDING', capture_state='PAYLOAD_DURABLE_PRE_KICKOFF', events=events)
                self.assertEqual(inspect_readiness(report)['fixture_result'], expected)

    def test_inspect_reports_retained_final_result(self):
        self.check_append_inspection(0, 4, 'FINAL', 'PRESENT')

    def check_append_inspection(self, home_corners, away_corners, event_state, result_readiness):
        captured = self.invoke(self.capture_job(), clock=NOW)
        intent = json.loads(next(self.registry.glob('intent-*')).read_bytes())['record']
        fixture = intent['fixtures'][0]
        at = NOW + timedelta(hours=7)
        receipt = encoded(dict(fixture=fixture, status='FINISHED', period='REGULATION',
                               completed_at=(at - timedelta(hours=1)).isoformat(), retrieved_at=at.isoformat(),
                               home_goals=None, away_goals=None, home_corners=home_corners, away_corners=away_corners,
                               provider='synthetic-fixture', source_sha256='a' * 64))
        transition = dict(operation_id='original', fixture=fixture, candidate_sha256=captured['candidate_sha256'],
                          kind='result', source_sha256=fingerprint(receipt), previous=None, reason=None)
        reviewed = fingerprint(encoded(transition))
        job = dict(self.common, action='append-evidence', enabled=True, fixture_id=fixture['provider_fixture_id'],
                   evidence=self.save('result.json', receipt), kind='result',
                   reviewed_transition_sha256=reviewed, previous=None, reason=None)
        invalid = dict(job, evidence=self.save('invalid.json', b'[{}]'))
        self.assertEqual(self.invoke(invalid, status=2)['reason'], 'INVALID_JOB')
        absent = self.inspect(expected_transition_sha256=reviewed)
        self.assertEqual(absent['expected_event_state'], 'ABSENT_NOT_RECONSTRUCTED')
        self.assertEqual(absent['readiness']['expected_event'], 'MISSING')
        self.assertEqual(self.invoke(job, clock=at, fault='event', status=3)['state'], 'UNCERTAIN')
        before = self.artifacts()
        reconciled = self.inspect(expected_transition_sha256=reviewed)
        self.assertEqual((reconciled['expected_event_state'], reconciled['event_count']), ('PRESENT', 1))
        self.assertEqual(reconciled['readiness']['expected_event'], 'PRESENT')
        self.assertEqual(reconciled['readiness']['fixture_result'], 'UNKNOWN')
        inspected = self.inspect(fixture_id=fixture['provider_fixture_id'])
        self.assertEqual((inspected['state'], inspected['event_count']), (event_state, 1))
        self.assertEqual(inspected['readiness']['fixture_result'], result_readiness)
        repeated = self.invoke(job, clock=at + timedelta(days=1))
        self.assertEqual(repeated['state'], event_state)
        self.assertNotIn('readiness', repeated)
        self.assertEqual(reconciled['event_sha256'], repeated['event_sha256'])
        self.assertEqual(before, self.artifacts())
