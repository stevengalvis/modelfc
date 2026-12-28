"""Convert pinned football-data.org v4 season responses to offline SP1/I1 Evidence."""
import argparse
from datetime import date
from pathlib import Path
import sys

from modelfc.acquisition_planner import LEAGUES, utc
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.five_league_readiness import Evidence, _pin, report
from modelfc.history_completeness import MAX_CALENDAR_BYTES
from modelfc.pl_calendar import _time
from modelfc.providers.oddspapi_saved_response import _json
from modelfc.spain_italy_readiness import CalendarRejected, calendar, require

COMPETITIONS = {'SP1': ('PD', 2014), 'I1': ('SA', 2019)}
STATUSES = {
    'FINISHED': 'FT', 'TIMED': 'SCHEDULED', 'SCHEDULED': 'SCHEDULED',
    'POSTPONED': 'POSTPONED', 'CANCELLED': 'CANCELLED',
}


def _id(value):
    return type(value) is int and 0 < value < 2**63


def _competition(value, code, identity, *, root=False):
    require(type(value['id']) is int and value['id'] == identity
            and value['code'] == code
            and value.get('type', None if root else 'LEAGUE') == 'LEAGUE',
            'SOURCE_COMPETITION_REJECTED')


def _goals(score, status, *, quarantine=False):
    full_time = [score['fullTime'][side] for side in ('home', 'away')]
    half_time = score.get('halfTime', {'home': None, 'away': None})
    half_time = [half_time[side] for side in ('home', 'away')]
    winner, duration = score.get('winner'), score.get('duration')
    if status != 'FT':
        if (quarantine and duration == 'REGULAR' and winner == 'DRAW' and 'halfTime' in score
                and all(type(n) is int and n == 0 for n in full_time)
                and (half_time == [None, None] or all(type(n) is int and n == 0 for n in half_time))):
            return None
        require(full_time == half_time == [None, None] and winner is None
                and duration in (None, 'REGULAR'), 'UNFINISHED_SCORE_REJECTED')
        return None

    require(duration == 'REGULAR' and all(type(n) is int and n >= 0 for n in full_time),
            'REGULATION_SCORE_REJECTED')
    require(half_time == [None, None] or all(type(n) is int and 0 <= n <= final
            for n, final in zip(half_time, full_time)), 'HALF_TIME_SCORE_REJECTED')
    home, away = full_time
    expected_winner = 'HOME_TEAM' if home > away else 'AWAY_TEAM' if away > home else 'DRAW'
    require(winner == expected_winner, 'SCORE_WINNER_CONTRADICTION')
    return full_time


def _project(value, native_code, native_id, season_id, year, *, quarantine_rayo_athletic):
    filters = value['filters']
    require(isinstance(filters, dict) and set(filters) <= {'season', 'permission'}
            and type(filters.get('season')) in (int, str) and str(filters['season']) == str(year)
            and 'pagination' not in value, 'FILTERED_CALENDAR_REJECTED')
    _competition(value['competition'], native_code, native_id, root=True)
    matches, result = value['matches'], value['resultSet']
    require(isinstance(matches, list) and len(matches) == 380
            and type(result['count']) is int and result['count'] == len(matches), 'CALENDAR_INCOMPLETE')

    bounds = None
    rows = []
    for match in matches:
        _competition(match['competition'], native_code, native_id)
        require(_id(match['id']) and match['stage'] == 'REGULAR_SEASON'
                and match.get('group') is None, 'FIXTURE_IDENTITY_REJECTED')
        season = match['season']
        require(_id(season['id']) and str(season['id']) == season_id, 'SOURCE_SEASON_REJECTED')
        dates = (season['startDate'], season['endDate'])
        require(all(isinstance(value, str) and date.fromisoformat(value).isoformat() == value
                    for value in dates) and bounds in (None, dates), 'SEASON_DATES_REJECTED')
        bounds = dates

        status = match['status']
        require(isinstance(status, str) and status in STATUSES, 'STATUS_UNSUPPORTED')
        kickoff = match['utcDate']
        # The native utcDate is an explicit UTC instant. Calendar validates its local day.
        require(isinstance(kickoff, str) and kickoff.endswith(('Z', '+00:00')), 'KICKOFF_REJECTED')
        row = {'fixture_id': str(match['id']), 'kickoff': kickoff, 'matchday': match['matchday'],
               'status': STATUSES[status]}
        for side in ('home', 'away'):
            team = match[side + 'Team']
            require(_id(team['id']), 'TEAM_IDENTITY_REJECTED')
            row[side + '_id'] = str(team['id'])
            row[side + '_name'] = team['name']
        # calendar() binds the exact native season and ordered team IDs to the
        # pinned reviewed mapping before any Evidence can be returned.
        quarantine = (quarantine_rayo_athletic and match['id'] == 564698
                      and type(row['matchday']) is int and row['matchday'] == 8
                      and status == 'CANCELLED'
                      and (row['home_name'], row['away_name']) == ('Rayo Vallecano', 'Athletic Club'))
        row['goals'] = _goals(match['score'], row['status'], quarantine=quarantine)
        rows.append(row)

    require(type(result['played']) is int and result['played'] == sum(r['status'] == 'FT' for r in rows),
            'PLAYED_COUNT_REJECTED')
    return bounds, rows


