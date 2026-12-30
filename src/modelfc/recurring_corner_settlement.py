"""Plan recurring E0, SP1 and I1 corner settlement from pinned local evidence."""
import argparse
from collections import defaultdict
import os
from pathlib import Path
import sys

from modelfc import pl_auto_settlement as epl
from modelfc import pl_corner_research_runner as runner
from modelfc import pl_observed_settlement as observed
from modelfc import spain_italy_corner_settlement as si
from modelfc.acquisition_storage import encoded, fingerprint, private_store, read_file
from modelfc.history_coverage import timestamp
from modelfc.providers.oddspapi_saved_response import _json

VERSION = 'recurring-corners-v1'
MANIFEST = 'recurring-plan.json'
LIMIT = 65536
EVIDENCE_ERRORS = (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, OSError,
                   RecursionError)


def _inputs(raw):
    value = _json(raw)
    epl.require(type(value) is dict and set(value) == {'version', 'as_of', 'e0', 'fixtures'}
                and value['version'] == VERSION
                and type(value['e0']) is list and type(value['fixtures']) is list)
    e0, fixtures = defaultdict(dict), defaultdict(dict)
    authorities = set()
    for entry in value['e0']:
        plan, authority = epl._validate_plan(entry, staged=False)
        epl.require(type(authority.path) is str and Path(authority.path).is_absolute()
                    and all(type(value) is int for value in (
                        authority.device, authority.inode, authority.owner)))
        authorities.add(authority)
        e0[plan['operation_id']][encoded(plan)] = plan
    epl.require(len(authorities) <= 1, 'MULTIPLE_E0_REGISTRY_AUTHORITIES')
    for entry in value['fixtures']:
        epl.require(type(entry) is dict and set(entry) == {
            'competition', 'fixture_id', 'store_dir', 'forecast_sha256', 'result_sha256',
        })
        code, fid = entry['competition'], entry['fixture_id']
        pins = entry['result_sha256']
        epl.require(code in ('SP1', 'I1') and type(fid) is str and bool(fid.strip())
                    and type(entry['store_dir']) is str and Path(entry['store_dir']).is_absolute()
                    and epl._pin(entry['forecast_sha256'])
                    and type(pins) is list and all(epl._pin(pin) for pin in pins))
        normalized = {**entry, 'result_sha256': sorted(set(pins))}
        fixtures[code, fid][encoded(normalized)] = normalized
    return timestamp(value['as_of']), e0, next(iter(authorities), None), fixtures


def _e0_fixture(inbox, plan, rows, capture, intent, done, identity, cutoff, evidence):
    fid = identity['provider_fixture_id']
    chain = runner._chain(rows, plan['operation_id'], fid)
    for event in chain:
        transition = event['transition']
        epl.require(rows.get(runner._name('event', event['event_sha256'])) == event
                    and transition['operation_id'] == plan['operation_id']
                    and transition['fixture'] == identity
                    and transition['candidate_sha256'] == plan['candidate_sha256']
                    and timestamp(event['recorded_at']) <= cutoff)
    if evidence is None:
        state, event = epl._prepare_fixture(
            inbox, plan['receipts'].get(fid), rows, capture, intent, done, identity, cutoff)
    else:
        state, event = observed.prepare_fixture(
            evidence, plan, rows, capture, intent, done, identity, cutoff)
    if state == 'EXISTING':
        event = chain[-1]
        kind = 'result' if evidence is None else observed.KIND
        epl.require(event['transition']['kind'] == kind
                    and fingerprint(encoded(event['evidence'])) == event['transition']['source_sha256'])
    return dict(fixture_id=fid, state='READY' if state == 'RECORDED' else state,
                result_sha256=event['transition']['source_sha256'] if event else None)


def _e0_operation(inbox, rows, plan, cutoff):
    intent, done, capture = epl._capture_scope(rows, plan)
    epl.require(intent['operation_id'] == plan['operation_id']
                and timestamp(capture['receipt']['payload_durability_observed_at']) <= cutoff)
    fixtures = {f['provider_fixture_id']: f for f in intent['fixtures']}
    epl.require(len(fixtures) == len(intent['fixtures']))
    forecasts = defaultdict(list)
    for forecast in capture['candidate']['computation']['forecasts']:
        identity = forecast['identity']
        forecasts[str(identity['fixture_id'])].append(identity)
    evidence = None
    if plan['purpose'] == observed.PURPOSE:
        evidence = observed.load(plan['state'], plan['refresh_sha256'], intent['request']['options'], cutoff)
    results = []
    for fid, fixture in sorted(fixtures.items()):
        try:
            epl._check_fixture_scope(fixture, plan['selected_day'])
            identity, = forecasts[fid]
            epl.require(identity['competition'] == 'E0'
                        and timestamp(identity['kickoff']) == timestamp(fixture['kickoff_utc'])
                        and all(identity[side]['history_name'] == fixture[side + '_team']
                                for side in ('home', 'away')))
            row = _e0_fixture(inbox, plan, rows, capture, intent, done, fixture, cutoff, evidence)
        except EVIDENCE_ERRORS:
            row = dict(fixture_id=fid, state='HELD_FIXTURE_EVIDENCE', result_sha256=None)
        results.append(row)
    return results


