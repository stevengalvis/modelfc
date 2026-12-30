"""Private E0 observation settlement with an injected refresh evidence reader."""
import csv
from datetime import timedelta
import io
import json
import unittest
from unittest.mock import Mock, patch

from modelfc import pl_auto_settlement, pl_observed_settlement as observed
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.history_coverage import timestamp
from tests import test_pl_auto_settlement as auto
from tests.test_pl_calendar import NOW


class ObservedSettlementTests(unittest.TestCase):
    def setUp(self):
        harness = self.harness = auto.AutoSettlementTests()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        harness.start()
        self.identity, _ = harness.fixture.frozen()
        self.plan = harness.plan
        self.plan.pop('receipts')
        self.plan.update(purpose=observed.PURPOSE, state=str(harness.fixture.root / 'state'),
                         refresh_sha256='a' * 64, previous={})
        self.at = NOW + timedelta(hours=8)
        harness.fixture.clock.return_value = self.at
        kickoff = timestamp(self.identity['kickoff_utc']).astimezone(observed.LONDON)
        self.row = dict(Div='E0', Date=kickoff.strftime('%d/%m/%Y'), Time=kickoff.strftime('%H:%M'),
                        HomeTeam=self.identity['home_team'], AwayTeam=self.identity['away_team'],
                        FTHG='2', FTAG='0', FTR='H', HC='0', AC='3')
        self.loader = Mock()
        mapping = patch('modelfc.pl_refresh_evidence', create=True, new=self.loader)
        mapping.start()
        self.addCleanup(mapping.stop)

    def source(self, *rows, **metadata):
        stream = io.StringIO(newline='')
        writer = csv.DictWriter(stream, fieldnames=list(self.row))
        writer.writeheader()
        writer.writerows(rows)
        raw = stream.getvalue().encode()
        self.loader.load.return_value = (dict(
            {'filename': 'E0_2627.csv', 'retrieved_at_utc': self.at.isoformat(),
             'file_sha256': fingerprint(raw)}, **metadata), raw)

    def execute(self):
        return self.harness.execute()

    def test_disabled_skips_plan_and_loader(self):
        self.assertEqual(pl_auto_settlement.run('/missing'), {'state': 'DISABLED', 'provider_requests': 0})
        self.loader.load.assert_not_called()

    def test_records_observation_and_replays_unchanged(self):
        self.source(self.row)
        before = self.harness.snapshot(self.harness.fixture.a)
        output = self.execute()
        self.loader.load.assert_called_once_with(self.plan['state'], self.plan['refresh_sha256'], as_of=self.at)
        self.assertEqual(output['counts'], {'RECORDED': 1, 'HELD_MISSING_RESULT': 7})
        event, = self.harness.fixture.inspect()['events']
        self.assertEqual(event['state'], 'OBSERVED_FINAL')
        self.assertNotIn('completed_at', event['evidence'])
        self.assertEqual(event['evidence']['source_sha256'], self.loader.load.return_value[0]['file_sha256'])
        self.assertEqual(event['evidence']['refresh_sha256'], self.plan['refresh_sha256'])
        self.assertEqual(event['evidence']['durability_sha256'], self.plan['durability_sha256'])
        self.assertEqual(event['transition']['candidate_sha256'], self.plan['candidate_sha256'])
        self.assertEqual(self.harness.projection(output)[0]['settled_fixtures'], 1)
        self.harness.fixture.clock.return_value += timedelta(days=1)
        replay = self.execute()
        self.assertEqual(replay['counts']['EXISTING'], 1)
        self.assertEqual(replay['projection_sha256'], output['projection_sha256'])
        self.assertEqual(self.harness.fixture.inspect()['events'], [event])
        self.assertEqual(self.harness.snapshot(self.harness.fixture.a), before)

    def test_matching_holds_missing_ambiguous_and_conflicting_rows(self):
        for rows, reason in [
            ([], 'HELD_MISSING_RESULT'),
            ([dict(self.row, Date='18/10/2026')], 'HELD_MISSING_RESULT'),
            ([dict(self.row, HomeTeam='Unreviewed Alias')], 'HELD_MISSING_RESULT'),
            ([self.row, self.row], 'HELD_AMBIGUOUS_RESULT'),
            ([self.row, dict(self.row, Time='23:00')], 'HELD_AMBIGUOUS_RESULT'),
            ([dict(self.row, Time='23:00')], 'HELD_INVALID_RESULT'),
            ([dict(self.row, Time='')], 'HELD_INVALID_RESULT'),
            ([dict(self.row, HC='')], 'HELD_INVALID_RESULT'),
            ([dict(self.row, FTR='A')], 'HELD_INVALID_RESULT'),
            ([dict(self.row, HomeTeam=self.row['AwayTeam'], AwayTeam=self.row['HomeTeam'])],
             'HELD_RESULT_CONFLICT'),
        ]:
            with self.subTest(rows=rows, reason=reason):
                self.source(*rows)
                self.assertIn(reason, self.execute()['counts'])
                self.assertEqual(self.harness.fixture.inspect()['events'], [])

    def test_rejects_bad_source_and_capture_pins_before_writes(self):
        before = self.harness.snapshot(self.harness.fixture.registry)
        for metadata in [
            dict(filename='E0_2526.csv'), dict(filename='E1_2627.csv'),
            dict(retrieved_at_utc=(self.at + timedelta(days=1)).isoformat()),
            dict(file_sha256='f' * 64),
        ]:
            with self.subTest(metadata=metadata), self.assertRaises(ValueError):
                self.source(self.row, **metadata)
                self.execute()
        self.source(dict(self.row, Div='E1'))
        with self.assertRaises(ValueError):
            self.execute()
        self.source(self.row)
        for change in (dict(candidate_sha256='f' * 64), dict(durability_sha256='f' * 64),
                       dict(selected_day='2026-12-30')):
            with self.subTest(change=change), patch.dict(self.plan, change), self.assertRaises(ValueError):
                self.execute()
        self.assertEqual(self.harness.snapshot(self.harness.fixture.registry), before)
        self.assertEqual(list(self.harness.stage.iterdir()), [])

    def test_loader_error_and_pre_kickoff_observation(self):
        before = self.harness.snapshot(self.harness.fixture.registry)
        self.loader.load.side_effect = ValueError('bad envelope pin')
        with self.assertRaisesRegex(ValueError, 'bad envelope pin'):
            self.execute()
        self.assertEqual(list(self.harness.stage.iterdir()), [])
        self.loader.load.side_effect = None
        self.source(self.row, retrieved_at_utc=self.identity['kickoff_utc'])
        self.assertEqual(self.execute()['counts']['HELD_INVALID_RESULT'], 1)
        self.assertEqual(self.harness.snapshot(self.harness.fixture.registry), before)

    def test_postponement_blocks_csv_result(self):
        fixture = self.harness.fixture
        fixture.data.payload['matches'][0]['status'] = 'POSTPONED'
        calendar, options = fixture.data.options()
        options = {key: options[key] for key in ('contract_raw', 'reviewed_contract_sha256',
                                                 'competition', 'season_year')}
        pending = fixture.append(calendar, 'calendar', options=options)
        self.plan['previous'][self.harness.fid] = pending['event_sha256']
        self.source(self.row)
        self.assertEqual(self.execute()['counts']['HELD_STATUS_CONFLICT'], 1)
        self.assertEqual(fixture.inspect()['events'], [pending])

    def test_prior_receipt_conflict_and_reviewed_tip(self):
        fixture = self.harness.fixture
        raw = json.loads(fixture.result(None, None))
        raw.update(home_goals=1, away_goals=0)
        pending = fixture.append(encoded(raw))
        fixture.clock.return_value = self.at
        self.source(self.row)
        self.assertEqual(self.execute()['counts']['HELD_CHAIN_TIP_CONFLICT'], 1)
        self.plan['previous'][self.harness.fid] = pending['event_sha256']
        self.assertEqual(self.execute()['counts']['HELD_RESULT_CONFLICT'], 1)
        self.source(dict(self.row, FTHG='1'))
        self.assertEqual(self.execute()['counts']['RECORDED'], 1)
        self.source(dict(self.row, FTHG='1', HC='5'))
        self.assertEqual(self.execute()['counts']['HELD_RESULT_CONFLICT'], 1)
        self.assertEqual(len(fixture.inspect()['events']), 2)
