"""Offline JSON reports. Read one supplied document, never a provider or ledger."""
import argparse
import json
import sys

from modelfc.acquisition_planner import Fixture, LEAGUES
from modelfc.epl_timing_report import compare_windows
from modelfc.history_coverage import timestamp
from modelfc.multi_book_batches import CaptureSlot, DueObligation, simulate_month


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate field")
    return result


def _due(rows):
    tournaments = {league.competition: league.tournament_id for league in LEAGUES}
    if type(rows) is not list:
        raise ValueError("Expected list")
    for row in rows:
        if set(row) != {"competition", "fixture_id", "kickoff", "bookmaker", "at", "window"}:
            raise ValueError("Invalid obligation")
        code = row["competition"]
        fixture = Fixture(code, tournaments[code], row["fixture_id"], timestamp(row["kickoff"]))
        yield DueObligation(fixture, row["bookmaker"], CaptureSlot(timestamp(row["at"]), row["window"]))


def report(kind, raw):
    data = json.loads(raw, object_pairs_hook=_unique)
    if kind == "credits":
        rows = data.pop("due")
        return simulate_month(_due(rows), **data)
    if kind == "timing":
        return compare_windows(**data)
    raise ValueError("Unknown report")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("credits", "timing"))
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(4_194_305)
        if len(raw) > 4_194_304:
            raise ValueError("Input exceeds 4 MiB")
        print(json.dumps(report(args.kind, raw), allow_nan=False, sort_keys=True, indent=2))
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        parser.error("Invalid offline report input")


if __name__ == "__main__":
    main()
