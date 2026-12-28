"""Offline, pinned SP1/I1 saved-price research; no acquisition or refitting."""
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import math

from modelfc import goal_totals
from modelfc.acquisition_planner import utc
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.btts_market_data import DECIMAL_AMERICAN_ODDS_TOLERANCE, timestamp
from modelfc.btts_model import btts_probabilities
from modelfc.corner_markets import american_odds_terms
from modelfc.five_league_readiness import SavedQuotes
from modelfc.providers.oddspapi_saved_response import _json
from modelfc.shared_odds import snapshot_from_bytes


def _now():
    return datetime.now(timezone.utc)


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _check_prices(quotes, retrieved, observed, now):
    for q in quotes:
        _require(q.status == 'AVAILABLE' and q.changed_at is not None,
                 'QUOTE_UNAVAILABLE_OR_UNDATED')
        _require(type(q.decimal_odds) in (int, float) and math.isfinite(q.decimal_odds)
                 and q.decimal_odds > 1, 'QUOTE_PRICE_REJECTED')
        if q.american_odds is not None:
            profit, _ = american_odds_terms(int(q.american_odds))
            _require(math.isclose(q.decimal_odds, 1 + profit, rel_tol=0,
                                 abs_tol=DECIMAL_AMERICAN_ODDS_TOLERANCE),
                     'QUOTE_PRICE_CONTRADICTION')
        for value in (q.changed_at, q.bookmaker_changed_at):
            if value is not None:
                changed = timestamp(value)
                _require(changed <= retrieved and timedelta(0) <= observed - changed
                         and now - changed <= timedelta(minutes=15), 'QUOTE_STALE_OR_FUTURE')


def consume(frozen, saved, *, binding_raw, binding_sha256, line, as_of):
    """Return canonical immutable JSON bytes for one total and BTTS pair.

    The caller must independently review the binding and source pins. Timestamps
    and hashes document supplied evidence; they do not authenticate its origin.
    """
    _require(isinstance(frozen, goal_totals.FrozenGoals)
             and (frozen.fixture.competition, frozen.fixture.timezone) in {
                 ('SP1', 'Europe/Madrid'), ('I1', 'Europe/Rome')}, 'FROZEN_INPUTS_REJECTED')
    _require(isinstance(saved, SavedQuotes) and type(saved.payload) is bytes
             and type(saved.metadata) is bytes and type(binding_raw) is bytes
             and 0 < len(binding_raw) <= 4096, 'EVIDENCE_REJECTED')
    for pin in (saved.payload_sha256, saved.metadata_sha256, binding_sha256):
        goal_totals.digest(pin)
    _require(fingerprint(saved.payload) == saved.payload_sha256
             and fingerprint(saved.metadata) == saved.metadata_sha256
             and fingerprint(binding_raw) == binding_sha256, 'EVIDENCE_PIN_REJECTED')
    observed, retrieved, now = utc(as_of), utc(saved.retrieved_at), utc(_now())
    _require(frozen.frozen_at < retrieved <= observed <= now < frozen.fixture.kickoff
             and now - retrieved <= timedelta(minutes=15), 'QUOTE_CHRONOLOGY_REJECTED')

    # Keep the shared consumer authoritative for total line and quote semantics.
    total = goal_totals.consume(frozen, saved, binding_raw=binding_raw,
                                binding_sha256=binding_sha256, line=line, as_of=observed)
    binding = _json(binding_raw)
    snap = snapshot_from_bytes(saved.payload, saved.metadata, retrieved_at=retrieved)
    f = frozen.fixture
    fixtures = [row for row in snap.fixtures if row.identity.competition == f.competition
                and row.identity.fixture_id == binding['quote_fixture_id']
                and row.identity.kickoff_utc == f.kickoff
                and (row.home_team, row.away_team) == (f.home, f.away)]
    _require(len(fixtures) == 1 and snap.observation_id == total['snapshot_id'],
             'QUOTE_FIXTURE_REJECTED')
    fixture = fixtures[0]
    total_quotes = [q for q in fixture.quotes if q.family in {
        'MATCH_GOAL_TOTALS', 'ALTERNATE_GOAL_TOTALS'} and q.period == 'fulltime'
        and q.market_type == 'totals' and q.line == total['line'] and q.player_id == '0']
    _require(len(total_quotes) == 2 and len({q.family for q in total_quotes}) == 1
             and len({q.outcome_id for q in total_quotes}) == 2
             and len([q for q in fixture.quotes if q.market_id == total_quotes[0].market_id]) == 2,
             'TOTAL_PAIR_REJECTED')

    present = [m.market_id for m in fixture.present_markets if m.family == 'BTTS']
    _require(len(present) == 1, 'BTTS_MARKET_MISSING_OR_AMBIGUOUS')
    _require(not any(d.get('market_id') == present[0] and d.get('status') == 'MISSING_OUTCOME_METADATA'
                     for d in _json(fixture.diagnostics_json.encode())), 'BTTS_OUTCOME_MAPPING_REJECTED')
    btts = [q for q in fixture.quotes if q.market_id == present[0]]
    _require(len(btts) == 2 and {q.outcome for q in btts} == {'Yes', 'No'}
             and len({q.outcome_id for q in btts}) == 2
             and all(q.family == 'BTTS' and q.period == 'fulltime' and q.player_id == '0'
                     and (q.line is None or type(q.line) in (int, float) and q.line == 0)
                     and (q.market_type == 'bothteamsscore' or
                          q.market_type == 'totals' and q.market_name == 'Both Teams To Score'
                          and q.line == 0) for q in btts), 'BTTS_PAIR_REJECTED')
    _check_prices(total_quotes + btts, retrieved, observed, now)
    yes, no = btts_probabilities(frozen.home_rate, frozen.away_rate)
    return encoded({'state': 'RESEARCH_ONLY', 'validated': False, 'live': False,
        'provider_requests': 0, 'forecast_id': frozen.record_id,
        'payload_sha256': saved.payload_sha256, 'metadata_sha256': saved.metadata_sha256,
        'binding_sha256': binding_sha256, 'snapshot_id': snap.observation_id,
        'retrieved_at': retrieved.isoformat(), 'as_of': observed.isoformat(),
        'full_time_match_total': {'line': total['line'], 'probabilities': total['probabilities'],
                                  'quotes': [asdict(q) for q in sorted(total_quotes, key=lambda q: q.outcome)]},
        'btts': {'probabilities': {'yes': yes, 'no': no},
                 'quotes': [asdict(q) for q in sorted(btts, key=lambda q: q.outcome)]}})
