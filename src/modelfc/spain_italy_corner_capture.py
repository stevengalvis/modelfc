"""Opt-in private durable capture of one saved-input SP1/I1 corner forecast."""

from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path

from modelfc import spain_italy_corner_forecast as forecast
from modelfc.acquisition_planner import utc
from modelfc.acquisition_storage import encoded, fingerprint, private_store
from modelfc.five_league_readiness import Evidence
from modelfc.pl_calendar import _time

VERSION = 'sp1-i1-private-corner-capture-v1'
_SUFFIX = fingerprint(VERSION.encode()) + '.json'
CLAIM = 'claim-' + _SUFFIX
PAYLOAD = 'payload-' + _SUFFIX
RECEIPT = 'receipt-' + _SUFFIX
COMPLETION = 'completion-' + _SUFFIX
SEMANTICS = 'TRUSTED_HOST_POST_PAYLOAD_AND_RECEIPT_FSYNC_OBSERVATIONS'


class CaptureWriteUncertain(OSError):
    """Hold the attempt and inspect the same store; never automatically retry."""


def _now():
    return datetime.now(timezone.utc)


def _require(condition, reason='CAPTURE_REJECTED'):
    if not condition:
        raise ValueError(reason)


def _implementation():
    root = Path(__file__).parent
    names = ('spain_italy_corner_capture.py', 'spain_italy_corner_forecast.py',
             'corner_forecasts.py', 'corners.py', 'matches.py', 'team_match_stats.py',
             'spain_italy_readiness.py', 'five_league_readiness.py',
             'history_completeness.py', 'history_coverage.py', 'pl_calendar.py',
             'providers/football_data.py', 'providers/football_data_org_saved.py',
             'acquisition_planner.py', 'acquisition_storage.py', 'ledger_storage.py')
    return {name: fingerprint((root / name).read_bytes()) for name in names}


def _request(e, fixture_id, native, native_sha256, native_retrieved_at, quarantine):
    _require(isinstance(e, Evidence) and e.competition in ('SP1', 'I1'))
    _require(type(fixture_id) is str and bool(fixture_id) and type(quarantine) is bool)
    _require(type(native) is bytes and type(e.calendar) is bytes and type(e.mapping) is bytes)
    _require(type(e.sources) is tuple)
    sources = []
    for name, raw, pin, retrieved in e.sources:
        _require(type(name) is str and type(raw) is bytes)
        sources.append({'name': name, 'bytes_sha256': fingerprint(raw), 'pin': pin,
                        'retrieved_at': utc(retrieved).isoformat()})
    return {'version': VERSION, 'competition': e.competition, 'tournament_id': e.tournament_id,
            'season_year': e.season_year, 'selected_day': e.selected_day.isoformat(),
            'stage': e.stage, 'provenance': e.provenance, 'fixture_id': fixture_id,
            'calendar_sha256': fingerprint(e.calendar), 'calendar_pin': e.calendar_sha256,
            'mapping_sha256': fingerprint(e.mapping), 'mapping_pin': e.mapping_sha256,
            'native_sha256': fingerprint(native), 'native_pin': native_sha256,
            'native_retrieved_at': utc(native_retrieved_at).isoformat(),
            'sources': sorted(sources, key=lambda source: source['name']),
            'quarantine_rayo_athletic': quarantine,
            'model': {**forecast.MODEL, 'team_lines': list(forecast.LINES)},
            'forecast_version': forecast.VERSION, 'implementation_sha256': _implementation()}


