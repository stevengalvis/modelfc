"""Consume one authorized E0 capture after an existing refresh, entirely offline."""
import argparse
from datetime import timedelta
import grp
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from modelfc import model_performance as quality, pl_auto_settlement as batch
from modelfc import pl_corner_research_runner as runner, pl_refresh_evidence
from modelfc.acquisition_storage import directory, encoded, fingerprint, private_store, read_file
from modelfc.history_coverage import timestamp
from modelfc.providers.oddspapi_saved_response import _json

OUTPUT = Path('/etc/modelfc/epl-model-quality.json')
STATE = Path('/var/lib/modelfc/history/data/corner-refresh')


def check(ok):
    if not ok:
        raise ValueError('E0_REFRESH_SETTLEMENT_REJECTED')


def _source(control, now):
    # Bind the current scheduled delivery, never last_success or a skipped invocation.
    state = Path(control['plan']['state'])
    check(state == STATE)
    fd = os.open(state, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        info = os.fstat(fd)
        check([info.st_dev, info.st_ino, info.st_uid] == control['refresh_identity']
              and not info.st_mode & 0o022)
        report = _json(read_file(fd, 'status.json', quality.LIMIT, owner=info.st_uid, mode=0o600))
    finally:
        os.close(fd)
    invocation, = [x for x in report['invocation'] if x['league'] == 'E0']
    row, = [x for x in report['results'] if x['league'] == 'E0']
    check(invocation['status'] == 'VALIDATED_SOURCE_RESPONSE'
          and row['status'] in ('updated', 'unchanged') and row['stale'] is False
          and 'settlement_eligibility' not in row and row['corrected'] == 0
          and row['result_evidence']['status'] == 'RETAINED')
    pin = row['result_evidence']['sha256']
    meta, _ = pl_refresh_evidence.load(state, pin, as_of=now)
    check(meta['file_sha256'] == row['file_sha256'] and meta['url'] == row['source']
          and now - timedelta(hours=1) <= timestamp(meta['retrieved_at_utc'])
          <= timestamp(row['checked_at']) <= timestamp(report['checked_at']) <= now)
    return pin


def _current(fd, gid):
    info = os.stat(OUTPUT.name, dir_fd=fd, follow_symlinks=False)
    check(info.st_gid == gid and stat.S_ISREG(info.st_mode))
    return read_file(fd, OUTPUT.name, quality.LIMIT, owner=os.geteuid(), mode=0o440)


def _install(fd, old, new, gid):
    # Only extend the current cohort. Never replace forecasts or settled values.
    before, after = [_json(raw)['data'] for raw in (old, new)]
    check(timestamp(before['generated_at']) <= timestamp(after['generated_at']))
    check(len(before['rows']) == len(after['rows']))
    for a, b in zip(before['rows'], after['rows']):
        check(a == b or (a['actual'] is None and dict(a, actual=b['actual']) == b))
    if old == new:
        return 'EXISTING'
    with NamedTemporaryFile(dir=OUTPUT.parent, delete=False) as out:
        name = Path(out.name)
        try:
            out.write(new)
            out.flush()
            os.fchown(out.fileno(), os.geteuid(), gid)
            os.fchmod(out.fileno(), 0o440)
            os.fsync(out.fileno())
            check(_current(fd, gid) == old)
            os.replace(name.name, OUTPUT.name, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            name.unlink(missing_ok=True)
    check(_current(fd, gid) == new)
    return 'INSTALLED'


def run(inbox_dir, pin, *, enabled=False):
    if enabled is not True:
        return dict(state='DISABLED', provider_requests=0)
    with private_store(inbox_dir) as inbox:
        raw = read_file(inbox.fd, 'control.json', batch.RESULT_LIMIT, owner=os.geteuid(), mode=0o600)
        check(fingerprint(raw) == pin)
        control = _json(raw)
        now = runner.now()
        check(set(control) == {'plan', 'refresh_identity', 'expires_at', 'projection_sha256'}
              and now < timestamp(control['expires_at'])
              and 'refresh_sha256' not in control['plan']
              and control['plan']['purpose'] == batch.pl_observed_settlement.PURPOSE
              and control['plan']['selected_day'] != '2026-12-30')
        material = encoded(dict(control['plan'], refresh_sha256=_source(control, now)))
        plan, authority = batch._plan(material, fingerprint(material))
        gid = grp.getgrnam('modelfc-runtime').gr_gid
        with runner._registry(authority.path, authority) as store, private_store(plan['stage_dir']) as stage:
            anchor = directory(OUTPUT.parent)
            try:
                fd = os.open('.', os.O_RDONLY | os.O_DIRECTORY, dir_fd=anchor)
            finally:
                os.close(anchor)
            try:
                old = _current(fd, gid)
                quality._epl(old, now)
                prior = quality._project_epl_records(runner._inventory(store), now, stable=True)
                if fingerprint(old) != control['projection_sha256']:
                    # Only an already published replay may have moved the authorized pin.
                    check(old == prior)
                    records = runner._inventory(store)
                    intent = records[runner._name('intent', plan['operation_id'])]
                    for fixture in intent['fixtures']:
                        chain = runner._chain(records, plan['operation_id'], fixture['provider_fixture_id'])
                        check(chain and chain[-1]['state'] == batch.pl_observed_settlement.FINAL
                              and chain[-1]['evidence']['refresh_sha256'] == plan['refresh_sha256'])
                result = batch._settle(inbox, store, stage, plan, require_complete=True)
                new = encoded(stage.get(result['projection']))
                check(fingerprint(new) == result['projection_sha256'])
                quality._epl(new, runner.now())
                result['state'] = _install(fd, old, new, gid)
                return result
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
        print(json.dumps(dict(state='HOLD', provider_requests=0)))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
