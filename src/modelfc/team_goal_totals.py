"""Offline team-goal totals and saved quotes; no qualification or live claim.

Result and cross-provider binding pins must be independently reviewed: hashes
establish integrity, not provider authenticity. The caller supplies as-of time.
"""
import argparse
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import math
import sys

from modelfc.acquisition_planner import utc
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.btts_model import BttsForecast
from modelfc.btts_market_data import DECIMAL_AMERICAN_ODDS_TOLERANCE
from modelfc.corner_markets import american_odds_terms
from modelfc.five_league_readiness import SavedQuotes
from modelfc.goal_totals import (
    FrozenGoals, GoalFixture, GoalObservation, _wire, digest, line_value,
    from_btts, probabilities, require,
)
from modelfc.providers.oddspapi_saved_response import _json
from modelfc.shared_odds import snapshot_from_bytes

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


def consume(frozen, selected, saved, *, forecast_id, team_forecast_id,
            binding_raw, binding_sha256, as_of):
    """Consume a reviewed, byte-pinned cross-provider fixture binding and saved pair.

    The binding contains forecast_id, team_forecast_id, competition,
    quote_fixture_id, home, away, kickoff and bookmaker. Its independent review
    establishes the cross-provider join; hashes alone do not authenticate it.
    Returns immutable encoded research evidence, never a recommendation.
    """
    require(type(frozen) is FrozenGoals and type(selected) is TeamGoalForecast,
            'QUOTE_FORECAST_REJECTED')
    # Revalidate even frozen dataclasses if an object was altered after creation.
    frozen = replace(frozen, fixture=replace(frozen.fixture), aggregates=replace(frozen.aggregates))
    expected = forecast(frozen, team_side=selected.team_side, line=selected.line,
                        selection=selected.selection)
    require(frozen.record_id == digest(forecast_id)
            and selected.record_id == digest(team_forecast_id)
            and encoded(_wire(asdict(selected))) == encoded(_wire(asdict(expected))),
            'QUOTE_FORECAST_REJECTED')
    require(type(saved) is SavedQuotes and type(saved.payload) is bytes
            and type(saved.metadata) is bytes and type(binding_raw) is bytes,
            'QUOTE_SOURCES_REJECTED')
    observed, retrieved = utc(as_of), utc(saved.retrieved_at)
    require(frozen.frozen_at < retrieved <= observed < frozen.fixture.kickoff,
            'QUOTE_CHRONOLOGY_REJECTED')
    require(observed - retrieved <= timedelta(minutes=15), 'QUOTES_STALE')
    require(fingerprint(saved.payload) == digest(saved.payload_sha256)
            and fingerprint(saved.metadata) == digest(saved.metadata_sha256)
            and fingerprint(binding_raw) == digest(binding_sha256), 'QUOTE_PIN_REJECTED')
    binding = _json(binding_raw)
    f = frozen.fixture
    require(isinstance(binding, dict) and set(binding) == {
        'forecast_id', 'team_forecast_id', 'competition', 'quote_fixture_id',
        'home', 'away', 'kickoff', 'bookmaker'}, 'QUOTE_BINDING_REJECTED')
    require(binding['forecast_id'] == forecast_id and binding['team_forecast_id'] == team_forecast_id
            and binding['competition'] == f.competition and binding['home'] == f.home
            and binding['away'] == f.away and binding['kickoff'] == f.kickoff.isoformat()
            and binding['bookmaker'] == 'fanduel', 'QUOTE_BINDING_REJECTED')
    snap = snapshot_from_bytes(saved.payload, saved.metadata, retrieved_at=retrieved)
    fixtures = [s for s in snap.fixtures if s.identity.competition == f.competition
                and s.identity.fixture_id == binding['quote_fixture_id']
                and s.identity.kickoff_utc == f.kickoff
                and (s.home_team, s.away_team) == (f.home, f.away)]
    require(len(fixtures) == 1, 'QUOTE_FIXTURE_REJECTED')
    fixture = fixtures[0]
    family = selected.team_side + '_TEAM_GOAL_TOTALS'
    kind = 'teamtotals-team1' if selected.team_side == 'HOME' else 'teamtotals-team2'
    family_quotes = [q for q in fixture.quotes if q.family == family]
    # Empty markets have no line in the snapshot, so they cannot be excluded
    # as a competing market for this line.
    require({m.market_id for m in fixture.present_markets if m.family == family}
            <= {q.market_id for q in family_quotes}, 'QUOTE_PAIR_MISSING_OR_AMBIGUOUS')
    prices = [q for q in family_quotes if q.period == 'fulltime'
              and q.market_type == kind and q.line == selected.line]
    require(len(prices) == 2 and {q.outcome for q in prices} == {'Over', 'Under'}
            and len({q.market_id for q in prices}) == 1
            and all(q.player_id == '0' and q.status == 'AVAILABLE' for q in prices),
            'QUOTE_PAIR_MISSING_OR_AMBIGUOUS')
    market_id = prices[0].market_id
    require(not any(d.get('market_id') == market_id and d.get('status') == 'MISSING_OUTCOME_METADATA'
                    for d in _json(fixture.diagnostics_json.encode())), 'QUOTE_OUTCOME_MAPPING_REJECTED')
    for q in prices:
        require(type(q.decimal_odds) in (int, float) and math.isfinite(q.decimal_odds)
                and q.decimal_odds > 1 and q.american_odds is not None, 'QUOTE_PRICE_REJECTED')
        profit, _ = american_odds_terms(int(q.american_odds))
        require(math.isclose(q.decimal_odds, 1 + profit, rel_tol=0,
                             abs_tol=DECIMAL_AMERICAN_ODDS_TOLERANCE), 'QUOTE_PRICE_CONTRADICTION')
        require(q.changed_at is not None, 'QUOTE_CHANGE_TIME_MISSING')
        for value in (q.changed_at, q.bookmaker_changed_at):
            if value is not None:
                changed = utc(datetime.fromisoformat(value.replace('Z', '+00:00')))
                require(changed <= retrieved and timedelta(0) <= observed - changed <= timedelta(minutes=15),
                        'QUOTES_STALE')
    return encoded({
        'version': VERSION, 'state': 'RESEARCH_ONLY', 'qualified': False, 'live': False,
        'forecast_id': forecast_id, 'team_forecast_id': team_forecast_id,
        'model_version': frozen.version, 'implementation_sha256': frozen.implementation_sha256,
        'fixture': _wire(asdict(f)), 'team_side': selected.team_side, 'team': selected.team,
        'line': selected.line, 'selection': selected.selection, 'period': 'REGULATION',
        'probabilities': {'over': selected.over_probability, 'under': selected.under_probability},
        'prices': {q.outcome.lower(): {'decimal_odds': q.decimal_odds, 'american_odds': q.american_odds,
                   'market_id': q.market_id, 'outcome_id': q.outcome_id,
                   'changed_at': q.changed_at, 'bookmaker_changed_at': q.bookmaker_changed_at}
                   for q in prices},
        'quote_fixture_id': fixture.identity.fixture_id, 'provider': snap.provider,
        'bookmaker': snap.bookmaker, 'retrieved_at': retrieved.isoformat(), 'as_of': observed.isoformat(),
        'snapshot_id': snap.observation_id, 'payload_sha256': snap.payload_sha256,
        'metadata_sha256': snap.metadata_sha256, 'binding_sha256': binding_sha256,
    })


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
