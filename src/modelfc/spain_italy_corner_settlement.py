"""Opt-in offline settlement of private SP1/I1 corner captures."""
from dataclasses import dataclass
import fcntl
import math
from pathlib import Path
from zoneinfo import ZoneInfo

from modelfc import spain_italy_corner_capture as capture
from modelfc import spain_italy_corner_forecast as forecast
from modelfc.acquisition_planner import utc
from modelfc.acquisition_storage import encoded, fingerprint, private_store
from modelfc.pl_calendar import _time
from modelfc.providers.oddspapi_saved_response import _json
from modelfc.spain_italy_readiness import CONFIG, require

VERSION = 'si-corners-v1'
SIDES = ('home', 'away')
LINES = (3.5, 4.5, 5.5, 6.5)
_EVIDENCE_ERRORS = (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, OSError,
                    RecursionError)


@dataclass(frozen=True)
class SettlementInput:
    fixture_id: str
    store_dir: Path
    forecast_sha256: str
    results: tuple[tuple[bytes, str], ...] = ()


@dataclass(frozen=True)
class SettlementBatch:
    raw: bytes
    sha256: str
    holds: tuple[tuple[str, str], ...]


def _capture(entry, competition, as_of):
    with private_store(entry.store_dir) as store:
        fcntl.flock(store.fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        claim, payload, receipt, completion = (
            store.get(name) for name in (capture.CLAIM, capture.PAYLOAD, capture.RECEIPT,
                                         capture.COMPLETION)
        )
        require(claim is not None, 'CAPTURE_MISSING')
        saved = capture._result(claim, payload, receipt, completion, 'EXISTING')
    require(saved['state'] == 'PAYLOAD_DURABLE_PRE_KICKOFF'
            and type(entry.forecast_sha256) is str
            and saved['forecast_sha256'] == entry.forecast_sha256
            and claim['request']['version'] == capture.VERSION, 'CAPTURE_REJECTED')
    record = saved['forecast']
    fixture = record['fixture']
    kickoff = _time(fixture['kickoff'])
    zone = ZoneInfo(CONFIG[competition])
    day = kickoff.astimezone(zone).date()
    season = day.year if day.month >= 7 else day.year - 1
    require(record['version'] == forecast.VERSION
            and record['timezone'] == zone.key
            and fixture['competition'] == competition
            and fixture['provider'] == 'football-data.org'
            and fixture['fixture_id'] == entry.fixture_id
            and type(record['season_year']) is int and record['season_year'] == season
            and record['history_before_exclusive'] == day.isoformat()
            and _time(record['frozen_at']).astimezone(zone).date() == day
            and _time(completion['receipt_durable_at']) <= as_of, 'CAPTURE_SCOPE_REJECTED')
    for key in ('home', 'away', 'home_id', 'away_id'):
        require(type(fixture[key]) is str and bool(fixture[key].strip()), 'TEAM_REJECTED')
    require(fixture['home'] != fixture['away'] and fixture['home_id'] != fixture['away_id'],
            'TEAM_REJECTED')
    return record, kickoff


def _prediction(record):
    expected, probabilities = [], []
    for side in SIDES:
        team = record['prediction'][side]
        mean = team['expected_corners']
        require(team['team'] == record['fixture'][side] and team['venue'] == side
                and type(mean) in (float, int) and math.isfinite(mean) and 0 <= mean <= 1000,
                'PREDICTION_REJECTED')
        expected.append(mean)
        lines = team['lines']
        require(tuple(line['line'] for line in lines) == LINES, 'LINES_REJECTED')
        overs = [line['over'] for line in lines]
        require(all(type(p) in (float, int) and 0 <= p <= 1 for p in overs)
                and overs == sorted(overs, reverse=True), 'PROBABILITIES_REJECTED')
        probabilities.extend(overs)
    return expected, probabilities


def _actual(raw, pin, record, kickoff, as_of):
    require(type(raw) is bytes and 0 < len(raw) <= 8192
            and type(pin) is str and fingerprint(raw) == pin, 'RESULT_PIN_REJECTED')
    final = _json(raw)
    require(type(final) is dict and set(final) == {
        'fixture', 'season_year', 'local_date', 'status', 'period', 'completed_at',
        'retrieved_at', 'corners',
    } and encoded(final) == raw, 'RESULT_RECORD_REJECTED')
    fixture = final['fixture']
    require(type(fixture) is dict and set(fixture) == set(record['fixture'])
            and _time(fixture['kickoff']) == kickoff
            and {**fixture, 'kickoff': record['fixture']['kickoff']} == record['fixture']
            and type(final['season_year']) is int and final['season_year'] == record['season_year']
            and final['local_date'] == record['history_before_exclusive'],
            'RESULT_IDENTITY_REJECTED')
    require(final['status'] == 'FINISHED' and final['period'] == 'REGULATION'
            and kickoff < _time(final['completed_at']) <= _time(final['retrieved_at']) <= as_of,
            'RESULT_CHRONOLOGY_OR_STATUS_REJECTED')
    counts = final['corners']
    require(type(counts) is dict and set(counts) == set(SIDES)
            and all(type(count) is int and 0 <= count <= 1000 for count in counts.values()),
            'RESULT_COUNTS_REJECTED')
    return [counts[side] for side in SIDES]


def settle(competition, entries, *, as_of, enabled=False):
    """Read trusted private stores and independently reviewed final bytes and pins.

    A caller must exclude capture attempts with an uncertain write. This function
    never writes to the stores or reconstructs missing capture observations.
    """
    require(enabled is True, 'OPT_IN_REQUIRED')
    require(type(competition) is str and competition in CONFIG, 'COMPETITION_REJECTED')
    as_of = utc(as_of)
    entries = tuple(entries)
    require(all(isinstance(entry, SettlementInput) and type(entry.fixture_id) is str
                and bool(entry.fixture_id.strip()) for entry in entries), 'ENTRIES_REJECTED')
    require(len({entry.fixture_id for entry in entries}) == len(entries), 'DUPLICATE_FIXTURE')
    rows, holds = [], []
    for entry in sorted(entries, key=lambda item: item.fixture_id):
        try:
            record, kickoff = _capture(entry, competition, as_of)
            expected, probabilities = _prediction(record)
        except _EVIDENCE_ERRORS:
            holds.append((entry.fixture_id, 'CAPTURE_HELD'))
            continue

        actual = result_pin = None
        try:
            if not entry.results:
                holds.append((entry.fixture_id, 'RESULT_MISSING'))
            else:
                raw, pin = entry.results[0]
                require(all(candidate == (raw, pin) for candidate in entry.results),
                        'RESULT_CONFLICT')
                actual = _actual(raw, pin, record, kickoff, as_of)
                result_pin = pin
        except _EVIDENCE_ERRORS:
            holds.append((entry.fixture_id, 'RESULT_HELD'))

        rows.append(dict(id=entry.fixture_id, kickoff=kickoff.isoformat(), expected=expected,
                         probabilities=probabilities, actual=actual,
                         forecast_sha256=entry.forecast_sha256, result_sha256=result_pin))
    raw = encoded(dict(version=VERSION, competition=competition, rows=rows))
    return SettlementBatch(raw, fingerprint(raw), tuple(holds))
