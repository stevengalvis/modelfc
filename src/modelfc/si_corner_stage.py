"""Stage an operator-pinned offline SP1 or I1 corner quality snapshot."""
import argparse
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import re
import stat
import tempfile

from modelfc import model_performance, recurring_corner_settlement
from modelfc.acquisition_storage import encoded, fingerprint, private_store, read_file
from modelfc.history_coverage import timestamp
from modelfc.providers.oddspapi_saved_response import _json

LEAGUES = ('SP1', 'I1')
OMITTED = {'CAPTURE_HELD', 'HELD_FIXTURE_CONFLICT'}
UNRESOLVED = {'RESULT_MISSING', 'RESULT_HELD', 'HELD_RESULT_CONFLICT'}
REPORT_LIMIT = 4 * model_performance.LIMIT


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _pin(value):
    return type(value) is str and re.fullmatch('[0-9a-f]{64}', value) is not None


def _report(raw, pin, competition, now):
    _require(_pin(pin) and fingerprint(raw) == pin, 'REPORT_PIN_MISMATCH')
    envelope = _json(raw)
    canonical = encoded(envelope)
    _require(raw in (canonical, canonical + b'\n')
             and type(envelope) is dict and set(envelope) == {'report', 'sha256'},
             'REPORT_ENVELOPE_REJECTED')
    report = envelope['report']
    _require(envelope['sha256'] == fingerprint(encoded(report))
             and type(report) is dict and set(report) == {
                 'version', 'state', 'as_of', 'plan_sha256', 'provider_requests', 'competitions'}
             and report['version'] == recurring_corner_settlement.VERSION
             and report['state'] == 'PLANNED' and _pin(report['plan_sha256'])
             and type(report['provider_requests']) is int and report['provider_requests'] == 0,
             'REPORT_REJECTED')
    cutoff = timestamp(report['as_of'])
    _require(cutoff <= now, 'FUTURE_REPORT')
    sections = report['competitions']
    _require(type(sections) is dict and set(sections) == {*LEAGUES, 'E0'}
             and type(sections['E0']) is list, 'REPORT_COMPETITIONS_REJECTED')
    section = sections[competition]
    _require(type(section) is dict and set(section) == {'batch', 'batch_sha256', 'holds'},
             'BATCH_SECTION_REJECTED')
    batch = section['batch']
    payload = encoded(batch)
    _require(section['batch_sha256'] == fingerprint(payload), 'BATCH_PIN_MISMATCH')
    rows = _rows(payload, batch, competition, cutoff)
    holds = section['holds']
    _require(type(holds) is dict, 'HOLDS_REJECTED')
    for fid, reason in holds.items():
        _require(0 < len(fid) <= 256 and bool(fid.strip()) and type(reason) is str
                 and ((fid not in rows and reason in OMITTED)
                      or (fid in rows and rows[fid]['actual'] is None and reason in UNRESOLVED)),
                 'HOLDS_REJECTED')
    _require(all(fid in holds for fid, row in rows.items() if row['actual'] is None),
             'HOLDS_REJECTED')
    return cutoff, payload, rows


def _rows(payload, batch, competition, cutoff):
    model_performance._si(payload, competition, cutoff)
    rows = {row['id']: row for row in batch['rows']}
    _require(list(rows) == sorted(rows) and all(fid.strip() for fid in rows),
             'ROW_ID_OR_ORDER_REJECTED')
    return rows


def _preserve(previous, proposed):
    for fid, old in previous.items():
        new = proposed.get(fid)
        if old['actual'] is not None:
            _require(new is not None and encoded(new) == encoded(old), 'SETTLED_ROW_CONFLICT')
        else:
            _require(new is not None, 'PENDING_ROW_MISSING')
            fields = ('id', 'kickoff', 'expected', 'probabilities', 'forecast_sha256')
            _require(encoded([old[key] for key in fields]) == encoded([new[key] for key in fields]),
                     'FORECAST_CONFLICT')


def _read_snapshot(parent, name, basename, competition, cutoff):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(fd)
        _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700,
                 'SNAPSHOT_DIRECTORY_REJECTED')
        raw = read_file(fd, basename + '.json', model_performance.LIMIT,
                        owner=os.geteuid(), mode=0o400)
        pin = read_file(fd, basename + '.sha256', 64, owner=os.geteuid(), mode=0o400)
        _require(pin == fingerprint(raw).encode('ascii'), 'SNAPSHOT_PIN_MISMATCH')
        return raw, _rows(raw, _json(raw), competition, cutoff)
    finally:
        os.close(fd)


