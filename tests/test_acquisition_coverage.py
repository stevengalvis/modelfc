"""Synthetic shared batch evidence; no genuine provider availability claims."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from modelfc.acquisition_coverage import compare_totals_coverage, preview_with_totals, LINES
from modelfc.five_league_readiness import SavedQuotes
from modelfc.shared_odds import snapshot_from_bytes
from tests.test_acquisition_dry_run import calendar
from tests.test_oddspapi_saved_response import saved_fixture
from tests.oddspapi_inventory_fixtures import NOW, metadata, market


def inputs():
    cal = calendar()
    definitions = []
    for mid, line in enumerate(LINES, 10):
        definition = deepcopy(metadata()[5])
        definition.update(marketId=mid, handicap=line)
        definition['outcomes'] = [{'outcomeId': mid*10+i, 'outcomeName': side}
                                  for i, side in enumerate(('Over', 'Under'))]
        definitions.append(definition)
    rows = []
    for code, fixtures in cal['competitions'].items():
        f = fixtures[0]
        row = saved_fixture(f['tournament_id'], f['fixture_id'])
        row.update(participant1Name=f['home_team'], participant2Name=f['away_team'],
                   participant1Id=f['home_provider_id'], participant2Id=f['away_provider_id'],
                   startTime=f['kickoff_utc'])
        row['bookmakerOdds']['fanduel']['markets'] = {str(mid): market(mid, main=mid==11)
                                                     for mid in range(10,14)}
        for m in row['bookmakerOdds']['fanduel']['markets'].values():
            for i, o in enumerate(m['outcomes'].values()):
                o['players']['0']['priceAmerican'] = '-111' if i == 0 else '+100'
        rows.append(row)
    return cal, rows, definitions


class CoverageTests(unittest.TestCase):
    def call(self, data=None, *, now=NOW, observed=NOW, saved=None, **kwargs):
        cal, rows, definitions = inputs() if data is None else data
        raw = json.dumps(cal).encode()
        payload, meta = json.dumps(rows).encode(), json.dumps(definitions).encode()
        saved = saved or SavedQuotes(payload, sha256(payload).hexdigest(), meta, sha256(meta).hexdigest(), observed)
        with patch('socket.socket', side_effect=AssertionError('network')), \
             patch('modelfc.guarded_acquisition.run_once', side_effect=AssertionError('runtime')), \
             patch('modelfc.goal_totals.freeze', side_effect=AssertionError('model fit')), \
             patch('modelfc.ledger_storage.write_new_record', side_effect=AssertionError('write')):
            return preview_with_totals(raw, saved=saved, calendar_sha256=sha256(raw).hexdigest(),
                enabled_competitions=kwargs.pop('enabled',list(cal['competitions'])), as_of=now, **kwargs)

    def test_five_leagues_four_independent_lines_one_normalization(self):
        with patch('modelfc.acquisition_coverage.snapshot_from_bytes', wraps=snapshot_from_bytes) as parse:
            r=self.call(reserved=179)
        self.assertEqual(parse.call_count,1)
        self.assertEqual(r['acquisition_plan']['request_demand'],1)
        coverage=r['goal_totals']
        self.assertEqual(len(coverage['fixtures']),5)
        for fixture in coverage['fixtures']:
            self.assertEqual([l['line'] for l in fixture['lines']],list(LINES))
            for line in fixture['lines']:
                self.assertEqual(line['status'],'AVAILABLE')
                self.assertEqual(line['paired_prices'],{'over':1.9,'under':2.0})
                self.assertEqual(line['over']['quotes'][0]['changed_at'],'2026-10-08T11:59:00Z')
        self.assertEqual(coverage['provider_requests'],0)
        self.assertFalse(coverage['validated']); self.assertFalse(coverage['live'])
        self.assertIsNone(coverage['recommendation'])
        self.assertEqual(coverage['model'],'NOT_ASSESSED')

    def test_partial_lines_keep_under_and_over_separate_without_changing_demand(self):
        data=inputs(); markets=data[1][0]['bookmakerOdds']['fanduel']['markets']
        del markets['10']
        del markets['12']['outcomes']['121']
        del markets['13']['outcomes']['130']
        report=self.call(data)
        lines=next(f for f in report['goal_totals']['fixtures'] if f['competition']=='E1')['lines']
        self.assertEqual([l['status'] for l in lines],['NOT_OBSERVED','AVAILABLE','INCOMPLETE','INCOMPLETE'])
        self.assertEqual(lines[2]['over']['quotes'][0]['decimal_odds'],1.9)
        self.assertEqual(lines[3]['under']['quotes'][0]['decimal_odds'],2.0)
        self.assertIsNone(lines[2]['paired_prices'])
        self.assertEqual(report['acquisition_plan']['request_demand'],1)

    def test_competition_summary_reconciles_mixed_and_empty_leagues(self):
        data = inputs()
        cal, saved_rows, definitions = data
        cal['competitions']['E0'] = []
        e1_fixtures = cal['competitions']['E1']
        for fixture_id in ('z-full', 'b-missing', 'a-missing', 'a-full'):
            kickoff = NOW + timedelta(hours=25 if fixture_id.startswith('a-') else 23)
            e1_fixtures.append(dict(e1_fixtures[0], fixture_id=fixture_id, kickoff_utc=kickoff.isoformat()))
            if fixture_id.endswith('-full'):
                row = deepcopy(saved_rows[0])
                row.update(fixtureId=fixture_id, startTime=kickoff.isoformat())
                saved_rows.append(row)
        markets = saved_rows[0]['bookmakerOdds']['fanduel']['markets']
        markets['10']['outcomes']['100']['players']['0']['changedAt'] = (NOW-timedelta(minutes=16)).isoformat()
        del markets['12']['outcomes']['121']
        del markets['13']

        report = self.call(data, enabled=['MLS', 'E1', 'E0'])['goal_totals']
        summary = report['coverage_by_competition']
        self.assertEqual(list(summary), ['E0', 'E1', 'MLS'])
        self.assertEqual(summary['E0']['fixture_counts'], {'full': 0, 'partial': 0, 'none': 0})
        self.assertEqual(summary['E1']['fixture_counts'], {'full': 2, 'partial': 1, 'none': 2})
        self.assertEqual(summary['MLS']['fixture_counts'], {'full': 1, 'partial': 0, 'none': 0})
        for line, status in zip(LINES, ('AVAILABLE', 'AVAILABLE', 'INCOMPLETE', 'NOT_OBSERVED')):
            available = ['a-full', 'z-full']
            blocked = {'FIXTURE_NOT_OBSERVED': ['a-missing', 'b-missing']}
            if status == 'AVAILABLE':
                available.insert(0, 'E1')
            else:
                blocked[status] = ['E1']
            self.assertEqual(summary['E1']['lines'][str(line)], {
                'available_fixture_ids': available, 'blocked_fixture_ids_by_status': blocked,
            })

        for code, competition in summary.items():
            fixture_ids = [row['fixture_id'] for row in report['fixtures'] if row['competition'] == code]
            self.assertEqual(sum(competition['fixture_counts'].values()), len(fixture_ids))
            self.assertEqual(list(competition['lines']), [str(line) for line in LINES])
            for line in competition['lines'].values():
                blocked = line['blocked_fixture_ids_by_status']
                self.assertEqual(list(blocked), sorted(blocked))
                classified = line['available_fixture_ids'] + [fid for ids in blocked.values() for fid in ids]
                self.assertCountEqual(classified, fixture_ids)

        e1_fixtures.reverse()
        saved_rows.reverse()
        definitions.reverse()
        repeated = self.call(data, enabled=['E0', 'E1', 'MLS'])['goal_totals']
        self.assertEqual(json.dumps(repeated['coverage_by_competition']), json.dumps(summary))

    def test_stale_suspended_missing_time_and_contradictory_prices_are_not_pairs(self):
        for change in ('stale','inactive','undated','old','future','price'):
            data=inputs(); m=data[1][0]['bookmakerOdds']['fanduel']['markets']['10']
            p=m['outcomes']['100']['players']['0']
            if change=='stale': p['staleOdds']=True
            if change=='inactive': m['marketActive']=False
            if change=='undated': p.pop('changedAt')
            if change=='old': p['changedAt']=(NOW-timedelta(minutes=16)).isoformat()
            if change=='future': p['changedAt']=(NOW+timedelta(seconds=1)).isoformat()
            if change=='price': p['priceAmerican']='+1000'
            r=self.call(data)
            lines=next(f for f in r['goal_totals']['fixtures'] if f['competition']=='E1')['lines']
            with self.subTest(change=change):
                if change == 'old':
                    self.assertEqual(lines[0]['status'], 'AVAILABLE')
                    continue
                self.assertNotEqual(lines[0]['status'],'AVAILABLE')
                self.assertIsNone(lines[0]['paired_prices'])
                self.assertEqual(lines[1]['status'],'AVAILABLE')

    def test_duplicate_market_and_unknown_outcome_fail_closed(self):
        for kind in ('duplicate','unknown'):
            data=inputs(); markets=data[1][0]['bookmakerOdds']['fanduel']['markets']
            if kind=='duplicate':
                definition=deepcopy(data[2][0]); definition['marketId']=99; data[2].append(definition)
                markets['99']=deepcopy(markets['10'])
            else: markets['10']['outcomes']['999']=deepcopy(markets['10']['outcomes']['100'])
            lines=next(f for f in self.call(data)['goal_totals']['fixtures'] if f['competition']=='E1')['lines']
            self.assertEqual(lines[0]['status'],'AMBIGUOUS' if kind=='duplicate' else 'UNRESOLVED_METADATA')
            self.assertIsNone(lines[0]['paired_prices'])

    def test_only_unmapped_outcomes_are_unknown_not_absent(self):
        data=inputs(); markets=data[1][0]['bookmakerOdds']['fanduel']['markets']
        markets['10']['outcomes']={'999':markets['10']['outcomes']['100']}
        lines=next(f for f in self.call(data)['goal_totals']['fixtures'] if f['competition']=='E1')['lines']
        self.assertEqual(lines[0]['status'],'UNRESOLVED_METADATA')
        self.assertIsNone(lines[0]['paired_prices'])
        self.assertTrue(all(l['status']=='AVAILABLE' for l in lines[1:]))

    def test_wrong_period_team_and_unsupported_lines_never_fill_target(self):
        for update in ({'period':'p1'},{'marketType':'teamtotals-team1'}, {'handicap':1.25}, {'handicap':1.0}, {'handicap':5.5}):
            data=inputs(); data[2][0].update(update)
            r=self.call(data)
            for f in r['goal_totals']['fixtures']:
                self.assertNotEqual(f['lines'][0]['status'],'AVAILABLE')
                self.assertEqual(f['lines'][1]['status'],'AVAILABLE')

    def test_calendar_identity_mismatch_missing_fixture_and_other_league_isolation(self):
        for field,value in (('participant1Id',None),
                            ('startTime',(NOW+timedelta(hours=25)).isoformat()),('tournamentId',23)):
            data=inputs(); data[1][1][field]=value
            report=self.call(data)
            rows={r['competition']:r for r in report['goal_totals']['fixtures']}
            self.assertTrue(all(l['status']=='FIXTURE_IDENTITY_MISMATCH' for l in rows['E0']['lines']))
            self.assertTrue(all(l['over']['quotes']==[] for l in rows['E0']['lines']))
            self.assertTrue(all(l['status']=='AVAILABLE' for l in rows['MLS']['lines']))
        data=inputs(); data[1][0]['participant1Name']='Different'
        with self.assertRaises(ValueError): self.call(data)
        data=inputs(); data[1].pop(0)
        rows={r['competition']:r for r in self.call(data)['goal_totals']['fixtures']}
        self.assertTrue(all(l['status']=='FIXTURE_NOT_OBSERVED' for l in rows['E1']['lines']))

    def test_old_snapshot_kickoff_and_absent_book_cannot_look_current(self):
        for kind in ('old','kickoff','book'):
            data=inputs(); now=NOW
            if kind=='old': now+=timedelta(minutes=16)
            if kind=='kickoff':
                data[0]['competitions']['E1'][0]['kickoff_utc']=NOW.isoformat()
                data[1][0]['startTime']=NOW.isoformat()
            if kind=='book': data[1][0]['bookmakerOdds']={}
            rows={r['competition']:r for r in self.call(data,now=now)['goal_totals']['fixtures']}
            expected={'old':'SNAPSHOT_STALE','kickoff':'NOT_PREMATCH','book':'BOOKMAKER_MISSING'}[kind]
            self.assertTrue(all(l['status']==expected for l in rows['E1']['lines']))

    def test_hash_future_source_and_missing_calendar_rejected(self):
        with self.assertRaises(ValueError): self.call(observed=NOW+timedelta(seconds=1))
        s=SavedQuotes(b'[]','0'*64,b'[]',sha256(b'[]').hexdigest(),NOW)
        with self.assertRaises(ValueError): self.call(saved=s)
        data=inputs(); del data[0]['competitions']['MLS']
        with self.assertRaises(ValueError): self.call(data,enabled=['MLS'])

    def test_deterministic_no_input_mutation_disabled_and_exhausted_budget(self):
        data=inputs(); before=deepcopy(data)
        r=self.call(data,reserved=180)
        self.assertEqual(data,before)
        self.assertEqual(r,self.call(data,reserved=180))
        self.assertEqual(r['acquisition_plan']['reason'],'CAPACITY_EXHAUSTED')
        disabled = self.call(enabled=[])['goal_totals']
        self.assertEqual(disabled['fixtures'], [])
        self.assertEqual(disabled['coverage_by_competition'], {})
        data[1].reverse(); data[2].reverse()
        # Snapshot identity pins raw source ordering, but interpreted coverage is canonical.
        self.assertEqual(r['goal_totals']['fixtures'],self.call(data,reserved=180)['goal_totals']['fixtures'])


class CompareTotalsCoverageTests(unittest.TestCase):
    def setUp(self):
        self.cal, self.rows, self.definitions = inputs()
        self.old = self.saved(self.rows, NOW - timedelta(seconds=30))
        self.new = self.saved(self.rows, NOW)

    def saved(self, rows, observed):
        payload, meta = json.dumps(rows).encode(), json.dumps(self.definitions).encode()
        return SavedQuotes(payload, sha256(payload).hexdigest(),
                           meta, sha256(meta).hexdigest(), observed)

    def compare(self, **overrides):
        raw = json.dumps(self.cal).encode()
        kwargs = dict(old_saved=self.old, new_saved=self.new, as_of=NOW,
                      calendar_sha256=sha256(raw).hexdigest(), enabled_competitions=['MLS', 'E1', 'E0'])
        kwargs.update(overrides)
        with patch('socket.socket', side_effect=AssertionError('network')):
            return compare_totals_coverage(raw, **kwargs)

    def test_gain_loss_and_changed_blocker(self):
        old_rows, new_rows = deepcopy(self.rows), deepcopy(self.rows)
        old_markets = old_rows[0]['bookmakerOdds']['fanduel']['markets']
        new_markets = new_rows[0]['bookmakerOdds']['fanduel']['markets']
        del old_markets['10']
        del new_markets['11']
        del old_markets['12']
        del new_markets['12']['outcomes']['121']
        self.cal['competitions']['E0'] = []
        self.old = self.saved(old_rows, self.old.retrieved_at)
        self.new = self.saved(new_rows, NOW)

        report = self.compare()
        for key, saved in [('old_snapshot_id', self.old), ('new_snapshot_id', self.new)]:
            snapshot = snapshot_from_bytes(saved.payload, saved.metadata, retrieved_at=saved.retrieved_at)
            self.assertEqual(report[key], snapshot.observation_id)
        self.assertEqual(report['bookmaker'], 'fanduel')
        self.assertEqual(report['as_of'], NOW.isoformat())
        self.assertEqual(report['changes'], [
            {'competition': 'E1', 'fixture_id': 'E1', 'line': line, 'change': change,
             'old_status': old_status, 'new_status': new_status}
            for line, change, old_status, new_status in [
                (1.5, 'gained', 'NOT_OBSERVED', 'AVAILABLE'),
                (2.5, 'lost', 'AVAILABLE', 'NOT_OBSERVED'),
                (3.5, 'changed_blocker', 'NOT_OBSERVED', 'INCOMPLETE'),
            ]
        ])
        counts = report['counts_by_competition']
        self.assertEqual(list(counts), ['E0', 'E1', 'MLS'])
        self.assertEqual(counts['E1'], {
            'old_fixture_counts': {'full': 0, 'partial': 1, 'none': 0},
            'new_fixture_counts': {'full': 0, 'partial': 1, 'none': 0},
            'gained': 1, 'lost': 1, 'changed_blocker': 1,
        })
        self.assertEqual(counts['E0']['new_fixture_counts'], {'full': 0, 'partial': 0, 'none': 0})
        self.assertEqual(counts['MLS']['new_fixture_counts'], {'full': 1, 'partial': 0, 'none': 0})

    def test_no_status_change(self):
        report = self.compare()
        self.assertNotEqual(report['old_snapshot_id'], report['new_snapshot_id'])
        self.assertEqual(report['changes'], [])
        for counts in report['counts_by_competition'].values():
            self.assertEqual(counts['old_fixture_counts'], counts['new_fixture_counts'])
            self.assertEqual([counts[key] for key in ('gained', 'lost', 'changed_blocker')], [0, 0, 0])

    def test_invalid_inputs(self):
        for error, overrides in [
            ('SAVED_QUOTE_ORDER_REJECTED', dict(old_saved=self.new)),
            ('SAVED_QUOTE_ORDER_REJECTED', dict(old_saved=self.new, new_saved=self.old)),
            ('SAVED_QUOTE_TIME_REJECTED', dict(new_saved=replace(self.new, retrieved_at=NOW + timedelta(seconds=1)))),
            ('SAVED_QUOTE_PIN_OR_SIZE_REJECTED', dict(old_saved=None)),
            ('SAVED_QUOTE_PIN_OR_SIZE_REJECTED', dict(new_saved=replace(self.new, payload_sha256='0' * 64))),
            ('CALENDAR_HASH_OR_SIZE_REJECTED', dict(calendar_sha256='0' * 64)),
            ('ENABLED_SELECTION_REJECTED', dict(enabled_competitions=['MLS', 'MLS'])),
        ]:
            with self.subTest(error=error, overrides=list(overrides)), self.assertRaisesRegex(ValueError, error):
                self.compare(**overrides)

    def test_bookmaker_mismatch(self):
        def different_bookmaker(payload, meta, *, retrieved_at):
            snapshot = snapshot_from_bytes(payload, meta, retrieved_at=retrieved_at)
            return replace(snapshot, bookmaker='draftkings') if retrieved_at == NOW else snapshot

        # The saved parser currently emits FanDuel only.
        with patch('modelfc.acquisition_coverage.snapshot_from_bytes', side_effect=different_bookmaker):
            with self.assertRaisesRegex(ValueError, 'SAVED_QUOTE_BOOKMAKER_MISMATCH'):
                self.compare()
