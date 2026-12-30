"""One private E0 tournament observation after durable forecasts. No production writes
except the shared budget. Never qualifies a model, publishes, retries or schedules.
"""
import argparse
import base64
from datetime import date, timedelta
import json
from pathlib import Path

from modelfc import guarded_acquisition as guard, pl_corner_research_capture as capture
from modelfc import pl_corner_odds as odds
from modelfc.acquisition_storage import AcquisitionRejected, encoded, fingerprint, private_store, shared_runner
from modelfc.corner_prospective import _RequestBudgetGuard, _load
from modelfc.corner_prospective_budget import validate_calendar_control
from modelfc.five_league_readiness import SavedQuotes
from modelfc.oddspapi_research_metadata import filter_metadata, MAX_SOURCE_BYTES
from modelfc.pl_operator_once import LONDON, KIND_MAX_BYTES, _PreparationClient
from modelfc.providers.oddspapi_saved_response import _json
from modelfc.providers.oddspapi_tournaments import OddsPapiTournamentClient, TOURNAMENT_KIND, MAX_RESPONSE_BYTES
from modelfc.shared_odds import snapshot_from_bytes


DICTIONARY = 'PRIVATE_E0_DICTIONARY'
WITH_DICTIONARY = 'PRIVATE_E0_FANDUEL_WITH_DICTIONARY'
PREMATCH = 'PRIVATE_E0_PREMATCH_REVIEW'
CHUNK = 8 * 1024 * 1024


class _DictionaryClient(_PreparationClient):
    # Reuse the fixed endpoint, timeout, no-redirect opener and error boundary.
    _limits = {'MARKET_METADATA': MAX_SOURCE_BYTES}


class _Rejected(AcquisitionRejected):
    """Only constant operator-visible reasons, never arbitrary exception text."""


def require(ok, reason):
    if not ok:
        raise _Rejected(reason)


def _read_plan(path, pin):
    raw = guard._local_bytes(path, 16384, private=True)
    require(fingerprint(raw) == pin, 'PLAN_CHANGED')
    plan = _json(raw)
    require(type(plan) is dict and set(plan) - {'bookmaker', 'window'} == {'version', 'purpose', 'selected_day', 'state_dir', 'private_dir',
                          'capture_dir', 'issued_at', 'expires_at', 'quota_observed_at',
                          'quota_remaining', 'quota_floor', 'max_requests', 'candidate_sha256',
                          'receipt_sha256', 'discovery_sha256', 'metadata_sha256',
                          'metadata_day', 'bindings', 'reviewed_aliases'}, 'PLAN_SCHEMA')
    require(type(plan['version']) is int and plan['version'] in (1, 2)
            and plan['purpose'] in ('PRIVATE_E0_FANDUEL_CORNERS', DICTIONARY, WITH_DICTIONARY, PREMATCH)
            and all(type(plan[k]) is int and plan[k] > 0
                    for k in ('max_requests', 'quota_floor'))
            and plan['max_requests'] == 1
            and (_scheduled(plan) or (type(plan['quota_remaining']) is int
                                     and plan['quota_remaining'] > plan['quota_floor'])),
            'PLAN_SCOPE_OR_QUOTA')
    for k in ('state_dir', 'private_dir', 'capture_dir'):
        require(Path(plan[k]).is_absolute(), 'PLAN_PATH')
    for k in ('selected_day', 'metadata_day'):
        require(date.fromisoformat(plan[k]).isoformat() == plan[k], 'PLAN_DATE')
    if plan['purpose'] in (DICTIONARY, WITH_DICTIONARY):
        require(plan['metadata_day'] == plan['selected_day'] and
                (plan['metadata_sha256'] is None) == (plan['purpose'] == DICTIONARY), 'DICTIONARY_SCOPE')
    if plan['version'] == 2:
        require(_scheduled(plan) and plan.get('bookmaker') in ('fanduel', 'draftkings'),
                'BOOKMAKER_SCOPE')
    else:
        require('bookmaker' not in plan, 'BOOKMAKER_SCOPE')
    require('window' not in plan or (plan['version'] == 2 and plan['window'] in WINDOWS),
            'WINDOW_SCOPE')
    if plan['purpose'] == PREMATCH:
        age = date.fromisoformat(plan['selected_day']) - date.fromisoformat(plan['metadata_day'])
        require((age.days == 1 or (age.days == 0 and plan['version'] == 2)) and type(plan['bindings']) is dict
                and valid_slate(plan) and type(plan['metadata_sha256']) is str, 'SLATE_SCOPE')
    return plan


