"""Synthetic offline settlement evidence; no provider data or publication."""
from copy import deepcopy
from dataclasses import asdict
from datetime import timedelta, timezone
import builtins
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from modelfc import goal_totals, spain_italy_goal_settlement as settlement
from modelfc.acquisition_storage import encoded, fingerprint
from tests import test_spain_italy_goals as unpriced


class SpainItalyGoalSettlementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reports = {}
        for code in ('SP1', 'I1'):
            native, mapping, history, fixture_id = unpriced.sample(code)
            evidence, raw, receipt = unpriced.evidence(native, mapping, history)
            with patch.object(unpriced.consumer, '_now', return_value=unpriced.NOW):
                cls.reports[code] = encoded(unpriced.run(evidence, raw, receipt, fixture_id))

    def inputs(self, code='SP1', home=2, away=1):
        report_raw = self.reports[code]
        row = json.loads(report_raw)['frozen']['fixture']
        fixture = goal_totals.GoalFixture(**{**row, 'kickoff':
                                             settlement.timestamp(row['kickoff'])})
        result = goal_totals.GoalObservation(fixture, home, away,
            fixture.kickoff + timedelta(hours=2), fixture.kickoff + timedelta(hours=3), 'd' * 64)
        return report_raw, encoded(goal_totals._wire(asdict(result)))

    def call(self, report_raw, result_raw, **kwargs):
        options = dict(report_sha256=fingerprint(report_raw), result_sha256=fingerprint(result_raw),
                       result_season_year=2026, line=2.5, enabled=True)
        options.update(kwargs)
        with patch.object(settlement, '_now', return_value=unpriced.NOW + timedelta(hours=4)):
            return settlement.settle(report_raw, result_raw, **options)

    def test_both_leagues_outcomes_are_immutable_and_offline(self):
        for code in ('SP1', 'I1'):
            for home, away, over, yes in ((2, 1, True, True), (0, 0, False, False),
                                          (3, 0, True, False), (1, 1, False, True)):
                with self.subTest(code=code, score=(home, away)):
                    report, result = self.inputs(code, home, away)
                    with patch('socket.socket', side_effect=AssertionError('network')), \
                         patch.object(Path, 'write_bytes', side_effect=AssertionError('write')), \
                         patch.object(Path, 'write_text', side_effect=AssertionError('write')), \
                         patch.object(goal_totals, 'freeze', side_effect=AssertionError('refit')), \
                         patch.object(unpriced.consumer, 'prepare', side_effect=AssertionError('refit')):
                        raw = self.call(report, result)
                    self.assertIs(type(raw), bytes)
                    outcome = json.loads(raw)
                    self.assertEqual(encoded(outcome), raw)
                    self.assertEqual(outcome['state'], 'RESEARCH_ONLY')
                    self.assertFalse(outcome['validated'])
                    self.assertFalse(outcome['live'])
                    self.assertFalse(outcome['provenance_authenticated'])
                    self.assertEqual(outcome['provider_requests'], 0)
                    self.assertEqual(outcome['forecast_id'], json.loads(report)['forecast_id'])
                    self.assertEqual(outcome['forecast_report_sha256'], fingerprint(report))
                    self.assertEqual(outcome['result_sha256'], fingerprint(result))
                    self.assertEqual(outcome['result'], json.loads(result))
                    self.assertEqual(outcome['result_season_year'], 2026)
                    self.assertEqual(outcome['full_time_match_total'],
                                     {'line': 2.5, 'over_won': over, 'under_won': not over})
                    self.assertEqual(outcome['btts'], {'yes_won': yes, 'no_won': not yes})
                    self.assertNotIn('return', raw.decode())

    def test_no_network_writes_or_refit(self):
        report, raw = self.inputs()
        original_io_open, original_builtin_open, original_os_open = io.open, builtins.open, os.open

        def read_only_open(original, file, mode='r', *args, **kwargs):
            if any(flag in mode for flag in 'wax+'):
                raise AssertionError('write')
            return original(file, mode, *args, **kwargs)

        def read_only_os_open(path, flags, *args, **kwargs):
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                raise AssertionError('write')
            return original_os_open(path, flags, *args, **kwargs)

        with patch('socket.socket', side_effect=AssertionError('network')), \
             patch('io.open', side_effect=lambda *a, **kw: read_only_open(original_io_open, *a, **kw)), \
             patch('builtins.open', side_effect=lambda *a, **kw: read_only_open(original_builtin_open, *a, **kw)), \
             patch('os.open', side_effect=read_only_os_open), \
             patch.object(goal_totals, 'freeze', side_effect=AssertionError('refit')):
            self.call(report, raw)

    def test_reads_actual_utc_clock_and_allows_selected_report_lines(self):
        report, raw = self.inputs()
        instant = unpriced.NOW + timedelta(hours=4)
        with patch.object(settlement, 'datetime') as clock:
            clock.now.return_value = instant
            outcome = json.loads(settlement.settle(report, raw, report_sha256=fingerprint(report),
                result_sha256=fingerprint(raw), result_season_year=2026, line=3.5, enabled=True))
        clock.now.assert_called_once_with(timezone.utc)
        self.assertEqual(outcome['settled_at'], instant.isoformat())
        self.assertEqual(outcome['full_time_match_total'],
                         {'line': 3.5, 'over_won': False, 'under_won': True})

    def test_season_spans_calendar_years(self):
        now = unpriced.NOW.replace(year=2027, month=1, day=22)
        for code in ('SP1', 'I1'):
            native, mapping, history, fixture_id = unpriced.sample(code, now=now)
            evidence, native_raw, receipt = unpriced.evidence(native, mapping, history, now=now)
            with patch.object(unpriced.consumer, '_now', return_value=now):
                report = encoded(unpriced.run(evidence, native_raw, receipt, fixture_id))
            row = json.loads(report)['frozen']['fixture']
            fixture = goal_totals.GoalFixture(**{**row, 'kickoff': settlement.timestamp(row['kickoff'])})
            result = goal_totals.GoalObservation(fixture, 0, 1, fixture.kickoff + timedelta(hours=2),
                                                 fixture.kickoff + timedelta(hours=3), 'd' * 64)
            raw = encoded(goal_totals._wire(asdict(result)))
            with patch.object(settlement, '_now', return_value=now + timedelta(hours=4)):
                outcome = settlement.settle(report, raw, report_sha256=fingerprint(report),
                    result_sha256=fingerprint(raw), result_season_year=2026, line=2.5, enabled=True)
                self.assertEqual(json.loads(outcome)['result_season_year'], 2026)
                with self.assertRaisesRegex(ValueError, 'SEASON'):
                    settlement.settle(report, raw, report_sha256=fingerprint(report),
                        result_sha256=fingerprint(raw), result_season_year=2027, line=2.5, enabled=True)

    def test_result_identity_and_season(self):
        for code in ('SP1', 'I1'):
            report, raw = self.inputs(code)
            result = json.loads(raw)
            fixture = result['fixture']
            changes = ({'provider': 'other'}, {'fixture_id': 'different'},
                       {'competition': 'I1' if code == 'SP1' else 'SP1'},
                       {'timezone': 'UTC'}, {'home': fixture['away'], 'away': fixture['home']},
                       {'home': 'Other'}, {'away': 'Other'},
                       {'kickoff': (settlement.timestamp(fixture['kickoff']) + timedelta(minutes=1)).isoformat()})
            for change in changes:
                altered = deepcopy(result)
                altered['fixture'].update(change)
                with self.subTest(code=code, change=change), self.assertRaises(ValueError):
                    self.call(report, encoded(altered))
            for season in (2025, 2027, True, '2026', None):
                with self.subTest(code=code, season=season), self.assertRaisesRegex(ValueError, 'SEASON'):
                    self.call(report, raw, result_season_year=season)

    def test_rejects_invalid_chronology_status_and_history_only_results(self):
        for code in ('SP1', 'I1'):
            report, raw = self.inputs(code)
            result = json.loads(raw)
            kickoff = settlement.timestamp(result['fixture']['kickoff'])
            cases = [
                {'completed_at': None}, {'completed_at': kickoff.isoformat()},
                {'completed_at': (kickoff + timedelta(hours=4)).isoformat()},
                {'completed_at': (unpriced.NOW + timedelta(hours=5)).isoformat(),
                 'retrieved_at': (unpriced.NOW + timedelta(hours=6)).isoformat()},
                {'completed_at': (kickoff + timedelta(hours=2)).replace(tzinfo=None).isoformat()},
                {'retrieved_at': (unpriced.NOW + timedelta(hours=5)).isoformat()},
                {'retrieved_at': (kickoff + timedelta(hours=1)).isoformat()},
                {'period': 'ET'}, {'status': 'CANCELLED'}, {'status': 'POSTPONED'},
                {'status': 'FINISHED'}, {'home_goals': -1}, {'away_goals': True},
            ]
            for change in cases:
                altered = {**result, **change}
                with self.subTest(code=code, change=change), self.assertRaises((ValueError, TypeError, AttributeError)):
                    self.call(report, encoded(altered))
            missing_completion = dict(result)
            del missing_completion['completed_at']
            with self.assertRaises((ValueError, TypeError, KeyError)):
                self.call(report, encoded(missing_completion))
            f = goal_totals.GoalFixture(**{**result['fixture'], 'kickoff': kickoff})
            observed = goal_totals.ObservedFinalGoals(f, 2, 1, kickoff + timedelta(hours=2),
                         kickoff + timedelta(hours=3), 'a' * 64, 'b' * 64, 'c' * 64)
            with self.assertRaises((ValueError, TypeError, KeyError)):
                self.call(report, encoded(goal_totals._wire(asdict(observed))))
            with self.assertRaisesRegex(ValueError, 'RESULT_BYTES'):
                settlement.settle(report, observed, report_sha256=fingerprint(report),
                                  result_sha256='d' * 64, result_season_year=2026,
                                  line=2.5, enabled=True)

            # At the real clock boundary the original receipt is already known.
            with patch.object(settlement, '_now', return_value=kickoff + timedelta(hours=3)):
                settlement.settle(report, raw, report_sha256=fingerprint(report),
                                  result_sha256=fingerprint(raw), result_season_year=2026,
                                  line=2.5, enabled=True)
            with patch.object(settlement, '_now', return_value=kickoff + timedelta(hours=3) - timedelta(microseconds=1)):
                with self.assertRaisesRegex(ValueError, 'NOT_YET_KNOWN'):
                    settlement.settle(report, raw, report_sha256=fingerprint(report),
                                      result_sha256=fingerprint(raw), result_season_year=2026,
                                      line=2.5, enabled=True)

    def test_pins_canonical_form_and_report_validation(self):
        report, raw = self.inputs()
        for kwargs in ({'enabled': False}, {'report_sha256': '0' * 64},
                       {'result_sha256': '0' * 64}, {'result_sha256': 'invalid'},
                       {'line': 4.5}, {'line': 2}, {'line': True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.call(report, raw, **kwargs)
        for bad in (raw + b' ', b'{}', b'x' * 8193, b''):
            with self.subTest(bad=bad[:50]), self.assertRaises((ValueError, TypeError, KeyError)):
                self.call(report, bad)
        with self.assertRaises(ValueError):
            self.call(report, raw.replace(b'"home_goals":2', b'"home_goals":3'),
                      result_sha256=fingerprint(raw))
        for change in ({'forecast_id': '0' * 64}, {'validated': True}, {'live': True},
                       {'full_time_match_totals': []}, {'market_qualification': 'QUALIFIED'}):
            altered = json.loads(report)
            altered.update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.call(encoded(altered), raw)
        altered = json.loads(report)
        altered['frozen']['home_rate'] += 1
        with self.assertRaises(ValueError):
            self.call(encoded(altered), raw)
        for bad in (b'', b'x' * (64 * 1024 + 1)):
            with self.assertRaises(ValueError):
                self.call(bad, raw)


if __name__ == '__main__':
    unittest.main()
