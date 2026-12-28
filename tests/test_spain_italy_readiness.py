"""Entirely synthetic normalized calendars, names, provider IDs and history."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.five_league_readiness import Evidence, SavedQuotes, report as shared_report
from modelfc.spain_italy_readiness import calendar, report
from tests.test_five_league_readiness import e1, e0

NOW = datetime(2026, 10, 22, 12, tzinfo=timezone.utc)


def sample(code='SP1'):
    teams = [{'source_team_id': f'synthetic-{i}', 'source_name': f'Synthetic Team {i}',
              'history_name': f'Team {i}'} for i in range(20)]
    contract = {'version': 1, 'competition': code, 'source': 'synthetic-only',
        'source_competition_id': 'synthetic-league', 'source_season_id': 'synthetic-season',
        'season_year': 2026, 'timezone': 'Europe/Madrid' if code == 'SP1' else 'Europe/Rome', 'team_bindings': teams}
    ring, rounds = list(teams), []
    for _ in range(19):
        rounds.append([(ring[i], ring[-1-i]) for i in range(10)])
        ring = [ring[0], ring[-1], *ring[1:-1]]
    rounds += [[(a, h) for h, a in pairs] for pairs in rounds]
    rows = []
    for number, pairs in enumerate(rounds, 1):
        for h, a in pairs:
            rows.append({'fixture_id': f'synthetic-fixture-{len(rows)}', 'kickoff': '2027-05-01T14:00:00Z',
                'matchday': number, 'home_id': h['source_team_id'], 'home_name': h['source_name'],
                'away_id': a['source_team_id'], 'away_name': a['source_name'], 'status': 'SCHEDULED', 'goals': None})
    rows[0].update(kickoff='2026-10-20T18:00:00Z', status='FT', goals=[0, 0])
    source = 'SYNTHETIC ORIGINAL SOURCE - NOT GENUINE EVIDENCE'
    bundle = {k: contract[k] for k in ('version', 'competition', 'source', 'source_competition_id', 'source_season_id')}
    bundle.update(season_start='2026-08-01', season_end='2027-05-31', stage='REGULAR_SEASON',
        retrieved_at=NOW.isoformat(), source_payload=source, source_sha256=fingerprint(source.encode()), matches=rows)
    history = f'Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HC,AC,HS,HST\n{code},20/10/2026,Team 0,Team 19,0,0,D,0,0,2,7\n'.encode()
    return contract, bundle, history


def evidence(code='SP1', contract=None, bundle=None, history=None, retrieved=NOW, provenance='SYNTHETIC'):
    c, b, h = sample(code)
    c, b, h = contract or c, bundle or b, h if history is None else history
    cb, bb = encoded(c), encoded(b)
    return Evidence(code, 8 if code == 'SP1' else 23, 2026, date(2026, 10, 22),
        calendar=bb, calendar_sha256=fingerprint(bb), mapping=cb, mapping_sha256=fingerprint(cb),
        sources=((code+'_2627.csv', h, fingerprint(h), retrieved),), provenance=provenance)


def league(e, **kwargs):
    return next(r for r in report({e.competition:e}, as_of=NOW, **kwargs)['leagues'] if r['competition']==e.competition)


EARLY_NOW = datetime(2026, 8, 1, 12, tzinfo=timezone.utc)


def early_sample(code):
    """Synthetic native-shaped data; the reviewed fixture IDs alone are real."""
    c, b, h = sample(code)
    native_code, comp_id, start, kickoff, ids = (
        ('PD', 2014, '2026-08-16', '2026-08-15T20:00:00Z', [564634, 564633])
        if code == 'SP1' else
        ('SA', 2019, '2026-08-23', '2026-08-22T20:00:00Z', [558629, 558632, 558631, 558636]))
    c.update(source='football-data.org', source_competition_id=str(comp_id), source_season_id='999')
    for i, team in enumerate(c['team_bindings']):
        old = team['source_team_id']; team['source_team_id'] = str(10000+i)
        for row in b['matches']:
            for side in ('home', 'away'):
                if row[side+'_id'] == old:
                    row[side+'_id'] = team['source_team_id']
    b.update({key: c[key] for key in ('source', 'source_competition_id', 'source_season_id')})
    b.update(season_start=start, retrieved_at=EARLY_NOW.isoformat())
    comp = {'id': comp_id, 'code': native_code, 'type': 'LEAGUE'}
    native = {'filters': {'season': '2026'}, 'competition': comp.copy(), 'matches': []}
    for row, fixture_id in zip(b['matches'], ids):
        row.update(fixture_id=str(fixture_id), kickoff=kickoff, status='SCHEDULED', goals=None)
        native['matches'].append({
            'id': fixture_id, 'competition': comp.copy(),
            'season': {'id': 999, 'startDate': start, 'endDate': b['season_end']},
            'stage': 'REGULAR_SEASON', 'matchday': 1, 'utcDate': kickoff,
            'homeTeam': {'id': int(row['home_id']), 'name': row['home_name']},
            'awayTeam': {'id': int(row['away_id']), 'name': row['away_name']},
            'status': 'TIMED', 'score': {'fullTime': {'home': None, 'away': None}},
        })
    return c, b, h, native


def early_evidence(code, c, b, h, native):
    b['source_payload'] = encoded(native).decode()
    b['source_sha256'] = fingerprint(b['source_payload'].encode())
    return replace(evidence(code, c, b, h), selected_day=EARLY_NOW.date())


class SpainItalyTests(unittest.TestCase):
    def test_reviewed_early_native_fixtures_for_both_leagues(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code), patch('socket.socket', side_effect=AssertionError('network')):
                c, b, h, native = early_sample(code)
                e = early_evidence(code, c, b, h, native)
                cal, mapping, rows = calendar(e, EARLY_NOW)
                self.assertEqual(cal['state'], 'VALID')
                self.assertEqual(cal['fixture_count'], 380)
                self.assertEqual(mapping['state'], 'VALID')
                self.assertFalse(cal['normalization_authenticated'])
                self.assertEqual(len([r for r in rows if r['day'].isoformat() < b['season_start']]), len(native['matches']))
                result = next(r for r in report({code: e}, as_of=EARLY_NOW)['leagues'] if r['competition'] == code)
                for market in result['markets'].values():
                    self.assertEqual(market['gates']['calendar']['state'], 'VALID')
                    self.assertEqual(market['input_state'], 'UNSUPPORTED')
                    self.assertFalse(market['validated']); self.assertFalse(market['live'])

    def test_early_exception_rejects_mismatches(self):
        changes = ('provider', 'competition', 'native_competition', 'native_code', 'filter', 'other_season',
                   'season_id', 'missing_season', 'native_start', 'native_end', 'declared_start', 'fixture_id', 'other_league_id',
                   'missing_fixture', 'duplicate_fixture', 'duplicate_string_id', 'native_id_type', 'round', 'native_round',
                   'stage', 'kickoff', 'early_day', 'late_day', 'home_id', 'home_name', 'normalized_team',
                   'swapped_teams', 'status', 'score', 'missing_score', 'empty_matches')
        for code in ('SP1', 'I1'):
            for change in changes:
                with self.subTest(code=code, change=change):
                    c, b, h, n = early_sample(code)
                    r, m = b['matches'][0], n['matches'][0]
                    if change == 'provider': c['source'] = b['source'] = 'other'
                    if change == 'competition': c['source_competition_id'] = b['source_competition_id'] = '1'
                    if change == 'native_competition': m['competition']['id'] = 1
                    if change == 'native_code': n['competition']['code'] = 'other'
                    if change == 'filter': n['filters']['season'] = '2025'
                    if change == 'other_season': c['season_year'] = 2025
                    if change == 'season_id': m['season']['id'] = 998
                    if change == 'missing_season': del m['season']
                    if change == 'native_start': m['season']['startDate'] = '2026-08-01'
                    if change == 'native_end': m['season']['endDate'] = '2027-05-30'
                    if change == 'declared_start': b['season_start'] = '2026-08-24'
                    if change == 'fixture_id': r['fixture_id'] = '123456'
                    if change == 'other_league_id': r['fixture_id'] = '558629' if code == 'SP1' else '564634'
                    if change == 'missing_fixture': n['matches'].pop(0)
                    if change == 'duplicate_fixture': n['matches'].append(m.copy())
                    if change == 'duplicate_string_id': n['matches'].append({**m, 'id': str(m['id'])})
                    if change == 'native_id_type': m['id'] = str(m['id'])
                    if change == 'round': r['matchday'] = 2
                    if change == 'native_round': m['matchday'] = 2
                    if change == 'stage': m['stage'] = 'PLAYOFF'
                    if change == 'kickoff': m['utcDate'] = m['utcDate'].replace('20:00', '21:00')
                    if change == 'early_day': r['kickoff'] = m['utcDate'] = '2026-08-01T20:00:00Z'
                    if change == 'late_day': r['kickoff'] = m['utcDate'] = '2027-06-01T20:00:00Z'
                    if change == 'home_id': m['homeTeam']['id'] += 1
                    if change == 'home_name': m['homeTeam']['name'] = 'Other'
                    if change == 'normalized_team': r['home_id'], r['home_name'] = r['away_id'], r['away_name']
                    if change == 'swapped_teams': m['homeTeam'], m['awayTeam'] = m['awayTeam'], m['homeTeam']
                    if change == 'status': m['status'] = 'FINISHED'
                    if change == 'score': m['score']['fullTime']['home'] = 1
                    if change == 'missing_score': del m['score']
                    if change == 'empty_matches': n['matches'] = []
                    e = early_evidence(code, c, b, h, n)
                    with self.assertRaises(ValueError):
                        calendar(e, EARLY_NOW)

    def test_early_local_midnight_and_finished_coverage(self):
        for code, previous_day, current_day in (('SP1', '2026-08-14', '15/08/2026'),
                                                 ('I1', '2026-08-21', '22/08/2026')):
            with self.subTest(code=code):
                c, b, h, n = early_sample(code)
                b['matches'][0]['kickoff'] = n['matches'][0]['utcDate'] = previous_day+'T22:15:00Z'
                e = early_evidence(code, c, b, h, n)
                self.assertEqual(calendar(e, EARLY_NOW)[0]['state'], 'VALID')
                b['matches'][0]['kickoff'] = n['matches'][0]['utcDate'] = previous_day+'T21:59:00Z'
                with self.assertRaises(ValueError): calendar(early_evidence(code, c, b, h, n), EARLY_NOW)
                b['matches'][0]['kickoff'] = n['matches'][0]['utcDate'] = previous_day+'T22:15:00Z'
                history = f'Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HC,AC,HS,HST\n'
                names = {t['source_team_id']: t['history_name'] for t in c['team_bindings']}
                for row, native in zip(b['matches'], n['matches']):
                    row.update(status='FT', goals=[0, 0])
                    native['status'] = 'FINISHED'; native['score']['fullTime'] = {'home': 0, 'away': 0}
                    history += f"{code},{current_day},{names[row['home_id']]},{names[row['away_id']]},0,0,D,0,0,2,7\n"
                at = datetime(2026, 8, 24, 12, tzinfo=timezone.utc)
                b['retrieved_at'] = at.isoformat()
                e = early_evidence(code, c, b, history.encode(), n)
                e = replace(e, selected_day=at.date(), sources=((code+'_2627.csv', history.encode(), fingerprint(history.encode()), at),))
                result = next(r for r in report({code: e}, as_of=at)['leagues'] if r['competition'] == code)
                for market in result['markets'].values():
                    self.assertEqual(market['gates']['calendar']['state'], 'VALID')
                    self.assertEqual(market['gates']['coverage']['state'], 'VALID')
                    self.assertEqual(market['gates']['coverage']['prior_matches'], len(n['matches']))
                n['matches'][0]['score']['fullTime']['home'] = False
                with self.assertRaises(ValueError): calendar(early_evidence(code, c, b, h, n), at)

    def test_early_pin_json_bounds_and_existing_gates(self):
        c, b, h, n = early_sample('SP1')
        for source in ('', 'not json', '{"matches":[],"matches":[]}'):
            e = early_evidence('SP1', c, b, h, n)
            b['source_payload'] = source; b['source_sha256'] = fingerprint(source.encode())
            e = replace(e, calendar=encoded(b), calendar_sha256=fingerprint(encoded(b)))
            with self.subTest(source=source), self.assertRaises(ValueError): calendar(e, EARLY_NOW)
        e = early_evidence('SP1', c, b, h, n)
        b['source_sha256'] = '0'*64
        e = replace(e, calendar=encoded(b), calendar_sha256=fingerprint(encoded(b)))
        with self.assertRaises(ValueError): calendar(e, EARLY_NOW)
        for change in ('incomplete', 'round', 'stale', 'unknown', 'cancelled'):
            c, b, h, n = early_sample('SP1')
            if change == 'incomplete': b['matches'].pop()
            if change == 'round': b['matches'][10]['matchday'] = 3
            if change == 'stale': b['retrieved_at'] = (EARLY_NOW-timedelta(hours=7)).isoformat()
            if change == 'cancelled':
                b['matches'][0].update(status='CANCELLED'); n['matches'][0]['status'] = 'CANCELLED'
            e = early_evidence('SP1', c, b, h, n)
            if change == 'unknown': e = replace(e, provenance='UNKNOWN')
            if change in ('incomplete', 'round'):
                with self.subTest(change=change), self.assertRaises(ValueError): calendar(e, EARLY_NOW)
            else:
                at = datetime(2026, 8, 16, 12, tzinfo=timezone.utc) if change == 'cancelled' else EARLY_NOW
                if change == 'cancelled': b['retrieved_at'] = at.isoformat(); e = early_evidence('SP1', c, b, h, n)
                self.assertEqual(calendar(e, at)[0]['state'], {'stale': 'STALE', 'unknown': 'UNKNOWN', 'cancelled': 'BLOCKED'}[change])

    def test_both_leagues_complete_zero_values_unqualified(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code), patch('socket.socket', side_effect=AssertionError('network')):
                r=league(evidence(code))
            self.assertEqual(set(r['markets']), {'corners','btts','goal_totals'})
            for m in r['markets'].values():
                self.assertEqual(m['gates']['calendar']['state'],'VALID')
                self.assertEqual(m['gates']['coverage']['prior_matches'],1)
                self.assertEqual(m['gates']['history']['state'],'VALID')
                self.assertEqual(m['input_state'],'UNSUPPORTED')
                self.assertFalse(m['validated']);self.assertFalse(m['live'])

    def test_partial_or_mislabelled_round_never_complete(self):
        for change in ('partial','round','duplicate','pair'):
            c,b,h=sample()
            if change=='partial':b['matches'].pop()
            if change=='round':b['matches'][0]['matchday']=2
            if change=='duplicate':b['matches'][1]['fixture_id']=b['matches'][0]['fixture_id']
            if change=='pair':b['matches'][1].update({k:b['matches'][0][k] for k in ('home_id','home_name','away_id','away_name')})
            r=league(evidence(bundle=b))
            self.assertEqual(r['markets']['btts']['gates']['calendar']['state'],'INVALID',change)

    def test_mapping_ambiguity_and_cross_league_scope(self):
        for key in ('source_team_id','source_name','history_name'):
            c,b,h=sample();c['team_bindings'][1][key]=c['team_bindings'][0][key].upper()
            self.assertEqual(league(evidence(contract=c))['markets']['btts']['gates']['calendar']['state'],'INVALID')
        e=evidence()
        for changed in (replace(e,tournament_id=23),replace(e,season_year=2025),replace(e,stage='PLAYOFF')):
            self.assertEqual(league(changed)['markets']['btts']['gates']['calendar']['state'],'INVALID')

    def test_corner_missing_or_invalid_does_not_block_goals(self):
        c,b,h=sample()
        for replacement in (b'D,,,2,7', b'D,-1,0,2,7'):
            r=league(evidence(history=h.replace(b'D,0,0,2,7',replacement)))
            self.assertNotEqual(r['markets']['corners']['gates']['coverage']['state'],'VALID')
            for m in ('btts','goal_totals'):
                self.assertEqual(r['markets'][m]['gates']['coverage']['state'],'VALID')
                self.assertEqual(r['markets'][m]['gates']['history']['validation_scope'],'GOALS')

    def test_invalid_missing_goals_and_ftr_rejected(self):
        c,b,h=sample()
        for values in (b',,0,D,',b',-1,0,D,',b',0,0,H,'):
            r=league(evidence(history=h.replace(b',0,0,D,',values)))
            for m in r['markets'].values():self.assertEqual(m['gates']['history']['state'],'INVALID')

    def test_calendar_scores_and_history_reconcile_both_ways(self):
        c,b,h=sample();b['matches'][0]['goals']=[1,0]
        self.assertEqual(league(evidence(bundle=b))['markets']['btts']['gates']['coverage']['reason'],'HISTORY_CALENDAR_SCORE_CONFLICT')
        for hist in (h.splitlines(keepends=True)[0], h+h.splitlines(keepends=True)[1].replace(b'20/10',b'19/10')):
            self.assertNotEqual(league(evidence(history=hist))['markets']['btts']['gates']['coverage']['state'],'VALID')

    def test_provenance_stale_unknown_future_and_pins(self):
        for timestamp,state in ((None,'UNKNOWN'),((NOW-timedelta(hours=7)).isoformat(),'STALE'),
                                 ((NOW+timedelta(seconds=1)).isoformat(),'INVALID')):
            c,b,h=sample();b['retrieved_at']=timestamp
            self.assertEqual(league(evidence(bundle=b))['markets']['btts']['gates']['calendar']['state'],state)
        for e in (replace(evidence(),calendar_sha256='0'*64),replace(evidence(),mapping_sha256='0'*64)):
            self.assertEqual(league(e)['markets']['btts']['gates']['calendar']['state'],'INVALID')
        for e in (evidence(provenance='UNKNOWN'),evidence(retrieved=None)):
            self.assertEqual(league(e)['markets']['btts']['gates']['history']['state'],'UNKNOWN')
        _,_,old_history=sample()
        old_history=old_history.replace(b'20/10/2026',b'01/10/2026')
        self.assertEqual(league(evidence(history=old_history,retrieved=NOW-timedelta(days=15)))['markets']['btts']['gates']['history']['state'],'STALE')

    def test_bad_source_hash_names_stage_and_result_types(self):
        for change in ('hash','name','stage','bool_score','aet','scope'):
            c,b,h=sample()
            if change=='hash':b['source_sha256']='0'*64
            if change=='name':b['matches'][0]['home_name']='wrong'
            if change=='stage':b['stage']='PLAYOFF'
            if change=='bool_score':b['matches'][0]['goals']=[True,0]
            if change=='aet':b['matches'][0]['status']='AET'
            if change=='scope':b['source_competition_id']='other'
            self.assertEqual(league(evidence(bundle=b))['markets']['btts']['gates']['calendar']['state'],'INVALID',change)

    def test_prior_unresolved_is_blocked_not_empty(self):
        c,b,h=sample();b['matches'][0].update(status='POSTPONED',goals=None)
        self.assertEqual(league(evidence(bundle=b))['markets']['btts']['gates']['calendar']['reason'],'CALENDAR_PRIOR_UNRESOLVED')

    def test_local_day_and_same_day_results_not_history(self):
        c,b,h=sample();b['matches'][0]['kickoff']='2026-10-19T23:30:00Z'
        self.assertEqual(league(evidence(bundle=b))['markets']['btts']['gates']['coverage']['state'],'VALID')
        b['matches'][0]['kickoff']='2026-10-22T08:00:00Z'
        e=evidence(bundle=b,history=h.splitlines(keepends=True)[0])
        self.assertEqual(league(e)['markets']['btts']['gates']['coverage']['prior_matches'],0)

    def test_unknown_input_and_malformed_json_fail_closed(self):
        for data in (b'{}',b'{"x":1,"x":2}',b'invalid'):
            e=replace(evidence(),calendar=data,calendar_sha256=fingerprint(data))
            self.assertEqual(league(e)['markets']['btts']['gates']['calendar']['state'],'INVALID')
        result=report({},as_of=NOW)
        self.assertEqual(len(result['leagues']),5)
        for changed in (replace(evidence(),mapping=None),replace(evidence(),calendar=None)):
            self.assertEqual(league(changed)['markets']['btts']['gates']['calendar']['state'],'MISSING')

    def test_history_duplicates_wrong_div_and_future_receipt(self):
        c,b,h=sample()
        for data in (h+h.splitlines(keepends=True)[1],h.replace(b'SP1,',b'I1,')):
            self.assertEqual(league(evidence(history=data))['markets']['btts']['gates']['history']['state'],'INVALID')
        self.assertEqual(league(evidence(retrieved=NOW+timedelta(seconds=1)))['markets']['btts']['gates']['history']['state'],'INVALID')

    def test_season_bounds_timezone_and_future_finished_fixture(self):
        c,b,h=sample();c['timezone']='Europe/London'
        self.assertEqual(league(evidence(contract=c))['markets']['btts']['gates']['calendar']['state'],'INVALID')
        for field,value in (('season_end','2028-05-31'),('season_start','2026-11-01')):
            c,b,h=sample();b[field]=value
            self.assertEqual(league(evidence(bundle=b))['markets']['btts']['gates']['calendar']['state'],'INVALID')
        c,b,h=sample();b['matches'][0]['kickoff']='2026-10-23T18:00:00Z'
        self.assertEqual(league(evidence(bundle=b))['markets']['btts']['gates']['calendar']['state'],'INVALID')

    def test_quotes_use_shared_normalization_without_qualification(self):
        from tests.oddspapi_inventory_fixtures import NOW as at, metadata
        from tests.test_oddspapi_saved_response import saved_fixture
        payload=encoded([saved_fixture(8,'synthetic-sp1'),saved_fixture(23,'synthetic-i1')])
        meta=encoded(metadata())
        quotes=SavedQuotes(payload,fingerprint(payload),meta,fingerprint(meta),at)
        for q,state in ((quotes,'AVAILABLE'),(replace(quotes,payload_sha256='0'*64),'INVALID'),
                        (replace(quotes,retrieved_at=at-timedelta(hours=7)),'STALE')):
            result=report({},as_of=at,quotes=q)
            for r in result['leagues']:
                if r['competition'] not in ('SP1','I1'):continue
                for m in r['markets'].values():
                    self.assertEqual(m['gates']['quotes']['state'],state)
                    self.assertEqual(m['input_state'],'UNSUPPORTED')
                    self.assertFalse(m['validated'])

    def test_e1_e0_and_mls_rows_unchanged(self):
        e,now=e0();inputs={'E0':e,'E1':e1()}
        base=shared_report(inputs,as_of=now);extended=report(inputs,as_of=now)
        for code in ('E1','E0','MLS'):
            self.assertEqual(next(r for r in base['leagues'] if r['competition']==code),
                             next(r for r in extended['leagues'] if r['competition']==code))

    def test_deterministic_reordered_calendar_and_no_self_attestation(self):
        c,b,h=sample();first=league(evidence(bundle=b,provenance='SUPPLIED'))
        b['matches'].reverse();second=league(evidence(bundle=b,provenance='SUPPLIED'))
        self.assertEqual(first['markets']['corners']['gates']['coverage'],second['markets']['corners']['gates']['coverage'])
        e=evidence();self.assertEqual(encoded(league(e)),encoded(league(e)))
        self.assertFalse(first['markets']['btts']['gates']['calendar']['normalization_authenticated'])


if __name__=='__main__':unittest.main()
