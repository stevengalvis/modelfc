"""Offline, pinned SP1/I1 saved-price research; no acquisition or refitting."""
import argparse
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
import math
from pathlib import Path
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from modelfc import goal_totals
from modelfc.acquisition_planner import utc
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.btts_market_data import DECIMAL_AMERICAN_ODDS_TOLERANCE, timestamp
from modelfc.btts_model import btts_probabilities
from modelfc.corner_markets import american_odds_terms
from modelfc.five_league_readiness import SavedQuotes
from modelfc.oddspapi_market_inventory import MAX_METADATA_BYTES
from modelfc.providers.football_data_org_saved import _read_saved
from modelfc.providers.oddspapi_saved_response import MAX_RESPONSE_BYTES, _json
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


def _load_frozen_report(raw, pin, line):
    """Re-read a separately retained, independently pinned unpriced report."""
    goal_totals.digest(pin)
    _require(fingerprint(raw) == pin, 'FORECAST_REPORT_PIN_REJECTED')
    report = _json(raw)
    _require(type(report) is dict and report.get('state') == 'RESEARCH_ONLY'
             and report.get('market_qualification') == 'UNQUALIFIED'
             and report.get('validated') is False and report.get('live') is False
             and report.get('provenance_authenticated') is False
             and type(report.get('provider_requests')) is int
             and report['provider_requests'] == 0, 'FORECAST_REPORT_REJECTED')
    row = report['frozen']
    values = dict(row)
    fixture = dict(values['fixture'])
    fixture['kickoff'] = timestamp(fixture['kickoff'])
    values['fixture'] = goal_totals.GoalFixture(**fixture)
    values['frozen_at'] = timestamp(values['frozen_at'])
    values['cutoff'] = date.fromisoformat(values['cutoff'])
    values['aggregates'] = goal_totals.GoalAggregates(**values['aggregates'])
    _require(type(values['sources']) is list, 'FORECAST_SOURCES_REJECTED')
    values['sources'] = tuple(values['sources'])
    frozen = goal_totals.FrozenGoals(**values)
    f = frozen.fixture
    _require(encoded(row) == encoded(goal_totals._wire(asdict(frozen)))
             and report['forecast_id'] == frozen.record_id
             and frozen.implementation_sha256 == goal_totals.implementation_hash()
             and frozen.origin == 'PRIOR_GOAL_OBSERVATIONS'
             and f.provider == 'football-data.org'
             and (f.competition, f.timezone) in {('SP1', 'Europe/Madrid'), ('I1', 'Europe/Rome')}
             and frozen.cutoff == frozen.frozen_at.astimezone(ZoneInfo(f.timezone)).date()
             == f.kickoff.astimezone(ZoneInfo(f.timezone)).date(), 'FORECAST_RECORD_REJECTED')
    # The receipt and source pins are reviewed structural evidence, not proof
    # of source authenticity. Do not rebuild, refit, or backdate the forecast.
    for key in ('calendar_sha256', 'mapping_sha256', 'native_sha256',
                'consumer_implementation_sha256'):
        goal_totals.digest(report[key])
    history = report['history_sources']
    _require(type(history) is list and len(history) == 1, 'FORECAST_HISTORY_REJECTED')
    year = frozen.cutoff.year if frozen.cutoff.month >= 7 else frozen.cutoff.year - 1
    _require(history[0]['filename'] == f'{f.competition}_{year % 100:02d}{(year + 1) % 100:02d}.csv'
             and set(frozen.sources) == {history[0]['sha256'], report['native_sha256'], report['mapping_sha256']}
             and timestamp(report['native_retrieved_at']) <= frozen.frozen_at
             and timestamp(history[0]['retrieved_at']) <= frozen.frozen_at, 'FORECAST_HISTORY_REJECTED')
    line = goal_totals.line_value(line)
    over, under = goal_totals.probabilities(frozen.home_rate, frozen.away_rate, line)
    yes, no = btts_probabilities(frozen.home_rate, frozen.away_rate)
    matches = [m for m in report['full_time_match_totals'] if m['line'] == line]
    _require(len(matches) == 1 and matches[0] == {'line': line, 'over': over, 'under': under}
             and report['btts'] == {'yes': yes, 'no': no}, 'FORECAST_MARKET_CONFLICT')
    return frozen


def main(argv=None):
    """Operator entry point: retained forecast first, then independently saved odds."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enabled', action='store_true', required=True)
    for name in ('forecast', 'payload', 'metadata', 'binding'):
        parser.add_argument('--' + name, type=Path, required=True)
        parser.add_argument('--' + name + '-sha256', required=True)
    parser.add_argument('--retrieved-at', required=True)
    parser.add_argument('--line', type=float, required=True)
    args = parser.parse_args(argv)
    try:
        frozen = _load_frozen_report(_read_saved(args.forecast, 64 * 1024),
                                     args.forecast_sha256, args.line)
        saved = SavedQuotes(_read_saved(args.payload, MAX_RESPONSE_BYTES), args.payload_sha256,
                            _read_saved(args.metadata, MAX_METADATA_BYTES), args.metadata_sha256,
                            timestamp(args.retrieved_at))
        result = _json(consume(frozen, saved, binding_raw=_read_saved(args.binding, 4096),
                               binding_sha256=args.binding_sha256, line=args.line, as_of=_now()))
        result['forecast_report_sha256'] = args.forecast_sha256
        print(encoded(result).decode())
        return 0
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError,
            OSError, UnicodeError, ZoneInfoNotFoundError, RecursionError):
        print('PRICED_GOALS_CONSUMER_REJECTED', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
