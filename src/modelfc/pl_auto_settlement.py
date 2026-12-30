"""Opt-in offline settlement of frozen private EPL corner forecasts."""
import argparse
import json
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from modelfc import model_performance, pl_corner_research_runner as runner, pl_observed_settlement
from modelfc.acquisition_storage import encoded, fingerprint, private_store, read_file
from modelfc.history_coverage import timestamp
from modelfc.pl_product_source import _result_source
from modelfc.providers.oddspapi_saved_response import _json

PURPOSE = 'PRIVATE_E0_CORNER_SETTLEMENT_V1'
RESULT_LIMIT = 65536
LONDON = ZoneInfo('Europe/London')
STATUS_CONFLICTS = {'RESCHEDULED', 'POSTPONED', 'CANCELED', 'HELD_STATUS_CONFLICT'}


def require(ok, reason='INVALID_SETTLEMENT_PLAN'):
    runner.require(ok, reason)


def _pin(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value)


def _plan(raw, pin):
    require(fingerprint(raw) == pin, 'SETTLEMENT_PLAN_PIN_MISMATCH')
    return _validate_plan(_json(raw), staged=True)


def _validate_plan(plan, *, staged):
    require(type(plan) is dict)
    common = {
        'purpose', 'registry', 'operation_id', 'candidate_sha256',
        'durability_sha256', 'selected_day', 'next_day',
    }
    if staged:
        common.add('stage_dir')
    observed = plan.get('purpose') == pl_observed_settlement.PURPOSE
    require(set(plan) == common | (
        {'state', 'refresh_sha256', 'previous'} if observed else {'receipts'}))
    require(plan['purpose'] in (PURPOSE, pl_observed_settlement.PURPOSE)
            and type(plan['next_day']) is bool
            and isinstance(plan['operation_id'], str)
            and re.fullmatch('[A-Za-z0-9_-]{1,80}', plan['operation_id'])
            and _pin(plan['candidate_sha256']) and _pin(plan['durability_sha256']))
    authority = plan['registry']
    require(type(authority) is dict and set(authority) == {'path', 'device', 'inode', 'owner'})
    if observed:
        previous = plan['previous']
        require(type(previous) is dict and len(previous) <= runner.MAX_FIXTURES
                and all(re.fullmatch('[1-9][0-9]{0,18}', fid) and _pin(pin)
                        for fid, pin in previous.items())
                and _pin(plan['refresh_sha256'])
                and isinstance(plan['state'], str) and Path(plan['state']).is_absolute())
        return plan, runner.RegistryAuthority(**authority)
    receipts = plan['receipts']
    require(type(receipts) is dict and len(receipts) <= runner.MAX_FIXTURES)
    for fid, receipt in receipts.items():
        require(re.fullmatch('[1-9][0-9]{0,18}', fid) and type(receipt) is dict
                and set(receipt) == {'receipt_sha256', 'source_sha256', 'previous'}
                and _pin(receipt['receipt_sha256']) and _pin(receipt['source_sha256'])
                and (receipt['previous'] is None or _pin(receipt['previous'])))
    return plan, runner.RegistryAuthority(**authority)


def _prepare_fixture(inbox, entry, rows, capture, intent, done, identity, observed):
    operation = intent['operation_id']
    fid = identity['provider_fixture_id']
    chain = runner._chain(rows, operation, fid)
    if any(event['state'] in STATUS_CONFLICTS for event in chain):
        return 'HELD_STATUS_CONFLICT', None
    if entry is None:
        return 'HELD_MISSING_RECEIPT', None
    pin = entry['receipt_sha256']
    try:
        raw = read_file(inbox.fd, fid + '.json', RESULT_LIMIT, owner=os.geteuid(), mode=0o600)
        receipt = _result_source(raw, pin, identity, observed)
    except FileNotFoundError:
        return 'HELD_MISSING_RECEIPT', None
    except (ValueError, TypeError, KeyError, RecursionError):
        return 'HELD_INVALID_RECEIPT', None
    if receipt['source_sha256'] != entry['source_sha256']:
        return 'HELD_SOURCE_PIN_MISMATCH', None
    if receipt['home_corners'] is None:
        return 'HELD_MISSING_CORNERS', None
    tip = chain[-1] if chain else None
    if tip and tip['state'] == 'FINAL' and tip['transition']['source_sha256'] == pin:
        return 'EXISTING', None
    if any(event['state'] != 'PENDING' for event in chain):
        return 'HELD_RESULT_CONFLICT', None
    previous = tip['event_sha256'] if tip else None
    if previous != entry['previous']:
        return 'HELD_CHAIN_TIP_CONFLICT', None
    if tip and timestamp(receipt['retrieved_at']) < timestamp(tip['evidence']['retrieved_at']):
        return 'HELD_STALE_RECEIPT', None
    # A later receipt may supply missing counts, but corrections require review.
    for event in chain:
        if event['transition']['kind'] == 'calendar':
            continue
        prior = event['evidence']
        if timestamp(prior['completed_at']) != timestamp(receipt['completed_at']):
            return 'HELD_RESULT_CONFLICT', None
        for field in ('home_goals', 'away_goals'):
            if prior[field] is not None and receipt[field] is not None and prior[field] != receipt[field]:
                return 'HELD_RESULT_CONFLICT', None
    reason = 'Independently verified regulation-final corner receipt' if tip else None
    transition = dict(operation_id=operation, fixture=identity, candidate_sha256=done['candidate_sha256'],
                      kind='result', source_sha256=pin, previous=previous, reason=reason)
    event = runner._prepare_evidence(
        rows, capture, intent, done, identity, raw=raw, source_sha256=pin, kind='result',
        reviewed_transition_sha256=fingerprint(encoded(transition)), previous=previous, reason=reason,
        calendar_options=None, observed=observed)
    require(event['state'] == 'FINAL')
    return 'RECORDED', event


