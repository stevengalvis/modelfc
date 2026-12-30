"""Synthetic SP1/I1 calendar and corner-history boundaries; no provider access."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from modelfc.acquisition_storage import fingerprint
from modelfc.history_coverage import CoverageRejected, audit_sources, validated_sources


NOW = datetime(2026, 10, 22, 12, tzinfo=timezone.utc)
HEADER = b'Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HC,AC\n'


def row(code, day='20/10/2026', home='Team 0', away='Team 19', corners='0,0'):
    return f'{code},{day},{home},{away},0,0,D,{corners}\n'.encode()


def source(code, raw, retrieved=NOW):
    return (f'{code}_2627.csv', raw, fingerprint(raw), retrieved)


def corner_report(code, *, bundle=None, raw=None, selected_day=date(2026, 10, 22),
                  observed=NOW, retrieved=NOW, sources=None):
    from modelfc.spain_italy_readiness import report
    from tests.test_spain_italy_readiness import evidence

    raw = HEADER + row(code) if raw is None else raw
    e = evidence(code, bundle=bundle, history=raw, retrieved=retrieved)
    e = replace(e, selected_day=selected_day,
                sources=(source(code, raw, retrieved),) if sources is None else sources)
    output = report({code: e}, as_of=observed)
    league = next(item for item in output['leagues'] if item['competition'] == code)
    return output, league['markets']


class SpainItalyCornerBoundaryTests(unittest.TestCase):
    def setUp(self):
        network = patch('socket.socket', side_effect=AssertionError('provider access'))
        network.start()
        self.addCleanup(network.stop)

    def assert_unqualified(self, output, markets):
        self.assertEqual(output['provider_requests'], 0)
        corners = markets['corners']
        self.assertEqual(corners['input_state'], 'UNSUPPORTED')
        self.assertEqual(corners['gates']['model']['reason'], 'MODEL_CONSUMER_UNQUALIFIED')
        self.assertFalse(corners['validated'])
        self.assertFalse(corners['live'])

    def test_local_midnight_and_selected_day_bound_prior_results(self):
        from tests.test_spain_italy_readiness import sample

        # October 20 23:30 UTC is October 21 in both Madrid and Rome.
        for code in ('SP1', 'I1'):
            for minute, expected in ((59, 0), (60, 1)):
                with self.subTest(code=code, minute=minute):
                    observed = datetime(2026, 10, 21, 21, tzinfo=timezone.utc) + timedelta(minutes=minute)
                    _, bundle, _ = sample(code)
                    bundle['matches'][0]['kickoff'] = '2026-10-20T23:30:00Z'
                    bundle['retrieved_at'] = observed.isoformat()
                    raw = HEADER + row(code, day='21/10/2026')
                    output, markets = corner_report(code, bundle=bundle, raw=raw,
                                                     observed=observed, retrieved=observed)
                    gates = markets['corners']['gates']
                    self.assertEqual(gates['calendar']['state'], 'VALID')
                    self.assertEqual(gates['coverage']['state'], 'VALID')
                    self.assertEqual(gates['coverage']['prior_matches'], expected)
                    # Inventory is counted against selected_day, not the observed local day.
                    self.assertEqual(gates['history']['complete_team_observations'], 2)
                    self.assert_unqualified(output, markets)
                    local_cutoff = date(2026, 10, 21 + expected)
                    audit = audit_sources(code, [source(code, raw, observed)],
                                          before=local_cutoff, observed_at=observed)
                    self.assertEqual(audit['eligible_fixtures'], expected)
                    self.assertEqual(audit['excluded_at_or_after_cutoff'], 1 - expected)
                    self.assertEqual(audit['calendar_completeness'], 'NOT_ASSESSED')
                    if expected:
                        _, earlier = corner_report(code, bundle=bundle, raw=raw,
                                                   selected_day=date(2026, 10, 21),
                                                   observed=observed, retrieved=observed)
                        self.assertEqual(earlier['corners']['gates']['coverage']['prior_matches'], 0)
                        self.assertEqual(earlier['corners']['gates']['history']['complete_team_observations'], 0)

    def test_inventory_does_not_prove_calendar_completeness(self):
        from tests.test_spain_italy_readiness import sample

        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                contract, bundle, _ = sample(code)
                bundle['matches'][1].update(kickoff='2026-10-19T18:00:00Z', status='FT', goals=[0, 0])
                raw = HEADER + row(code)
                names = {team['source_team_id']: team['history_name'] for team in contract['team_bindings']}
                match = bundle['matches'][1]
                complete = raw + row(code, day='19/10/2026', home=names[match['home_id']],
                                     away=names[match['away_id']])
                _, baseline = corner_report(code, bundle=bundle, raw=complete)
                self.assertEqual(baseline['corners']['gates']['coverage']['prior_matches'], 2)
                audit = audit_sources(code, [source(code, raw)], before=NOW.date(), observed_at=NOW)
                self.assertEqual(audit['eligible_fixtures'], 1)
                self.assertEqual(audit['calendar_completeness'], 'NOT_ASSESSED')
                output, markets = corner_report(code, bundle=bundle, raw=raw)
                self.assertEqual(markets['corners']['gates']['history']['state'], 'VALID')
                self.assertEqual(markets['corners']['gates']['coverage']['reason'], 'HISTORY_CALENDAR_MISSING_OR_EXTRA')
                self.assertEqual(markets['corners']['gates']['coverage']['state'], 'BLOCKED')
                self.assert_unqualified(output, markets)

    def test_missing_source_or_receipt_is_not_qualified(self):
        for code in ('SP1', 'I1'):
            raw = HEADER + row(code)
            for kind in ('source', 'retrieval', 'pin'):
                with self.subTest(code=code, kind=kind):
                    supplied = {'source': (), 'retrieval': (source(code, raw, None),),
                                'pin': ((f'{code}_2627.csv', raw, None, NOW),)}[kind]
                    output, markets = corner_report(code, raw=raw, sources=supplied)
                    history = markets['corners']['gates']['history']
                    self.assertEqual((history['state'], history['reason']), {
                        'source': ('MISSING', 'HISTORY_MISSING'),
                        'retrieval': ('UNKNOWN', 'HISTORY_PROVENANCE_UNKNOWN'),
                        'pin': ('INVALID', 'HISTORY_REJECTED'),
                    }[kind])
                    if kind == 'retrieval':
                        self.assertIsNone(history['sources'][0]['retrieved_at'])
                        self.assertEqual(markets['corners']['gates']['coverage']['state'], 'VALID')
                    else:
                        self.assertEqual(markets['corners']['gates']['coverage']['reason'], 'HISTORY_REJECTED')
                    self.assert_unqualified(output, markets)
                    with self.assertRaises(CoverageRejected):
                        validated_sources(code, supplied, before=NOW.date(), observed_at=NOW,
                                          validation_scope='GOALS_CORNERS')

    def test_history_audit_local_cutoffs_and_receipt_validation(self):
        for code in ('SP1', 'I1'):
            raw = HEADER + row(code, day='21/10/2026', corners=',0')
            observed = datetime(2026, 10, 21, 22, tzinfo=timezone.utc)
            supplied = source(code, raw, observed)
            with self.subTest(code=code):
                before = audit_sources(code, [supplied], before=date(2026, 10, 21), observed_at=observed)
                after = audit_sources(code, [supplied], before=date(2026, 10, 22), observed_at=observed)
                self.assertEqual((before['eligible_fixtures'], before['excluded_at_or_after_cutoff']), (0, 1))
                self.assertEqual((after['eligible_fixtures'], after['excluded_at_or_after_cutoff']), (1, 0))
                self.assertEqual(after['seasons'][0]['fields']['corners']['missing_team_values'], 1)
                self.assertEqual(after['calendar_completeness'], 'NOT_ASSESSED')
                self.assertEqual(after['sources'][0]['sha256'], fingerprint(raw))
                with self.assertRaises(CoverageRejected):
                    audit_sources(code, [source(code, raw, None)], before=date(2026, 10, 22), observed_at=observed)

    def test_local_same_day_receipt_is_rejected_by_readiness_utc_date_check(self):
        from tests.test_spain_italy_readiness import sample

        observed = datetime(2026, 10, 21, 22, 30, tzinfo=timezone.utc)
        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                _, bundle, _ = sample(code)
                bundle['matches'][0]['kickoff'] = '2026-10-21T22:10:00Z'
                bundle['retrieved_at'] = observed.isoformat()
                raw = HEADER + row(code, day='22/10/2026')
                audit = audit_sources(code, [source(code, raw, observed)],
                                      before=date(2026, 10, 22), observed_at=observed)
                self.assertEqual(audit['excluded_at_or_after_cutoff'], 1)
                output, markets = corner_report(code, bundle=bundle, raw=raw,
                                                 observed=observed, retrieved=observed)
                self.assertEqual(markets['corners']['gates']['calendar']['state'], 'VALID')
                self.assertEqual(markets['corners']['gates']['history']['reason'], 'HISTORY_REJECTED')
                self.assertEqual(markets['corners']['gates']['coverage']['reason'], 'HISTORY_REJECTED')
                self.assert_unqualified(output, markets)

    def test_team_mismatch_and_extra_history_block_reconciliation(self):
        for code in ('SP1', 'I1'):
            for change in ('home', 'away', 'swapped', 'extra'):
                with self.subTest(code=code, change=change):
                    raw = HEADER + {
                        'home': row(code, home='Unknown Team'),
                        'away': row(code, away='Unknown Team'),
                        'swapped': row(code, home='Team 19', away='Team 0'),
                        'extra': row(code) + row(code, day='19/10/2026', home='Team 1', away='Team 2'),
                    }[change]
                    output, markets = corner_report(code, raw=raw)
                    self.assertEqual(markets['corners']['gates']['history']['state'], 'VALID')
                    for market in ('corners', 'btts', 'goal_totals'):
                        gate = markets[market]['gates']['coverage']
                        self.assertEqual((gate['state'], gate['reason']),
                                         ('BLOCKED', 'HISTORY_CALENDAR_MISSING_OR_EXTRA'))
                    self.assert_unqualified(output, markets)

    def test_score_conflict_blocks_reconciliation_for_all_markets(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                raw = (HEADER + row(code)).replace(b',0,0,D,', b',1,0,H,')
                output, markets = corner_report(code, raw=raw)
                self.assertEqual(markets['corners']['gates']['history']['state'], 'VALID')
                for market in ('corners', 'btts', 'goal_totals'):
                    gate = markets[market]['gates']['coverage']
                    self.assertEqual((gate['state'], gate['reason']),
                                     ('BLOCKED', 'HISTORY_CALENDAR_SCORE_CONFLICT'))
                self.assert_unqualified(output, markets)

    def test_missing_corners_are_not_zero_and_do_not_block_goals(self):
        for code in ('SP1', 'I1'):
            for corners in ('0,0', ',0', '0,', ','):
                with self.subTest(code=code, corners=corners):
                    raw = HEADER + row(code, corners=corners)
                    output, markets = corner_report(code, raw=raw)
                    gate = markets['corners']['gates']['coverage']
                    self.assertEqual(gate['state'], 'VALID' if corners == '0,0' else 'MISSING')
                    if corners != '0,0':
                        self.assertEqual(gate['reason'], 'CALENDAR_CORNER_HISTORY_GAP')
                    for market in ('btts', 'goal_totals'):
                        self.assertEqual(markets[market]['gates']['coverage']['state'], 'VALID')
                        self.assertEqual(markets[market]['gates']['history']['state'], 'VALID')
                    audit = audit_sources(code, [source(code, raw)], before=NOW.date(), observed_at=NOW)
                    fields = audit['seasons'][0]['fields']['corners']
                    self.assertEqual(fields['complete_fixtures'], int(corners == '0,0'))
                    self.assertEqual(fields['missing_team_values'],
                                     sum(not value for value in corners.split(',')))
                    self.assert_unqualified(output, markets)

    def test_malformed_corners_reject_corner_scope_but_not_goals(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code):
                output, markets = corner_report(code, raw=HEADER + row(code, corners='bad,0'))
                self.assertEqual(markets['corners']['gates']['history']['reason'], 'HISTORY_REJECTED')
                self.assertEqual(markets['corners']['gates']['coverage']['reason'], 'HISTORY_REJECTED')
                for market in ('btts', 'goal_totals'):
                    self.assertEqual(markets[market]['gates']['history']['state'], 'VALID')
                    self.assertEqual(markets[market]['gates']['coverage']['state'], 'VALID')
                self.assert_unqualified(output, markets)


if __name__ == '__main__':
    unittest.main()