def _e0(inbox, groups, authority, cutoff):
    if authority is None:
        return []
    operations = []
    fixtures = defaultdict(set)
    try:
        with runner._registry(authority.path, authority) as store:
            rows = runner._inventory(store)
            for operation, candidates in sorted(groups.items()):
                intent = rows.get(runner._name('intent', operation))
                for fixture in (intent['fixtures'] if intent is not None else ()):
                    fixtures[fixture['provider_fixture_id']].add(operation)
                result = dict(operation_id=operation, fixtures=[])
                operations.append(result)
                if len(candidates) != 1:
                    result['state'] = 'HELD_PLAN_CONFLICT'
                    continue
                plan, = candidates.values()
                frozen_options = intent['request']['options'] if intent is not None else {}
                if '2026-12-30' in (plan['selected_day'], frozen_options.get('selected_day')):
                    result['state'] = 'EXCLUDED_EXPERIMENT'
                    continue
                try:
                    result['fixtures'] = _e0_operation(inbox, rows, plan, cutoff)
                    result['state'] = 'CHECKED'
                except EVIDENCE_ERRORS:
                    result['state'] = 'HELD_OPERATION_EVIDENCE'
    except EVIDENCE_ERRORS:
        return [dict(operation_id=op, state='HELD_REGISTRY', fixtures=[])
                for op in sorted(groups)]
    for operation in operations:
        for row in operation['fixtures']:
            if len(fixtures[row['fixture_id']]) > 1:
                row.update(state='HELD_FIXTURE_CONFLICT', result_sha256=None)
    return operations


def _si(inbox, groups, cutoff):
    entries = {'SP1': [], 'I1': []}
    holds = {'SP1': {}, 'I1': {}}
    for (code, fid), candidates in sorted(groups.items()):
        if len(candidates) != 1:
            holds[code][fid] = 'HELD_FIXTURE_CONFLICT'
            continue
        entry, = candidates.values()
        pins = entry['result_sha256']
        results = ()
        if len(pins) > 1:
            holds[code][fid] = 'HELD_RESULT_CONFLICT'
        elif pins:
            pin, = pins
            try:
                raw = read_file(inbox.fd, pin + '.json', 8192, owner=os.geteuid(), mode=0o600)
                results = ((raw, pin),)
            except FileNotFoundError:
                holds[code][fid] = 'RESULT_MISSING'
            except EVIDENCE_ERRORS:
                holds[code][fid] = 'RESULT_HELD'
        entries[code].append(si.SettlementInput(fid, Path(entry['store_dir']),
                                                entry['forecast_sha256'], results))
    batches = {}
    for code, inputs in entries.items():
        batch = si.settle(code, inputs, as_of=cutoff, enabled=True)
        for fid, reason in batch.holds:
            if reason == 'CAPTURE_HELD' or fid not in holds[code]:
                holds[code][fid] = reason
        batches[code] = dict(batch=_json(batch.raw), batch_sha256=batch.sha256, holds=holds[code])
    return batches


def run(inbox_dir=None, *, plan_sha256=None, enabled=False):
    """Return canonical report bytes from a private inbox and fixed evidence cutoff."""
    if enabled is not True:
        return encoded(dict(state='DISABLED', provider_requests=0))
    with private_store(inbox_dir) as inbox:
        raw = read_file(inbox.fd, MANIFEST, LIMIT, owner=os.geteuid(), mode=0o600)
        epl.require(epl._pin(plan_sha256) and fingerprint(raw) == plan_sha256, 'PLAN_PIN_MISMATCH')
        cutoff, e0, authority, fixtures = _inputs(raw)
        reports = _si(inbox, fixtures, cutoff)
        reports['E0'] = _e0(inbox, e0, authority, cutoff)
    report = dict(version=VERSION, state='PLANNED', as_of=cutoff.isoformat(),
                  plan_sha256=plan_sha256, provider_requests=0, competitions=reports)
    return encoded(dict(report=report, sha256=fingerprint(encoded(report))))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true', help='enable read-only planning')
    parser.add_argument('--inbox')
    parser.add_argument('--plan-sha256')
    args = parser.parse_args(argv)
    if args.execute and (not args.inbox or not epl._pin(args.plan_sha256)):
        parser.error('--execute requires --inbox and a lowercase SHA-256 --plan-sha256')
    try:
        raw = run(args.inbox, plan_sha256=args.plan_sha256, enabled=args.execute)
    except EVIDENCE_ERRORS:
        sys.stdout.buffer.write(encoded(dict(state='HOLD', provider_requests=0)) + b'\n')
        return 1
    sys.stdout.buffer.write(raw + b'\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
