"""Offline tests for the recommendation projection and New York date filter."""

from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modelfc import current_corner_value as value
from modelfc.ledger_storage import LedgerStorageUnavailable


def offer(target_id, kickoff, **overrides):
    return {
        "target_id": target_id, "prediction_id": "prediction", "kickoff_utc": kickoff,
        "competition": "E1", "provider": "provider", "provider_fixture_id": "fixture",
        "home_team": "Home", "away_team": "Away", "market_type": "TEAM_TOTAL",
        "team_side": "HOME", "team": "Home", "direction": "OVER", "line": 5.0,
        "bookmaker": "draftkings", "american_odds": 120, "decimal_odds": 2.2,
        "model_probability": 0.6, "push_probability": 0.1, "decisive_model_probability": 0.667,
        "sportsbook_implied_probability": 0.455, "no_vig_market_probability": 0.45,
        "no_vig_probability_edge": 0.217, "expected_profit": 0.42,
        "retrieved_at_utc": "2026-07-12T00:59:00Z",
        **overrides,
    }


class CurrentCornerValueTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.reader = self.enterContext(patch.object(value.corner_prospective_read, "read_recommendations"))
        clock = self.enterContext(patch.object(value, "datetime", wraps=datetime))
        clock.now.return_value = datetime.fromisoformat("2026-07-12T01:00:00+00:00")

    def test_retains_reader_order_after_filtering_and_projects_public_offer_fields(self):
        first = offer("first", "2026-07-12T03:59:59Z", expected_profit=0.1)
        second = offer("second", "2026-07-12T02:00:00Z", expected_profit=0.3)
        third = offer("third", "2026-07-11T22:30:00-04:00", expected_profit=0.2)
        self.reader.return_value = [
            offer("tomorrow", "2026-07-12T04:00:00Z"),
            offer("kickoff-now", "2026-07-12T01:00:00Z"),
            offer("started", "2026-07-12T00:30:00Z"),
            offer("other-league", "2026-07-12T03:00:00Z", competition="E0"),
            offer("match-total", "2026-07-12T03:00:00Z", market_type="MATCH_TOTAL"),
            {**first, "record_hash": "private", "qualified": True},
            second, third, offer("fourth", "2026-07-12T03:00:00Z"),
        ]
        self.assertEqual(value.read(self.state), {
            "status": "OK", "date": "2026-07-11", "timezone": "America/New_York",
            "offers": [first, second, third],
        })
        self.reader.assert_called_once_with(self.state)

    def test_empty_reader_and_no_matching_offers(self):
        for rows in ([], [offer("tomorrow", "2026-07-12T04:00:00Z")]):
            with self.subTest(rows=rows):
                self.reader.return_value = rows
                result = value.read(self.state)
                self.assertEqual(result["status"], "NO_QUALIFYING_OFFER")
                self.assertEqual(result["offers"], [])

    def test_reader_failure_propagates(self):
        self.reader.side_effect = LedgerStorageUnavailable("read failed")
        with self.assertRaises(LedgerStorageUnavailable):
            value.read(self.state)
        self.reader.assert_called_once_with(self.state)


class CurrentCornerValueReadOnlyTests(unittest.TestCase):
    def test_missing_state_remains_absent(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            with self.assertRaises(OSError):
                value.read(state)
            self.assertFalse(state.exists())
