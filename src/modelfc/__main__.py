"""Finite adapter for the installed private EPL research runner."""
from datetime import date
import json
import os
from pathlib import Path
import re
import sys

from modelfc.acquisition_storage import directory, encoded, fingerprint, read_file
try:
    from modelfc import pl_corner_research_runner as runner
    from modelfc.history_coverage import MAX_SOURCE_BYTES, timestamp
    from modelfc.pl_corner_research_capture import ResearchWriteUncertain
    from modelfc.providers.oddspapi_saved_response import _json
except ImportError:
    runner = None


ACTIONS = ('inspect', 'capture', 'append-evidence')
JOB_LIMIT = 16384
INPUT_LIMIT = 2_000_000


class Rejected(ValueError):
    """An adapter rejection carrying a fixed public reason."""


def require(condition, reason='INVALID_JOB'):
    if not condition:
        raise Rejected(reason)


def fields(value, required, optional=()):
    require(type(value) is dict and set(required) <= value.keys() <= set(required) | set(optional))


def matches(value, pattern):
    return type(value) is str and re.fullmatch(pattern, value) is not None


def pin(value):
    require(matches(value, '[0-9a-f]{64}'))
    return value


def path(value):
    require(type(value) is str and 0 < len(value) <= 4095 and '\0' not in value)
    parsed = Path(value)
    require(parsed.is_absolute() and parsed.anchor == '/' and '..' not in parsed.parts
            and str(parsed) == value and bool(parsed.name))
    return parsed


def read_pinned(filename, digest, limit, label):
    target = path(filename)
    pin(digest)
    try:
        parent = directory(target.parent)
        try:
            raw = read_file(parent, target.name, limit)
        finally:
            os.close(parent)
    except FileNotFoundError:
        raise Rejected(label + '_MISSING') from None
    except (ValueError, OSError):
        raise Rejected(label + '_UNREADABLE') from None
    require(fingerprint(raw) == digest, label + '_HASH_MISMATCH')
    return raw


def saved(ref, *, limit=INPUT_LIMIT):
    fields(ref, ('path', 'sha256'))
    return read_pinned(ref['path'], ref['sha256'], limit, 'INPUT')


def calendar_options(value, *, capture=False):
    keys = ('contract', 'competition', 'season_year')
    fields(value, keys + ('selected_day',) if capture else keys)
    require(value['competition'] == 'E0' and type(value['season_year']) is int)
    options = dict(competition=value['competition'], season_year=value['season_year'])
    if capture:
        day = value['selected_day']
        require(matches(day, '[0-9]{4}-[0-9]{2}-[0-9]{2}'))
        options['selected_day'] = date.fromisoformat(day)
    options['contract_raw'] = saved(value['contract'])
    options['reviewed_contract_sha256'] = value['contract']['sha256']
    return options


def capture_inputs(job):
    options = calendar_options(job['options'], capture=True)
    raw = saved(job['calendar'])
    sources = job['sources']
    require(type(sources) is list and len(sources) == 5)
    history = []
    for source in sources:
        fields(source, ('path', 'sha256', 'name', 'retrieved_at'))
        require(matches(source['name'], r'E0_[0-9]{4}\.csv'))
        retrieved = timestamp(source['retrieved_at'])
        data = saved({key: source[key] for key in ('path', 'sha256')}, limit=MAX_SOURCE_BYTES)
        history.append((source['name'], data, source['sha256'], retrieved))
    return dict(store_dir=str(path(job['store_dir'])), raw=raw, sources=history,
                bundle_sha256=job['calendar']['sha256'], enabled=True, **options)


def evidence_inputs(job):
    require(job['kind'] in ('calendar', 'result'))
    require(('options' in job) == (job['kind'] == 'calendar'))
    require(matches(job['fixture_id'], '[0-9]{1,40}'))
    require(job['reason'] is None or type(job['reason']) is str and 0 < len(job['reason']) <= 2000)
    raw = saved(job['evidence'], limit=65536 if job['kind'] == 'result' else INPUT_LIMIT)
    if job['kind'] == 'result':
        require(type(_json(raw)) is dict)
    return dict(fixture_id=job['fixture_id'], raw=raw,
                source_sha256=job['evidence']['sha256'], kind=job['kind'],
                reviewed_transition_sha256=pin(job['reviewed_transition_sha256']),
                previous=None if job['previous'] is None else pin(job['previous']),
                reason=job['reason'],
                calendar_options=calendar_options(job['options']) if 'options' in job else None,
                enabled=True)


