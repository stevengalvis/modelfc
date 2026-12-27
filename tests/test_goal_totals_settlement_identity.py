import json
import unittest
from dataclasses import replace
from datetime import timedelta

from modelfc.goal_totals import GoalObservation, settle
from tests.test_goal_totals import frozen


class GoalTotalsSettlementIdentityTests(unittest.TestCase):
    def setUp(self):
        self.forecast = frozen()
        fixture = self.forecast.fixture
        self.result = GoalObservation(
            fixture=fixture,
            home_goals=3,
            away_goals=2,
            completed_at=fixture.kickoff + timedelta(hours=2),
            retrieved_at=fixture.kickoff + timedelta(hours=3),
            source_sha256='d' * 64,
        )

    def test_matching_regulation_result_retains_forecast_id(self):
        record = json.loads(settle(self.forecast, self.result, line=4.5))

        self.assertEqual(record['forecast_id'], self.forecast.record_id)
        self.assertEqual(record['period'], 'REGULATION')
        self.assertTrue(record['over_won'])

    def test_mismatched_fixture_identity_is_rejected(self):
        fixture = self.forecast.fixture
        mismatches = {
            'fixture_id': replace(fixture, fixture_id='different-fixture'),
            'provider': replace(fixture, provider='synthetic'),
            'kickoff': replace(fixture, kickoff=fixture.kickoff + timedelta(minutes=1)),
            'swapped_teams': replace(fixture, home=fixture.away, away=fixture.home),
        }

        for field, mismatched_fixture in mismatches.items():
            with self.subTest(field=field):
                result = replace(self.result, fixture=mismatched_fixture)
                with self.assertRaisesRegex(ValueError, r'\ASETTLEMENT_IDENTITY_REJECTED\Z'):
                    settle(self.forecast, result, line=4.5)
