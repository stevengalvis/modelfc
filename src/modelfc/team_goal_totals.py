"""Offline team-goal totals from frozen goals; no market or qualification claim.

Result pins must be independently reviewed: hashes establish integrity, not
provider authenticity. The caller supplies an as-of time and trusted result pin.
"""
import argparse
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import sys

from modelfc.acquisition_planner import utc
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.btts_model import BttsForecast
from modelfc.goal_totals import (
    FrozenGoals, GoalFixture, GoalObservation, _wire, digest, line_value,
    from_btts, probabilities, require,
)

VERSION = 'independent-poisson-regulation-team-totals-v1'


@dataclass(frozen=True)
class TeamGoalForecast:
    """One selected team, line and direction bound to an existing frozen record."""
    forecast_id: str
    model_version: str
    implementation_sha256: str
    fixture: GoalFixture
    team_side: str
    team: str
    line: float
    selection: str
    over_probability: float
    under_probability: float
    state: str = 'RESEARCH_ONLY'
    qualified: bool = False
    live: bool = False

    @property
    def record_id(self):
        return fingerprint(encoded(_wire(asdict(self))))


def forecast(frozen, *, team_side, line, selection):
    """Calculate both tails from one frozen team rate, with no additional fit."""
    require(type(frozen) is FrozenGoals, 'FROZEN_INPUTS_REQUIRED')
    require(type(team_side) is str and team_side in ('HOME', 'AWAY'), 'TEAM_SIDE_REJECTED')
    require(type(selection) is str and selection in ('OVER', 'UNDER'), 'SELECTION_REJECTED')
    line = line_value(line)
    team = frozen.fixture.home if team_side == 'HOME' else frozen.fixture.away
    rate = frozen.home_rate if team_side == 'HOME' else frozen.away_rate
    over, under = probabilities(rate, 0, line)
    return TeamGoalForecast(frozen.record_id, frozen.version, frozen.implementation_sha256,
                            frozen.fixture, team_side, team, line, selection, over, under)


def settle(frozen, selected, result, *, team_forecast_id, result_sha256, as_of):
    """Return immutable encoded research evidence for the exact selection.

    The caller pins the selected record ID and an independently trusted hash
    of the canonical GoalObservation wire record. A hash does not authenticate
    a result; the caller must establish its provenance separately.
    """
    require(type(frozen) is FrozenGoals and type(selected) is TeamGoalForecast,
            'SETTLEMENT_FORECAST_REJECTED')
    expected = forecast(frozen, team_side=selected.team_side, line=selected.line,
                        selection=selected.selection)
    require(encoded(_wire(asdict(selected))) == encoded(_wire(asdict(expected)))
            and selected.record_id == team_forecast_id, 'SETTLEMENT_FORECAST_REJECTED')
    require(type(result) is GoalObservation and type(result.fixture) is GoalFixture,
            'SETTLEMENT_RESULT_REJECTED')
    # Re-run existing validation for objects that may have been altered since creation.
    result = replace(result, fixture=replace(result.fixture))
    require(result.fixture == frozen.fixture, 'SETTLEMENT_IDENTITY_REJECTED')
    result_wire = _wire(asdict(result))
    digest(result_sha256)
    require(fingerprint(encoded(result_wire)) == result_sha256, 'SETTLEMENT_RESULT_PIN_REJECTED')
    require(result.retrieved_at <= utc(as_of), 'SETTLEMENT_RESULT_NOT_YET_KNOWN')
    goals = result.home_goals if selected.team_side == 'HOME' else result.away_goals
    over_won = goals > selected.line
    won = over_won if selected.selection == 'OVER' else not over_won
    return encoded({
        'version': VERSION,
        'state': 'RESEARCH_ONLY',
        'qualified': False,
        'live': False,
        'forecast_id': frozen.record_id,
        'team_forecast_id': selected.record_id,
        'model_version': frozen.version,
        'implementation_sha256': frozen.implementation_sha256,
        'competition': frozen.fixture.competition,
        'fixture': _wire(asdict(frozen.fixture)),
        'team_side': selected.team_side,
        'team': selected.team,
        'line': selected.line,
        'selection': selected.selection,
        'period': 'REGULATION',
        'team_goals': goals,
        'outcome': 'WIN' if won else 'LOSS',
        'result': result_wire,
        'result_sha256': result_sha256,
    })

# The command reuses an existing reviewed E1 forecast, never runs acquisition
# or fitting, and is deliberately separate from production recommendation paths.
MAX_FORECAST_BYTES = 2 * 1024 * 1024


def main(argv=None):
    parser = argparse.ArgumentParser(description='Offline E1 team-goal totals research')
    parser.add_argument('--forecast-sha256', required=True)
    parser.add_argument('--team-side', choices=('HOME', 'AWAY'), required=True)
    parser.add_argument('--line', type=float, required=True)
    parser.add_argument('--selection', choices=('OVER', 'UNDER'), required=True)
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(MAX_FORECAST_BYTES + 1)
        require(0 < len(raw) <= MAX_FORECAST_BYTES, 'FORECAST_SIZE_REJECTED')
        require(fingerprint(raw) == digest(args.forecast_sha256), 'FORECAST_PIN_REJECTED')
        old = BttsForecast.model_validate_json(raw)
        require(old.competition == 'E1', 'COMPETITION_REJECTED')
        frozen = from_btts(old)
        require(frozen.frozen_at <= datetime.now(timezone.utc), 'FORECAST_NOT_YET_KNOWN')
        selected = forecast(frozen, team_side=args.team_side, line=args.line,
                            selection=args.selection)
        output = encoded({
            'version': VERSION,
            'state': 'RESEARCH_ONLY',
            'qualified': False,
            'live': False,
            'source_btts_sha256': args.forecast_sha256,
            'frozen_at_utc': frozen.frozen_at.isoformat(),
            'team_forecast_id': selected.record_id,
            'selected': _wire(asdict(selected)),
        })
    except (ValueError, TypeError, OSError, OverflowError, RecursionError):
        print('{"state":"REJECTED","reason":"INVALID_RESEARCH_INPUT"}', file=sys.stderr)
        return 1
    print(output.decode('utf-8').rstrip('\n'))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
