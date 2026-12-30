from datetime import timedelta
import unittest
from unittest.mock import patch

from modelfc import bookmaker_performance as b


def pick(i, result="PENDING", **offer):
    fields = dict(competition="E1", provider="example", provider_fixture_id=str(i),
                  kickoff_utc=(b.CORNER_START + timedelta(hours=4)).isoformat(),
                  market_type="TEAM_TOTAL", team_side="AWAY", line=3.5, direction="UNDER",
                  decisive_model_probability=.6, no_vig_market_probability=.5)
    fields.update(offer)
    return dict(offer=fields, record_hash=str(i), publication_id=str(i), strategy="best_value",
                published_at_utc=b.CORNER_START.isoformat(), result=result,
                profit_units={"WIN": 1.2, "LOSS": -1, "PUSH": 0}.get(result))


class CornerTrial(unittest.TestCase):
    now = b.CORNER_START + timedelta(hours=12)

    def test_overlap_and_scores(self):
        rows = [pick(1, "WIN"), pick(2, "LOSS", team_side="HOME"),
                pick(3, "PUSH", line=4), pick(4, line=6.5, direction="OVER"),
                pick(5, "SIMULATION_VOID", line=7.5), pick(6, line=2.5),
                pick(7, competition="E0"), pick(8, market_type="BTTS"),
                dict(pick(9), strategy="higher_probability")]
        result = b._corner_trial(rows, self.now)
        self.assertEqual(result, b._corner_trial(rows[::-1], self.now))
        groups = result["groups"]
        self.assertEqual({k: g["picks"] for k, g in groups.items()},
                         dict(all_best_value=6, under_3_5=2, away_under=4, away_under_3_5=1, lines_3_5_to_6_5=4))
        all_picks = groups["all_best_value"]
        self.assertEqual([all_picks[k] for k in ("scored", "settled", "pending", "voids")], [2, 3, 2, 1])
        self.assertAlmostEqual(all_picks["roi"], .2/3)
        self.assertAlmostEqual(all_picks["scores"]["brier_improvement"], -.01)
        rows[0] = pick(1, "LOSS")
        self.assertNotEqual(result["evidence_sha256"], b._corner_trial(rows, self.now)["evidence_sha256"])

    def test_time_and_empty_states(self):
        before = b.CORNER_START - timedelta(seconds=1)
        self.assertEqual(b._corner_trial([], before)["status"], "SCHEDULED")
        rows = [dict(pick(1), published_at_utc=before.isoformat()),
                dict(pick(2), published_at_utc=(b.CORNER_START + timedelta(seconds=1)).isoformat())]
        self.assertEqual(b._corner_trial(rows, b.CORNER_START)["status"], "NO_PICKS")
        arm = b._corner_trial([pick(3)], b.CORNER_START)["groups"]["away_under"]
        self.assertEqual(arm["pending"], 1)
        self.assertIsNone(arm["roi"])
        self.assertIsNone(arm["profit_units"])
        self.assertIsNone(arm["scores"])
        with self.assertRaises(ValueError):
            b._corner_trial([pick(4, kickoff_utc=b.CORNER_START.isoformat())], self.now)

    def test_existing_reads_only_and_failure_isolation(self):
        for rows, status in (([pick(1)], "TRACKING"), ([pick(1), pick(1)], "READ_FAILED")):
            with patch.object(b.pub, "_now", return_value=b.CORNER_START), patch.object(
                    b.pub, "read", side_effect=[{"publications": []}, {"publications": rows}]) as reader:
                report = b.read(None)
            self.assertEqual(reader.call_count, 2)
            self.assertEqual(report["corner_trial"]["status"], status)
            self.assertEqual(report["prospective_trial"]["status"], "TRACKING")
        with patch.object(b.pub, "read", side_effect=ValueError):
            self.assertEqual(b.read(None)["corner_trial"]["status"], "READ_FAILED")