WINDOWS = {'early': 90, 'late': 30}
SLATE_PINS = ('selected_day', 'state_dir', 'private_dir', 'capture_dir', 'candidate_sha256',
              'receipt_sha256', 'bindings', 'reviewed_aliases', 'metadata_day', 'metadata_sha256',
              'discovery_sha256')


def evidence_key(plan):
    # Early occupies the original one-shot slot, so a legacy plan cannot add a third call.
    key = dict(day=plan['selected_day'], competition='E0', bookmaker=plan.get('bookmaker', 'fanduel'))
    if plan.get('window') == 'late':
        key['window'] = 'late'
    return key


def valid_slate(plan):
    if 'window' in plan and (plan['version'] != 2 or plan['window'] not in WINDOWS):
        return False
    size = len(plan['bindings'])
    if plan['version'] == 1:
        return size == 7 and 'bookmaker' not in plan
    return (plan['version'] == 2 and _scheduled(plan) and 1 <= size <= 10
            and plan.get('bookmaker') in ('fanduel', 'draftkings'))


def _scheduled(plan):
    return (plan['purpose'] == PREMATCH and plan['quota_observed_at'] is None
            and plan['quota_remaining'] is None)


def _check_time(plan, now, deadline):
    if _scheduled(plan):
        issued, expires = (guard._timestamp(plan[k]) for k in ('issued_at', 'expires_at'))
        if 'window' in plan:
            target = deadline - timedelta(minutes=WINDOWS[plan['window']])
            require(expires == target + timedelta(minutes=5), 'WINDOW_SCOPE')
        else:
            require(deadline - timedelta(hours=1) <= expires <= deadline - timedelta(minutes=10),
                    'WINDOW_CLOSED')
        require(issued <= now < expires <= issued + timedelta(hours=30)
                and timedelta(minutes=2) < deadline - now <= timedelta(hours=30), 'WINDOW_CLOSED')
        return
    issued, expires, observed = (guard._timestamp(plan[k]) for k in
                                 ('issued_at', 'expires_at', 'quota_observed_at'))
    require(observed <= issued <= now < expires <= issued + timedelta(hours=1)
            and now - observed <= timedelta(hours=1)
            and timedelta(minutes=2) < deadline - now <= timedelta(hours=27), 'WINDOW_CLOSED')


def _source(store, kind, day, pin, now):
    claim = guard._name('eplprepclaim', {'competition': 'E0', 'day': day})
    original = store.get(claim)
    record = store.get(guard._name('eplprepresponse', {'claim': claim, 'kind': kind}))
    require(original and record and record['kind'] == kind
            and record['authorization_sha256'] == original['authorization_sha256']
            and fingerprint(encoded(record)) == pin, 'PREPARATION_UNVERIFIED')
    start = guard._timestamp(record['started_at'])
    end = guard._timestamp(record['retrieved_at'])
    require(guard._timestamp(original['claimed_at']) <= start <= end <= now
            and now - start <= timedelta(hours=30), 'PREPARATION_AGE')
    raw = base64.b64decode(record['payload_base64'], validate=True)
    require(0 < len(raw) <= KIND_MAX_BYTES[kind] and fingerprint(raw) == record['payload_sha256'],
            'PREPARATION_BYTES')
    return raw


