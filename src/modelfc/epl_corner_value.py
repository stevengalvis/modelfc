"""Read the private E0 collector's saved decision without re-running the experiment."""
import base64
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path

from modelfc import guarded_acquisition as guard, pl_shadow_once as shadow
from modelfc.acquisition_storage import encoded, fingerprint, private_store
from modelfc.corner_opportunities import qualification_decision_for_policy
from modelfc.providers.oddspapi import _selection_american
from modelfc.published_recommendations import QUALIFICATION_POLICY
from modelfc.history_coverage import timestamp
from modelfc.providers.oddspapi_saved_response import _json

_PLAN = Path('/etc/modelfc/epl-private-review.json')
_V1 = 'private-e0-higher-probability-v1'
_V2 = 'private-e0-higher-probability-v2'


def _check(ok):
    if not ok:
        raise ValueError('Invalid EPL evidence')


def _empty(status):
    return dict(competition='E0', bookmaker='fanduel', research_only=True,
                publication_allowed=False, status=status, offers=[], snapshot_offers=[], fixtures=[], captured_pairs=0, current_pairs=0)


def _price(pair, forecast, policy, retrieved, decision, kickoff, payload, raw, bookmaker):
    pin = fingerprint(encoded({k: v for k, v in pair.items() if k != 'comparison_sha256'}))
    identity = forecast['identity']
    side, line = pair['team_side'], pair['line']
    _check(side in ('HOME', 'AWAY') and line in shadow.odds.SHADOW_LINES
           and pair['team'] == identity[side.lower()]['history_name']
           and pair['comparison_sha256'] == pin and pair['bookmaker'] == bookmaker
           and pair['forecast_artifact_sha256'] == fingerprint(encoded(forecast))
           and pair['payload_sha256'] == payload['sha256']
           and pair['metadata_sha256'] == payload['filtered_metadata_sha256']
           and retrieved <= timestamp(pair['as_of']) <= decision)
    prediction = forecast['prediction']
    model = shadow.odds.corner_line_probabilities(
        prediction[side.lower()]['expected_corners'], line, prediction['dispersion_size'])
    sides = pair['sides']
    _check(set(sides) == {'over', 'under'})
    _check(raw['statusId'] == 0 and set(raw['bookmakerOdds']) == {bookmaker})
    book = raw['bookmakerOdds'][bookmaker]
    market = book['markets'][pair['market_id']]
    players = [o['players']['0'] for o in market['outcomes'].values() if '0' in o['players']]
    _check(raw['hasOdds'] is True and book['bookmakerIsActive'] is True
           and book['suspended'] is False and market['marketActive'] is True
           and len(players) == 2 and all(r.get('staleOdds') is not True
                                        for r in (raw, book, market, *players)))
    clocks, american = [], {}
    for direction, row in sides.items():
        price = row['decimal_odds']
        _check(type(price) in (int, float) and math.isfinite(price) and price > 1
               and row['outcome'].lower() == direction
               and encoded(row['model_probability']) == encoded(getattr(model, direction)))
        player = next((p for p in players if p['price'] == price
                      and p.get('changedAt') == row['changed_at']
                      and p.get('bookmakerChangedAt') == row['bookmaker_changed_at']), None)
        _check(player is not None and player.get('active') is not False)
        american[direction] = _selection_american(player)
        players.remove(player)
        clocks.append(timestamp(row['changed_at']))
        if row['bookmaker_changed_at'] is not None:
            clocks.append(timestamp(row['bookmaker_changed_at']))
    _check(max(clocks) <= retrieved)
    until = min(clocks) + timedelta(minutes=15) if policy == _V1 else retrieved + timedelta(minutes=5)
    total = sum(1 / row['decimal_odds'] for row in sides.values())
    result = dict(side=side, line=line, expires_at=min(kickoff, until).isoformat())
    for direction, row in sides.items():
        odds = row['decimal_odds']
        result[direction] = dict(american_odds=american[direction], decimal_odds=odds,
                                 model_probability=row['model_probability'],
                                 no_vig_probability=(1 / odds) / total)
    return result


