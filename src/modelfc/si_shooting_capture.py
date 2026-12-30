"""Opt-in offline capture of one private SP1/I1 shooting comparison."""

import argparse
import csv
from datetime import date
import fcntl
import os
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

from modelfc import recent_shooting
from modelfc.acquisition_planner import LEAGUES
from modelfc.acquisition_storage import directory, encoded, fingerprint, private_store, read_file
from modelfc.five_league_readiness import Evidence
from modelfc.history_completeness import MAX_CALENDAR_BYTES
from modelfc.history_coverage import MAX_SOURCE_BYTES
from modelfc.pl_calendar import _time
from modelfc.spain_italy_readiness import CONFIG, calendar, require, text

VERSION = 'si-shooting-capture-v1'
PROVIDER = 'football-data.org'
INPUT_LIMITS = dict(native=MAX_CALENDAR_BYTES, calendar=MAX_CALENDAR_BYTES,
                    mapping=20_000, history=MAX_SOURCE_BYTES)
REJECTIONS = (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError, csv.Error)


def _read_pinned(path, pin, limit):
    parent = directory(path.parent)
    try:
        raw = read_file(parent, path.name, limit)
    finally:
        os.close(parent)
    require(fingerprint(raw) == pin, 'INPUT_PIN_REJECTED')
    return raw


def _request(args):
    require(args.provenance == 'SUPPLIED', 'SUPPLIED_PROVENANCE_REQUIRED')
    kickoff = _time(args.kickoff)
    zone = CONFIG[args.competition]
    require(all(text(value) for value in (args.fixture_id, args.home, args.away))
            and args.home != args.away
            and kickoff.astimezone(ZoneInfo(zone)).date() == args.selected_day,
            'REVIEWED_IDENTITY_REJECTED')
    pins = {name: getattr(args, name + '_sha256') for name in INPUT_LIMITS}
    inputs = {name: _read_pinned(getattr(args, name), pins[name], limit)
              for name, limit in INPUT_LIMITS.items()}
    native_at = _time(args.native_retrieved_at)
    history_at = _time(args.history_retrieved_at)
    history_name = args.history.name
    evidence = Evidence(
        args.competition,
        next(league.tournament_id for league in LEAGUES if league.competition == args.competition),
        args.season_year,
        args.selected_day,
        calendar=inputs['calendar'],
        calendar_sha256=pins['calendar'],
        mapping=inputs['mapping'],
        mapping_sha256=pins['mapping'],
        sources=((history_name, inputs['history'], pins['history'], history_at),),
        provenance=args.provenance,
    )
    fixture = dict(competition=args.competition, provider=PROVIDER, fixture_id=args.fixture_id,
                   home=args.home, away=args.away, kickoff=kickoff.isoformat(), timezone=zone)
    request = dict(
        version=VERSION, provenance=evidence.provenance, season_year=evidence.season_year,
        selected_day=evidence.selected_day.isoformat(), fixture=fixture, pins=pins,
        native_retrieved_at=native_at.isoformat(),
        history_source=dict(filename=history_name, sha256=pins['history'],
                            retrieved_at=history_at.isoformat()),
        quarantine_rayo_athletic=args.quarantine_rayo_athletic,
    )
    return request, evidence, dict(native=inputs['native'], native_sha256=pins['native'],
                                  native_retrieved_at=native_at,
                                  quarantine_rayo_athletic=args.quarantine_rayo_athletic)


def _verified_result(request, key, pair, receipt, completed):
    require(pair is not None and receipt is not None, 'CAPTURE_INCOMPLETE')
    receipt_pin = fingerprint(encoded(receipt))
    require(set(receipt) == {'key', 'sha256', 'observed_at'} and receipt['key'] == key
            and receipt['sha256'] == fingerprint(encoded(pair))
            and pair['version'] == recent_shooting.VERSION
            and pair.get('capture_request_sha256') == fingerprint(encoded(request))
            and pair['provenance'] == request['provenance'], 'PAIR_RECEIPT_REJECTED')
    baseline = pair['baseline']
    frozen = baseline['frozen']
    require(frozen['fixture'] == request['fixture']
            and frozen['cutoff'] == request['selected_day']
            and baseline['forecast_id'] == fingerprint(encoded(frozen))
            and all(baseline[name + '_sha256'] == request['pins'][name]
                    for name in ('calendar', 'mapping', 'native'))
            and baseline['native_retrieved_at'] == request['native_retrieved_at']
            and baseline['history_sources'] == [request['history_source']],
            'PAIR_BINDING_REJECTED')
    require(_time(frozen['frozen_at']) <= _time(receipt['observed_at']) <= completed
            < _time(request['fixture']['kickoff']), 'CAPTURE_CUTOFF_MISSED')
    require(set(pair['forecasts']) == {'goals', 'recent'}, 'PAIR_REJECTED')
    return dict(state='RECORDED', provider_requests=0, receipt=receipt, receipt_sha256=receipt_pin,
                forecasts=pair['forecasts'], provenance=pair['provenance'])


