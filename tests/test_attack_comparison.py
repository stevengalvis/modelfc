from datetime import date, datetime, timedelta, timezone
import hashlib
import math
import unittest

from modelfc.attack_comparison import compare

START = date(2026, 11, 1)
NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)


def run_case(league='SP1', shots='10,8,5,3', xg=',', last='10,8,5,3', n=100, receipt=NOW):
    lines = ['Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HS,AS,HST,AST,HxG,AxG']
    for i in range(n, -1, -1):
        day = START - timedelta(days=i)
        stats = shots if i else last
        lines.append(f'{league},{day:%d/%m/%Y},Home,Away,2,1,H,{stats},{xg}')
    raw = ('\n'.join(lines)+'\n').encode()
    source = (league+'_2627.csv', raw, hashlib.sha256(raw).hexdigest(), receipt)
    return compare(league, [source], start=START, before=START+timedelta(days=1), observed_at=NOW)


class AttackTests(unittest.TestCase):
    def test_matched_baseline_and_supplied_xg(self):
        for league in ('SP1', 'I1'):
            result = run_case(league, xg='1.0,0.5')
            self.assertEqual(result['provider_requests'], 0)
            self.assertEqual(result['holdout'], 1)
            shots = result['shots']
            self.assertEqual(shots['scored'], 1)
            p = (1-math.exp(-2))*(1-math.exp(-1))
            self.assertAlmostEqual(shots['goals_only']['brier'], (1-p)**2)
            self.assertAlmostEqual(shots['blended']['log_loss'], -math.log(p))
            self.assertGreater(result['supplied_xg']['blended']['brier'], (1-p)**2)

    def test_same_day_statistics_do_not_change_score(self):
        result = run_case(last='0,0,0,0')
        self.assertEqual(result['shots'], run_case()['shots'])
        self.assertIsNone(result['supplied_xg']['blended'])
        self.assertEqual(run_case(last=',,,')['shots']['scored'], 1)
        self.assertEqual(run_case(n=99)['shots']['scored'], 0)

    def test_zero_is_observed_but_no_conversion_rate(self):
        zero = run_case(shots='0,0,0,0')['shots']
        self.assertEqual(zero['complete_history'], 101)
        self.assertIsNone(zero['blended'])
        self.assertEqual(run_case(shots='10,8,,3')['shots']['complete_history'], 1)

    def test_validation(self):
        for kwargs in (dict(league='E0'), dict(receipt=None), dict(shots='3,8,4,3')):
            with self.assertRaises(ValueError):
                run_case(**kwargs)
