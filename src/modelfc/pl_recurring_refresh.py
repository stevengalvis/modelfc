"""Apply a bounded list of reviewed EPL operations to one saved baseline delivery."""
import argparse
import grp
import json
import os
from pathlib import Path

from modelfc import pl_refresh_settlement as bridge
from modelfc.acquisition_storage import directory, encoded, fingerprint, private_store, read_file
from modelfc.history_coverage import timestamp
from modelfc.providers.oddspapi_saved_response import _json

batch, runner, check = bridge.batch, bridge.runner, bridge.check
VERSION = 'e0-recurring-refresh-v1'


def _plans(control, now):
    check(set(control) == {'version', 'plans', 'expires_at', 'projection_sha256', 'refresh_identity'}
          and control['version'] == VERSION and batch._pin(control['projection_sha256'])
          and now < timestamp(control['expires_at'])
          and type(control['plans']) is list and 1 <= len(control['plans']) <= 32)
    plans = {}
    authority = None
    refresh = None
    stage_path = None
    for entry in control['plans']:
        check(entry['purpose'] == batch.pl_observed_settlement.PURPOSE
              and 'refresh_sha256' not in entry and Path(entry['state']) == bridge.STATE
              and entry['selected_day'] != '2026-12-30' and entry['operation_id'] not in plans)
        check(type(entry['stage_dir']) is str and Path(entry['stage_dir']).is_absolute()
              and (stage_path is None or stage_path == entry['stage_dir']))
        stage_path = entry['stage_dir']
        if refresh is None:
            refresh = bridge._source(dict(control, plan=entry), now)
        plan, auth = batch._validate_plan(dict(entry, refresh_sha256=refresh), staged=True)
        check(authority is None or authority == auth)
        authority = auth
        plans[entry['operation_id']] = plan
    return plans, authority


def _prepare(records, plans, now):
    seen, allowed, pending, states = set(), set(), {}, {}
    for op, plan in sorted(plans.items()):
        intent, done, capture = batch._capture_scope(records, plan)
        ids = {r['provider_fixture_id'] for r in intent['fixtures']}
        check(ids and len(ids) == len(intent['fixtures']) and not ids.intersection(seen))
        seen.update(ids)
        evidence = batch.pl_observed_settlement.load(
            plan['state'], plan['refresh_sha256'], intent['request']['options'], now)
        operation = {}
        for identity in intent['fixtures']:
            batch._check_fixture_scope(identity, plan['selected_day'])
            state, event = batch.pl_observed_settlement.prepare_fixture(
                evidence, plan, records, capture, intent, done, identity, now)
            if state not in ('RECORDED', 'EXISTING'):
                states[op] = 'HELD'
                break
            if event is not None:
                operation[runner._name('event', event['event_sha256'])] = event
        else:
            allowed.update(ids)
            states[op] = 'RECORDED' if operation else 'EXISTING'
            pending.update(operation)
    return allowed, pending, states


def _apply(inbox, store, stage, control, plans, fd, gid):
    now = runner.now()
    old = bridge._current(fd, gid)
    bridge.quality._epl(old, now)
    records = runner._inventory(store)
    dirs = {(s.st_dev, s.st_ino) for s in map(os.fstat, (inbox.fd, store.fd, stage.fd))}
    check(len(dirs) == 3 and not any(
        tuple(r['store_identity']) in dirs for k, r in records.items() if k.startswith('intent-')))
    check(not Path(control['plans'][0]['stage_dir']).resolve().is_relative_to(bridge.STATE.resolve()))
    prior = bridge.quality._project_epl_records(records, now, stable=True)
    allowed, pending, states = _prepare(records, plans, now)
    if fingerprint(old) != control['projection_sha256']:
        check(old == prior and not pending and set(states.values()) == {'EXISTING'})
    if not pending and old == prior:
        return dict(state='HOLD' if 'HELD' in states.values() else 'EXISTING',
                    operations=states, provider_requests=0)
    # An interrupted install may already have appended a subset of these exact events.
    # No unrelated result or forecast may hitch a ride on this authorization.
    a, b = (_json(blob)['data']['rows'] for blob in (old, prior))
    check(len(a) == len(b))
    for left, right in zip(a, b):
        if encoded(left) != encoded(right):
            check(left['id'] in allowed and left['actual'] is None
                  and encoded(dict(left, actual=right['actual'])) == encoded(right))
    if not pending and a == b:
        return dict(state='HOLD' if 'HELD' in states.values() else 'EXISTING',
                    operations=states, provider_requests=0)
    proposed = {**records, **pending}
    check(len(proposed) <= runner.MAX_RECORDS and len(proposed) == len(records) + len(pending))
    new = bridge.quality._project_epl_records(proposed, now, stable=True)
    check(timestamp(_json(old)['data']['generated_at']) <= timestamp(_json(new)['data']['generated_at']))
    pin = fingerprint(new)
    name = runner._name('projection', pin)
    saved = stage.get(name)
    check(saved is None or encoded(saved) == new)
    check(now <= runner.now() < timestamp(control['expires_at']))
    for key, event in pending.items():
        runner._put(store, key, event)
    os.fsync(store.fd)
    stage.put(name, _json(new))
    os.fsync(stage.fd)
    completed = runner.now()
    check(now <= completed < timestamp(control['expires_at']) and encoded(stage.get(name)) == new
          and new == bridge.quality._project_epl_records(runner._inventory(store), completed, stable=True))
    state = bridge._install(fd, old, new, gid)
    return dict(state=state, operations=states, projection_sha256=pin, provider_requests=0)


def run(inbox_dir=None, pin=None, *, enabled=False):
    if enabled is not True:
        return dict(state='DISABLED', provider_requests=0)
    with private_store(inbox_dir) as inbox:
        raw = read_file(inbox.fd, 'recurring.json', batch.RESULT_LIMIT, owner=os.geteuid(), mode=0o600)
        check(fingerprint(raw) == pin)
        control = _json(raw)
        plans, authority = _plans(control, runner.now())
        gid = grp.getgrnam('modelfc-runtime').gr_gid
        with runner._registry(authority.path, authority) as store:
            anchor = directory(bridge.OUTPUT.parent)
            try:
                fd = os.open('.', os.O_RDONLY | os.O_DIRECTORY, dir_fd=anchor)
            finally:
                os.close(anchor)
            try:
                with private_store(control['plans'][0]['stage_dir']) as stage:
                    return _apply(inbox, store, stage, control, plans, fd, gid)
            finally:
                os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--inbox')
    parser.add_argument('--control-sha256')
    args = parser.parse_args()
    try:
        check(not args.execute or os.geteuid() == 0)
        result = run(args.inbox, args.control_sha256, enabled=args.execute)
    except Exception:
        print('{"state":"HOLD","provider_requests":0}')
        return 1
    print(json.dumps(result, sort_keys=True))
    return int('HELD' in result.get('operations', {}).values())


if __name__ == '__main__':
    raise SystemExit(main())
