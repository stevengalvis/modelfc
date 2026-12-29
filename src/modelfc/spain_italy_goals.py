"""Offline SP1/I1 unpriced goals research from explicitly pinned saved inputs."""
import argparse
import csv
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

from modelfc import goal_totals as totals
from modelfc.acquisition_planner import LEAGUES, utc
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.btts_model import btts_probabilities
from modelfc.five_league_readiness import CONTRACTS, Evidence, _pin, _scope
from modelfc.history_completeness import MAX_CALENDAR_BYTES
from modelfc.history_coverage import MAX_SOURCE_BYTES
from modelfc.matches import Venue
from modelfc.pl_calendar import _time
from modelfc.providers.football_data import _REQUIRED_FIELDS, _normalize_team_stats
from modelfc.providers.football_data_org_saved import normalize, _read_saved
from modelfc.spain_italy_readiness import CONFIG, calendar, coverage, require


def _now():
    return datetime.now(timezone.utc)


def _history(e, frozen):
    """Validate the sole current-season CSV in memory, without writing copies."""
    require(len(e.sources) == 1, 'HISTORY_SOURCE_REJECTED')
    name, raw, pin, receipt = e.sources[0]
    expected_name = f'{e.competition}_{e.season_year % 100:02d}{(e.season_year + 1) % 100:02d}.csv'
    require(name == expected_name and isinstance(raw, bytes) and 0 < len(raw) <= MAX_SOURCE_BYTES
            and _pin(raw, pin) and receipt is not None, 'HISTORY_SOURCE_REJECTED')
    receipt = utc(receipt)
    require(timedelta(0) <= frozen - receipt <= timedelta(days=14), 'HISTORY_RECEIPT_REJECTED')
    reader = csv.DictReader(StringIO(raw.decode('utf-8-sig'), newline=''), strict=True)
    columns = reader.fieldnames or []
    require(len(columns) == len(set(columns)) and set(_REQUIRED_FIELDS) <= set(columns)
            and 'Div' in columns, 'HISTORY_COLUMNS_REJECTED')
    records, seen = [], set()
    for row in reader:
        require(None not in row and all(v is not None for v in row.values())
                and row['Div'] == e.competition, 'HISTORY_ROW_REJECTED')
        pair = _normalize_team_stats(row, e.competition, 'GOALS')
        home = pair[0]
        key = (home.match_date, home.team, home.opponent)
        require(key not in seen and home.season == f'{e.season_year}/{e.season_year + 1}'
                and home.match_date < e.selected_day
                and home.match_date <= receipt.astimezone(ZoneInfo(CONFIG[e.competition])).date(),
                'HISTORY_IDENTITY_OR_DATE_REJECTED')
        seen.add(key)
        records.extend(pair)
    return records, receipt


def prepare(evidence, fixture_id, *, native, native_sha256, native_retrieved_at,
            enabled=False, quarantine_rayo_athletic=False):
    """Freeze once at the actual clock time; no source or receipt is authenticated."""
    require(enabled is True, 'OPT_IN_REQUIRED')
    require(isinstance(evidence, Evidence) and evidence.competition in CONFIG, 'EVIDENCE_REJECTED')
    e = evidence
    frozen = utc(_now())
    league = next(x for x in LEAGUES if x.competition == e.competition)
    contract = next(x for x in CONTRACTS if x.competition == e.competition)
    require(_scope(e, contract, league) is None and e.provenance in ('SUPPLIED', 'SYNTHETIC')
            and e.selected_day == frozen.astimezone(ZoneInfo(CONFIG[e.competition])).date(),
            'EVIDENCE_SCOPE_REJECTED')
    require(native_retrieved_at is not None, 'NATIVE_RECEIPT_REQUIRED')
    native_receipt = utc(native_retrieved_at)
    derived = normalize(native, source_sha256=native_sha256, retrieved_at=native_receipt,
        mapping=e.mapping, mapping_sha256=e.mapping_sha256, competition=e.competition,
        season_year=e.season_year, selected_day=e.selected_day, as_of=frozen,
        sources=e.sources, provenance=e.provenance, quarantine_rayo_athletic=quarantine_rayo_athletic)
    require(derived == e, 'CALENDAR_BINDING_REJECTED')
    cal, mapping, rows = calendar(e, frozen)
    require(cal['state'] == mapping['state'] == 'VALID', 'CALENDAR_NOT_ELIGIBLE')
    require(isinstance(fixture_id, str) and fixture_id, 'FIXTURE_REJECTED')
    selected = [r for r in rows if r['fixture_id'] == fixture_id]
    require(len(selected) == 1, 'FIXTURE_NOT_FOUND')
    target = selected[0]
    require(target['status'] == 'SCHEDULED' and target['day'] == e.selected_day
            and frozen < target['kickoff'], 'FIXTURE_NOT_PREMATCH')
    records, receipt = _history(e, frozen)
    require(coverage(rows, records, e, 'btts', frozen)['state'] == 'VALID', 'HISTORY_CALENDAR_MISMATCH')
    history = {(r.match_date, r.team, r.opponent): r for r in records if r.venue == Venue.HOME}
    prior = [r for r in rows if r['status'] == 'FT' and r['day'] < e.selected_day]
    require(len(prior) == len(history), 'HISTORY_CALENDAR_MISMATCH')
    zone = CONFIG[e.competition]
    def fixture(row):
        return totals.GoalFixture(e.competition, 'football-data.org', row['fixture_id'],
                                  row['home'], row['away'], row['kickoff'], zone)
    observations = []
    for row in prior:
        record = history[(row['day'], row['home'], row['away'])]
        observations.append(totals.ObservedFinalGoals(fixture(row), record.goals_for,
            record.goals_against, native_receipt, receipt, e.sources[0][2], native_sha256,
            e.mapping_sha256))
    result = totals.freeze(fixture(target), observations, frozen_at=frozen, cutoff=e.selected_day)
    require(frozen <= utc(_now()) < target['kickoff'], 'FIXTURE_NOT_PREMATCH')
    return result


