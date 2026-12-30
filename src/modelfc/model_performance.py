"""Read-only, aggregate model quality. No raw offers, tokens, names or file paths."""
from datetime import datetime, timezone
import math
import os
import re
from pathlib import Path

from modelfc import research_performance as performance, shooting_quality
from modelfc.acquisition_storage import directory, encoded, fingerprint, read_file
from modelfc.history_coverage import timestamp
from modelfc.providers.oddspapi_saved_response import _json

LIMIT = 1024 * 1024
VERSION = 'epl-corner-quality-v1'
SI_VERSION = 'si-corners-v1'


def require(ok):
    if not ok:
        raise ValueError('INVALID_PERFORMANCE_EVIDENCE')


def project_epl(registry, authority):
    """Trusted operator only. Return bytes for independent review outside the MCP."""
    from modelfc import pl_corner_research_runner as runner
    with runner._registry(registry, authority) as store:
        return _project_epl_records(runner._inventory(store), datetime.now(timezone.utc))


def _project_epl_records(records, now, *, stable=False):
    from modelfc import pl_corner_research_runner as runner, pl_observed_settlement
    from modelfc.pl_product_source import _result_source

    latest = None
    rows = []
    consumed = set()
    for key, intent in records.items():
        if not key.startswith('intent-'):
            continue
        op = intent['operation_id']
        done_key = runner._name('done', op)
        require(key == runner._name('intent', op) and done_key in records)
        consumed.update((key, done_key))
        require(intent['request_sha256'] == fingerprint(encoded(intent['request'])))
        next_day = intent['request']['options'].get('next_day', False)
        require(type(next_day) is bool)
        done = records[done_key]
        result = runner._capture_result(intent, done)
        require(result['state'] == 'PAYLOAD_DURABLE_PRE_KICKOFF')
        candidate = result['candidate']
        durable = timestamp(result['receipt']['payload_durability_observed_at'])
        require(durable <= now)
        latest = max(latest or durable, durable)
        forecasts = candidate['computation']['forecasts']
        require(len(forecasts) == len(intent['fixtures']))
        for forecast in forecasts:
            require(forecast.get('date_contract') == 'next-day-prior-observation-day-v1'
                    if next_day else 'date_contract' not in forecast)
            identity = forecast['identity']
            fid = str(identity['fixture_id'])
            fixture, = [f for f in intent['fixtures'] if f['provider_fixture_id'] == fid]
            require(fixture['competition'] == identity['competition'] == 'E0'
                    and timestamp(fixture['kickoff_utc']) == timestamp(identity['kickoff'])
                    and all(fixture[s+'_team'] == identity[s]['history_name'] for s in ('home','away')))
            events = runner._chain(records, op, fid)
            for event in events:
                name = runner._name('event', event['event_sha256'])
                require(records.get(name) == event and name not in consumed)
                consumed.add(name)
                recorded = timestamp(event['recorded_at'])
                latest = max(latest, recorded)
                t = event['transition']
                require(t['fixture'] == fixture and t['operation_id'] == op
                        and t['candidate_sha256'] == done['candidate_sha256']
                        and timestamp(event['recorded_at']) <= now)
            actual = None
            if events and events[-1]['state'] in ('FINAL', pl_observed_settlement.FINAL):
                tip = events[-1]
                kind = tip['transition']['kind']
                raw = encoded(tip['evidence'])
                pin = tip['transition']['source_sha256']
                recorded = timestamp(tip['recorded_at'])
                require(not any(
                    e['state'] in ('RESCHEDULED','POSTPONED','CANCELED','HELD_STATUS_CONFLICT') for e in events))
                if tip['state'] == pl_observed_settlement.FINAL:
                    require(kind == pl_observed_settlement.KIND
                            and all(event['state'] == 'PENDING' for event in events[:-1]))
                    evidence = pl_observed_settlement.validate(
                        raw, pin, fixture, intent['request']['options'], result['receipt'], recorded)
                else:
                    require(kind == 'result')
                    evidence = _result_source(raw, pin, fixture, recorded)
                actual = [evidence[s+'_corners'] for s in ('home','away')]
                require(all(type(n) is int for n in actual))
            pairs = [p for p in candidate['paired_probabilities'] if str(p['fixture_id']) == fid]
            probs = []
            for side in ('home', 'away'):
                for line in (3.5,4.5,5.5,6.5):
                    p, = [p for p in pairs if p['venue'] == side and p['line'] == line]
                    probs.append(p['model_over'])
            require(len(pairs) == 8)
            rows.append(dict(id=fid, kickoff=fixture['kickoff_utc'], actual=actual,
                             expected=[forecast['prediction'][s]['expected_corners'] for s in ('home','away')],
                             probabilities=probs, next_day=next_day))
    require(consumed == set(records))
    generated = latest if stable and latest is not None else now
    data = dict(version=VERSION, generated_at=generated.isoformat(), rows=sorted(rows, key=lambda r: r['id']))
    raw = encoded(dict(data=data, sha256=fingerprint(encoded(data))))
    _epl(raw, now)
    return raw