def _capture_scope(rows, plan):
    operation = plan['operation_id']
    intent = rows.get(runner._name('intent', operation))
    done = rows.get(runner._name('done', operation))
    require(intent is not None and done is not None, 'SETTLEMENT_CAPTURE_INCOMPLETE')
    result = runner._capture_result(intent, done)
    require(result['state'] == 'PAYLOAD_DURABLE_PRE_KICKOFF', 'SETTLEMENT_CAPTURE_EXCLUDED')
    require(done['candidate_sha256'] == plan['candidate_sha256']
            and fingerprint(encoded(result['receipt'])) == plan['durability_sha256'],
            'SETTLEMENT_CAPTURE_PIN_MISMATCH')
    options = intent['request']['options']
    day = plan['selected_day']
    require(day == options['selected_day'] and day != '2026-12-30'
            and options.get('next_day', False) is plan['next_day'], 'SETTLEMENT_CUTOFF_MISMATCH')
    fixtures = intent['fixtures']
    require(0 < len(fixtures) <= runner.MAX_FIXTURES)
    csv_plan = plan['purpose'] == pl_observed_settlement.PURPOSE
    entries = plan['previous'] if csv_plan else plan['receipts']
    require(set(entries) <= {fixture['provider_fixture_id'] for fixture in fixtures},
            'SETTLEMENT_UNKNOWN_FIXTURE')
    return intent, done, result


def _check_fixture_scope(identity, day):
    require(identity['competition'] == 'E0' and identity['provider'] == 'football-data.org'
            and timestamp(identity['kickoff_utc']).astimezone(LONDON).date().isoformat() == day,
            'SETTLEMENT_FIXTURE_SCOPE_MISMATCH')


def _settle(inbox, store, stage, plan, *, require_complete=False):
    rows = runner._inventory(store)
    intent, done, result = _capture_scope(rows, plan)
    csv_plan = plan['purpose'] == pl_observed_settlement.PURPOSE
    entries = plan['previous'] if csv_plan else plan['receipts']
    directories = {(info.st_dev, info.st_ino)
                   for info in (os.fstat(inbox.fd), os.fstat(store.fd), os.fstat(stage.fd))}
    require(len(directories) == 3 and not any(
        tuple(row['store_identity']) in directories for name, row in rows.items()
        if name.startswith('intent-')), 'SETTLEMENT_DIRECTORY_OVERLAP')

    observed = runner.now()
    if csv_plan:
        require(not Path(plan['stage_dir']).resolve().is_relative_to(Path(plan['state']).resolve()),
                'SETTLEMENT_DIRECTORY_OVERLAP')
        evidence = pl_observed_settlement.load(
            plan['state'], plan['refresh_sha256'], intent['request']['options'], observed)
    pending = {}
    counts = {}
    for identity in intent['fixtures']:
        _check_fixture_scope(identity, plan['selected_day'])
        if csv_plan:
            state, event = pl_observed_settlement.prepare_fixture(
                evidence, plan, rows, result, intent, done, identity, observed)
        else:
            state, event = _prepare_fixture(
                inbox, entries.get(identity['provider_fixture_id']), rows, result, intent, done,
                identity, observed)
        counts[state] = counts.get(state, 0) + 1
        if event is not None:
            pending[runner._name('event', event['event_sha256'])] = event

    if require_complete:
        require(set(counts) <= {"RECORDED", "EXISTING"}, "INCOMPLETE_REFRESH_SETTLEMENT")
    proposed = {**rows, **pending}
    require(len(proposed) <= runner.MAX_RECORDS, 'RESEARCH_REGISTRY_CAPACITY')
    projection = model_performance._project_epl_records(proposed, observed, stable=True)
    pin = fingerprint(projection)
    name = runner._name('projection', pin)
    record = _json(projection)
    existing = stage.get(name)
    require(existing is None or existing == record, 'SETTLEMENT_STAGE_CONFLICT')
    for key, event in pending.items():
        runner._put(store, key, event)
    # A previous attempt may have linked an event before its directory sync failed.
    os.fsync(store.fd)
    stage.put(name, record)
    os.fsync(stage.fd)
    return dict(state='STAGED', counts=counts, projection=name, projection_sha256=pin, provider_requests=0)


def run(inbox_dir, *, plan_sha256=None, enabled=False):
    """Use one pinned plan and saved evidence in an owner-only inbox."""
    if enabled is not True:
        return dict(state='DISABLED', provider_requests=0)
    with private_store(inbox_dir) as inbox:
        raw = read_file(inbox.fd, 'plan.json', RESULT_LIMIT, owner=os.geteuid(), mode=0o600)
        plan, authority = _plan(raw, plan_sha256)
        with runner._registry(authority.path, authority) as store, private_store(plan['stage_dir']) as stage:
            return _settle(inbox, store, stage, plan)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inbox')
    parser.add_argument('--plan-sha256')
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args(argv)
    if args.execute and (not args.inbox or not _pin(args.plan_sha256)):
        parser.error('--execute requires --inbox and a lowercase SHA-256 --plan-sha256')
    try:
        result = run(args.inbox, plan_sha256=args.plan_sha256, enabled=args.execute)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        print(json.dumps(dict(state='HOLD', provider_requests=0)))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