def consume(evidence, fixture_id, *, native, native_sha256, native_retrieved_at, lines,
            enabled=False, quarantine_rayo_athletic=False):
    """Produce only unpriced BTTS and full-time match-total probabilities."""
    require(isinstance(lines, (tuple, list)) and 1 <= len(lines) <= 20, 'LINES_REJECTED')
    clean = [totals.line_value(line) for line in lines]
    require(len(clean) == len(set(clean)), 'LINES_REJECTED')
    frozen = prepare(evidence, fixture_id, native=native, native_sha256=native_sha256,
                     native_retrieved_at=native_retrieved_at, enabled=enabled,
                     quarantine_rayo_athletic=quarantine_rayo_athletic)
    yes, no = btts_probabilities(frozen.home_rate, frozen.away_rate)
    markets = []
    for line in clean:
        over, under = totals.probabilities(frozen.home_rate, frozen.away_rate, line)
        markets.append({'line': line, 'over': over, 'under': under})
    return {'state': 'RESEARCH_ONLY', 'market_qualification': 'UNQUALIFIED',
        'validated': False, 'live': False, 'provenance_authenticated': False,
        'provider_requests': 0, 'forecast_id': frozen.record_id,
        'frozen': totals._wire(asdict(frozen)), 'calendar_sha256': evidence.calendar_sha256,
        'mapping_sha256': evidence.mapping_sha256, 'native_sha256': native_sha256,
        'native_retrieved_at': utc(native_retrieved_at).isoformat(),
        'history_sources': [{'filename': name, 'sha256': pin, 'retrieved_at': utc(at).isoformat()}
                            for name, _, pin, at in evidence.sources],
        'consumer_implementation_sha256': fingerprint(Path(__file__).read_bytes()),
        'btts': {'yes': yes, 'no': no}, 'full_time_match_totals': markets}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enabled', action='store_true', required=True)
    parser.add_argument('--quarantine-rayo-athletic', action='store_true',
                        help='Use the independently reviewed SP1 2026 cancellation quarantine')
    parser.add_argument('--competition', choices=sorted(CONFIG), required=True)
    parser.add_argument('--season-year', type=int, required=True)
    parser.add_argument('--selected-day', type=date.fromisoformat, required=True)
    parser.add_argument('--fixture-id', required=True)
    for name in ('native', 'calendar', 'mapping', 'history'):
        parser.add_argument('--' + name, type=Path, required=True)
        parser.add_argument('--' + name + '-sha256', required=True)
    parser.add_argument('--native-retrieved-at', required=True)
    parser.add_argument('--history-retrieved-at', required=True)
    parser.add_argument('--provenance', choices=('SUPPLIED', 'SYNTHETIC'), required=True)
    parser.add_argument('--line', type=float, action='append', required=True)
    args = parser.parse_args(argv)
    try:
        native = _read_saved(args.native, MAX_CALENDAR_BYTES)
        mapping = _read_saved(args.mapping, 20_000)
        calendar_raw = _read_saved(args.calendar, MAX_CALENDAR_BYTES)
        history = _read_saved(args.history, MAX_SOURCE_BYTES)
        e = Evidence(args.competition, next(x.tournament_id for x in LEAGUES if x.competition == args.competition),
            args.season_year, args.selected_day, calendar=calendar_raw, calendar_sha256=args.calendar_sha256,
            mapping=mapping, mapping_sha256=args.mapping_sha256,
            sources=((args.history.name, history, args.history_sha256, _time(args.history_retrieved_at)),),
            provenance=args.provenance)
        result = consume(e, args.fixture_id, native=native, native_sha256=args.native_sha256,
                         native_retrieved_at=_time(args.native_retrieved_at), lines=args.line, enabled=args.enabled,
                         quarantine_rayo_athletic=args.quarantine_rayo_athletic)
        print(encoded(result).decode())
        return 0
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError, UnicodeError, csv.Error):
        print('GOALS_CONSUMER_REJECTED', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