def _offer(pick, price, fixture, decision):
    direction = pick['direction']
    _check(direction in ('over', 'under'))
    data = dict(price[direction])
    american = data.pop('american_odds')
    implied = {k: 1 / price[k]['decimal_odds'] for k in ('over', 'under')}
    result = qualification_decision_for_policy(
        dict(direction=direction, american_odds=american), implied, sum(implied.values()),
        data['model_probability'], QUALIFICATION_POLICY)
    _check(result['qualified'])
    prob = data['model_probability']
    edge = prob - data['no_vig_probability']
    profit = prob * data['decimal_odds'] - 1
    _check(prob >= .65 and profit > 0 and edge > 0 and decision < timestamp(price['expires_at']))
    fields = dict(**data, side=price['side'], line=price['line'], direction=direction,
                  edge=edge, expected_profit=profit, expires_at=price['expires_at'],
                  team=fixture[price['side'].lower()])
    _check(encoded(fields) == encoded({k: pick[k] for k in fields}))
    return dict(fields, american_odds=american, home=fixture['home'], away=fixture['away'], kickoff=fixture['kickoff'])


def _rank(rows, limit=3):
    ranked = sorted(rows, key=lambda r: (r['expected_profit'], r['edge'], r['model_probability'],
                                         r['decimal_odds'], -r['line'], r['direction'], r['team']),
                    reverse=True)
    return [dict(row, rank=i) for i, row in enumerate(ranked[:limit], 1)]


def _project(plan, report, payload, forecasts, clock, limit=3):
    bookmaker = plan.get('bookmaker', 'fanduel')
    _check(bookmaker in ('fanduel', 'draftkings'))
    review = report['private_review']
    policy = review['policy']
    _check(plan['version'] == 1 or policy == _V2)
    decision = timestamp(review['decision_at'])
    retrieved = timestamp(payload['retrieved_at'])
    _check(policy in (_V1, _V2) and retrieved <= decision < timestamp(plan['expires_at'])
           and decision - retrieved <= timedelta(minutes=15 if policy == _V1 else 5)
           and all(r['research_only'] is True and r['publication_allowed'] is False
                   for r in (report, review)) and report['recommendation'] is None)
    bindings = plan['bindings']
    index = {bindings[str(f['identity']['fixture_id'])]: f for f in forecasts}
    _check(len(index) == len(bindings) == len(forecasts) == len(review['fixtures']) and shadow.valid_slate(plan)
           and {r['fixture'] for r in review['fixtures']} == set(index)
           and set(report['missing']) <= set(index))
    slots = {(fid, side, line) for fid in index if fid not in report['missing']
             for side in ('HOME', 'AWAY') for line in shadow.odds.SHADOW_LINES}
    for row in report['unavailable']:
        _check(row['reason'] in ('CORNER_PAIR_REJECTED', 'CORNER_QUOTE_STALE', 'CORNER_QUOTE_UNDATED',
                                 'CORNER_PRICE_REJECTED', 'CORNER_OUTCOME_MAPPING_REJECTED'))
        slots.remove((row['fixture'], row['team'], row['line']))
    rows = _json(base64.b64decode(payload['payload_base64'], validate=True))
    rows = rows if isinstance(rows, list) else [rows]
    raw = {r['fixtureId']: r for r in rows}
    _check(len(raw) == len(rows) and set(report['missing']) == set(index) - set(raw))
    fixtures, offers = [], []
    for row in review['fixtures']:
        fid = row['fixture']
        forecast = index[fid]
        identity = forecast['identity']
        source = str(identity['fixture_id'])
        kickoff = timestamp(identity['kickoff'])
        fixture = dict(home=identity['home']['history_name'], away=identity['away']['history_name'],
                       kickoff=kickoff.isoformat())
        aliases = plan['reviewed_aliases'].get(source)
        names = [a['provider_name'] for a in aliases] if aliases else [fixture['home'], fixture['away']]
        _check(identity['competition'] == 'E0' and decision < kickoff == timestamp(row['kickoff'])
               and kickoff.astimezone(shadow.LONDON).date().isoformat() == plan['selected_day']
               and names == [row['home'], row['away']])
        if fid in raw:
            match = raw[fid]
            _check(match['tournamentId'] == 17 and match['sportId'] == 10
                   and timestamp(match['startTime']) == kickoff
                   and [match['participant1Name'], match['participant2Name']] == names)
        prices = {}
        for pair in report['comparisons']:
            match = pair['fixture']
            _check(match['quote_fixture_id'] in index)
            if match['quote_fixture_id'] != fid:
                continue
            slots.remove((fid, pair['team_side'], pair['line']))
            _check(match['competition'] == 'E0' and match['source_fixture_id'] == source
                   and timestamp(match['kickoff']) == kickoff
                   and all(match[k] == fixture[k] for k in ('home', 'away')))
            prices[pair['comparison_sha256']] = _price(
                pair, forecast, policy, retrieved, decision, kickoff, payload, raw[fid], bookmaker)
        fresh = sum(decision < timestamp(p['expires_at']) for p in prices.values())
        state = ('MISSING_FIXTURE' if fid in report['missing'] else 'NO_FRESH_PAIRS' if not fresh
                 else 'PRIVATE_CANDIDATE' if row['candidates'] else 'NO_QUALIFIER')
        _check(row['state'] == state and len(prices) == row['valid_pairs'] and fresh == row['fresh_pairs']
               and len(row['candidates']) == len({p['side'] for p in row['candidates']}))
        for pick in row['candidates']:
            offers.append(_offer(pick, prices[pick['comparison_sha256']], fixture, decision))
        excluded = [dict(side=r['team'], line=r['line'], reason=r['reason'])
                    for r in report['unavailable'] if r['fixture'] == fid]
        fixtures.append(dict(fixture, missing=fid in report['missing'], snapshot_state=state,
                             snapshot_prices=list(prices.values()), unavailable=excluded))
    _check(not slots)
    now = clock()
    _check(decision <= now)
    current = [p for p in offers if now < timestamp(p['expires_at'])]
    active = sum(now < timestamp(p['expires_at']) for f in fixtures for p in f['snapshot_prices'])
    status = ('OK' if current else 'EXPIRED' if offers or (report['comparisons'] and not active)
              else 'NO_QUALIFYING_OFFER' if active else 'NO_FRESH_PAIRS')
    return dict(_empty(status), bookmaker=bookmaker, day=plan['selected_day'], policy=policy, as_of=now.isoformat(),
                retrieved_at=retrieved.isoformat(), decision_at=decision.isoformat(), fixtures=fixtures,
                offers=_rank(current, limit), snapshot_offers=_rank(offers, limit), current_pairs=active,
                captured_pairs=len(report['comparisons']), unavailable_pairs=len(report['unavailable']))


