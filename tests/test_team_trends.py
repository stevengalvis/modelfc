from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from modelfc.team_trends import TeamTrendsRejected, compare_team_seasons

HEADER = b"Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HC,AC\n"
BASE = HEADER + b"E1,10/08/2024,Club,Other,2,1,H,0,\n"
TARGET = HEADER + (
    b"E1,11/08/2025,Opponent,Club,2,0,H,5,\n"
    b"E1,10/08/2025,Club,Other,1,1,D,4,3\n"
    b"E1,12/08/2025,Club,Other,4,0,H,9,1\n"
    b"E1,13/08/2025,Other,Club,0,2,A,2,7\n"
    b"E1,09/08/2025,Club City,Other,3,1,H,2,1\n"
)
SEASONS = ("2024/2025", "2025/2026")
BEFORE = date(2025, 8, 12)
OBSERVED = datetime(2025, 8, 13, 23, 45, tzinfo=timezone(timedelta(hours=1)))


def source(raw=BASE, filename="E1_2425.csv", retrieved=OBSERVED):
    return filename, raw, sha256(raw).hexdigest(), retrieved


def compare(sources, **overrides):
    options = dict(competition="E1", team="Club", seasons=SEASONS, before=BEFORE,
                   observed_at=OBSERVED)
    return compare_team_seasons(sources=sources, **(options | overrides))