def _inputs(plan, store, now):
    with private_store(plan['capture_dir']) as source:
        candidate, receipt = source.get(capture.CANDIDATE), source.get(capture.RECEIPT)
    require(candidate and receipt and fingerprint(encoded(candidate)) == plan['candidate_sha256']
            and fingerprint(encoded(receipt)) == plan['receipt_sha256']
            and candidate['version'] == capture.VERSION and candidate['research_only'] is True
            and candidate['publication_allowed'] is False and candidate['live_activation'] is False
            and capture._result(candidate, receipt, 'EXISTING')['state'] == 'PAYLOAD_DURABLE_PRE_KICKOFF',
            'FORECAST_RECEIPT')
    durable = guard._timestamp(receipt['payload_durability_observed_at'])
    writing = guard._timestamp(candidate['write_started_at'])
    require(guard._timestamp(candidate['computation_started_at']) <= writing <= durable < now,
            'FORECAST_TIME')
    deadline = guard._timestamp(receipt['earliest_kickoff'])
    _check_time(plan, now, deadline)
    fixtures = _json(_source(store, 'FIXTURE_DISCOVERY', plan['selected_day'],
                             plan['discovery_sha256'], now))
    bindings = plan['bindings']
    require(type(fixtures) is list and type(bindings) is dict and 1 <= len(bindings) <= 20
            and len(set(bindings.values())) == len(bindings), 'BINDINGS')
    forecasts = candidate['computation']['forecasts']
    require(len(forecasts) == len(bindings)
            and {str(f['identity']['fixture_id']) for f in forecasts} == set(bindings), 'COHORT')
    aliases = plan['reviewed_aliases']
    require(type(aliases) is dict and aliases.keys() <= bindings.keys(), 'ALIAS_SCOPE')
    targets = {}
    participants = set()
    known_names = {f['identity'][s]['history_name'] for f in forecasts for s in ('home', 'away')}
    require(len(known_names) == 2 * len(forecasts), 'DUPLICATE_TEAM')
    seen_names = set()
    for forecast in forecasts:
        raw = encoded(forecast)
        _, frozen, kickoff, names = odds._forecast(raw, fingerprint(raw))
        key = str(forecast['identity']['fixture_id'])
        fid = bindings[key]
        require(type(fid) is str and 0 < len(fid) <= 120 and fid.strip() == fid
                and frozen <= durable and kickoff.astimezone(LONDON).date().isoformat() == plan['selected_day'],
                'FIXTURE_TIME')
        matches = [r for r in fixtures if r['fixtureId'] == fid]
        require(len(matches) == 1, 'FIXTURE_BINDING')
        row = matches[0]
        ids = (row['participant1Id'], row['participant2Id'])
        require(type(row['sportId']) is int and row['sportId'] == 10
                and type(row['tournamentId']) is int and row['tournamentId'] == 17
                and type(row['statusId']) is int and row['statusId'] == 0
                and row.get('categorySlug', 'england') == 'england'
                and row.get('tournamentSlug', 'premier-league') == 'premier-league'
                and guard._timestamp(row['startTime']) == kickoff
                and all(type(i) is int and i > 0 for i in ids) and ids[0] != ids[1]
                and not participants.intersection(ids), 'FIXTURE_IDENTITY')
        participants.update(ids)
        provider_names = (row['participant1Name'], row['participant2Name'])
        require(all(type(name) is str and name.strip() == name and 0 < len(name) <= 120
                    and name.isprintable() for name in provider_names)
                and len(set(provider_names)) == 2 and not seen_names.intersection(provider_names)
                and all(n == names[j] or n not in known_names for j, n in enumerate(provider_names)),
                'FIXTURE_IDENTITY')
        seen_names.update(provider_names)
        reviewed = None
        if provider_names != tuple(names):
            identity = forecast['identity']
            reviewed = [dict(source_id=identity[side]['source_team_id'], history_name=names[j],
                             provider_id=ids[j], provider_name=provider_names[j])
                        for j, side in enumerate(('home', 'away'))]
            require(encoded(aliases.get(key)) == encoded(reviewed), 'REVIEWED_ALIAS_REQUIRED')
        else:
            require(key not in aliases, 'ALIAS_SCOPE')
        binding = encoded(dict(forecast_id=forecast['forecast_sha256'], competition='E0',
                               source_fixture_id=key, quote_fixture_id=fid, home=names[0],
                               away=names[1], kickoff=kickoff.isoformat(), bookmaker=plan.get('bookmaker', 'fanduel')))
        if reviewed:
            binding = encoded(dict(_json(binding), reviewed_teams=reviewed))
        targets[fid] = (raw, binding, ids, kickoff, provider_names, reviewed)
    metadata = None
    if plan['purpose'] in (WITH_DICTIONARY, PREMATCH):
        ready = store.get(_dictionary_name('ready', plan['metadata_day']))
        require(ready and ready['metadata_sha256'] == plan['metadata_sha256']
                and guard._timestamp(ready['verified_at']) <= guard._timestamp(plan['issued_at']), 'DICTIONARY_NOT_READY')
        metadata = _verified_dictionary(store, plan, now, guard._timestamp(ready['verified_at']))
        require(fingerprint(metadata) == ready['filtered_sha256'], 'DICTIONARY_PROJECTION')
    elif plan['purpose'] != DICTIONARY:
        metadata = _filtered(_source(store, 'MARKET_METADATA', plan['metadata_day'],
                                     plan['metadata_sha256'], now), now)
    return targets, metadata, deadline


