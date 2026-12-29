"""Offline SP1/I1 research outcomes from independently reviewed saved evidence."""
from dataclasses import asdict
from datetime import datetime, timezone

from modelfc import goal_totals
from modelfc.acquisition_planner import utc
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.btts_market_data import timestamp
from modelfc.providers.oddspapi_saved_response import _json
from modelfc.spain_italy_priced_goals import _load_frozen_report


def _now():
    return datetime.now(timezone.utc)


def _result(raw, pin):
    goal_totals.require(type(raw) is bytes and 0 < len(raw) <= 8192,
                        'RESULT_BYTES_REJECTED')
    goal_totals.digest(pin)
    goal_totals.require(fingerprint(raw) == pin, 'RESULT_PIN_REJECTED')
    row = _json(raw)
    goal_totals.require(type(row) is dict and type(row.get('fixture')) is dict,
                        'RESULT_RECORD_REJECTED')
    values = dict(row)
    fixture = dict(values.pop('fixture'))
    fixture['kickoff'] = timestamp(fixture['kickoff'])
    values['completed_at'] = timestamp(values['completed_at'])
    values['retrieved_at'] = timestamp(values['retrieved_at'])
    result = goal_totals.GoalObservation(fixture=goal_totals.GoalFixture(**fixture), **values)
    goal_totals.require(encoded(goal_totals._wire(asdict(result))) == raw,
                        'RESULT_CANONICAL_BYTES_REJECTED')
    return result


def settle(report_raw, result_raw, *, report_sha256, result_sha256, result_season_year,
           line, enabled=False):
    """Return immutable JSON bytes, with no acquisition, refit, or publication.

    The caller independently reviews and retains both pins and the result season.
    The canonical result must include the actual match completion time, not a
    receipt substituted for it. Pins alone do not authenticate this evidence.
    """
    goal_totals.require(enabled is True, 'OPT_IN_REQUIRED')
    goal_totals.require(type(report_raw) is bytes and 0 < len(report_raw) <= 64 * 1024,
                        'FORECAST_REPORT_BYTES_REJECTED')
    frozen = _load_frozen_report(report_raw, report_sha256, line)
    result = _result(result_raw, result_sha256)
    goal_totals.require(result.fixture == frozen.fixture, 'SETTLEMENT_IDENTITY_REJECTED')
    day = frozen.cutoff
    season = day.year if day.month >= 7 else day.year - 1
    goal_totals.require(type(result_season_year) is int and result_season_year == season,
                        'SETTLEMENT_SEASON_REJECTED')
    now = utc(_now())
    goal_totals.require(result.retrieved_at <= now, 'SETTLEMENT_RESULT_NOT_YET_KNOWN')

    total = _json(goal_totals.settle(frozen, result, line=line))
    yes = result.home_goals > 0 and result.away_goals > 0
    return encoded({
        'version': 1, 'state': 'RESEARCH_ONLY', 'validated': False, 'live': False,
        'provenance_authenticated': False, 'provider_requests': 0,
        'forecast_id': frozen.record_id, 'forecast_report_sha256': report_sha256,
        'result_sha256': result_sha256, 'result_season_year': season,
        'result': goal_totals._wire(asdict(result)), 'settled_at': now.isoformat(),
        'full_time_match_total': {'line': total['line'], 'over_won': total['over_won'],
                                  'under_won': not total['over_won']},
        'btts': {'yes_won': yes, 'no_won': not yes},
    })
