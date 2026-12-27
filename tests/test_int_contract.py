"""Characterize integer validation in the corner prediction code."""

from datetime import date
from functools import partial
import json
from pathlib import Path
import unittest

from modelfc.corner_forecasts import _log_count_probability
from modelfc.corners import (
    negative_binomial_log_probability,
    negative_binomial_probabilities,
    rolling_corner_predictions,
)
from modelfc.matches import TeamCornerObservation, Venue


VALUES = {
    "-1": -1,
    "0": 0,
    "1": 1,
    "True": True,
    "False": False,
    "2.5": 2.5,
    "'1'": "1",
    "None": None,
    "float('nan')": float("nan"),
}
OBSERVATIONS = (
    TeamCornerObservation(date(2025, 1, 1), "A", "B", Venue.HOME, 4, 2),
    TeamCornerObservation(date(2025, 1, 2), "A", "B", Venue.AWAY, 3, 5),
)
# The point model produces a prediction without consuming max_corners.
PROBES = {
    "rolling_corner_predictions.min_history": (
        partial(rolling_corner_predictions, OBSERVATIONS, "team-average"),
        "min_history",
    ),
    "rolling_corner_predictions.max_corners": (
        partial(rolling_corner_predictions, OBSERVATIONS, "team-average", min_history=1),
        "max_corners",
    ),
    "negative_binomial_probabilities.max_corners": (
        partial(negative_binomial_probabilities, mu=4.0, size=2.0),
        "max_corners",
    ),
    "negative_binomial_log_probability.count": (
        partial(negative_binomial_log_probability, mu=4.0, size=2.0),
        "count",
    ),
    "corner_forecasts._log_count_probability.count": (
        partial(_log_count_probability, mean=4.0, size=2.0),
        "count",
    ),
}


class IntegerContractTests(unittest.TestCase):
    def test_integer_validation_matches_golden(self) -> None:
        golden_path = Path(__file__).with_name("golden") / "int_contract_main.json"
        expected = json.loads(golden_path.read_text(encoding="utf-8"))["current"]
        self.assertEqual(expected.keys(), PROBES.keys())
        for probe, (call, parameter) in PROBES.items():
            self.assertEqual(expected[probe].keys(), VALUES.keys())
            for label, value in VALUES.items():
                with self.subTest(probe=probe, value=label):
                    try:
                        result = call(**{parameter: value})
                    except Exception as error:
                        actual = {"exception": type(error).__name__, "message": str(error)}
                    else:
                        actual = {"status": "OK", "return_type": type(result).__name__}
                    self.assertEqual(actual, expected[probe][label])