def _read(store, raw, clock, limit=3):
    plan = _json(raw)
    _check(plan['purpose'] == shadow.PREMATCH and shadow.valid_slate(plan))
    key = shadow.evidence_key(plan)
    report = store.get(guard._name('shadowreport', key))
    if report is None:
        return dict(_empty('NOT_CAPTURED'), day=plan['selected_day'], bookmaker=key['bookmaker'])
    claim = store.get(guard._name('shadowclaim', key))
    payload = store.get(guard._name('shadowpayload', key))
    _check(encoded(claim['plan']) == encoded(plan)
           and all(r['authorization_sha256'] == fingerprint(raw) for r in (claim, payload, report))
           and fingerprint(base64.b64decode(payload['payload_base64'], validate=True))
           == payload['sha256'] == report['payload_sha256']
           and timestamp(plan['issued_at']) <= timestamp(claim['claimed_at'])
           <= timestamp(payload['started_at']) <= timestamp(payload['retrieved_at']))
    with private_store(plan['capture_dir']) as source:
        candidate = source.get(shadow.capture.CANDIDATE)
        receipt = source.get(shadow.capture.RECEIPT)
    _check(fingerprint(encoded(candidate)) == plan['candidate_sha256']
           and fingerprint(encoded(receipt)) == plan['receipt_sha256']
           and timestamp(receipt['payload_durability_observed_at']) < timestamp(claim['claimed_at'])
           and shadow.capture._result(candidate, receipt, 'EXISTING')['state'] == 'PAYLOAD_DURABLE_PRE_KICKOFF')
    return _project(plan, report, payload, candidate['computation']['forecasts'], clock, limit)


_DK_PLAN = _PLAN.with_name('epl-private-review-draftkings.json')


def _best(rows):
    # Each book has already selected its best qualifying line per team.
    # Compare identical selections first, then keep one result per fixture/team.
    lines = {}
    for row in rows:
        key = tuple(row[k] for k in ('kickoff', 'home', 'away', 'side', 'line', 'direction'))
        previous = lines.get(key)
        if previous:
            _check(row['model_probability'] == previous['model_probability'])
        if not previous or row['decimal_odds'] > previous['decimal_odds']:
            lines[key] = row
    teams = {}
    for row in _rank(lines.values(), None):
        key = tuple(row[k] for k in ('kickoff', 'home', 'away', 'side'))
        teams.setdefault(key, row)
    return _rank(teams.values())


