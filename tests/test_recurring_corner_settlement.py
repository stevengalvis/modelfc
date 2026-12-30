"""Offline batch planning over saved evidence and real synthetic captures."""
import base64
import csv
from datetime import timedelta
import io
import json
import unittest
from unittest.mock import patch

from modelfc import pl_observed_settlement
from modelfc import recurring_corner_settlement as planner
from modelfc.acquisition_storage import Store, encoded, fingerprint
from modelfc.history_coverage import timestamp
from tests import test_pl_auto_settlement as epl_tests
from tests import test_spain_italy_corner_settlement as si_tests
from tests.test_pl_calendar import NOW


class RecurringSettlementTests(unittest.TestCase):
    def setUp(self):
        self.epl = epl_tests.AutoSettlementTests()
        self.epl.setUp()
        self.addCleanup(self.epl.doCleanups)
        self.si = si_tests.SettlementTests()
        self.addCleanup(self.si.doCleanups)
        self.manifest = dict(version=planner.VERSION, as_of=(max(NOW, si_tests.NOW) + timedelta(days=1)).isoformat(),
                             e0=[], fixtures=[])

    def save(self, name, raw):
        path = self.epl.inbox / name
        path.write_bytes(raw)
        path.chmod(0o600)
        return path

    def execute(self):
        raw = encoded(self.manifest)
        self.save(planner.MANIFEST, raw)
        with patch.object(Store, 'put', side_effect=AssertionError('unexpected write')):
            output = planner.run(self.epl.inbox, plan_sha256=fingerprint(raw), enabled=True)
        envelope = json.loads(output)
        self.assertEqual(fingerprint(encoded(envelope['report'])), envelope['sha256'])
        self.assertEqual(envelope['report']['provider_requests'], 0)
        return output, envelope['report']['competitions']

    def add_e0(self):
        self.epl.start()
        self.epl.save(self.epl.fixture.result())
        entry = json.loads(encoded(self.epl.plan))
        entry.pop('stage_dir')
        self.manifest['e0'].append(entry)
        return entry

    def add_si(self, code):
        source, _, result = self.si.make_capture(code)
        raw, pin = self.si.pin(result)
        path = self.save(pin + '.json', raw)
        entry = dict(competition=code, fixture_id=source.fixture_id,
                     store_dir=str(source.store_dir), forecast_sha256=source.forecast_sha256,
                     result_sha256=[pin])
        self.manifest['fixtures'].append(entry)
        return entry, path

    def test_mixed_batch_deduplicates_and_replays_without_writes(self):
        e0 = self.add_e0()
        spain, _ = self.add_si('SP1')
        italy, _ = self.add_si('I1')
        self.manifest['e0'].append(dict(e0))
        self.manifest['fixtures'].append(dict(spain))
        self.manifest['fixtures'].append(dict(italy, result_sha256=italy['result_sha256'] * 2))
        registry = self.epl.snapshot(self.epl.fixture.registry)
        output, competitions = self.execute()
        operation, = competitions['E0']
        self.assertEqual(operation['state'], 'CHECKED')
        states = {row['fixture_id']: row['state'] for row in operation['fixtures']}
        self.assertEqual(states[self.epl.fid], 'READY')
        self.assertEqual(list(states.values()).count('HELD_MISSING_RECEIPT'), 7)
        for code in ('SP1', 'I1'):
            planned = competitions[code]
            row, = planned['batch']['rows']
            self.assertEqual(row['actual'], [0, 7])
            self.assertEqual(planned['holds'], {})
            self.assertEqual(planned['batch_sha256'], fingerprint(encoded(planned['batch'])))
        self.epl.fixture.clock.return_value += timedelta(days=3)
        self.assertEqual(output, self.execute()[0])
        self.assertEqual(registry, self.epl.snapshot(self.epl.fixture.registry))
        self.assertEqual(list(self.epl.stage.iterdir()), [])

    def test_conflicts_missing_and_tampered_evidence_hold(self):
        plan = self.add_e0()
        spain, path = self.add_si('SP1')
        italy, _ = self.add_si('I1')
        self.manifest['e0'].append(dict(plan, candidate_sha256='0' * 64))
        self.manifest['fixtures'].append(dict(spain, forecast_sha256='0' * 64))
        path.unlink()
        italy['result_sha256'].append('0' * 64)
        _, reports = self.execute()
        self.assertEqual(reports['E0'][0]['state'], 'HELD_PLAN_CONFLICT')
        self.assertEqual(reports['SP1']['holds'][spain['fixture_id']], 'HELD_FIXTURE_CONFLICT')
        self.assertEqual(reports['SP1']['batch']['rows'], [])
        self.assertEqual(reports['I1']['holds'][italy['fixture_id']], 'HELD_RESULT_CONFLICT')
        self.assertIsNone(reports['I1']['batch']['rows'][0]['actual'])

        self.manifest['fixtures'].pop()
        italy['result_sha256'].pop()
        self.save(italy['result_sha256'][0] + '.json', b'{}')
        self.manifest['e0'].pop(0)
        _, reports = self.execute()
        self.assertEqual(reports['E0'][0]['state'], 'HELD_OPERATION_EVIDENCE')
        self.assertEqual(reports['SP1']['holds'][spain['fixture_id']], 'RESULT_MISSING')
        self.assertEqual(reports['I1']['holds'][italy['fixture_id']], 'RESULT_HELD')

    def test_e0_experiment_is_excluded_before_capture_read(self):
        entry = self.add_e0()
        entry['selected_day'] = '2026-12-30'
        with patch.object(planner.epl, '_capture_scope', side_effect=AssertionError('experiment read')):
            _, reports = self.execute()
        self.assertEqual(reports['E0'], [
            dict(operation_id='one', state='EXCLUDED_EXPERIMENT', fixtures=[]),
        ])

    def test_existing_e0_tip_and_alternate_receipt(self):
        self.add_e0()
        self.epl.fixture.append(self.epl.fixture.result())
        _, reports = self.execute()
        row = next(r for r in reports['E0'][0]['fixtures'] if r['fixture_id'] == self.epl.fid)
        self.assertEqual(row['state'], 'EXISTING')
        self.epl.save(self.epl.fixture.result(3, 5))
        _, reports = self.execute()
        row = next(r for r in reports['E0'][0]['fixtures'] if r['fixture_id'] == self.epl.fid)
        self.assertEqual(row['state'], 'HELD_INVALID_RECEIPT')
        self.manifest['e0'][0]['receipts'] = self.epl.plan['receipts']
        _, reports = self.execute()
        row = next(r for r in reports['E0'][0]['fixtures'] if r['fixture_id'] == self.epl.fid)
        self.assertEqual(row['state'], 'HELD_RESULT_CONFLICT')

    def test_e0_saved_refresh_uses_reviewed_pin_and_cutoff(self):
        plan = self.add_e0()
        plan.pop('receipts')
        identity, _ = self.epl.fixture.frozen()
        kickoff = timestamp(identity['kickoff_utc']).astimezone(pl_observed_settlement.LONDON)
        row = dict(Div='E0', Date=kickoff.strftime('%d/%m/%Y'), Time=kickoff.strftime('%H:%M'),
                   HomeTeam=identity['home_team'], AwayTeam=identity['away_team'],
                   FTHG=2, FTAG=0, FTR='H', HC=0, AC=3)
        stream = io.StringIO(newline='')
        writer = csv.DictWriter(stream, fieldnames=row)
        writer.writeheader()
        writer.writerow(row)
        raw = stream.getvalue().encode()
        url = 'https://www.football-data.co.uk/mmz4281/2627/E0.csv'
        at = NOW + timedelta(hours=8)
        metadata = dict(schema_version=1, url=url, response_url=url, http_status=200,
                        headers={}, requested_at_utc=at.isoformat(), retrieved_at_utc=at.isoformat(),
                        filename='E0_2627.csv', file_sha256=fingerprint(raw))
        state = self.epl.fixture.root / 'refresh'
        evidence = state / 'pl-result-evidence'
        evidence.mkdir(mode=0o700, parents=True)
        saved = dict(metadata=metadata, csv_base64=base64.b64encode(raw).decode('ascii'))
        saved_raw = encoded(saved)
        pin = fingerprint(saved_raw)
        path = evidence / (pin + '.json')
        path.write_bytes(saved_raw)
        path.chmod(0o600)
        plan.update(purpose=pl_observed_settlement.PURPOSE, state=str(state),
                    refresh_sha256=pin, previous={})
        _, reports = self.execute()
        fixture = next(r for r in reports['E0'][0]['fixtures'] if r['fixture_id'] == self.epl.fid)
        self.assertEqual(fixture['state'], 'READY')
        self.manifest['as_of'] = (at - timedelta(seconds=1)).isoformat()
        _, reports = self.execute()
        self.assertEqual(reports['E0'][0]['state'], 'HELD_OPERATION_EVIDENCE')

    def test_disabled_pin_and_out_of_scope_manifest(self):
        self.assertEqual(json.loads(planner.run('/missing'))['state'], 'DISABLED')
        self.manifest['fixtures'].append(dict(competition='E1', fixture_id='1',
                                              store_dir='/missing', forecast_sha256='a' * 64,
                                              result_sha256=[]))
        raw = encoded(self.manifest)
        self.save(planner.MANIFEST, raw)
        for pin, reason in [('a' * 64, 'PLAN_PIN_MISMATCH'), (fingerprint(raw), 'INVALID_SETTLEMENT_PLAN')]:
            with self.assertRaisesRegex(ValueError, reason):
                planner.run(self.epl.inbox, plan_sha256=pin, enabled=True)
