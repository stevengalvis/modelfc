"""Saved-receipt settlement, replay and private projection staging."""
from dataclasses import asdict
from datetime import timedelta
import json
import unittest
from unittest.mock import patch

from modelfc import model_performance, pl_auto_settlement as batch
from modelfc import pl_corner_research_capture as capture
from modelfc import pl_corner_research_runner as runner
from modelfc.acquisition_storage import Store, encoded, fingerprint
from tests import test_pl_corner_research_runner as pilot
from tests.test_pl_calendar import NOW


class AutoSettlementTests(unittest.TestCase):
    def setUp(self):
        self.fixture = pilot.ResearchRunnerTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.inbox = self.fixture.root / 'inbox'
        self.stage = self.fixture.root / 'stage'
        self.inbox.mkdir(mode=0o700)
        self.stage.mkdir(mode=0o700)

    def start(self, next_day=False):
        f = self.fixture
        day = NOW.date() + timedelta(days=int(next_day))
        if next_day:
            for match in f.data.payload['matches'][:8]:
                match['utcDate'] = '2026-10-18T12:00:00Z'
            raw, options = f.data.options()
            options.pop('as_of')
            options.update(next_day=True, selected_day=day)
            runner.run_once(f.registry, f.a, raw, operation_id='one', authority=f.authority(),
                            enabled=True, sources=f.data.sources, **options)
        else:
            f.run_capture()
        fixture, pin = f.frozen()
        self.fid = fixture['provider_fixture_id']
        receipt = json.loads((f.a / capture.RECEIPT).read_bytes())['record']
        self.plan = dict(purpose=batch.PURPOSE, registry=asdict(f.authority()), stage_dir=str(self.stage),
                         operation_id='one', candidate_sha256=pin, durability_sha256=fingerprint(encoded(receipt)),
                         selected_day=day.isoformat(), next_day=next_day, receipts={})

    def save(self, raw, *, previous=None):
        path = self.inbox / (self.fid + '.json')
        path.write_bytes(raw)
        path.chmod(0o600)
        self.plan['receipts'][self.fid] = dict(receipt_sha256=fingerprint(raw),
                                               source_sha256='a'*64, previous=previous)

    def execute(self):
        raw = encoded(self.plan)
        path = self.inbox / 'plan.json'
        path.write_bytes(raw)
        path.chmod(0o600)
        return batch.run(self.inbox, plan_sha256=fingerprint(raw), enabled=True)

    def snapshot(self, directory):
        return {p.name: p.read_bytes() for p in directory.iterdir()}

    def projection(self, output):
        envelope = json.loads((self.stage / output['projection']).read_bytes())
        raw = encoded(envelope['record'])
        self.assertEqual(fingerprint(raw), output['projection_sha256'])
        return model_performance._epl(raw, self.fixture.clock.return_value)

    def test_disabled_and_replay_preserve_frozen_forecasts(self):
        self.assertEqual(batch.run('/missing')['state'], 'DISABLED')
        self.start()
        self.save(self.fixture.result())
        before = self.snapshot(self.fixture.a)
        output = self.execute()
        self.assertEqual(output['counts'], {'RECORDED': 1, 'HELD_MISSING_RECEIPT': 7})
        group, = self.projection(output)
        self.assertEqual((group['cutoff'], group['settled_fixtures']), ('SAME_DAY', 1))
        registry = self.snapshot(self.fixture.registry)
        staged = self.snapshot(self.stage)
        self.fixture.clock.return_value += timedelta(days=1)
        replay = self.execute()
        self.assertEqual(replay['counts']['EXISTING'], 1)
        self.assertEqual(output['projection'], replay['projection'])
        self.assertEqual(staged, self.snapshot(self.stage))
        self.assertEqual(registry, self.snapshot(self.fixture.registry))
        self.assertEqual(before, self.snapshot(self.fixture.a))

    def test_next_day_and_pending_append(self):
        self.start(next_day=True)
        raw = json.loads(self.fixture.result(None, None))
        raw['completed_at'] = (NOW + timedelta(days=1, hours=4)).isoformat()
        raw['retrieved_at'] = (NOW + timedelta(days=1, hours=5)).isoformat()
        self.fixture.clock.return_value = NOW + timedelta(days=1, hours=6)
        pending = self.fixture.append(encoded(raw))
        self.save(encoded(dict(raw, home_corners=0, away_corners=3)), previous=pending['event_sha256'])
        group, = self.projection(self.execute())
        self.assertEqual((group['cutoff'], group['settled_fixtures']), ('NEXT_DAY', 1))
        self.assertEqual(len(self.fixture.inspect()['events']), 2)

    def test_pending_calendar_can_precede_verified_final_result(self):
        self.start()
        raw = self.fixture.result()
        calendar, options = self.fixture.data.options()
        options = {k: options[k] for k in ('contract_raw', 'reviewed_contract_sha256', 'competition', 'season_year')}
        pending = self.fixture.append(calendar, 'calendar', options=options)
        self.assertEqual(pending['state'], 'PENDING')
        self.save(raw, previous=pending['event_sha256'])
        self.assertEqual(self.execute()['counts']['RECORDED'], 1)
        self.assertEqual(self.execute()['counts']['EXISTING'], 1)
        self.assertEqual(len(self.fixture.inspect()['events']), 2)

    def test_pending_facts_cannot_be_silently_corrected(self):
        self.start()
        raw = json.loads(self.fixture.result(None, None))
        raw.update(home_goals=1, away_goals=0)
        pending = self.fixture.append(encoded(raw))
        final = dict(raw, home_corners=3, away_corners=4)
        for change in (dict(home_goals=2), dict(away_goals=1),
                       dict(completed_at=(NOW + timedelta(hours=6, minutes=1)).isoformat())):
            with self.subTest(change=change):
                self.save(encoded(dict(final, **change)), previous=pending['event_sha256'])
                self.assertEqual(self.execute()['counts']['HELD_RESULT_CONFLICT'], 1)
                self.assertEqual(len(self.fixture.inspect()['events']), 1)
        self.save(encoded(final), previous=pending['event_sha256'])
        self.assertEqual(self.execute()['counts']['RECORDED'], 1)

    def test_invalid_missing_and_conflicting_receipts_hold(self):
        self.start()
        raw = self.fixture.result()
        value = json.loads(raw)
        cases = [
            (dict(value, home_corners=None, away_corners=None), 'HELD_MISSING_CORNERS'),
            (dict(value, home_corners=True), 'HELD_INVALID_RECEIPT'),
            (dict(value, fixture=dict(value['fixture'], away_team='Other')), 'HELD_INVALID_RECEIPT'),
            (dict(value, period='EXTRA_TIME'), 'HELD_INVALID_RECEIPT'),
            (dict(value, completed_at=NOW.isoformat()), 'HELD_INVALID_RECEIPT'),
            (dict(value, retrieved_at=(NOW+timedelta(days=1)).isoformat()), 'HELD_INVALID_RECEIPT'),
            (dict(value, source_sha256='b'*64), 'HELD_SOURCE_PIN_MISMATCH'),
        ]
        for receipt, reason in cases:
            with self.subTest(reason=reason, receipt=receipt):
                self.save(encoded(receipt))
                self.assertEqual(self.execute()['counts'][reason], 1)
                self.assertEqual(self.fixture.inspect()['events'], [])
        self.save(raw)
        self.plan['receipts'][self.fid]['receipt_sha256'] = 'b'*64
        self.assertEqual(self.execute()['counts']['HELD_INVALID_RECEIPT'], 1)
        self.save(raw)
        self.fixture.append(self.fixture.result(6, 3))
        self.assertEqual(self.execute()['counts']['HELD_RESULT_CONFLICT'], 1)
        self.assertEqual(len(self.fixture.inspect()['events']), 1)

    def test_postponement_and_stale_tip_hold(self):
        self.start()
        raw = self.fixture.result()
        self.save(raw, previous='b'*64)
        self.assertEqual(self.execute()['counts']['HELD_CHAIN_TIP_CONFLICT'], 1)
        self.fixture.data.payload['matches'][0]['status'] = 'POSTPONED'
        calendar, options = self.fixture.data.options()
        options = {k: options[k] for k in ('contract_raw', 'reviewed_contract_sha256', 'competition', 'season_year')}
        self.fixture.append(calendar, 'calendar', options=options)
        output = self.execute()
        self.assertEqual(output['counts']['HELD_STATUS_CONFLICT'], 1)
        self.assertEqual(self.projection(output)[0]['settled_fixtures'], 0)

    def test_authority_capture_pins_and_projection_preflight(self):
        self.start()
        self.save(self.fixture.result())
        before = self.snapshot(self.fixture.registry)
        for key, changed in [('registry', dict(self.plan['registry'], inode=0)), ('candidate_sha256', '0'*64),
                             ('durability_sha256', '0'*64), ('next_day', True), ('stage_dir', str(self.fixture.a))]:
            with self.subTest(key=key), patch.dict(self.plan, {key: changed}):
                with self.assertRaises(ValueError):
                    self.execute()
        with patch.object(model_performance, '_project_epl_records', side_effect=ValueError):
            with self.assertRaises(ValueError):
                self.execute()
        self.assertEqual(before, self.snapshot(self.fixture.registry))
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_unpinned_plan_and_late_capture_block_writes(self):
        with patch.object(capture, 'now', side_effect=[NOW, NOW, NOW + timedelta(hours=4)]):
            self.start()
        self.save(self.fixture.result())
        before = self.snapshot(self.fixture.registry)
        with self.assertRaisesRegex(ValueError, 'SETTLEMENT_CAPTURE_EXCLUDED'):
            self.execute()
        with self.assertRaisesRegex(ValueError, 'SETTLEMENT_PLAN_PIN_MISMATCH'):
            batch.run(self.inbox, plan_sha256='0'*64, enabled=True)
        self.assertEqual(before, self.snapshot(self.fixture.registry))
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_uncertain_append_and_stage_failure_recover_on_replay(self):
        self.start()
        self.save(self.fixture.result())
        put = Store.put

        def uncertain(store, name, record):
            result = put(store, name, record)
            if name.startswith('event-'):
                raise OSError('event directory sync uncertain')
            return result

        with patch.object(Store, 'put', uncertain), self.assertRaises(capture.ResearchWriteUncertain):
            self.execute()
        events = self.fixture.inspect()['events']
        self.assertEqual(len(events), 1)
        self.assertEqual(list(self.stage.iterdir()), [])
        self.fixture.clock.return_value += timedelta(days=1)
        with patch.object(Store, 'put', side_effect=OSError('stage write failed')), self.assertRaises(OSError):
            self.execute()
        self.assertEqual(list(self.stage.iterdir()), [])
        self.assertEqual(self.execute()['counts']['EXISTING'], 1)
        self.assertEqual(self.fixture.inspect()['events'], events)