class TeamTrendsTests(unittest.TestCase):
    def test_comparison_uses_exact_team_cutoff_and_known_corner_denominators(self):
        sources = [source(TARGET, "E1_2526.csv"), source()]
        with patch("socket.socket", side_effect=AssertionError("network")):
            report = compare(sources)
        baseline, target = report["seasons"]
        self.assertEqual(baseline, {
            "season": SEASONS[0],
            "observed_dates": {"earliest": "2024-08-10", "latest": "2024-08-10"},
            "matches": 1,
            "known_corners_for_matches": 1, "known_corners_against_matches": 0,
            "missing_corners_for_matches": 0, "missing_corners_against_matches": 1,
            "goals_for_total": 2, "goals_against_total": 1,
            "goals_for_rate": 2.0, "goals_against_rate": 1.0,
            "corners_for_total": 0, "corners_against_total": None,
            "corners_for_rate": 0.0, "corners_against_rate": None,
            "limitations": ["INCOMPLETE_CORNERS_AGAINST", "NO_KNOWN_CORNERS_AGAINST"],
        })
        self.assertIsInstance(baseline["corners_for_rate"], float)
        self.assertEqual(target, {
            "season": SEASONS[1],
            "observed_dates": {"earliest": "2025-08-10", "latest": "2025-08-11"},
            "matches": 2,
            "known_corners_for_matches": 1, "known_corners_against_matches": 2,
            "missing_corners_for_matches": 1, "missing_corners_against_matches": 0,
            "goals_for_total": 1, "goals_against_total": 3,
            "goals_for_rate": 0.5, "goals_against_rate": 1.5,
            "corners_for_total": 4, "corners_against_total": 8,
            "corners_for_rate": 4.0, "corners_against_rate": 4.0,
            "limitations": ["INCOMPLETE_CORNERS_FOR"],
        })
        self.assertEqual(report["comparison"], {
            "baseline_season": SEASONS[0], "target_season": SEASONS[1],
            "matches_delta": 1, "unequal_sample_sizes": True,
            "goals_for_rate_delta": -1.5, "goals_against_rate_delta": 0.5,
            "corners_for_rate_delta": 4.0, "corners_against_rate_delta": None,
        })
        self.assertEqual({key: value for key, value in report.items()
                          if key not in ("seasons", "comparison", "sources")}, {
            "version": 1, "competition": "E1", "team": "Club",
            "before_date_exclusive": "2025-08-12",
            "observed_at_utc": "2025-08-13T22:45:00+00:00",
            "research_only": True, "publication_allowed": False, "provider_requests": 0,
        })
        self.assertEqual(report["sources"], [
            {"filename": name, "sha256": pin, "retrieved_at_utc": "2025-08-13T22:45:00+00:00"}
            for name, _, pin, _ in reversed(sources)
        ])
        self.assertEqual(json.dumps(report, allow_nan=False),
                         json.dumps(compare(sources[::-1]), allow_nan=False))

    def test_e0_requested_order_and_empty_season(self):
        raw = BASE.replace(b"E1,", b"E0,")
        report = compare([source(raw, "E0_2425.csv")], competition="E0",
                         seasons=list(reversed(SEASONS)))
        empty, populated = report["seasons"]
        self.assertEqual(empty, {
            "season": SEASONS[1], "observed_dates": None, "matches": 0,
            "known_corners_for_matches": 0, "known_corners_against_matches": 0,
            "missing_corners_for_matches": 0, "missing_corners_against_matches": 0,
            "goals_for_total": 0, "goals_against_total": 0,
            "goals_for_rate": None, "goals_against_rate": None,
            "corners_for_total": None, "corners_against_total": None,
            "corners_for_rate": None, "corners_against_rate": None,
            "limitations": ["NO_KNOWN_CORNERS_AGAINST", "NO_KNOWN_CORNERS_FOR", "NO_MATCHES"],
        })
        self.assertEqual(populated["season"], SEASONS[0])
        self.assertEqual(report["comparison"]["matches_delta"], 1)
        for key, value in report["comparison"].items():
            if key.endswith("_rate_delta"):
                self.assertIsNone(value)
        exact = compare([source()], team="club")
        self.assertEqual(exact["seasons"][0]["matches"], 0)
        self.assertIs(exact["comparison"]["unequal_sample_sizes"], False)

    def test_missing_corner_columns(self):
        raw = b"Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR\nE1,10/08/2024,Club,Other,1,1,D\n"
        baseline = compare([source(raw)])["seasons"][0]
        self.assertEqual(baseline["limitations"], [
            "INCOMPLETE_CORNERS_AGAINST", "INCOMPLETE_CORNERS_FOR",
            "NO_KNOWN_CORNERS_AGAINST", "NO_KNOWN_CORNERS_FOR",
        ])
        self.assertIsNone(baseline["corners_for_total"])
        self.assertEqual(baseline["missing_corners_against_matches"], 1)

    def test_invalid_arguments(self):
        for key, code, values in (
            ("competition", "COMPETITION_REJECTED", ("SP1", "e1", [])),
            ("team", "TEAM_REJECTED", ("", " Club", "Club ", "Cl\tub", None)),
            ("seasons", "SEASONS_REJECTED",
             ("2024/2025", SEASONS[:1], (SEASONS[0],) * 2, ("2025/2027", SEASONS[0]),
              ("0000/0001", SEASONS[0]), ("24/25", SEASONS[0]), ([], SEASONS[0]))),
            ("before", "HISTORY_VALIDATION_REJECTED", ("2025-08-12", date(2025, 8, 14))),
            ("observed_at", "OBSERVED_AT_REJECTED", (None, OBSERVED.replace(tzinfo=None))),
        ):
            for value in values:
                with self.subTest(key=key, value=value):
                    with self.assertRaisesRegex(TeamTrendsRejected, f"^{code}$"):
                        compare([source()], **{key: value})

    def test_explicit_division_required_for_every_source_and_row(self):
        missing = b"\n".join(line.split(b",", 1)[1] for line in TARGET.splitlines()) + b"\n"
        for raw in (missing, TARGET.replace(b"E1,", b",", 1),
                    TARGET.replace(b"E1,", b" E1,", 1),
                    TARGET.replace(b"E1,13/08", b"E0,13/08")):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(
                    TeamTrendsRejected, r"^(SOURCE_DIV|HISTORY_VALIDATION)_REJECTED$"
                ):
                    compare([source(), source(raw, "E1_2526.csv")])

    def test_pin_retrieval_season_and_row_failures_are_sanitized(self):
        name, raw, pin, _ = source()
        for sources in (
            [], [source()] * 2,
            [("/private/path.csv", raw, pin, OBSERVED)],
            [(name, raw, "0" * 64, OBSERVED)],
            [source(retrieved=None)],
            [source(retrieved=OBSERVED + timedelta(seconds=1))],
            [source(retrieved=OBSERVED - timedelta(days=400))],
            [source(filename="E1_2526.csv")],
            [source(filename="E1_2426.csv")],
            [source(BASE.replace(b"2,1,H", b"private-score,1,H"))],
            [source(BASE.replace(b"0,\n", b"1" + b"0" * 400 + b",\n"))],
        ):
            with self.subTest(sources=sources):
                with self.assertRaisesRegex(
                    TeamTrendsRejected, r"^(HISTORY_VALIDATION_REJECTED|RATE_OUT_OF_RANGE)$"
                ):
                    compare(sources)


if __name__ == "__main__":
    unittest.main()
