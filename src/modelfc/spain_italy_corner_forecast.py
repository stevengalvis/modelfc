"""Opt-in private, same-day SP1/I1 team corner forecasts from saved evidence."""

import argparse
from collections import Counter
import csv
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

from modelfc.acquisition_planner import LEAGUES, utc
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.corner_forecasts import predict_corner_fixture
from modelfc.five_league_readiness import CONTRACTS, Evidence, _pin, _scope
from modelfc.history_completeness import MAX_CALENDAR_BYTES
from modelfc.history_coverage import MAX_SOURCE_BYTES
from modelfc.matches import TeamCornerObservation, UpcomingFixture, Venue
from modelfc.pl_calendar import _time
from modelfc.providers.football_data import _REQUIRED_FIELDS, _normalize_team_stats
from modelfc.providers.football_data_org_saved import _read_saved, normalize
from modelfc.spain_italy_readiness import CONFIG, calendar, coverage, require

VERSION = 'sp1-i1-private-corner-forecast-v1'
LINES = (3.5, 4.5, 5.5, 6.5)
MODEL = dict(model='venue-opponent-negative-binomial', min_history=100,
             min_venue_history=5, smoothing_matches=5.0)


def _now():
    return datetime.now(timezone.utc)


def _wire(value):
    return json.loads(json.dumps(value, default=lambda item: (
        item.value if isinstance(item, Venue) else item.isoformat()), allow_nan=False))


def _history(e, frozen, zone):
    years = {f'{e.competition}_{y%100:02d}{(y+1)%100:02d}.csv': y
             for y in range(e.season_year-4, e.season_year+1)}
    require(len(e.sources) == len(years), 'FIVE_HISTORY_SOURCES_REQUIRED')
    records, pins, seen = [], {}, set()
    for name, raw, pin, receipt in e.sources:
        require(name in years and name not in pins and _pin(raw, pin)
                and 0 < len(raw) <= MAX_SOURCE_BYTES, 'HISTORY_SOURCE_REJECTED')
        require(receipt is not None, 'HISTORY_RECEIPT_REQUIRED')
        at = utc(receipt)
        year = years[name]
        require(at <= frozen, 'HISTORY_RECEIPT_REJECTED')
        if year == e.season_year:
            require(frozen - at <= timedelta(days=14), 'CURRENT_HISTORY_STALE')
            current_receipt = at
        pins[name] = {'filename': name, 'sha256': pin, 'retrieved_at': at.isoformat()}
        reader = csv.DictReader(StringIO(raw.decode('utf-8-sig'), newline=''), strict=True)
        columns = reader.fieldnames or []
        require(len(columns) == len(set(columns)) and {*_REQUIRED_FIELDS, 'Div'} <= set(columns),
                'HISTORY_COLUMNS_REJECTED')
        receipt_day = at.astimezone(zone).date()
        for row in reader:
            require(None not in row and all(v is not None for v in row.values())
                    and row['Div'] == e.competition, 'HISTORY_ROW_REJECTED')
            pair = _normalize_team_stats(row, e.competition, 'GOALS_CORNERS')
            home = pair[0]
            key = (home.match_date, home.team, home.opponent)
            require(key not in seen and home.season == f'{year}/{year+1}'
                    and home.match_date <= receipt_day, 'HISTORY_IDENTITY_OR_DATE_REJECTED')
            seen.add(key)
            records.extend(pair)
    return records, [pins[name] for name in years], current_receipt


