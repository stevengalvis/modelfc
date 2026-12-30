"""Disabled operator primitives: two identity/metadata requests, then reviewed capture.

No scheduler, automatic mapping, qualification, publication or retry. Preparation
receipts live in the existing private acquisition store; accounting stays in the
existing shared prospective control. Public functions expose no clock or endpoint.
"""
import base64
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener
from zoneinfo import ZoneInfo

from modelfc import guarded_acquisition as acquisition
from modelfc.acquisition_storage import AcquisitionRejected, encoded, fingerprint, private_store, shared_runner
from modelfc.corner_prospective import _load, _save, _RequestBudgetGuard
from modelfc.corner_prospective_budget import validate_calendar_control
from modelfc.providers.oddspapi import BASE_URL, USER_AGENT, _NoRedirect
from modelfc.providers.oddspapi_saved_response import _json

MAX_BYTES = 8 * 1024 * 1024
MARKET_METADATA_MAX_BYTES = 16 * 1024 * 1024
KIND_MAX_BYTES = {
    'FIXTURE_DISCOVERY': MAX_BYTES,
    'MARKET_METADATA': MARKET_METADATA_MAX_BYTES,
}
ALLOWED_FAILURE_CODES = frozenset({
    'EPL_PREPARATION_REJECTED',
    'EPL_PREPARATION_ALREADY_CLAIMED',
    'EPL_PREPARATION_AUTHORIZATION_OR_BUDGET_REJECTED',
    'EPL_PREPARATION_CLAIM_REJECTED',
    'EPL_PREPARATION_RESERVATION_REJECTED',
    'EPL_PREPARATION_HTTP_3XX',
    'EPL_PREPARATION_HTTP_4XX',
    'EPL_PREPARATION_HTTP_5XX',
    'EPL_PREPARATION_HTTP_OTHER',
    'EPL_PREPARATION_TRANSPORT_REJECTED',
    'EPL_PREPARATION_RESPONSE_EMPTY',
    'EPL_PREPARATION_RESPONSE_OVERSIZE',
    'EPL_PREPARATION_TIMESTAMP_REJECTED',
    'EPL_PREPARATION_INVALID_JSON_OR_LIST',
    'EPL_PREPARATION_RETENTION_REJECTED',
    'EPL_PREPARATION_COMPLETION_REJECTED',
    'EPL_SHARED_RESERVE_FLOOR',
    'AUTHORIZATION_CHANGED',
    'PERIOD_EXPIRED',
    'CREDENTIAL_MISSING',
    'REQUEST_REJECTED',
    'RUNTIME_IDENTITY_REJECTED',
    'BUSY',
})
LONDON = ZoneInfo('Europe/London')


def _http_failure_code(status):
    if type(status) is int:
        if 300 <= status < 400:
            return 'EPL_PREPARATION_HTTP_3XX'
        if 400 <= status < 500:
            return 'EPL_PREPARATION_HTTP_4XX'
        if 500 <= status < 600:
            return 'EPL_PREPARATION_HTTP_5XX'
    return 'EPL_PREPARATION_HTTP_OTHER'


def _now():
    return datetime.now(timezone.utc)


def _require(ok, reason='EPL_PREPARATION_REJECTED'):
    if not ok:
        raise AcquisitionRejected(reason)


def _authorization(path):
    raw = acquisition._local_bytes(path, 8192, private=True)
    a = _json(raw)
    _require(type(a) is dict and set(a) == {'version', 'state_dir', 'private_dir',
        'selected_day', 'issued_at', 'expires_at', 'quota_observed_at',
        'quota_remaining', 'quota_floor', 'max_requests'})
    _require(type(a['version']) is int and a['version'] in (1, 2)
             and type(a['max_requests']) is int and a['max_requests'] == (2 if a['version'] == 1 else 1))
    at = _now()
    issued, expiry, observed = (acquisition._timestamp(a[k]) for k in
                               ('issued_at', 'expires_at', 'quota_observed_at'))
    day = date.fromisoformat(a['selected_day'])
    _require(day.isoformat() == a['selected_day'] and day == at.astimezone(LONDON).date() +
             timedelta(days=1 if a['version'] == 1 else 0))
    _require(issued <= at < expiry and timedelta(0) < expiry-issued <= timedelta(hours=6)
             and timedelta(0) <= at-observed <= timedelta(hours=1))
    _require(all(type(a[k]) is int and a[k] >= 1 for k in ('quota_remaining', 'quota_floor'))
             and a['quota_remaining']-a['max_requests'] >= a['quota_floor'])
    _require(all(type(a[k]) is str and Path(a[k]).is_absolute() for k in ('state_dir','private_dir')))
    return a, fingerprint(raw)