def _publish(parent, name, basename, payload, pin):
    # Build and sync both files privately before exposing the snapshot directory.
    root = Path(f'/proc/self/fd/{parent}')
    with tempfile.TemporaryDirectory(prefix='.pending-', dir=root) as pending:
        path = Path(pending)
        for suffix, raw in (('.json', payload), ('.sha256', pin.encode('ascii'))):
            with (path / (basename + suffix)).open('xb') as output:
                output.write(raw)
                output.flush()
                os.fchmod(output.fileno(), 0o400)
                os.fsync(output.fileno())
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(path.name, name, src_dir_fd=parent, dst_dir_fd=parent)
    os.fsync(parent)


def run(report_path=None, stage_dir=None, *, report_sha256=None, competition=None, enabled=False):
    """Return a receipt after publishing or verifying an immutable snapshot."""
    if enabled is not True:
        return dict(state='DISABLED', provider_requests=0)
    _require(competition in LEAGUES, 'COMPETITION_REJECTED')
    report_path = Path(report_path)
    with private_store(report_path.parent) as source:
        raw = read_file(source.fd, report_path.name, REPORT_LIMIT, owner=os.geteuid(), mode=0o600)
        cutoff, payload, rows = _report(raw, report_sha256, competition, datetime.now(timezone.utc))
        source_info = os.fstat(source.fd)

    basename = competition.lower() + '-corner-quality'
    pin = fingerprint(payload)
    prefix = competition.lower() + '-'
    stamp = cutoff.isoformat(timespec='microseconds').replace(':', '_')
    name = f'{prefix}{stamp}-{report_sha256}'
    with private_store(stage_dir) as stage:
        info = os.fstat(stage.fd)
        _require((info.st_dev, info.st_ino) != (source_info.st_dev, source_info.st_ino),
                 'STAGE_DIRECTORY_OVERLAP')
        fcntl.flock(stage.fd, fcntl.LOCK_EX)
        entries = sorted(entry for entry in os.listdir(stage.fd) if entry.startswith(prefix))
        latest = None
        for entry in entries:
            match = re.fullmatch(re.escape(prefix)
                                 + r'(\d{4}-\d{2}-\d{2}T\d{2}_\d{2}_\d{2}\.\d{6}\+00_00)-[0-9a-f]{64}',
                                 entry)
            _require(match is not None, 'SNAPSHOT_NAME_REJECTED')
            prior = timestamp(match[1].replace('_', ':'))
            _require(latest is None or latest < prior, 'STAGED_CUTOFF_CONFLICT')
            latest = prior
        _require(latest is None or latest <= cutoff, 'STALE_OR_CONFLICTING_REPORT')
        if name in entries:
            saved, _ = _read_snapshot(stage.fd, name, basename, competition, cutoff)
            _require(saved == payload, 'REPLAY_CONFLICT')
            os.fsync(stage.fd)
            state = 'EXISTING'
        else:
            if latest is not None:
                _require(latest < cutoff, 'STALE_OR_CONFLICTING_REPORT')
                _, previous = _read_snapshot(stage.fd, entries[-1], basename, competition, latest)
                _preserve(previous, rows)
            _publish(stage.fd, name, basename, payload, pin)
            state = 'STAGED'
    return dict(state=state, competition=competition, as_of=cutoff.isoformat(), snapshot=name,
                batch_sha256=pin, report_sha256=report_sha256, provider_requests=0)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--report')
    parser.add_argument('--report-sha256')
    parser.add_argument('--competition', choices=LEAGUES)
    parser.add_argument('--stage-dir')
    args = parser.parse_args(argv)
    if args.execute and not (args.report and args.stage_dir and args.competition and _pin(args.report_sha256)):
        parser.error('--execute requires --report, --report-sha256, --competition and --stage-dir')
    try:
        receipt = run(args.report, args.stage_dir, report_sha256=args.report_sha256,
                      competition=args.competition, enabled=args.execute)
    except recurring_corner_settlement.EVIDENCE_ERRORS:
        print(encoded(dict(state='HOLD', provider_requests=0)).decode('ascii'))
        return 1
    print(encoded(receipt).decode('ascii'))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