def consume(evidence, fixture_id, *, native, native_sha256, native_retrieved_at,
            enabled=False, quarantine_rayo_athletic=False):
    """Return one unpriced forecast or an explicit insufficient-history skip."""
    require(enabled is True, 'OPT_IN_REQUIRED')
    require(isinstance(evidence, Evidence) and evidence.competition in CONFIG, 'EVIDENCE_REJECTED')
    e = evidence
    frozen = utc(_now())
    zone = ZoneInfo(CONFIG[e.competition])
    league = next(league for league in LEAGUES if league.competition == e.competition)
    contract = next(contract for contract in CONTRACTS if contract.competition == e.competition)
    require(_scope(e, contract, league) is None and e.provenance in ('SUPPLIED', 'SYNTHETIC')
            and e.selected_day == frozen.astimezone(zone).date(), 'EVIDENCE_SCOPE_REJECTED')
    require(native_retrieved_at is not None, 'NATIVE_RECEIPT_REQUIRED')
    native_at = utc(native_retrieved_at)
    derived = normalize(native, source_sha256=native_sha256, retrieved_at=native_at,
        mapping=e.mapping, mapping_sha256=e.mapping_sha256, competition=e.competition,
        season_year=e.season_year, selected_day=e.selected_day, as_of=frozen,
        sources=e.sources, provenance=e.provenance, quarantine_rayo_athletic=quarantine_rayo_athletic)
    require(derived == e, 'CALENDAR_BINDING_REJECTED')
    cal, mapping, rows = calendar(e, frozen)
    require(cal['state'] == mapping['state'] == 'VALID', cal['reason'])
    target = next((row for row in rows if row['fixture_id'] == fixture_id), None)
    require(target is not None, 'FIXTURE_NOT_FOUND')
    require(target['status'] == 'SCHEDULED' and target['day'] == e.selected_day
            and frozen < target['kickoff'], 'FIXTURE_NOT_PREMATCH')

    records, sources, current_at = _history(e, frozen, zone)
    reconciled = coverage(rows, records, e, 'corners', frozen)
    require(reconciled['state'] == 'VALID', reconciled['reason'])
    require(all(row['kickoff'] < current_at for row in rows
                if row['status'] == 'FT' and row['day'] < e.selected_day),
            'CURRENT_HISTORY_BEFORE_PRIOR_KICKOFF')

    observations = sorted(
        (TeamCornerObservation(r.match_date, r.team, r.opponent, r.venue, r.corners_for, r.corners_against)
         for r in records if r.match_date < e.selected_day
         and r.corners_for is not None and r.corners_against is not None),
        key=lambda r: (r.match_date, r.team, r.opponent, r.venue.value),
    )
    counts = Counter((r.team, r.venue) for r in observations)
    home_count = counts[target['home'], Venue.HOME]
    away_count = counts[target['away'], Venue.AWAY]
    reasons = []
    if len(observations) < MODEL['min_history']:
        reasons.append('LEAGUE_HISTORY_INSUFFICIENT')
    if home_count < MODEL['min_venue_history']:
        reasons.append('HOME_VENUE_HISTORY_INSUFFICIENT')
    if away_count < MODEL['min_venue_history']:
        reasons.append('AWAY_VENUE_HISTORY_INSUFFICIENT')

    implementation = ('spain_italy_corner_forecast.py', 'corner_forecasts.py', 'corners.py',
                      'matches.py', 'team_match_stats.py', 'spain_italy_readiness.py',
                      'providers/football_data.py', 'providers/football_data_org_saved.py')
    root = Path(__file__).parent
    result = {
        'version': VERSION, 'state': 'SKIPPED' if reasons else 'RESEARCH_ONLY',
        'market_qualification': 'UNQUALIFIED', 'validated': False, 'live': False,
        'provenance': e.provenance, 'provenance_authenticated': False,
        'provider_requests': 0, 'frozen_at': frozen.isoformat(),
        'history_before_exclusive': e.selected_day.isoformat(), 'timezone': zone.key,
        'season_year': e.season_year, 'quarantine_rayo_athletic': quarantine_rayo_athletic,
        'fixture': {'competition': e.competition, 'provider': 'football-data.org',
                    'fixture_id': target['fixture_id'], 'kickoff': target['kickoff'].isoformat(),
                    **{key: target[key] for key in ('home', 'away', 'home_id', 'away_id')}},
        'calendar_sha256': e.calendar_sha256, 'mapping_sha256': e.mapping_sha256,
        'native_sha256': native_sha256, 'native_retrieved_at': native_at.isoformat(),
        'history_sources': sources, 'prior_matches_reconciled': reconciled['prior_matches'],
        'model': {**MODEL, 'team_lines': list(LINES)},
        'implementation_sha256': {name: fingerprint((root / name).read_bytes()) for name in implementation},
        'model_input_sha256': fingerprint(encoded(_wire([asdict(r) for r in observations]))),
        'model_observation_count': len(observations),
        'venue_observation_counts': {'home': home_count, 'away': away_count},
        'skip_reasons': reasons,
    }
    if not reasons:
        prediction = predict_corner_fixture(observations,
            UpcomingFixture(e.selected_day, target['home'], target['away']),
            home_lines=LINES, away_lines=LINES, **MODEL)
        team_prediction = asdict(prediction)
        del team_prediction['total']
        result['prediction'] = _wire(team_prediction)
    result['evidence_sha256'] = fingerprint(encoded(result))
    require(frozen <= utc(_now()) < target['kickoff'], 'FIXTURE_NOT_PREMATCH')
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enabled', action='store_true', required=True)
    parser.add_argument('--quarantine-rayo-athletic', action='store_true')
    parser.add_argument('--competition', choices=sorted(CONFIG), required=True)
    parser.add_argument('--season-year', type=int, required=True)
    parser.add_argument('--selected-day', type=date.fromisoformat, required=True)
    parser.add_argument('--fixture-id', required=True)
    for name in ('native', 'calendar', 'mapping'):
        parser.add_argument('--' + name, type=Path, required=True)
        parser.add_argument('--' + name + '-sha256', required=True)
    parser.add_argument('--native-retrieved-at', required=True)
    parser.add_argument('--source', nargs=3, action='append', required=True,
                        metavar=('CSV', 'SHA256', 'RETRIEVED_AT'))
    parser.add_argument('--provenance', choices=('SUPPLIED', 'SYNTHETIC'), required=True)
    args = parser.parse_args(argv)
    try:
        require(len(args.source) == 5, 'FIVE_HISTORY_SOURCES_REQUIRED')
        sources = tuple((Path(path).name, _read_saved(Path(path), MAX_SOURCE_BYTES), pin, _time(at))
                        for path, pin, at in args.source)
        e = Evidence(args.competition, next(x.tournament_id for x in LEAGUES if x.competition == args.competition),
            args.season_year, args.selected_day, calendar=_read_saved(args.calendar, MAX_CALENDAR_BYTES),
            calendar_sha256=args.calendar_sha256, mapping=_read_saved(args.mapping, 20_000),
            mapping_sha256=args.mapping_sha256, sources=sources, provenance=args.provenance)
        result = consume(e, args.fixture_id, native=_read_saved(args.native, MAX_CALENDAR_BYTES),
                         native_sha256=args.native_sha256, native_retrieved_at=_time(args.native_retrieved_at),
                         enabled=args.enabled, quarantine_rayo_athletic=args.quarantine_rayo_athletic)
        print(encoded(result).decode())
        return 0
    except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError, OSError, csv.Error):
        print('CORNER_FORECAST_REJECTED', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