def _epl(raw, now):
    envelope = _json(raw)
    data = envelope['data']
    require(len(raw) <= LIMIT and encoded(envelope) == raw and set(envelope) == {'data','sha256'}
            and fingerprint(encoded(data)) == envelope['sha256']
            and set(data) == {'version','generated_at','rows'} and data['version'] == VERSION
            and timestamp(data['generated_at']) <= now and type(data['rows']) is list)
    rows = []
    seen = set()
    for item in data['rows']:
        require(set(item) == {'id','kickoff','actual','expected','probabilities','next_day'}
                and re.fullmatch('[1-9][0-9]{0,18}', item['id']) and item['id'] not in seen
                and type(item['next_day']) is bool)
        seen.add(item['id'])
        kickoff = timestamp(item['kickoff'])
        actual, expected, probs = (item[k] for k in ('actual','expected','probabilities'))
        require(type(expected) is list and len(expected) == 2 and type(probs) is list and len(probs) == 8
                and all(type(x) in (float,int) and math.isfinite(x) and 0 <= x <= 1000 for x in expected)
                and all(type(p) in (float,int) and 0 <= p <= 1 for p in probs))
        settled = actual is not None
        if settled:
            require(type(actual) is list and len(actual) == 2 and kickoff < timestamp(data['generated_at'])
                    and all(type(x) is int and 0 <= x <= 1000 for x in actual))
        targets = [dict(decisive_probability=p, result=None if not settled else
                        'WIN' if actual[i//4] > 3.5+i%4 else 'LOSS') for i,p in enumerate(probs)]
        rows.append(dict(selected_for_metrics=True, next_day=item['next_day'],
                         status='SETTLED' if settled else 'UPCOMING' if kickoff > now else 'UNRESOLVED',
                         expected_home_corners=expected[0], expected_away_corners=expected[1],
                         probabilities=targets, result=dict(home_corners=actual[0], away_corners=actual[1]) if settled else None))
    groups = []
    for flag in (False, True):
        subset = [r for r in rows if r['next_day'] is flag]
        if subset:
            groups.append(dict(performance._summary(subset,'CORNER'), competition='E0',
                               cutoff='NEXT_DAY' if flag else 'SAME_DAY',
                               probability_unit='team-over-at-four-half-lines', evidence='OPERATOR_PROJECTION',
                               evidence_at=timestamp(data['generated_at']).isoformat()))
    return groups


def _projection():
    fd = directory('/etc/modelfc')
    try:
        return read_file(fd, 'epl-model-quality.json', LIMIT, owner=0, mode=0o440)
    finally:
        os.close(fd)


def _si_projection(competition):
    return _pinned(competition, '-corner-quality')


def _shooting_projection(competition):
    return _pinned(competition, '-recent-shooting')


def _pinned(competition, kind):
    """Read independently installed root-owned projection and its operator pin."""
    require(competition in ('SP1', 'I1'))
    fd = directory('/etc/modelfc')
    try:
        name = competition.lower() + kind
        files = []
        for suffix, limit in (('.json', LIMIT), ('.sha256', 64)):
            try:
                files.append(read_file(fd, name + suffix, limit, owner=0, mode=0o440))
            except FileNotFoundError:
                files.append(None)
        raw, pin = files
        if raw is None and pin is None:
            raise FileNotFoundError
        require(raw is not None and pin is not None
                and re.fullmatch(b'[0-9a-f]{64}', pin) is not None
                and fingerprint(raw).encode('ascii') == pin)
        return raw
    finally:
        os.close(fd)


def _si(raw, competition, now):
    """Validate a canonical, already pinned projection before returning aggregates."""
    require(competition in ('SP1', 'I1') and len(raw) <= LIMIT)
    data = _json(raw)
    require(type(data) is dict and encoded(data) == raw
            and set(data) == {'version', 'competition', 'rows'}
            and data['version'] == SI_VERSION and data['competition'] == competition
            and type(data['rows']) is list)
    rows = []
    seen = set()
    for item in data['rows']:
        require(type(item) is dict and set(item) == {
            'id', 'kickoff', 'expected', 'probabilities', 'actual', 'forecast_sha256', 'result_sha256'})
        fid = item['id']
        require(type(fid) is str and 0 < len(fid) <= 256 and fid not in seen)
        seen.add(fid)
        kickoff_text = item['kickoff']
        require(type(kickoff_text) is str and re.fullmatch(
            r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)', kickoff_text))
        kickoff = timestamp(kickoff_text)
        actual, expected, probs = (item[k] for k in ('actual', 'expected', 'probabilities'))
        require(type(expected) is list and len(expected) == 2
                and all(type(x) in (float, int) and 0 <= x <= 1000 for x in expected)
                and type(probs) is list and len(probs) == 8
                and all(type(p) in (float, int) and 0 <= p <= 1 for p in probs)
                and type(item['forecast_sha256']) is str
                and re.fullmatch('[0-9a-f]{64}', item['forecast_sha256']))
        require(all(probs[base+i] >= probs[base+i+1] for base in (0, 4) for i in range(3)))
        settled = actual is not None
        if settled:
            require(type(actual) is list and len(actual) == 2 and kickoff < now
                    and all(type(x) is int and 0 <= x <= 1000 for x in actual)
                    and type(item['result_sha256']) is str
                    and re.fullmatch('[0-9a-f]{64}', item['result_sha256']))
        else:
            require(item['result_sha256'] is None)
        targets = [dict(decisive_probability=p, result=None if not settled else
                        'WIN' if actual[i//4] > 3.5+i%4 else 'LOSS') for i, p in enumerate(probs)]
        rows.append(dict(selected_for_metrics=True,
                         status='SETTLED' if settled else 'UPCOMING' if kickoff > now else 'UNRESOLVED',
                         expected_home_corners=expected[0], expected_away_corners=expected[1],
                         probabilities=targets, result=dict(home_corners=actual[0], away_corners=actual[1])
                         if settled else None))
    if not rows:
        return []
    return [dict(performance._summary(rows, 'CORNER'), competition=competition,
                 cutoff='OPERATOR_PINNED', probability_unit='team-over-at-four-half-lines',
                 evidence='OPERATOR_PROJECTION')]


def read(state):
    now = datetime.now(timezone.utc)
    groups = []
    missing = []
    for market in ('CORNER', 'BTTS'):
        try:
            report = performance.read(state, competition='E1', market=market, as_of=now)
            require(all(r['competition'] == 'E1' for r in report['forecasts']))
            summary, = report['markets']
            if summary['unique_fixtures']:
                groups.append(dict(summary, competition='E1', evidence='VALIDATED_LEDGER',
                                   cutoff='EARLIEST_SAVED_PER_FIXTURE'))
            else:
                missing.append(['E1',market,'NO_EVIDENCE'])
        except Exception:
            missing.append(['E1',market,'READ_FAILED'])
    try:
        if Path(state) != Path('/var/lib/modelfc/state'):
            raise FileNotFoundError
        epl = _epl(_projection(), now)
        groups.extend(epl)
        if not epl:
            missing.append(['E0','CORNER','NO_EVIDENCE'])
    except FileNotFoundError:
        missing.append(['E0','CORNER','NOT_PROJECTED'])
    except Exception:
        missing.append(['E0','CORNER','READ_FAILED'])
    for competition in ('SP1', 'I1'):
        try:
            if Path(state) != Path('/var/lib/modelfc/state'):
                raise FileNotFoundError
            projected = _si(_si_projection(competition), competition, now)
            groups.extend(projected)
            if not projected:
                missing.append([competition, 'CORNER', 'NO_EVIDENCE'])
        except FileNotFoundError:
            missing.append([competition, 'CORNER', 'NOT_PROJECTED'])
        except Exception:
            missing.append([competition, 'CORNER', 'READ_FAILED'])
    reader = _shooting_projection if Path(state) == Path('/var/lib/modelfc/state') else None
    return dict(recent_shooting=shooting_quality.report(reader, now),
                as_of=now.isoformat(), groups=groups, unavailable=missing,
                scope='E1 corners and BTTS, E0, SP1 and I1 private corners. Separate SP1/I1 shooting comparison.',
                interpretation='Main groups use frozen forecasts only. Correlated lines are not independent matches. No return or profit estimate.')