def _result(claim, payload, receipt, completion, write_state):
    _require(claim['request_sha256'] == fingerprint(encoded(claim['request'])))
    _require(not (payload is None and (receipt is not None or completion is not None))
             and not (receipt is None and completion is not None))
    if payload is not None:
        _require(payload['request_sha256'] == claim['request_sha256'])
    if receipt is not None:
        _require(receipt['payload_sha256'] == fingerprint(encoded(payload))
                 and receipt['request_sha256'] == claim['request_sha256'])
    if payload is None or receipt is None or completion is None:
        return {'state': 'INCOMPLETE', 'write_state': write_state,
                'reason': 'INSPECT_SAME_STORE_DO_NOT_RECONSTRUCT', 'research_only': True,
                'publication_allowed': False, 'provider_requests': 0}
    forecast_bytes = payload['forecast_json'].encode('utf-8')
    _require(fingerprint(forecast_bytes) == payload['forecast_sha256'])
    result = json.loads(forecast_bytes)
    _require(encoded(result) == forecast_bytes)
    evidence = dict(result)
    evidence_pin = evidence.pop('evidence_sha256')
    _require(evidence_pin == fingerprint(encoded(evidence)))
    request = claim['request']
    _require(result['fixture']['competition'] == request['competition']
             and result['fixture']['fixture_id'] == request['fixture_id']
             and result['calendar_sha256'] == request['calendar_pin'] == request['calendar_sha256']
             and result['mapping_sha256'] == request['mapping_pin'] == request['mapping_sha256']
             and result['native_sha256'] == request['native_pin'] == request['native_sha256']
             and result['native_retrieved_at'] == request['native_retrieved_at']
             and result['version'] == request['forecast_version'] and result['model'] == request['model']
             and result['season_year'] == request['season_year']
             and result['history_before_exclusive'] == request['selected_day']
             and result['provenance'] == request['provenance']
             and result['quarantine_rayo_athletic'] == request['quarantine_rayo_athletic']
             and all(request['implementation_sha256'].get(name) == pin
                     for name, pin in result['implementation_sha256'].items())
             and type(result['model_observation_count']) is int and result['model_observation_count'] >= 0
             and set(result['venue_observation_counts']) == {'home', 'away'}
             and all(type(count) is int and 0 <= count <= result['model_observation_count']
                     for count in result['venue_observation_counts'].values()))
    _require(sorted(({'name': source['filename'], 'bytes_sha256': source['sha256'],
                      'pin': source['sha256'], 'retrieved_at': source['retrieved_at']}
                     for source in result['history_sources']), key=lambda source: source['name'])
             == request['sources'])
    _require(completion['receipt_sha256'] == fingerprint(encoded(receipt))
             and completion['semantics'] == SEMANTICS)
    frozen = _time(result['frozen_at'])
    writing = _time(payload['write_started_at'])
    durable = _time(receipt['payload_durable_at'])
    completed = _time(completion['receipt_durable_at'])
    kickoff = _time(result['fixture']['kickoff'])
    _require(frozen <= writing < kickoff and writing <= durable <= completed)
    state = ('LATE_EXCLUDED' if completed >= kickoff else
             'SKIPPED' if result['state'] == 'SKIPPED' else 'PAYLOAD_DURABLE_PRE_KICKOFF')
    _require((result['state'] == 'SKIPPED' and bool(result['skip_reasons'])
              and 'prediction' not in result)
             or (result['state'] == 'RESEARCH_ONLY' and result['skip_reasons'] == []
                 and 'prediction' in result))
    return {'state': state, 'write_state': write_state, 'forecast': result,
            'forecast_sha256': payload['forecast_sha256'], 'receipt': receipt,
            'completion': completion, 'research_only': True, 'publication_allowed': False,
            'provider_requests': 0}


def capture(store_dir, evidence=None, fixture_id=None, *, native=None, native_sha256=None,
            native_retrieved_at=None, enabled=False, quarantine_rayo_athletic=False):
    """Capture once per private store; never recreate a missing timing observation.

    The caller must hold any uncertain write, even if files later appear present.
    """
    if enabled is not True:
        return {'state': 'DISABLED', 'research_only': True, 'publication_allowed': False,
                'provider_requests': 0}
    request = _request(evidence, fixture_id, native, native_sha256, native_retrieved_at,
                       quarantine_rayo_athletic)
    request_sha = fingerprint(encoded(request))
    with private_store(store_dir) as store:
        fcntl.flock(store.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        claim, payload, receipt, completion = (store.get(name) for name in
                                               (CLAIM, PAYLOAD, RECEIPT, COMPLETION))
        if claim is not None:
            _require(claim == {'request': request, 'request_sha256': request_sha},
                     'CAPTURE_STORE_CONFLICT')
            return _result(claim, payload, receipt, completion, 'EXISTING')
        _require(payload is None and receipt is None and completion is None, 'CAPTURE_STORE_CONFLICT')
        result = forecast.consume(evidence, fixture_id, native=native, native_sha256=native_sha256,
                                  native_retrieved_at=native_retrieved_at, enabled=True,
                                  quarantine_rayo_athletic=quarantine_rayo_athletic)
        writing = utc(_now())
        _require(_time(result['frozen_at']) <= writing < _time(result['fixture']['kickoff']),
                 'FIXTURE_NOT_PREMATCH')
        forecast_bytes = encoded(result)
        claim = {'request': request, 'request_sha256': request_sha}
        payload = {'request_sha256': request_sha, 'write_started_at': writing.isoformat(),
                   'forecast_json': forecast_bytes.decode('utf-8'),
                   'forecast_sha256': fingerprint(forecast_bytes)}
        try:
            store.put(CLAIM, claim)
            store.put(PAYLOAD, payload)
            durable = utc(_now())
            _require(writing <= durable, 'CLOCK_REJECTED')
            receipt = {'request_sha256': request_sha, 'payload_sha256': fingerprint(encoded(payload)),
                       'payload_durable_at': durable.isoformat()}
            store.put(RECEIPT, receipt)
            completed = utc(_now())
            _require(durable <= completed, 'CLOCK_REJECTED')
            completion = {'receipt_sha256': fingerprint(encoded(receipt)),
                          'receipt_durable_at': completed.isoformat(), 'semantics': SEMANTICS}
            store.put(COMPLETION, completion)
        except (OSError, ValueError):
            raise CaptureWriteUncertain('CAPTURE_WRITE_UNCERTAIN_INSPECT_SAME_STORE') from None
        return _result(claim, payload, receipt, completion, 'CREATED')
