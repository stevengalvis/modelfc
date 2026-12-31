"""Pure credit comparisons from synthetic slots and supplied balances."""
import json
import unittest
from datetime import datetime, timedelta, timezone

from modelfc.acquisition_planner import Fixture, LEAGUES
from modelfc.multi_book_batches import BOOKMAKERS, CaptureSlot, DueObligation, simulate_month


def simulate(due, **overrides):
    codes = tuple(league.competition for league in LEAGUES)
    options = dict(month="2027-01", entitlements=dict.fromkeys(BOOKMAKERS, codes),
                   preparation_requests=10, protected_requests=144,
                   shared_remaining=180, provider_remaining=71)
    return simulate_month(due, **(options | overrides))


def sample(leagues):
    for day in (1, 2, 3, 5, 6):
        kickoff = datetime(2027, 1, day, 20, tzinfo=timezone.utc)
        for league in leagues:
            fixture = Fixture(league.competition, league.tournament_id,
                              f"{league.competition}-{day}", kickoff)
            for book in BOOKMAKERS:
                for name, minutes in (("early", 90), ("late", 30)):
                    instant = kickoff - timedelta(minutes=minutes)
                    if book == "draftkings":
                        instant += timedelta(seconds=45)
                    yield DueObligation(fixture, book, CaptureSlot(instant, name))


class MonthlyBatchTests(unittest.TestCase):
    def test_full_overlap_counts_preparation_once_and_protects_reserves(self):
        report = simulate(sample(LEAGUES))
        self.assertEqual(report["status"], "HOLD")
        self.assertEqual(report["unbatched_requests"], 110)
        self.assertEqual(report["batched_requests"], 30)
        self.assertEqual(report["requests_saved"], 80)
        self.assertEqual(report["quota_floor"], 145)
        self.assertEqual(report["required_remaining"], 175)
        self.assertEqual(report["balances"]["provider"]["shortfall"], 104)
        self.assertEqual(report["balances"]["shared"]["headroom"], 5)
        for book in BOOKMAKERS:
            self.assertEqual(report["by_bookmaker"][book], dict(unbatched_quotes=50, batched_quotes=10))
        self.assertEqual(json.loads(json.dumps(report)), report)
        self.assertEqual(report["provider_requests"], 0)
        self.assertEqual(report["reservations_written"], 0)
        self.assertFalse(report["authorized"])

    def test_epl_only_no_savings_even_with_duplicates(self):
        due = list(sample([league for league in LEAGUES if league.competition == "E0"]))
        report = simulate(due * 2, provider_remaining=175)
        self.assertEqual(report["requests_saved"], 0)
        self.assertEqual(report["batched_requests"], 30)
        self.assertEqual(report["status"], "FITS")
        self.assertFalse(report["authorized"])
        self.assertEqual(simulate(due, shared_remaining=174, provider_remaining=250)["status"], "HOLD")
        self.assertEqual(simulate(due, provider_remaining=175, buffer=2)["status"], "HOLD")

    def test_unknown_balance_and_prep_without_quotes(self):
        for name in ("shared", "provider"):
            result = simulate([], **{name + "_remaining": None})
            self.assertEqual(result["status"], "HOLD")
            self.assertIsNone(result["balances"][name]["shortfall"])
            self.assertEqual(result["batched_requests"], 10)

    def test_capture_month_is_utc_and_cross_month_input_rejected(self):
        local = datetime(2027, 2, 1, 1, tzinfo=timezone(timedelta(hours=2)))
        fixture = Fixture("E0", 17, "abc", local + timedelta(hours=2))
        slot = CaptureSlot(local, "early")
        due = DueObligation(fixture, "fanduel", slot)
        self.assertEqual(simulate([due])["batched_requests"], 11)
        with self.assertRaisesRegex(ValueError, "CAPTURE_OUTSIDE_MONTH"):
            simulate([due], month="2027-02")

    def test_invalid_costs_and_missing_entitlements_fail_closed(self):
        for bad in (dict(protected_requests=None), dict(buffer=0), dict(preparation_requests=-1),
                    dict(provider_remaining=True), dict(shared_remaining=181), dict(month="2027-13"),
                    dict(shared_remaining=-1), dict(month="2027-1"), dict(entitlements={})):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                simulate(sample(LEAGUES), **bad)
