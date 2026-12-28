from datetime import date, datetime, timezone, timedelta
import hashlib
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modelfc.history_coverage import audit_sources, timestamp, CoverageRejected, main, validated_sources

NOW=datetime(2026,10,12,12,tzinfo=timezone.utc)
HEADER='Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HC,AC,HS,AS,HST,AST\n'
RAW=(HEADER+'E0,10/10/2026,Home,Away,2,0,H,0,,10,8,4,3\n'
     +'E0,11/10/2026,Away,Home,0,0,D,3,4,,7,,2\n').encode()


def source(raw=RAW,name='E0_2627.csv'):
    return (name,raw,hashlib.sha256(raw).hexdigest(),NOW-timedelta(hours=1))


class CoverageTests(unittest.TestCase):
    def test_field_denominators_missing_not_zero_no_network(self):
        with patch('socket.socket',side_effect=AssertionError('network')):
            result=audit_sources('E0',[source()],before=NOW.date(),observed_at=NOW)
        self.assertEqual(result['eligible_fixtures'],2)
        fields=result['seasons'][0]['fields']
        self.assertEqual(fields['goals']['complete_fixtures'],2)
        self.assertEqual(fields['corners'],{'complete_fixtures':1,'fixture_denominator':2,
            'known_team_values':3,'team_value_denominator':4,'missing_team_values':1})
        self.assertEqual(fields['shots']['known_team_values'],3)
        self.assertEqual(result['seasons'][0]['teams'][1]['matches'],2)
        self.assertEqual(result['calendar_completeness'],'NOT_ASSESSED')
        self.assertEqual(result['provider_requests'],0)
        self.assertEqual(result['sources'][0]['age_seconds_at_observation'],3600)

    def test_missing_columns_and_old_season_are_explicit(self):
        raw=b'Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR\nE1,01/08/2025,Home,Away,0,0,D\n'
        result=audit_sources('E1',[source(raw,'E1_2526.csv')],before=NOW.date(),observed_at=NOW)
        self.assertEqual(result['sources'][0]['columns']['shots'],{'home':False,'away':False})
        self.assertEqual(result['seasons'][0]['fields']['shots']['missing_team_values'],2)
        self.assertGreater(result['days_since_latest_match'],365)

    def test_cutoff_excludes_same_day_future_and_empty_is_not_zero_stat(self):
        baseline=audit_sources('E0',[source()],before=date(2026,10,11),observed_at=NOW)
        self.assertEqual(baseline['eligible_fixtures'],1)
        self.assertEqual(baseline['excluded_at_or_after_cutoff'],1)
        self.assertEqual(baseline['latest_eligible_match_date'],'2026-10-10')
        empty=audit_sources('E0',[source()],before=date(2026,10,1),observed_at=NOW)
        self.assertEqual(empty['seasons'],[]);self.assertIsNone(empty['latest_eligible_match_date'])
        with self.assertRaises(CoverageRejected):
            audit_sources('E0',[source()],before=date(2026,10,13),observed_at=NOW)

    def test_pins_duplicates_contradictions_and_league_reject(self):
        for rows in ([source()]*2,[('E0_2627.csv',RAW,'0'*64,NOW)],
                     [source(RAW.replace(b'10,8,4,3',b'10,8,11,3'))],
                     [source(RAW.replace(b'E0,',b'E1,'))],
                     [source(RAW+RAW.splitlines(keepends=True)[1])]):
            with self.assertRaises(CoverageRejected):
                audit_sources('E0',rows,before=NOW.date(),observed_at=NOW)
        with self.assertRaises(CoverageRejected):
            audit_sources('E0',[source(),source(RAW,'E0_2526.csv')],before=NOW.date(),observed_at=NOW)

    def test_oversized_csv_fields_have_fixed_cli_rejection(self):
        oversized = [b'x'*140_000+b'\n', RAW.replace(b'Home', b'x'*140_000, 1)]
        for raw in oversized:
            with self.assertRaisesRegex(CoverageRejected, 'HISTORY_VALIDATION_REJECTED'):
                audit_sources('E0',[source(raw)],before=NOW.date(),observed_at=NOW)
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory)/'E0_2627.csv'; path.write_bytes(raw)
                args = ['coverage', '--competition', 'E0', '--before', '2000-01-01',
                        '--source', str(path), hashlib.sha256(raw).hexdigest(), '2000-01-01T00:00:00Z']
                out, err = io.StringIO(), io.StringIO()
                with patch('sys.argv', args), redirect_stdout(out), redirect_stderr(err):
                    with self.assertRaises(SystemExit) as result:
                        main()
                self.assertEqual(result.exception.code, 1)
                self.assertEqual(out.getvalue(), '')
                self.assertEqual(err.getvalue(), 'HISTORY_COVERAGE_REJECTED\n')

    def test_future_retrieval_and_overflowing_timestamp_reject(self):
        name,raw,pin,_=source()
        with self.assertRaises(CoverageRejected):
            audit_sources('E0',[(name,raw,pin,NOW+timedelta(seconds=1))],before=NOW.date(),observed_at=NOW)
        for invalid in ('0001-01-01T00:00:00+14:00','2026-10-12',None,[],'x'*41):
            with self.assertRaises(CoverageRejected): timestamp(invalid)