def _filtered(raw, now):
    metadata, _ = filter_metadata(raw)
    snapshot_from_bytes(b'[]', metadata, retrieved_at=now)
    require(any(m['marketType'] in ('teamtotals-corners-team1', 'teamtotals-corners-team2')
                and m['period'] == 'fulltime' and m['handicap'] in odds.SHADOW_LINES
                for m in _json(metadata)['markets']), 'NO_TEAM_CORNER_METADATA')
    return metadata


def _dictionary_name(kind, day, index=None):
    return guard._name('shadowdict' + kind, dict(day=day, competition='E0', index=index))


def _verified_dictionary(store, plan, now, verified_at):
    day = plan['metadata_day']
    # Only a pinned, competition-independent dictionary crosses days. The new
    # candidate, receipt, discovery and all seven identities are checked above.
    shared = ('private_dir', 'state_dir')
    if plan['purpose'] != PREMATCH or day == plan['selected_day']:
        shared += ('candidate_sha256', 'receipt_sha256', 'discovery_sha256', 'bindings', 'reviewed_aliases')
    claim = store.get(_dictionary_name('claim', day))
    record = store.get(_dictionary_name('manifest', day))
    require(claim and record and fingerprint(encoded(record)) == plan['metadata_sha256']
            and record['claim_sha256'] == fingerprint(encoded(claim))
            and claim['plan']['purpose'] == DICTIONARY and claim['plan']['selected_day'] == day
            and all(claim['plan'][k] == plan[k] for k in shared),
            'DICTIONARY_PIN')
    start = guard._timestamp(record['started_at'])
    end = guard._timestamp(record['retrieved_at'])
    original = claim['plan']
    require(guard._timestamp(original['issued_at']) <= guard._timestamp(claim['claimed_at'])
            <= start <= end <= verified_at < guard._timestamp(original['expires_at'])
            and verified_at <= now and now - start <= timedelta(hours=30), 'DICTIONARY_TIME')
    size = record['size']
    require(type(size) is int and 0 < size <= MAX_SOURCE_BYTES, 'DICTIONARY_SIZE')
    parts = []
    for offset in range(0, size, CHUNK):
        part = store.get(_dictionary_name('part', day, offset // CHUNK))
        require(part and part['claim_sha256'] == record['claim_sha256'], 'DICTIONARY_PART')
        data = base64.b64decode(part['payload_base64'], validate=True)
        require(len(data) == min(CHUNK, size - offset), 'DICTIONARY_PART')
        parts.append(data)
    raw = b''.join(parts)
    require(fingerprint(raw) == record['payload_sha256'], 'DICTIONARY_INTEGRITY')
    return _filtered(raw, now)


def _compare(targets, raw, metadata, observed, as_of, bookmaker="fanduel"):
    snapshot = snapshot_from_bytes(raw, metadata, retrieved_at=observed, bookmaker=bookmaker)
    saved = SavedQuotes(raw, fingerprint(raw), metadata, fingerprint(metadata), observed)
    comparisons, unavailable = [], []
    seen = set()
    for fixture in snapshot.fixtures:
        identity = fixture.identity
        require(identity.competition == 'E0' and identity.tournament_id == 17, 'TOURNAMENT')
        fid = identity.fixture_id
        if fid not in targets:
            continue
        forecast, binding, ids, kickoff, names, reviewed = targets[fid]
        require(identity.kickoff_utc == kickoff and (fixture.home_team, fixture.away_team) == names
                and (fixture.home_provider_team_id, fixture.away_provider_team_id) == ids,
                'QUOTE_IDENTITY')
        seen.add(fid)
        for team in ('HOME', 'AWAY'):
            for line in odds.SHADOW_LINES:
                try:
                    options = dict(forecast_sha256=fingerprint(forecast), binding_raw=binding,
                                   binding_sha256=fingerprint(binding), team_side=team,
                                   line=line, as_of=as_of, enabled=True)
                    if reviewed is None and bookmaker == "fanduel":
                        out = odds.compare_shadow(forecast, saved, **options)
                    else:
                        replay = odds._consume(forecast, saved, reviewed_teams=reviewed, bookmaker=bookmaker, **options)
                        out = odds._shadow_record(replay, binding, team, line, bookmaker)
                except ValueError as exc:
                    if str(exc) not in {'CORNER_PAIR_REJECTED', 'CORNER_QUOTE_STALE',
                                        'CORNER_QUOTE_UNDATED', 'CORNER_PRICE_REJECTED',
                                        'CORNER_OUTCOME_MAPPING_REJECTED'}:
                        raise
                    row = dict(fixture=fid, team=team, line=line, reason=str(exc))
                    if str(exc) == 'CORNER_QUOTE_STALE':
                        from modelfc.pl_private_review import quote_evidence
                        row['timestamps'] = quote_evidence(fixture, team, line, observed)
                    unavailable.append(row)
                else:
                    comparisons.append(json.loads(out))
    return dict(comparisons=comparisons, unavailable=unavailable, missing=sorted(set(targets)-seen))


def _put(store, name, record):
    require(store.put(name, record) and store.get(name) == record, 'RETENTION')


def run_once(*, authorization_path, authorization_sha256, enabled=False, check_only=False):
    summary = dict(status='DISABLED', provider_requests=0, research_only=True,
                   publication_allowed=False, recommendation=None, pairs=0)
    if enabled is not True:
        return summary
    stage = 'AUTHORIZATION'
    try:
        guard.require_runtime()
        plan = _read_plan(authorization_path, authorization_sha256)
        key = evidence_key(plan)
        bookmaker = key['bookmaker']
        dictionary = plan['purpose'] == DICTIONARY
        day = plan['selected_day']
        claim = _dictionary_name('claim', day) if dictionary else guard._name('shadowclaim', key)
        with shared_runner(plan['state_dir']) as path, private_store(plan['private_dir']) as store:
            stage = 'CLAIM_CHECK'
            require(all(store.get(guard._name(kind, key)) is None
                        for kind in ('shadowclaim', 'shadowpayload', 'shadowreport')), 'ALREADY_CLAIMED')
            if dictionary:
                names = [_dictionary_name(k, day) for k in ('claim', 'manifest', 'ready')]
                names.extend(_dictionary_name('part', day, i) for i in range(MAX_SOURCE_BYTES // CHUNK))
                require(all(store.get(n) is None for n in names), 'DICTIONARY_ALREADY_CLAIMED')
            if plan.get('window') == 'late' and not check_only:
                early_key = dict(key)
                del early_key['window']
                first = store.get(guard._name('shadowclaim', early_key))
                require(first and first['plan'].get('window') == 'early'
                        and first['plan']['bookmaker'] == bookmaker
                        and all(first['plan'][k] == plan[k] for k in SLATE_PINS)
                        and plan['quota_floor'] >= first['plan']['quota_floor'], 'EARLY_PIN')
            stage = 'REVIEWED_INPUTS'
            last = guard.now()
            targets, metadata, deadline = _inputs(plan, store, last)
            stage = 'BUDGET'
            control = _load(path)
            validate_calendar_control(control)
            period = control['period']
            require(period['allowance'] - period['reserved'] - 1 >= plan['quota_floor'], 'SHARED_FLOOR')

            executing = False
            quota_time = None

            def check():
                nonlocal last
                current = guard.now()
                require(current >= last, 'CLOCK_REVERSED')
                last = current
                require(_read_plan(authorization_path, authorization_sha256) == plan, 'PLAN_CHANGED')
                require(period['start'] <= current.date().isoformat() < period['end'], 'PERIOD')
                _check_time(plan, current, deadline)
                if executing and _scheduled(plan):
                    require(current >= guard._timestamp(plan['expires_at']) - timedelta(
                        minutes=5 if 'window' in plan else 10),
                            'NOT_DUE')
                    if quota_time is not None:
                        require(current - quota_time < timedelta(minutes=5), 'ACCOUNT_EXPIRED')
                return current

            check()
            if check_only is not False:
                return dict(summary, status='PREFLIGHT_ONLY', fixtures=len(targets))
            executing = True
            check()
            budget = _RequestBudgetGuard(path, control, summary,
                                         allowed_kinds=('MARKET_METADATA' if dictionary else TOURNAMENT_KIND,),
                                         invocation_limit=1)
            budget.calendar_check = check
            client = _DictionaryClient() if dictionary else OddsPapiTournamentClient(budget)
            stage = 'CLAIM'
            claim_record = dict(plan=plan, authorization_sha256=authorization_sha256,
                                claimed_at=check().isoformat())
            _put(store, claim, claim_record)
            if _scheduled(plan):
                from modelfc.pl_private_review import account_remaining
                stage = 'ACCOUNT'
                quota_time = check()
                remaining = account_remaining(bookmaker)
                require(remaining - 1 >= plan['quota_floor'], 'PROVIDER_FLOOR')
                _put(store, guard._name('shadowquota', key),
                     dict(remaining=remaining, observed_at=check().isoformat(),
                          authorization_sha256=authorization_sha256))
            stage = 'RESERVATION'
            budget.reserve(1)
            stage = 'TRANSPORT'
            if dictionary:
                raw, started, observed = client.retrieve('MARKET_METADATA', date.fromisoformat(day), budget)
                stage = 'DICTIONARY_RETENTION'
                pin = fingerprint(encoded(claim_record))
                require(type(raw) is bytes and 0 < len(raw) <= MAX_SOURCE_BYTES, 'DICTIONARY_SIZE')
                for offset in range(0, len(raw), CHUNK):
                    _put(store, _dictionary_name('part', day, offset // CHUNK),
                         dict(claim_sha256=pin, payload_base64=base64.b64encode(raw[offset:offset+CHUNK]).decode()))
                record = dict(claim_sha256=pin, started_at=started.isoformat(), retrieved_at=observed.isoformat(),
                              payload_sha256=fingerprint(raw), size=len(raw))
                _put(store, _dictionary_name('manifest', day), record)
                stage = 'DICTIONARY_VALIDATION'
                digest = fingerprint(encoded(record))
                require(last <= started <= observed <= check(), 'DICTIONARY_TIME')
                retained = check()
                filtered = _verified_dictionary(store, dict(plan, metadata_sha256=digest), retained, retained)
                _put(store, _dictionary_name('ready', day),
                     dict(metadata_sha256=digest, filtered_sha256=fingerprint(filtered), verified_at=check().isoformat()))
                return dict(summary, status='DICTIONARY_RETAINED', metadata_sha256=digest,
                            source_bytes=len(raw), filtered_sha256=fingerprint(filtered))
            started = check()
            response = (client.retrieve((17,), bookmaker=bookmaker) if bookmaker == "draftkings"
                        else client.retrieve((17,)))
            raw, observed = response.payload, response.retrieved_at
            require(response.http_status == 200 and type(raw) is bytes and 0 < len(raw) <= MAX_RESPONSE_BYTES,
                    'RESPONSE')
            stage = 'RAW_RETENTION'
            payload = dict(authorization_sha256=authorization_sha256, sha256=fingerprint(raw),
                           payload_base64=base64.b64encode(raw).decode('ascii'),
                           started_at=started.isoformat(), retrieved_at=observed.isoformat(),
                           filtered_metadata_sha256=fingerprint(metadata))
            _put(store, guard._name('shadowpayload', key), payload)
            stage = 'VALIDATION'
            request_checked = last
            as_of = check()
            require(started <= request_checked <= observed <= as_of < deadline, 'QUOTE_TIME')
            report = _compare(targets, raw, metadata, observed, as_of, bookmaker)
            stage = 'REPORT'
            if plan['purpose'] == PREMATCH:
                from modelfc.pl_private_review import shortlist
                snapshot = snapshot_from_bytes(raw, metadata, retrieved_at=observed, bookmaker=bookmaker)
                report['private_review'] = shortlist(targets, report, snapshot, check())
            check()
            name = guard._name('shadowreport', key)
            _put(store, name, dict(report, payload_sha256=payload['sha256'],
                                  authorization_sha256=authorization_sha256, research_only=True,
                                  publication_allowed=False, recommendation=None))
            pairs = len(report['comparisons'])
            summary.update(status='RECORDED' if pairs else 'NO_VALID_PAIRS', pairs=pairs,
                           missing_fixtures=len(report['missing']), report=name)
    except _Rejected as exc:
        summary.update(status='HOLD', stage=stage, reason=str(exc))
    except (ValueError, OSError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        summary.update(status='HOLD', stage=stage)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--authorization', required=True)
    parser.add_argument('--sha256', required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--execute', action='store_true')
    parser.add_argument('--systemd-credential', action='store_true')
    args = parser.parse_args()
    if args.systemd_credential:
        import os
        try:
            guard.require_runtime()
            plan = _read_plan(args.authorization, args.sha256)
            require(args.execute and _scheduled(plan), 'SCHEDULE_REQUIRED')
            path = Path(os.environ['CREDENTIALS_DIRECTORY']) / 'oddspapi.key'
            require(path.is_absolute() and not path.is_symlink(), 'INVALID_CREDENTIAL')
            with path.open('rb') as source:
                key = source.read(513)
            require(0 < len(key) <= 512 and bool(key.strip()) and
                    all(33 <= b <= 126 for b in key.strip()), 'INVALID_CREDENTIAL')
            os.environ['ODDSPAPI_API_KEY'] = key.strip().decode('ascii')
        except (OSError, KeyError, TypeError, ValueError, OverflowError):
            print(json.dumps(dict(status='HOLD', stage='SCHEDULE_SETUP')))
            return 1
    result = run_once(authorization_path=args.authorization, authorization_sha256=args.sha256,
                      enabled=True, check_only=args.check)
    print(json.dumps(result, sort_keys=True))
    return 0 if result['status'] in ('PREFLIGHT_ONLY', 'RECORDED', 'DICTIONARY_RETAINED') else 1


if __name__ == '__main__':
    raise SystemExit(main())