def _combined(store, primary, second, clock):
    fd, dk = _json(primary), _json(second)
    _check(fd['version'] == dk['version'] == 2 and fd['bookmaker'] == 'fanduel'
           and dk['bookmaker'] == 'draftkings')
    _check(fd.get('window') == dk.get('window'))
    if 'window' in fd:
        _check(timestamp(fd['expires_at']) == timestamp(dk['expires_at']))
    for key in shadow.SLATE_PINS:
        _check(fd[key] == dk[key])
    now = clock()
    views = [_read(store, raw, lambda: now, None) for raw in (primary, second)]
    _check(all(view.get('policy', _V2) == _V2 for view in views))
    rows = [dict(row, bookmaker=v['bookmaker']) for v in views for row in v['offers']]
    historical = [dict(row, bookmaker=v['bookmaker']) for v in views for row in v['snapshot_offers']]
    active = sum(v['current_pairs'] for v in views)
    total = sum(v['captured_pairs'] for v in views)
    status = ('OK' if rows else 'NO_QUALIFYING_OFFER' if active else 'EXPIRED' if total
              else 'NOT_CAPTURED' if all(v['status'] == 'NOT_CAPTURED' for v in views)
              else 'NO_FRESH_PAIRS')
    return dict(_empty(status), bookmaker='best_available', day=fd['selected_day'],
                window=fd.get('window', 'single'),
                policy=_V2, as_of=now.isoformat(), captured_pairs=total, current_pairs=active,
                offers=_best(rows), snapshot_offers=_best(historical),
                books={v['bookmaker']: dict(status=v['status'], captured_pairs=v['captured_pairs'],
                       current_pairs=v['current_pairs'], retrieved_at=v.get('retrieved_at')) for v in views},
                fixtures=[dict(home=f['home'], away=f['away'], kickoff=f['kickoff'],
                               bookmaker=v['bookmaker'], snapshot_state=f['snapshot_state'],
                               pairs=len(f['snapshot_prices']), missing=f['missing'])
                          for v in views for f in v['fixtures']])


def _trial(store, primary, now):
    early = (primary, guard._local_bytes(_DK_PLAN, 16384, private=True))
    late = tuple(guard._local_bytes(path.with_suffix('.late.json'), 16384, private=True)
                 for path in (_PLAN, _DK_PLAN))
    first = _json(primary)
    for pair, window in ((early, 'early'), (late, 'late')):
        for raw, book in zip(pair, ('fanduel', 'draftkings')):
            plan = _json(raw)
            _check(plan['window'] == window and plan['bookmaker'] == book and shadow.valid_slate(plan)
                   and all(first[k] == plan[k] for k in shadow.SLATE_PINS)
                   and timestamp(plan['expires_at']) == timestamp(first['expires_at'])
                   + timedelta(minutes=shadow.WINDOWS['early'] - shadow.WINDOWS[window]))
    switch = timestamp(_json(late[0])['expires_at']) - timedelta(minutes=5)
    return _combined(store, *(early if now < switch else late), lambda: now)


def read(state):
    try:
        if state != Path('/var/lib/modelfc/state') or not _PLAN.exists():
            return _empty('NOT_CONFIGURED')
        raw = guard._local_bytes(_PLAN, 16384, private=True)
        plan = _json(raw)
        path = state / 'provider-research'
        _check(Path(plan['state_dir']) == state and Path(plan['private_dir']) == path)
        with private_store(path) as store:
            _check(plan.get('bookmaker', 'fanduel') == 'fanduel')
            if 'window' in plan:
                return _trial(store, raw, datetime.now(timezone.utc))
            if plan['version'] == 2 and _DK_PLAN.exists():
                second = guard._local_bytes(_DK_PLAN, 16384, private=True)
                if _json(second)['selected_day'] == plan['selected_day']:
                    return _combined(store, raw, second, lambda: datetime.now(timezone.utc))
            return _read(store, raw, lambda: datetime.now(timezone.utc))
    except Exception:
        return _empty('READ_FAILED')