def prepare(job, result):
    common = ('version', 'action', 'operation_id', 'registry')
    require(type(job) is dict and type(job.get('version')) is int and job['version'] == 1)
    action = job.get('action')
    operation_id = job.get('operation_id')
    require(action in ACTIONS and matches(operation_id, '[A-Za-z0-9_-]{1,80}'))
    result.update(action=action, operation_id=operation_id)
    registry = job.get('registry')
    fields(registry, ('path', 'device', 'inode', 'owner'))
    path(registry['path'])
    require(all(type(registry[k]) is int and 0 <= registry[k] < 2**64
                for k in ('device', 'inode', 'owner')))
    authority = runner.RegistryAuthority(**registry)
    kwargs = dict(registry=authority.path, operation_id=operation_id, authority=authority)

    if action == 'inspect':
        fields(job, common, ('fixture_id', 'expected_transition_sha256'))
        require(not ('fixture_id' in job and 'expected_transition_sha256' in job))
        if 'fixture_id' in job:
            require(matches(job['fixture_id'], '[0-9]{1,40}'))
            return runner.inspect_fixture, dict(kwargs, fixture_id=job['fixture_id'])
        if 'expected_transition_sha256' in job:
            kwargs['expected_transition_sha256'] = pin(job['expected_transition_sha256'])
        return runner.reconcile_operation, kwargs

    if action == 'capture':
        fields(job, common + ('enabled', 'calendar', 'store_dir', 'sources', 'options'))
    else:
        fields(job, common + ('enabled', 'fixture_id', 'evidence', 'kind',
                             'reviewed_transition_sha256', 'previous', 'reason'), ('options',))
    require(type(job['enabled']) is bool)
    if not job['enabled']:
        return None, kwargs
    if action == 'capture':
        return runner.run_once, dict(kwargs, **capture_inputs(job))
    return runner.record_evidence, dict(kwargs, **evidence_inputs(job))


def check_registry(kwargs):
    try:
        with runner._registry(kwargs['registry'], kwargs['authority']):
            pass
    except FileNotFoundError:
        raise Rejected('REGISTRY_MISSING') from None
    except BlockingIOError:
        raise Rejected('REGISTRY_BUSY') from None
    except (ValueError, OSError):
        raise Rejected('REGISTRY_REJECTED') from None


def capture_failure(kwargs):
    """A post-reservation failure may be reported as an ordinary runner exception."""
    try:
        observed = runner.reconcile_operation(
            kwargs['registry'], operation_id=kwargs['operation_id'], authority=kwargs['authority'])
    except Exception:
        return True
    return observed['state'] == 'HOLD'


def summarize(report):
    summary = {}
    for key in ('state', 'capture_state', 'artifact_state', 'expected_event_state'):
        value = report.get(key)
        if matches(value, '[A-Z_]{1,64}'):
            summary[key] = value
    for key in ('intent_sha256', 'request_sha256', 'candidate_sha256', 'event_sha256',
                'reviewed_transition_sha256'):
        if matches(report.get(key), '[0-9a-f]{64}'):
            summary[key] = report[key]
    if type(report.get('event_count')) is int:
        summary['event_count'] = report['event_count']
    if 'events' in report:
        events = report['events']
        summary['event_count'] = len(events)
        if events:
            summary['event_sha256'] = pin(events[-1]['event_sha256'])
    if report.get('expected_event') is not None:
        summary['event_sha256'] = pin(report['expected_event']['event_sha256'])
    for key in ('overlaps', 'uncovered'):
        if key in report:
            summary[key + '_count'] = len(report[key])
    if report.get('durability_receipt') is not None:
        summary['durability_receipt_sha256'] = fingerprint(encoded(report['durability_receipt']))
    return summary