class _PreparationClient:
    def __init__(self):
        self.key = os.environ.get('ODDSPAPI_API_KEY', '').strip()
        _require(bool(self.key), 'CREDENTIAL_MISSING')
        self.opener = build_opener(_NoRedirect())

    _limits = KIND_MAX_BYTES

    def retrieve(self, kind, day, guard):
        # Deliberately no odds, account, caller URL, pagination or retry route.
        if kind == 'FIXTURE_DISCOVERY':
            endpoint = 'fixtures'
            params = {'tournamentId':17, 'statusId':0, 'language':'en',
                      'from':_midnight(day), 'to':_midnight(day+timedelta(days=1))}
        elif kind == 'MARKET_METADATA':
            endpoint, params = 'markets', {'language':'en'}
        else:
            raise AcquisitionRejected('REQUEST_REJECTED')
        limit = self._limits[kind]
        guard.before_request(kind)
        started = _now()
        try:
            request = Request(BASE_URL+'/'+endpoint+'?'+urlencode(dict(params, apiKey=self.key)),
                              headers={'User-Agent':USER_AGENT,'Accept':'application/json'})
            with self.opener.open(request, timeout=30) as response:
                if response.status != 200:
                    raise AcquisitionRejected(_http_failure_code(response.status))
                raw = response.read(limit+1)
            if not raw:
                raise AcquisitionRejected('EPL_PREPARATION_RESPONSE_EMPTY')
            if len(raw) > limit:
                raise AcquisitionRejected('EPL_PREPARATION_RESPONSE_OVERSIZE')
            return raw, started, _now()
        except AcquisitionRejected:
            raise
        except HTTPError as exc:
            raise AcquisitionRejected(_http_failure_code(getattr(exc, 'code', None))) from None
        except (URLError, OSError, HTTPException):
            raise AcquisitionRejected('EPL_PREPARATION_TRANSPORT_REJECTED') from None
        finally:
            guard.after_request()


def _midnight(day):
    return datetime.combine(day, datetime.min.time(), LONDON).astimezone(timezone.utc).isoformat().replace('+00:00','Z')


