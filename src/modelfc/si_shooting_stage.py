"""Stage immutable, per-league shooting results for the private performance reader."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import stat

from modelfc import model_performance, shooting_quality, si_corner_stage
from modelfc.acquisition_storage import encoded, fingerprint, private_store, read_file
from modelfc.history_coverage import timestamp
from modelfc.providers.oddspapi_saved_response import _json


def _check(ok):
    if not ok:
        raise ValueError('SHOOTING_STAGE_REJECTED')


def _validate(raw, league, now):
    summary = shooting_quality._prospective(raw, league, now)
    _check(summary['status'] == 'OPERATOR_PINNED')
    return timestamp(summary['as_of']), {r['fixture_id']: encoded(r) for r in _json(raw)['rows']}


def _read(parent, name, base, now, league):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(fd)
        _check(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700)
        data = read_file(fd, base + '.json', model_performance.LIMIT, owner=os.geteuid(), mode=0o400)
        pin = read_file(fd, base + '.sha256', 64, owner=os.geteuid(), mode=0o400)
        _check(pin == fingerprint(data).encode() and name.endswith('-' + pin.decode()))
        return _validate(data, league, now)
    finally:
        os.close(fd)


def run(source=None, stage=None, league=None, pin=None, *, enabled=False):
    if enabled is not True:
        return dict(state='DISABLED', provider_requests=0)
    _check(league in ('SP1', 'I1'))
    now = datetime.now(timezone.utc)
    path = Path(source)
    with private_store(path.parent) as inbox:
        raw = read_file(inbox.fd, path.name, model_performance.LIMIT, owner=os.geteuid(), mode=0o600)
        _check(fingerprint(raw) == pin)
        cutoff, rows = _validate(raw, league, now)
        origin = os.fstat(inbox.fd)
    base = league.lower() + '-recent-shooting'
    with private_store(stage) as target:
        fd = target.fd
        _check(not os.path.samestat(origin, os.fstat(fd)))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        names = sorted(n for n in os.listdir(fd) if n.startswith(base + '-'))
        previous, prior = {}, None
        for index, name in enumerate(names, 1):
            _check(re.fullmatch(f'{base}-{index:08d}-[0-9a-f]{{64}}', name))
            at, saved = _read(fd, name, base, now, league)
            _check((prior is None or at > prior) and previous.items() <= saved.items())
            previous, prior = saved, at
        if names and names[-1].endswith('-' + pin):
            os.fsync(fd)
            state, name = 'EXISTING', names[-1]
        else:
            _check((prior is None or cutoff > prior) and previous.items() <= rows.items())
            name = f'{base}-{len(names)+1:08d}-{pin}'
            si_corner_stage._publish(fd, name, base, raw, pin)
            _check(_read(fd, name, base, now, league) == (cutoff, rows))
            state = 'STAGED'
    return dict(state=state, competition=league, snapshot=name, sha256=pin,
                paired_fixtures=len(rows), provider_requests=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    for key in ('source', 'stage', 'league', 'pin'):
        parser.add_argument('--' + key)
    args = parser.parse_args()
    try:
        receipt = run(args.source, args.stage, args.league, args.pin, enabled=args.execute)
    except Exception:
        print('{"provider_requests":0,"state":"HOLD"}')
        return 1
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