def _capture(args):
    request, evidence, native = _request(args)
    fixture = request['fixture']
    key = fingerprint(encoded([recent_shooting.VERSION, fixture['competition'],
                               fixture['provider'], fixture['fixture_id']]))
    claim_name, pair_name, receipt_name, completion_name, hold_name = (
        f'{prefix}-{key}.json' for prefix in
        ('shotclaim', 'shotpair', 'shotreceipt', 'shotcomplete', 'shothold')
    )
    request_pin = fingerprint(encoded(request))
    claim = dict(request=request, request_sha256=request_pin)
    with private_store(args.store) as ledger:
        fcntl.flock(ledger.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(ledger.get(hold_name) is None, 'CAPTURE_WRITE_UNCERTAIN')
        saved_claim, pair, receipt, completion = (
            ledger.get(name) for name in (claim_name, pair_name, receipt_name, completion_name)
        )
        if saved_claim is not None:
            require(saved_claim == claim, 'CAPTURE_CONFLICT')
            require(completion is not None, 'CAPTURE_INCOMPLETE')
            require(completion['request_sha256'] == request_pin
                    and completion['receipt_sha256'] == fingerprint(encoded(receipt)),
                    'COMPLETION_REJECTED')
            return _verified_result(request, key, pair, receipt, _time(completion['completed_at']))
        require(pair is receipt is completion is None, 'CAPTURE_CONFLICT')

        kickoff = _time(fixture['kickoff'])
        started = recent_shooting.goals._now()
        require(started < kickoff
                and started.astimezone(ZoneInfo(fixture['timezone'])).date() == evidence.selected_day,
                'CAPTURE_CUTOFF_MISSED')
        cal, mapping, rows = calendar(evidence, started)
        require(cal['state'] == mapping['state'] == 'VALID', 'CALENDAR_NOT_ELIGIBLE')
        reviewed = [row for row in rows if row['fixture_id'] == fixture['fixture_id']]
        require(len(reviewed) == 1 and reviewed[0]['status'] == 'SCHEDULED'
                and reviewed[0]['kickoff'] == kickoff
                and all(reviewed[0][side] == fixture[side] for side in ('home', 'away')),
                'REVIEWED_IDENTITY_REJECTED')

        try:
            ledger.put(claim_name, claim)
            captured = recent_shooting.capture(
                args.store, evidence, fixture['fixture_id'], enabled=True, request_pin=request_pin, **native
            )
            completed = recent_shooting.goals._now()
            pair, receipt = ledger.get(pair_name), ledger.get(receipt_name)
            require(pair is not None and started <= _time(pair['baseline']['frozen']['frozen_at']),
                    'CAPTURE_CLOCK_REJECTED')
            result = _verified_result(request, key, pair, receipt, completed)
            require(result == captured, 'CAPTURE_READBACK_REJECTED')
            ledger.put(completion_name, dict(request_sha256=request_pin,
                                             receipt_sha256=result['receipt_sha256'],
                                             completed_at=completed.isoformat()))
        except REJECTIONS:
            # Even a failed fsync can leave a visible completion. Record the hold
            # when storage permits. The caller must retain the failure either way.
            try:
                ledger.put(hold_name, {'request_sha256': request_pin})
            except REJECTIONS:
                pass
            raise ValueError('CAPTURE_WRITE_UNCERTAIN') from None
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enabled', action='store_true')
    parser.add_argument('--store', type=Path)
    parser.add_argument('--competition', choices=sorted(CONFIG))
    parser.add_argument('--season-year', type=int)
    parser.add_argument('--selected-day', type=date.fromisoformat)
    for name in ('fixture-id', 'home', 'away', 'kickoff', 'provenance',
                 'native-retrieved-at', 'history-retrieved-at'):
        parser.add_argument('--' + name)
    for name in INPUT_LIMITS:
        parser.add_argument('--' + name, type=Path)
        parser.add_argument('--' + name + '-sha256')
    parser.add_argument('--quarantine-rayo-athletic', action='store_true')
    args = parser.parse_args(argv)
    if not args.enabled:
        print(encoded(dict(state='DISABLED', provider_requests=0)).decode())
        return 0
    try:
        require(all(value is not None for value in vars(args).values()), 'CAPTURE_INPUTS_REQUIRED')
        print(encoded(_capture(args)).decode())
    except REJECTIONS:
        print(encoded(dict(state='HELD', provider_requests=0)).decode(), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