def prepare(*, authorization_path=None, enabled=False, authorization_sha256=None):
    """Retain raw identity/metadata evidence only; never declare it reviewed/fresh."""
    result = {'status':'DISABLED', 'provider_requests':0}
    if enabled is not True:
        return result
    stage = 'AUTHORIZATION'
    reservations_consumed = 0
    try:
        acquisition.require_runtime()
        a, pin = _authorization(authorization_path)
        _require(authorization_sha256 is None or authorization_sha256==pin,'AUTHORIZATION_CHANGED')
        day = date.fromisoformat(a['selected_day'])
        # v2 leaves the large dictionary to the independently pinned chunked path.
        count = a['max_requests']
        kinds = ('FIXTURE_DISCOVERY', 'MARKET_METADATA')[:count]
        stage = 'SHARED_BUDGET'
        with shared_runner(a['state_dir']) as control_path, private_store(a['private_dir']) as store:
            control = _load(control_path)
            validate_calendar_control(control)
            # Do not roll over or repair control/old uncertain claims here.
            _require(control['period']['start'] <= _now().date().isoformat() < control['period']['end'],
                     'PERIOD_EXPIRED')
            _require(control['period']['allowance']-control['period']['reserved']-count >= a['quota_floor'],
                     'EPL_SHARED_RESERVE_FLOOR')
            stage = 'CLAIM'
            key = acquisition._name('eplprepclaim', {'competition':'E0','day':day.isoformat()})
            _require(store.get(key) is None, 'EPL_PREPARATION_ALREADY_CLAIMED')
            stage = 'AUTHORIZATION'
            client = _PreparationClient()
            guard = _RequestBudgetGuard(control_path, control, result,
                allowed_kinds=kinds, invocation_limit=count)
            def check():
                _require(_authorization(authorization_path) == (a,pin), 'AUTHORIZATION_CHANGED')
                _require(control['period']['start'] <= _now().date().isoformat() < control['period']['end'],
                         'PERIOD_EXPIRED')
            guard.calendar_check = check
            check()
            # Claim before any reservation/write that could have an uncertain outcome.
            stage = 'CLAIM'
            store.put(key, {'authorization_sha256':pin,'claimed_at':_now().isoformat()})
            stage = 'RESERVATION'
            reservations_consumed = count
            guard.reserve(count)
            receipts = []
            for kind in kinds:
                stage = kind
                limit = KIND_MAX_BYTES[kind]
                raw, started, completed = client.retrieve(kind, day, guard)
                if type(raw) is not bytes or len(raw) == 0:
                    raise AcquisitionRejected('EPL_PREPARATION_RESPONSE_EMPTY')
                if len(raw) > limit:
                    raise AcquisitionRejected('EPL_PREPARATION_RESPONSE_OVERSIZE')
                if not (started <= completed <= _now()):
                    raise AcquisitionRejected('EPL_PREPARATION_TIMESTAMP_REJECTED')
                receipt = {'kind':kind, 'payload_base64':base64.b64encode(raw).decode('ascii'),
                           'payload_sha256':fingerprint(raw), 'started_at':started.isoformat(),
                           'retrieved_at':completed.isoformat(), 'authorization_sha256':pin}
                name = acquisition._name('eplprepresponse', {'claim':key,'kind':kind})
                try:
                    store.put(name, receipt)
                    if store.get(name) != receipt:
                        raise AcquisitionRejected('EPL_PREPARATION_RETENTION_REJECTED')
                except (AcquisitionRejected, OSError, ValueError, TypeError):
                    raise AcquisitionRejected('EPL_PREPARATION_RETENTION_REJECTED') from None
                # Retain even malformed response bytes; no successful preparation on error.
                try:
                    parsed = _json(raw)
                except (ValueError, UnicodeError, TypeError):
                    raise AcquisitionRejected('EPL_PREPARATION_INVALID_JSON_OR_LIST') from None
                if type(parsed) is not list:
                    raise AcquisitionRejected('EPL_PREPARATION_INVALID_JSON_OR_LIST')
                receipts.append({'name':name,'sha256':fingerprint(encoded(receipt))})
            stage = 'FINAL_CHECK'
            check()
            stage = 'COMPLETION'
            result.update(status='RETAINED_UNREVIEWED', receipts=receipts,
                          authorization_sha256=pin, publication_allowed=False,
                          reservations_consumed=reservations_consumed)
            store.put(acquisition._name('eplprepcomplete',key), result)
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
        # Never print transport URLs, bodies, keys or arbitrary exception strings.
        if isinstance(exc, AcquisitionRejected) and str(exc) in ALLOWED_FAILURE_CODES:
            failure_code = str(exc)
        elif stage in ('AUTHORIZATION', 'SHARED_BUDGET', 'FINAL_CHECK'):
            failure_code = 'EPL_PREPARATION_AUTHORIZATION_OR_BUDGET_REJECTED'
        elif stage == 'CLAIM':
            failure_code = 'EPL_PREPARATION_CLAIM_REJECTED'
        elif stage == 'RESERVATION':
            failure_code = 'EPL_PREPARATION_RESERVATION_REJECTED'
        elif stage in ('FIXTURE_DISCOVERY', 'MARKET_METADATA'):
            failure_code = 'EPL_PREPARATION_TRANSPORT_REJECTED'
        else:
            failure_code = 'EPL_PREPARATION_COMPLETION_REJECTED'
        result.update(status='HOLD', reason='PREPARATION_INCOMPLETE_OR_REJECTED',
                      failure_stage=stage, failure_code=failure_code,
                      reservations_consumed=reservations_consumed)
    return result


def capture(*, enabled=False, state_dir=None, private_dir=None, calendar_path=None,
            metadata_path=None, data_config_path=None, authorization_path=None, epl_freeze=None,
            authorization_sha256=None):
    """Explicit operator handoff after separate review of authentic preparation.

    epl_freeze is the existing trusted saved-input contract; it must contain an
    independently approved qualification. Caller cannot supply a clock/client.
    """
    if enabled is not True:
        return {'status':'DISABLED','provider_requests':0}
    return acquisition.run_once(state_dir=state_dir, private_dir=private_dir,
        calendar_path=calendar_path, metadata_path=metadata_path, data_config_path=data_config_path,
        authorization_path=authorization_path, epl_freeze=epl_freeze,
        retain_handoff=True, epl_one_shot=True, authorization_sha256=authorization_sha256)
