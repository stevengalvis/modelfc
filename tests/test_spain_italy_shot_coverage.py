from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modelfc.history_coverage import CoverageRejected
from modelfc.spain_italy_shot_coverage import audit_sources, main

OBSERVED = datetime(2026, 10, 11, 22, 30, tzinfo=timezone.utc)
CUTOFF = date(2026, 10, 12)  # Already the 12th in Madrid and Rome.
HEADER = 'Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HS,AS,HST,AST\n'


def source(league, rows, *, season='2627', retrieved=OBSERVED):
    raw = (HEADER + ''.join(f'{league},{row}\n' for row in rows)).encode()
    return (f'{league}_{season}.csv', raw, hashlib.sha256(raw).hexdigest(), retrieved)


def audit(league, *sources, before=CUTOFF, observed_at=OBSERVED):
    return audit_sources(league, sources, before=before, observed_at=observed_at)


class ShotCoverageTests(unittest.TestCase):
    def test_leagues_seasons_complete_zero_missing_cutoff_and_provenance(self):
        for league in ('SP1', 'I1'):
            with self.subTest(league=league):
                current = source(league, [
                    '09/10/2026,A,B,0,0,D,0,0,0,0',
                    '10/10/2026,C,D,1,0,H,10,8,4,',
                    '11/10/2026,E,F,0,0,D,5,,2,0',
                    '12/10/2026,G,H,0,0,D,1,1,1,1',
                ])
                old = source(league, ['01/08/2025,A,B,0,0,D,2,3,1,1'], season='2526')
                with patch('socket.socket', side_effect=AssertionError('network')):
                    report = audit(league, current, old)
                self.assertEqual(report['competition'], league)
                self.assertEqual(report['eligible_fixtures'], 4)
                self.assertEqual(report['excluded_at_or_after_cutoff'], 1)
                self.assertEqual(report['calendar_completeness'], 'NOT_ASSESSED')
                self.assertEqual(report['provider_requests'], 0)
                self.assertEqual([s['season'] for s in report['seasons']], ['2025/2026', '2026/2027'])
                season = report['seasons'][1]
                self.assertEqual((season['fixtures'], season['complete_shot_fixtures'],
                                  season['incomplete_shot_fixtures']), (3, 1, 2))
                self.assertEqual(season['fields'], {
                    'HS': {'known': 3, 'missing': 0, 'zero': 1},
                    'AS': {'known': 2, 'missing': 1, 'zero': 1},
                    'HST': {'known': 3, 'missing': 0, 'zero': 1},
                    'AST': {'known': 2, 'missing': 1, 'zero': 2},
                })
                receipt = report['sources'][1]
                self.assertEqual(receipt['sha256'], current[2])
                self.assertEqual(receipt['retrieved_at_utc'], OBSERVED.isoformat())
                self.assertEqual(receipt['age_seconds_at_observation'], 0)

    def test_absent_columns_and_empty_cohort(self):
        raw = b'Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HS\nI1,10/10/2026,A,B,0,0,D,0\n'
        supplied = ('I1_2627.csv', raw, hashlib.sha256(raw).hexdigest(), OBSERVED)
        report = audit('I1', supplied)
        season = report['seasons'][0]
        self.assertEqual(season['complete_shot_fixtures'], 0)
        self.assertEqual(season['fields']['HS'], {'known': 1, 'missing': 0, 'zero': 1})
        self.assertEqual(season['fields']['AST'], {'known': 0, 'missing': 1, 'zero': 0})
        self.assertEqual(report['sources'][0]['columns']['shots'], {'home': True, 'away': False})
        empty = audit('I1', supplied, before=date(2026, 10, 1))
        self.assertEqual(empty['seasons'], [])
        self.assertEqual(empty['excluded_at_or_after_cutoff'], 1)

    def test_invalid_shots_reject_even_on_excluded_or_partial_rows(self):
        for shots in ('-1,2,0,1', '2,3,3,1', '2,3,1,4', '2,3,1.5,1', ',3,0,4'):
            for day in ('10', '12'):
                supplied = source('SP1', [f'{day}/10/2026,A,B,0,0,D,{shots}'])
                with self.subTest(shots=shots, day=day):
                    with self.assertRaisesRegex(CoverageRejected, 'HISTORY_VALIDATION_REJECTED'):
                        audit('SP1', supplied)

    def test_full_validation_rejects_unrelated_invalid_statistics(self):
        raw = (b'Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HS,AS,HST,AST,HC\n'
               b'I1,10/10/2026,A,B,0,0,D,2,3,1,1,-1\n')
        supplied = ('I1_2627.csv', raw, hashlib.sha256(raw).hexdigest(), OBSERVED)
        with self.assertRaisesRegex(CoverageRejected, 'HISTORY_VALIDATION_REJECTED'):
            audit('I1', supplied)

    def test_invalid_evidence_and_scope_fail_closed(self):
        good = source('I1', ['10/10/2026,A,B,0,0,D,2,3,1,1'])
        name, raw, pin, retrieved = good
        wrong_div = raw.replace(b'I1,', b'SP1,')
        cases = [
            ('I1', (name, raw, '0' * 64, retrieved)),
            ('I1', (name, raw, pin, None)),
            ('I1', (name, raw, pin, OBSERVED + timedelta(seconds=1))),
            ('I1', ('I1_2526.csv', raw, pin, retrieved)),
            ('I1', (name, wrong_div, hashlib.sha256(wrong_div).hexdigest(), retrieved)),
            ('SP1', good), ('E0', good),
        ]
        for league, supplied in cases:
            with self.subTest(league=league, name=supplied[0], retrieved=supplied[3]):
                with self.assertRaises(CoverageRejected):
                    audit(league, supplied)
        with self.assertRaises(CoverageRejected):
            audit('I1', good, good)
        with self.assertRaises(CoverageRejected):
            audit('I1', good, before=date(2026, 10, 13))
        with self.assertRaises(CoverageRejected):
            audit('I1', source('I1', ['10/10/2026,A,B,0,0,D,2,3,1,1'],
                                retrieved=datetime(2026, 10, 9, tzinfo=timezone.utc)))

    def test_cli_success_and_fixed_failure_without_partial_report(self):
        supplied = source('SP1', ['10/10/2026,A,B,0,0,D,2,3,1,1'])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / supplied[0]
            path.write_bytes(supplied[1])
            args = ['--competition', 'SP1', '--before', CUTOFF.isoformat(),
                    '--as-of', OBSERVED.isoformat(), '--source', str(path), supplied[2], OBSERVED.isoformat()]
            with redirect_stdout(io.StringIO()) as out:
                main(args)
            self.assertEqual(json.loads(out.getvalue())['seasons'][0]['complete_shot_fixtures'], 1)
            args[-2] = '0' * 64
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as result:
                main(args)
            self.assertEqual(result.exception.code, 1)
            self.assertEqual(out.getvalue(), '')
            self.assertEqual(err.getvalue(), 'SHOT_COVERAGE_REJECTED\n')
            # Read failures and impossible counts never emit a partial report or path.
            args[-2] = supplied[2]
            missing_args = args.copy()
            missing_args[-3] = str(Path(directory) / 'missing.csv')
            bad = source('SP1', ['10/10/2026,A,B,0,0,D,2,3,4,1'])
            path.write_bytes(bad[1])
            bad_args = args.copy()
            bad_args[-2] = bad[2]
            for rejected in (missing_args, bad_args):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as result:
                    main(rejected)
                self.assertEqual(result.exception.code, 1)
                self.assertEqual(out.getvalue(), '')
                self.assertEqual(err.getvalue(), 'SHOT_COVERAGE_REJECTED\n')


if __name__ == '__main__':
    unittest.main()
