"""Synthetic observed-final history, independent of any native adapter."""
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import datetime, timedelta, timezone
import unittest

from modelfc import goal_totals as goals
from modelfc import team_goal_totals as teams
from modelfc.acquisition_storage import encoded, fingerprint


NOW = datetime(2026, 6, 15, 12, tzinfo=timezone.utc)
ZONES = {'SP1': 'Europe/Madrid', 'I1': 'Europe/Rome'}
PINS = ('a' * 64, 'b' * 64, 'c' * 64)


def fixture(code='SP1', identity='future', kickoff=None):
    return goals.GoalFixture(code, 'native', identity, 'Home', 'Away',
                             kickoff or NOW + timedelta(days=1), ZONES[code])


def history(code='SP1'):
    rows = []
    for i in range(100):
        start = NOW - timedelta(days=100 - i)
        f = fixture(code, str(i), start)
        rows.append(goals.ObservedFinalGoals(f, i % 3, i % 2, start + timedelta(hours=2),
                                            start + timedelta(hours=3), *PINS))
    return tuple(rows)


def freeze(rows, code='SP1', **kwargs):
    return goals.freeze(fixture(code), rows, frozen_at=kwargs.get('frozen_at', NOW),
                        cutoff=kwargs.get('cutoff', NOW.date()))