def normalize(raw, *, source_sha256, retrieved_at, mapping, mapping_sha256, competition,
              season_year, selected_day, as_of, sources=(), provenance='UNKNOWN',
              quarantine_rayo_athletic=False):
    """Build Evidence from original response bytes and independently reviewed mapping bytes.

    Supply the original aware receipt time explicitly, or None when unknown.
    Structural success leaves freshness and readiness to the existing report.
    """
    try:
        require(isinstance(competition, str) and competition in COMPETITIONS, 'COMPETITION_UNSUPPORTED')
        require(type(season_year) is int and 2020 <= season_year <= 2100 and type(selected_day) is date
                and date(season_year, 7, 1) <= selected_day < date(season_year + 1, 7, 1), 'SEASON_REJECTED')
        require(isinstance(sources, tuple) and isinstance(provenance, str)
                and provenance in ('UNKNOWN', 'SUPPLIED', 'SYNTHETIC'), 'EVIDENCE_SCOPE_REJECTED')
        require(type(quarantine_rayo_athletic) is bool, 'QUARANTINE_OPT_IN_REJECTED')
        observed = utc(as_of)
        receipt = utc(retrieved_at) if retrieved_at is not None else None
        require(receipt is None or receipt <= observed, 'CALENDAR_FUTURE')
        require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_CALENDAR_BYTES
                and _pin(raw, source_sha256), 'SOURCE_PIN_REJECTED')
        require(isinstance(mapping, bytes) and 0 < len(mapping) <= 20_000
                and _pin(mapping, mapping_sha256), 'MAPPING_PIN_REJECTED')

        native_code, native_id = COMPETITIONS[competition]
        contract = _json(mapping.decode('utf-8'))
        require(contract['source'] == 'football-data.org'
                and contract['source_competition_id'] == str(native_id), 'MAPPING_SOURCE_REJECTED')
        source_text = raw.decode('utf-8')
        season_id = contract['source_season_id']
        (first, last), rows = _project(
            _json(source_text), native_code, native_id, season_id, season_year,
            quarantine_rayo_athletic=quarantine_rayo_athletic and competition == 'SP1' and season_year == 2026,
        )
        bundle = encoded({
            'version': 1, 'competition': competition, 'source': 'football-data.org',
            'source_competition_id': str(native_id), 'source_season_id': season_id,
            'season_start': first, 'season_end': last, 'stage': 'REGULAR_SEASON',
            'retrieved_at': receipt.isoformat() if receipt is not None else None,
            'source_payload': source_text, 'source_sha256': source_sha256, 'matches': rows,
        })
        evidence = Evidence(
            competition, next(league.tournament_id for league in LEAGUES if league.competition == competition),
            season_year, selected_day, calendar=bundle, calendar_sha256=fingerprint(bundle),
            mapping=mapping, mapping_sha256=mapping_sha256, sources=sources, provenance=provenance,
        )
        calendar(evidence, observed)
        return evidence
    except CalendarRejected:
        raise
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        raise CalendarRejected('FOOTBALL_DATA_ORG_SAVED_REJECTED') from None


def _read_saved(path, limit):
    """Read only explicitly selected local files, with the existing byte caps."""
    require(path.is_file(), 'SAVED_FILE_REJECTED')
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    require(0 < len(raw) <= limit, 'SAVED_FILE_SIZE_REJECTED')
    return raw


def main(argv=None):
    """Offline calendar-only readiness report; no acquisition or persistence."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--source-sha256', required=True)
    parser.add_argument('--mapping', required=True, type=Path)
    parser.add_argument('--mapping-sha256', required=True)
    parser.add_argument('--competition', required=True, choices=sorted(COMPETITIONS))
    parser.add_argument('--season-year', required=True, type=int)
    parser.add_argument('--selected-day', required=True, type=date.fromisoformat)
    parser.add_argument('--as-of', required=True)
    parser.add_argument('--retrieved-at', required=True, help='Original aware receipt or unknown')
    parser.add_argument('--provenance', required=True, choices=('UNKNOWN', 'SUPPLIED', 'SYNTHETIC'))
    parser.add_argument('--quarantine-rayo-athletic', action='store_true',
                        help='Allow the reviewed SP1 2026 fixture 564698 cancellation placeholder')
    args = parser.parse_args(argv)
    try:
        observed = _time(args.as_of)
        receipt = None if args.retrieved_at == 'unknown' else _time(args.retrieved_at)
        evidence = normalize(
            _read_saved(args.source, MAX_CALENDAR_BYTES),
            source_sha256=args.source_sha256, retrieved_at=receipt,
            mapping=_read_saved(args.mapping, 20_000), mapping_sha256=args.mapping_sha256,
            competition=args.competition, season_year=args.season_year,
            selected_day=args.selected_day, as_of=observed, provenance=args.provenance,
            quarantine_rayo_athletic=args.quarantine_rayo_athletic,
        )
        result = report({evidence.competition: evidence}, as_of=observed, spain_italy=True)
    except CalendarRejected as error:
        print(encoded({'status': 'REJECTED', 'provider_requests': 0,
                       'reason': str(error)}).decode('utf-8'), file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, OverflowError):
        print('{"provider_requests":0,"reason":"SAVED_READINESS_REJECTED","status":"REJECTED"}',
              file=sys.stderr)
        return 1
    print(encoded(result).decode('utf-8'))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