def inspect_readiness(report):
    """Describe retained evidence at the scope of the successful inspection."""
    state = report['state']
    if 'events' in report:
        # An incomplete fixture inspection has only checked the reservation.
        complete = 'capture_state' in report
        capture_evidence = 'PRESENT' if complete else 'UNKNOWN'
        completion = 'PRESENT' if complete else 'PENDING'
    else:
        capture_evidence = 'MISSING'
        completion = {'NO_RESERVATION': 'MISSING', 'HOLD': 'PENDING',
                      'RECORDS_PRESENT': 'PRESENT'}[state]

    fixture_result = 'UNKNOWN'
    if state == 'MISSING_RESULT':
        fixture_result = 'MISSING'
    elif state == 'FINAL':
        fixture_result = 'PRESENT'
    elif state == 'PENDING':
        # A routine calendar update does not replace retained result evidence.
        latest_result = next((event for event in reversed(report['events'])
                              if event['transition']['kind'] == 'result'), None)
        if latest_result is None:
            fixture_result = 'MISSING'
        else:
            fixture_result = {'FINAL': 'PRESENT', 'PENDING': 'PENDING'}.get(
                latest_result['state'], 'UNKNOWN')

    return {
        'reservation': 'MISSING' if state == 'NO_RESERVATION' else 'PRESENT',
        'candidate': 'PRESENT' if report.get('candidate_sha256') else capture_evidence,
        'durability_receipt': 'PRESENT' if report.get('durability_receipt') else capture_evidence,
        'runner_completion': completion,
        'fixture_result': fixture_result,
        'expected_event': {'PRESENT': 'PRESENT', 'ABSENT_NOT_RECONSTRUCTED': 'MISSING'}.get(
            report.get('expected_event_state'), 'UNKNOWN'),
    }


def execute(args, result):
    require(len(args) == 2, 'USAGE')
    require(runner is not None, 'RUNTIME_DEPENDENCY_MISSING')
    job = _json(read_pinned(*args, JOB_LIMIT, 'JOB').decode('utf-8'))
    call, kwargs = prepare(job, result)
    if call is None:
        result.update(state='DISABLED', reason='ENABLE_REQUIRED')
        return 2
    check_registry(kwargs)
    action = result['action']
    try:
        report = call(**kwargs)
        summary = summarize(report)
        require('state' in summary, 'RUNNER_FAILURE')
        if action == 'inspect':
            summary['readiness'] = inspect_readiness(report)
    except ResearchWriteUncertain:
        return uncertain(result)
    except BlockingIOError:
        if action == 'capture' and capture_failure(kwargs):
            return uncertain(result)
        raise Rejected('STORE_BUSY') from None
    except (ValueError, OSError) as error:
        if action == 'capture' and capture_failure(kwargs):
            return uncertain(result)
        if isinstance(error, FileNotFoundError):
            raise Rejected('STORE_MISSING') from None
        raise Rejected('RUNNER_REJECTED') from None
    except Exception:
        if action != 'inspect':
            return uncertain(result)
        raise Rejected('RUNNER_FAILURE') from None
    result.update(summary)
    if action == 'capture' and summary['state'] == 'INCOMPLETE':
        result['reason'] = 'RECONCILIATION_REQUIRED'
        return 3
    return 0


def uncertain(result):
    result.update(state='UNCERTAIN', reason='RECONCILIATION_REQUIRED')
    return 3


def main():
    result = dict(version=1, action=None, operation_id=None, state='REJECTED',
                  provider_requests=0, reason=None)
    try:
        status = execute(sys.argv[1:], result)
    except Rejected as error:
        result['reason'] = str(error)
        status = 2
    except (ValueError, OverflowError):
        result['reason'] = 'INVALID_JOB'
        status = 2
    except Exception:
        result['reason'] = 'RUNNER_FAILURE'
        status = 2
    print(json.dumps(result, separators=(',', ':'), sort_keys=True))
    return status


if __name__ == '__main__':
    raise SystemExit(main())
