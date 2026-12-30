import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from modelfc.acquisition_planner import LEAGUES, Fixture
from modelfc.multi_book_batches import (
    BOOKMAKERS,
    CaptureSlot,
    DueObligation,
    RequestReserve,
    batch_parameters,
    plan_batches,
)
from modelfc.providers.oddspapi_tournaments import TournamentRejected, request_parameters

NOW = datetime(2027, 1, 2, 12, tzinfo=timezone.utc)
EARLY = CaptureSlot(NOW, "EARLY")
COMPETITIONS = tuple(league.competition for league in LEAGUES)
ENTITLEMENTS = dict.fromkeys(BOOKMAKERS, COMPETITIONS)


def obligation(competition, book="fanduel", slot=EARLY, fixture_id=None):
    league = next(league for league in LEAGUES if league.competition == competition)
    fixture = Fixture(competition, league.tournament_id, fixture_id or competition,
                      NOW + timedelta(hours=24))
    return DueObligation(fixture, book, slot)


def plan(due, *, entitlements=ENTITLEMENTS, shared=RequestReserve(10, 2),
         provider=RequestReserve(10, 2)):
    return plan_batches(due, entitlements=entitlements, shared_reserve=shared,
                        provider_reserve=provider)


class BatchParametersTests(unittest.TestCase):
    def test_all_five_and_singles_match_transport_shape(self):
        for book in BOOKMAKERS:
            with self.subTest(book=book):
                self.assertEqual(
                    batch_parameters(iter([242, 8, 23, 17, 18]), bookmaker=book),
                    {"tournamentIds": "18,17,8,23,242", "bookmaker": book,
                     "language": "en", "verbosity": 3},
                )
                for league in LEAGUES:
                    ids = [league.tournament_id]
                    expected = request_parameters(ids) | {"bookmaker": book}
                    self.assertEqual(batch_parameters(ids, bookmaker=book), expected)
        self.assertEqual(batch_parameters([17], bookmaker="draftkings"),
                         request_parameters([17], bookmaker="draftkings"))
        with self.assertRaises(TournamentRejected):
            request_parameters([18, 17], bookmaker="draftkings")

    def test_rejects_bad_ids_and_bookmakers(self):
        for ids in (None, 17, [], [True], ["17"], [17.0], [999], [17, 17],
                    [18, 17, 8, 23, 242, 17], [[17]]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                batch_parameters(ids, bookmaker="fanduel")
        for book in (None, "", "FanDuel", "fanduel,draftkings", ["fanduel"], "other"):
            with self.subTest(book=book), self.assertRaises(ValueError):
                batch_parameters([17], bookmaker=book)


class BatchPlanTests(unittest.TestCase):
    def test_all_five_for_each_book_save_eight_requests(self):
        due = [obligation(code, book) for book in reversed(BOOKMAKERS)
               for code in reversed(COMPETITIONS)]
        result = plan(due, shared=RequestReserve(4, 2), provider=RequestReserve(3, 1))
        self.assertEqual([batch.bookmaker for batch in result.batches], list(BOOKMAKERS))
        self.assertEqual([batch.tournament_ids for batch in result.batches],
                         [(18, 17, 8, 23, 242)] * 2)
        self.assertEqual(result.requests_saved, 8)

    def test_partial_overlap_and_windows(self):
        offset = timezone(timedelta(hours=2))
        equivalent = CaptureSlot(NOW.astimezone(offset), "EARLY")
        late = CaptureSlot(NOW, "LATE")
        later = CaptureSlot(NOW + timedelta(minutes=1), "EARLY")
        epl = obligation("E0")
        result = plan([
            epl, obligation("E0", slot=equivalent), obligation("E1", slot=equivalent),
            obligation("E0", "draftkings"), obligation("MLS", "draftkings"),
            obligation("E0", slot=late), obligation("E0", slot=later),
            obligation("E0", fixture_id="second-epl-fixture"),
        ])
        self.assertEqual(
            [(batch.slot, batch.bookmaker, batch.tournament_ids) for batch in result.batches],
            [(EARLY, "fanduel", (18, 17)), (EARLY, "draftkings", (17, 242)),
             (late, "fanduel", (17,)), (later, "fanduel", (17,))],
        )
        self.assertEqual(len(result.batches[0].obligations), 3)
        self.assertEqual(result.batches[1].parameters["tournamentIds"], "17,242")
        self.assertEqual(result.requests_saved, 2)
        self.assertEqual(plan([epl]).requests_saved, 0)
        self.assertEqual(plan([], entitlements={}).batches, ())

    def test_rejects_invalid_identity_or_slot(self):
        with self.assertRaisesRegex(ValueError, "INVALID_FIXTURE_IDENTITY"):
            Fixture("E0", 18, "fixture", NOW)
        with self.assertRaisesRegex(ValueError, "CONFLICTING_FIXTURE"):
            plan([obligation("E0", fixture_id="same"), obligation("E1", fixture_id="same")])
        due = obligation("E0")
        rescheduled = replace(due.fixture, kickoff_utc=due.fixture.kickoff_utc + timedelta(hours=1))
        with self.assertRaisesRegex(ValueError, "CONFLICTING_FIXTURE"):
            plan([due, DueObligation(rescheduled, "draftkings", EARLY)])
        self.assertEqual(len(plan([
            due, DueObligation(rescheduled, "fanduel", CaptureSlot(NOW + timedelta(hours=1), "LATE")),
        ]).batches), 2)
        with self.assertRaisesRegex(ValueError, "UTC_TIMESTAMP_REQUIRED"):
            CaptureSlot(NOW.replace(tzinfo=None), "EARLY")
        with self.assertRaisesRegex(ValueError, "INVALID_CAPTURE_WINDOW"):
            CaptureSlot(NOW, "")
        with self.assertRaisesRegex(ValueError, "INVALID_DUE_OBLIGATION"):
            obligation("E0", slot=CaptureSlot(NOW + timedelta(hours=24), "LATE"))

    def test_entitlement_is_required_for_each_book_and_competition(self):
        due = [obligation("E0"), obligation("E1", "draftkings")]
        for entitlements in ({"fanduel": ["E0"]},
                             {"fanduel": ["E0", "E1"], "draftkings": ["E0"]}):
            with self.subTest(entitlements=entitlements):
                with self.assertRaisesRegex(ValueError, "MISSING_ENTITLEMENT"):
                    plan(due, entitlements=entitlements)
        with self.assertRaisesRegex(ValueError, "INVALID_ENTITLEMENTS"):
            plan(due, entitlements={"fanduel": ["unknown"]})

    def test_reserves_cover_entire_plan_and_preserve_floors(self):
        due = [obligation("E0"), obligation("E0", "draftkings")]
        for key in ("shared", "provider"):
            with self.subTest(reserve=key):
                with self.assertRaisesRegex(ValueError, f"INSUFFICIENT_{key.upper()}_RESERVE"):
                    plan(due, **{key: RequestReserve(3, 2)})
                with self.assertRaisesRegex(ValueError, f"MISSING_{key.upper()}_RESERVE"):
                    plan(due, **{key: None})
        with self.assertRaisesRegex(ValueError, "INVALID_REQUEST_RESERVE"):
            RequestReserve(True, 0)


if __name__ == "__main__":
    unittest.main()