class ContinentalCoverageTests(unittest.TestCase):
    def setUp(self):
        # October 12 in Madrid and Rome; still October 11 in London and UTC.
        self.observed = datetime(2026, 10, 11, 22, 30, tzinfo=timezone.utc)
        self.cutoff = date(2026, 10, 12)

    def sources(self, competition):
        raw = RAW.replace(b'E0,', competition.encode() + b',')
        name, raw, pin, _ = source(raw, f'{competition}_2627.csv')
        return name, raw, pin, self.observed - timedelta(minutes=10)

    def audit(self, competition, *sources):
        return audit_sources(competition, sources, before=self.cutoff, observed_at=self.observed)

    def test_local_day_coverage_and_original_retrieval(self):
        for competition in ('SP1', 'I1'):
            with self.subTest(competition=competition):
                name, raw, _, retrieved = self.sources(competition)
                raw += f'{competition},12/10/2026,Home,Other,0,0,D,,,,,,\n'.encode()
                pin = hashlib.sha256(raw).hexdigest()
                report = self.audit(competition, (name, raw, pin, retrieved))
                self.assertEqual(report['eligible_fixtures'], 2)
                self.assertEqual(report['excluded_at_or_after_cutoff'], 1)
                self.assertEqual(report['days_since_latest_match'], 1)
                self.assertEqual(report['calendar_completeness'], 'NOT_ASSESSED')
                self.assertEqual(report['seasons'][0]['season'], '2026/2027')
                receipt = report['sources'][0]
                self.assertEqual(receipt['sha256'], pin)
                self.assertEqual(receipt['retrieved_at_utc'], retrieved.isoformat())
                self.assertEqual(receipt['age_seconds_at_observation'], 600)
                with self.assertRaisesRegex(CoverageRejected, 'SOURCE_CHRONOLOGY_REJECTED'):
                    self.audit(competition, (name, raw, pin, retrieved - timedelta(hours=1)))
        with self.assertRaisesRegex(CoverageRejected, 'COVERAGE_SCOPE_REJECTED'):
            self.audit('E0', source())

    def test_identity_season_and_pins_fail_closed(self):
        name, raw, pin, retrieved = self.sources('SP1')
        cases = (
            ('COVERAGE_SOURCE_REJECTED', ('I1_2627.csv', raw, pin, retrieved)),
            ('COVERAGE_SOURCE_REJECTED', (name, raw, None, retrieved)),
            ('COVERAGE_SOURCE_REJECTED', (name, raw, 'invalid', retrieved)),
            ('COVERAGE_SOURCE_REJECTED', (name, raw, '0' * 64, retrieved)),
            ('SOURCE_SEASON_REJECTED', ('SP1_2628.csv', raw, pin, retrieved)),
            ('SOURCE_SEASON_REJECTED', ('SP1_2526.csv', raw, pin, retrieved)),
        )
        for diagnostic, supplied in cases:
            with self.subTest(diagnostic=diagnostic, supplied=supplied[0]):
                with self.assertRaisesRegex(CoverageRejected, diagnostic):
                    self.audit('SP1', supplied)
        for division in (b'I1,', b',', b' SP1,'):
            wrong_div = raw.replace(b'SP1,', division, 1)
            with self.subTest(division=division):
                with self.assertRaisesRegex(CoverageRejected, 'SOURCE_DIV_REJECTED'):
                    self.audit('SP1', (name, wrong_div, hashlib.sha256(wrong_div).hexdigest(), retrieved))
        missing_div = b'\n'.join(line.split(b',', 1)[1] for line in raw.splitlines())
        with self.assertRaisesRegex(CoverageRejected, 'SOURCE_DIV_REJECTED'):
            self.audit('SP1', (name, missing_div, hashlib.sha256(missing_div).hexdigest(), retrieved))

    def test_future_and_unknown_provenance(self):
        name, raw, pin, _ = self.sources('I1')
        with self.assertRaisesRegex(CoverageRejected, 'SOURCE_FUTURE_RETRIEVAL'):
            self.audit('I1', (name, raw, pin, self.observed + timedelta(seconds=1)))
        with self.assertRaises(CoverageRejected):
            self.audit('I1', (name, raw, pin, None))
        _, receipts = validated_sources(
            'I1', [(name, raw, pin, None)], before=self.cutoff, observed_at=self.observed,
            allow_unknown=True,
        )
        self.assertIsNone(receipts[0]['retrieved_at_utc'])
        self.assertIsNone(receipts[0]['age_seconds_at_observation'])
        future = raw.replace(b'11/10/2026', b'13/10/2026')
        for retrieved in (None, self.observed):
            with self.subTest(retrieved=retrieved):
                with self.assertRaisesRegex(CoverageRejected, 'SOURCE_CHRONOLOGY_REJECTED'):
                    validated_sources(
                        'I1', [(name, future, hashlib.sha256(future).hexdigest(), retrieved)],
                        before=self.cutoff, observed_at=self.observed, allow_unknown=True,
                    )

    def test_scoped_statistics_distinguish_missing_from_unvalidated(self):
        name, raw, _, retrieved = self.sources('I1')
        raw = raw.replace(b'10,8,4,3', b'invalid,8,4,3')
        supplied = (name, raw, hashlib.sha256(raw).hexdigest(), retrieved)
        with self.assertRaisesRegex(CoverageRejected, 'HISTORY_VALIDATION_REJECTED'):
            self.audit('I1', supplied)
        records, receipts = validated_sources(
            'I1', [supplied], before=self.cutoff, observed_at=self.observed,
            validation_scope='GOALS_CORNERS',
        )
        self.assertEqual(receipts[0]['validation_scope'], 'GOALS_CORNERS')
        self.assertEqual(receipts[0]['unvalidated_statistics'], ['shots', 'shots_on_target', 'xg'])
        self.assertEqual(receipts[0]['columns']['shots'], {'home': True, 'away': True})
        home, = [r for r in records if r.team == 'Home' and r.match_date == date(2026, 10, 10)]
        self.assertEqual(home.corners_for, 0)
        self.assertIsNone(home.corners_against)
        self.assertIsNone(home.shots_for)
        self.assertEqual(home.unvalidated_statistics, ('shots', 'shots_on_target', 'xg'))

    def test_operator_cli_accepts_both_leagues(self):
        for competition in ('SP1', 'I1'):
            with self.subTest(competition=competition), tempfile.TemporaryDirectory() as directory:
                name, raw, pin, retrieved = self.sources(competition)
                path = Path(directory) / name
                path.write_bytes(raw)
                args = ['coverage', '--competition', competition, '--before', self.cutoff.isoformat(),
                        '--source', str(path), pin, retrieved.isoformat()]
                with patch('sys.argv', args), patch('modelfc.history_coverage.datetime') as clock:
                    clock.now.return_value = self.observed
                    clock.fromisoformat.side_effect = datetime.fromisoformat
                    with redirect_stdout(io.StringIO()) as out:
                        main()
                report = json.loads(out.getvalue())
                self.assertEqual(report['competition'], competition)
                self.assertEqual(report['eligible_fixtures'], 2)
