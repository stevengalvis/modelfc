"""Convert pinned football-data.org v4 season responses to offline SP1/I1 Evidence."""
from datetime import date

from modelfc.acquisition_planner import LEAGUES, utc
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.five_league_readiness import Evidence, _pin
from modelfc.history_completeness import MAX_CALENDAR_BYTES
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


def _goals(score, status):
    full_time = [score['fullTime'][side] for side in ('home', 'away')]
    half_time = score.get('halfTime', {'home': None, 'away': None})
    half_time = [half_time[side] for side in ('home', 'away')]
    winner, duration = score.get('winner'), score.get('duration')
    if status != 'FT':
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


def _project(value, native_code, native_id, season_id, year):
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
               'status': STATUSES[status], 'goals': _goals(match['score'], STATUSES[status])}
        for side in ('home', 'away'):
            team = match[side + 'Team']
            require(_id(team['id']), 'TEAM_IDENTITY_REJECTED')
            row[side + '_id'] = str(team['id'])
            row[side + '_name'] = team['name']
        rows.append(row)

    require(type(result['played']) is int and result['played'] == sum(r['status'] == 'FT' for r in rows),
            'PLAYED_COUNT_REJECTED')
    return bounds, rows


def normalize(raw, *, source_sha256, retrieved_at, mapping, mapping_sha256, competition,
              season_year, selected_day, as_of, sources=(), provenance='UNKNOWN'):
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
        (first, last), rows = _project(_json(source_text), native_code, native_id, season_id, season_year)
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
