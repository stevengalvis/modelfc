"""Private, point-in-time EPL research. No provider, activation or public ledger."""
from datetime import timedelta

from modelfc.corner_opportunities import qualification_decision_for_policy
from modelfc.history_coverage import timestamp
from modelfc.published_recommendations import QUALIFICATION_POLICY
from modelfc.shared_odds import _american


def quote_evidence(fixture, team, line, observed):
    """Explain both clocks independently, never substitute retrieval time."""
    kind = 'teamtotals-corners-team1' if team == 'HOME' else 'teamtotals-corners-team2'
    rows = []
    for quote in fixture.quotes:
        if (quote.market_type != kind or quote.period != 'fulltime' or quote.line != line
                or quote.player_id != '0'):
            continue
        for field in ('changed_at', 'bookmaker_changed_at'):
            value = getattr(quote, field)
            if value is None:
                continue
            seconds = (observed - timestamp(value)).total_seconds()
            rows.append(dict(outcome=quote.outcome.lower(), field=field, age_seconds=seconds,
                             outside_window=not 0 <= seconds <= 900))
    return rows


def shortlist(targets, report, snapshot, decision_at):
    """Apply the existing higher-probability screen only to validated pairs."""
    index = {f.identity.fixture_id: f for f in snapshot.fixtures}
    results = []
    for fid, (_, _, _, kickoff, names, _) in targets.items():
        if decision_at >= kickoff:
            raise ValueError('CLOSED')
        pairs = [p for p in report['comparisons'] if p['fixture']['quote_fixture_id'] == fid]
        candidates = {}
        fresh = 0
        for pair in pairs:
            if not timestamp(pair['as_of']) <= decision_at:
                raise ValueError('CLOCK_REVERSED')
            quotes = {q.outcome.lower(): q for q in index[fid].quotes
                      if q.market_id == pair['market_id'] and q.line == pair['line'] and q.player_id == '0'}
            sides = pair['sides']
            expiry = min(kickoff, min(timestamp(value) for s in sides.values()
                                      for value in (s['changed_at'], s['bookmaker_changed_at'])
                                      if value is not None) + timedelta(minutes=15))
            if decision_at >= expiry:
                continue
            fresh += 1
            implied = {k: s['implied_probability'] for k, s in sides.items()}
            for direction, side in sides.items():
                price = _american(quotes[direction])
                probability = side['model_probability']
                decision = qualification_decision_for_policy(
                    dict(direction=direction, american_odds=price), implied, pair['overround'],
                    probability, QUALIFICATION_POLICY)
                profit = side['hypothetical_unit_expected_profit']
                if not decision['qualified'] or probability < .65 or profit <= 0:
                    continue
                edge = decision['no_vig_probability_edge']
                rank = (profit, edge, probability, side['decimal_odds'], -pair['line'], direction)
                team = pair['team_side']
                pick = dict(team=pair['team'], side=team, direction=direction, line=pair['line'],
                            decimal_odds=side['decimal_odds'], model_probability=probability,
                            no_vig_probability=decision['no_vig_market_probability'], edge=edge,
                            expected_profit=profit, expires_at=expiry.isoformat(),
                            comparison_sha256=pair['comparison_sha256'])
                if team not in candidates or rank > candidates[team][0]:
                    candidates[team] = (rank, pick)
        state = ('MISSING_FIXTURE' if fid in report['missing'] else 'NO_FRESH_PAIRS' if not fresh
                 else 'PRIVATE_CANDIDATE' if candidates else 'NO_QUALIFIER')
        results.append(dict(fixture=fid, home=names[0], away=names[1], kickoff=kickoff.isoformat(),
                            state=state, valid_pairs=len(pairs), fresh_pairs=fresh,
                            candidates=[row[1] for row in candidates.values()]))
    return dict(policy='private-e0-higher-probability-v1', decision_at=decision_at.isoformat(),
                publication_allowed=False, research_only=True, fixtures=results)


def account_remaining():
    """Single unmetered read. Never expose account payload, token or URL."""
    import os
    from urllib.parse import urlencode
    from urllib.request import Request, build_opener
    from modelfc.providers.oddspapi import BASE_URL, USER_AGENT, _NoRedirect
    from modelfc.providers.oddspapi_saved_response import _json

    try:
        secret = os.environ['ODDSPAPI_API_KEY'].strip()
        if not secret:
            raise ValueError
        req = Request(BASE_URL + '/account?' + urlencode({'apiKey':secret}),
                      headers={'User-Agent':USER_AGENT, 'Accept':'application/json'})
        with build_opener(_NoRedirect()).open(req, timeout=15) as response:
            raw = response.read(262145)
            if response.status != 200 or len(raw) > 262144:
                raise ValueError
        data = _json(raw)
        current = data['current_subscription_id']
        sub, = [s for s in data['subscriptions'] if s['subscription_id'] == current]
        limit, used = sub['request_limit'], sub['request_count']
        if (type(current) is not str or not current or sub['is_active'] is not True
                or 10 not in sub['sport_ids'] or not isinstance(sub['bookmakers'], dict)
                or 'fanduel' not in sub['bookmakers'] or type(limit) is not int
                or type(used) is not int or not 0 <= used <= limit):
            raise ValueError
        return limit - used
    except Exception:
        raise ValueError('ACCOUNT_UNVERIFIED') from None