class ObservedFinalGoalsTests(unittest.TestCase):
    def test_both_leagues_full_history_and_all_pins(self):
        for code in ZONES:
            with self.subTest(code=code):
                rows = history(code)
                result = freeze(rows, code)
                self.assertEqual(result.sources, tuple(sorted(PINS)))
                self.assertEqual(result.aggregates.history_matches, 100)
                self.assertEqual(result.aggregates.league_home_goals, sum(r.home_goals for r in rows))
                self.assertEqual(result.aggregates.league_away_goals, sum(r.away_goals for r in rows))
                expected = fingerprint(encoded(goals._wire([asdict(r) for r in rows])))
                self.assertEqual(result.history_sha256, expected)
                self.assertEqual(result.inputs_sha256, goals._inputs_hash(result.aggregates, expected))
                self.assertEqual(result, freeze(tuple(reversed(rows)), code))
                with self.assertRaises(FrozenInstanceError):
                    rows[0].home_goals = 9
                for field in ('source_sha256', 'native_source_sha256', 'mapping_sha256',
                              'observed_finished_at', 'retrieved_at', 'home_goals', 'fixture'):
                    if field.endswith('sha256'):
                        value = 'd' * 64
                    elif field.endswith('_at'):
                        value = getattr(rows[0], field) + timedelta(minutes=1)
                    elif field == 'fixture':
                        value = replace(rows[0].fixture, fixture_id='changed')
                    else:
                        value = rows[0].home_goals + 1
                    modified = (replace(rows[0], **{field: value}),) + rows[1:]
                    changed = freeze(modified, code)
                    self.assertNotEqual(result.history_sha256, changed.history_sha256, field)
                    self.assertNotEqual(result.inputs_sha256, changed.inputs_sha256, field)
                    if field.endswith('sha256'):
                        self.assertIn('d' * 64, changed.sources)

    def test_rejects_invalid_structure(self):
        row = history()[0]
        for field in ('source_sha256', 'native_source_sha256', 'mapping_sha256'):
            for value in ('', 'A' * 64, 'a' * 63, 'g' * 64, None):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, 'SOURCE_HASH'):
                    replace(row, **{field: value})
        for field in ('home_goals', 'away_goals'):
            for value in (-1, True, 1.0, '1', None):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, 'SCORE'):
                    replace(row, **{field: value})
        for field, values in (('status', ('FT', 'IN_PLAY', 'AET', 'PEN', None)),
                              ('period', ('ET', 'FULLTIME', None)), ('fixture', (None,))):
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, 'PERIOD_OR_STATUS'):
                    replace(row, **{field: value})
        for competition, zone in (('E1', 'Europe/London'), ('E0', 'Europe/London'),
                                  ('MLS', 'America/New_York'), ('SP1', 'Europe/Rome'),
                                  ('I1', 'Europe/Madrid'), ('SP1', 'UTC')):
            with self.subTest(competition=competition, zone=zone), self.assertRaisesRegex(ValueError, 'COMPETITION'):
                replace(row, fixture=replace(row.fixture, competition=competition, timezone=zone))

    def test_receipts_are_aware_after_kickoff_and_not_end_times(self):
        row = history()[0]
        start = row.fixture.kickoff
        for field in ('observed_finished_at', 'retrieved_at'):
            for value in (start, start - timedelta(seconds=1), start.replace(tzinfo=None), None):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    replace(row, **{field: value})
        for native, csv in ((start + timedelta(seconds=1), start + timedelta(hours=1)),
                            (start + timedelta(hours=1), start + timedelta(seconds=1))):
            result = replace(row, observed_finished_at=native, retrieved_at=csv)
            self.assertEqual(result.available_at, max(native, csv))
            self.assertFalse(hasattr(result, 'completed_at'))
        offset = timezone(timedelta(hours=2))
        row = replace(row, observed_finished_at=(start + timedelta(hours=2)).astimezone(offset))
        self.assertEqual(row.observed_finished_at, start + timedelta(hours=2))
        self.assertEqual(row.observed_finished_at.tzinfo, timezone.utc)

    def test_both_receipts_must_be_available_at_freeze(self):
        for code in ZONES:
            rows = history(code)
            for field in ('observed_finished_at', 'retrieved_at'):
                with self.subTest(code=code, field=field):
                    at_freeze = (replace(rows[0], **{field: NOW}),) + rows[1:]
                    self.assertEqual(freeze(at_freeze, code).aggregates.history_matches, 100)
                    late = (replace(rows[0], **{field: NOW + timedelta(microseconds=1)}),) + rows[1:]
                    with self.assertRaisesRegex(ValueError, 'INSUFFICIENT'):
                        freeze(late, code)
                    self.assertEqual(freeze(late + (replace(
                        rows[0], fixture=replace(rows[0].fixture, fixture_id='extra', home='Other')),), code)
                        .aggregates.history_matches, 100)

    def test_local_day_duplicate_competition_venue_and_staleness_guards(self):
        for code in ZONES:
            rows = history(code)
            with self.subTest(code=code):
                # 22:30 UTC is already the cutoff day locally in summer.
                local_day_start = NOW.replace(hour=0) - timedelta(hours=1, minutes=30)
                same_day = replace(rows[0], fixture=replace(rows[0].fixture, kickoff=local_day_start),
                                   observed_finished_at=local_day_start + timedelta(minutes=1),
                                   retrieved_at=local_day_start + timedelta(minutes=2))
                with self.assertRaisesRegex(ValueError, 'INSUFFICIENT'):
                    freeze((same_day,) + rows[1:], code)
                for duplicate in (rows[0], replace(rows[0], fixture=replace(rows[0].fixture, kickoff=rows[0].fixture.kickoff + timedelta(hours=1))),
                                  replace(rows[0], fixture=replace(rows[0].fixture, provider='other', fixture_id='other'))):
                    with self.assertRaisesRegex(ValueError, 'DUPLICATE'):
                        freeze(rows + (duplicate,), code)
                other_code = 'I1' if code == 'SP1' else 'SP1'
                with self.assertRaisesRegex(ValueError, 'COMPETITION'):
                    freeze(rows + history(other_code)[:1], code)
                with self.assertRaisesRegex(ValueError, 'VENUE'):
                    goals.freeze(replace(fixture(code), home='Unseen'), rows, frozen_at=NOW, cutoff=NOW.date())
                later = NOW + timedelta(days=14)
                # A recent receipt cannot make a 15-day-old kickoff fresh.
                recent_receipts = tuple(replace(r, observed_finished_at=later, retrieved_at=later) for r in rows)
                with self.assertRaisesRegex(ValueError, 'STALE'):
                    goals.freeze(fixture(code, kickoff=later + timedelta(days=1)), recent_receipts,
                                 frozen_at=later, cutoff=later.date())
                boundary = NOW + timedelta(days=13)
                boundary_rows = tuple(replace(r, observed_finished_at=boundary, retrieved_at=boundary) for r in rows)
                self.assertEqual(goals.freeze(fixture(code, kickoff=boundary + timedelta(days=1)),
                    boundary_rows, frozen_at=boundary, cutoff=boundary.date()).aggregates.history_matches, 100)

    def test_mixed_history_and_ordinary_observation_regression(self):
        rows = history()
        old = rows[0]
        ordinary = goals.GoalObservation(old.fixture, old.home_goals, old.away_goals,
                                         old.fixture.kickoff + timedelta(hours=2),
                                         old.fixture.kickoff + timedelta(hours=3), 'd' * 64)
        mixed = freeze((ordinary,) + rows[1:])
        self.assertEqual(mixed.sources, tuple(sorted(PINS + ('d' * 64,))))
        self.assertEqual(mixed.aggregates, freeze(rows).aggregates)
        with self.assertRaisesRegex(ValueError, 'DUPLICATE'):
            freeze((ordinary,) + rows)
        ordinary_rows = tuple(goals.GoalObservation(r.fixture, r.home_goals, r.away_goals,
                              r.observed_finished_at, r.retrieved_at, r.source_sha256) for r in rows)
        result = freeze(ordinary_rows)
        self.assertEqual(result.sources, (PINS[0],))
        self.assertEqual(result.history_sha256, fingerprint(encoded(goals._wire([asdict(r) for r in ordinary_rows]))))
        self.assertEqual(result.aggregates, mixed.aggregates)
        # Existing records retain their original implementation pin on validation.
        old_record = replace(result, implementation_sha256='e' * 64)
        self.assertEqual(replace(old_record).implementation_sha256, 'e' * 64)

    def test_observed_final_is_not_a_settlement_result(self):
        result = freeze(history())
        start = result.fixture.kickoff
        observed = goals.ObservedFinalGoals(result.fixture, 2, 1, start + timedelta(hours=2),
                                           start + timedelta(hours=3), *PINS)
        with self.assertRaisesRegex(ValueError, 'SETTLEMENT_IDENTITY'):
            goals.settle(result, observed, line=2.5)
        selected = teams.forecast(result, team_side='HOME', line=1.5, selection='OVER')
        with self.assertRaisesRegex(ValueError, 'SETTLEMENT_RESULT'):
            teams.settle(result, selected, observed, team_forecast_id=selected.record_id,
                         result_sha256='d' * 64, as_of=observed.available_at)
        ordinary = goals.GoalObservation(result.fixture, 2, 1, start + timedelta(hours=2),
                                         start + timedelta(hours=3), 'd' * 64)
        self.assertTrue(goals.settle(result, ordinary, line=2.5))


if __name__ == '__main__':
    unittest.main()
