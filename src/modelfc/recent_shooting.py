"""Opt-in paired BTTS research on the existing SP1/I1 current-season inputs."""

import csv
import fcntl
from io import StringIO
from pathlib import Path
from statistics import fmean

from modelfc import spain_italy_goals as goals, spain_italy_goal_settlement as outcomes
from modelfc.acquisition_storage import encoded, fingerprint, private_store
from modelfc.btts_market_data import timestamp
from modelfc.btts_model import btts_probabilities
from modelfc.goal_totals import digest, probabilities, require
from modelfc.providers.football_data import _normalize_team_stats
from modelfc.providers.oddspapi_saved_response import _json

VERSION = 'si-recent-shooting-v1'


def _markets(home, away):
    return dict(
        home=home,
        away=away,
        btts=btts_probabilities(home, away)[0],
        over_2_5=probabilities(home, away, 2.5)[0],
    )


def paired(rows, home, away, home_rate, away_rate):
    """Same earlier local dates for both models. Five venue games, five league priors."""
    require(len(rows) >= 100, 'HISTORY_SHORT')
    windows = []
    for group in ([r for r in rows if r.team == home], [r for r in rows if r.opponent == away]):
        require(
            len(group) >= 5 and len({r.match_date for r in group}) == len(group), 'VENUE_WINDOW_REJECTED'
        )
        windows.append(sorted(group, key=lambda r: r.match_date)[-5:])
    recent = []
    for side, base in (('_for', home_rate), ('_against', away_rate)):
        league_goals = fmean(getattr(r, 'goals' + side) for r in rows)
        proxies = []
        for field in ('shots', 'shots_on_target'):
            values = [getattr(r, field + side) for r in rows]
            require(
                all(type(x) is int and x >= 0 for x in values) and sum(values) > 0,
                'SHOTS_MISSING_OR_INVALID',
            )
            league = fmean(values)
            smoothed = fmean(
                (sum(getattr(r, field + side) for r in w) + 5 * league) / 10 for w in windows
            )
            proxies.append(smoothed * league_goals / league)
        recent.append((base + fmean(proxies)) / 2)
    return dict(goals=_markets(home_rate, away_rate), recent=_markets(*recent))


def capture(store, evidence, fixture_id, *, enabled=False, request_pin=None, **native_inputs):
    """Use a dedicated existing private store. Never overwrite an earlier pair."""
    if enabled is not True:
        return dict(state='DISABLED', provider_requests=0)
    report = goals.consume(evidence, fixture_id, lines=[2.5], enabled=True, **native_inputs)
    frozen = report['frozen']
    f = frozen['fixture']
    raw = evidence.sources[0][1]
    require(fingerprint(raw) == report['history_sources'][0]['sha256'], 'SOURCE_CHANGED')
    rows = [
        _normalize_team_stats(row, f['competition'])[0]
        for row in csv.DictReader(StringIO(raw.decode('utf-8-sig'), newline=''), strict=True)
    ]
    require(
        len(rows) == frozen['aggregates']['history_matches']
        and all(r.match_date < evidence.selected_day for r in rows),
        'UNPAIRED_HISTORY',
    )
    forecasts = paired(rows, f['home'], f['away'], frozen['home_rate'], frozen['away_rate'])
    key = fingerprint(encoded([VERSION, f['competition'], f['provider'], fixture_id]))
    data = dict(
        version=VERSION,
        provenance=evidence.provenance,
        baseline=report,
        implementation_sha256=fingerprint(Path(__file__).read_bytes()),
        forecasts=forecasts,
    )
    if request_pin is not None:
        data['capture_request_sha256'] = digest(request_pin)
    pin = fingerprint(encoded(data))
    start, kickoff = timestamp(frozen['frozen_at']), timestamp(f['kickoff'])
    with private_store(store) as ledger:
        writing = goals._now()
        require(start <= writing < kickoff, 'WINDOW_CLOSED')
        ledger.put('shotpair-' + key + '.json', data)
        observed = goals._now()
        require(writing <= observed < kickoff, 'DURABILITY_UNCONFIRMED')
        receipt = dict(key=key, sha256=pin, observed_at=observed.isoformat())
        ledger.put('shotreceipt-' + key + '.json', receipt)
    return dict(
        state='RECORDED',
        provider_requests=0,
        receipt=receipt,
        receipt_sha256=fingerprint(encoded(receipt)),
        forecasts=forecasts,
        provenance=evidence.provenance,
    )


def settle(store, receipt, receipt_sha256, result_raw, *, result_sha256, season, enabled=False):
    """Score both predictions against the same independently pinned regulation final."""
    if enabled is not True:
        return dict(state='DISABLED', provider_requests=0)
    require(fingerprint(encoded(receipt)) == receipt_sha256, 'RECEIPT_CHANGED')
    key = receipt['key']
    digest(key)
    with private_store(store) as ledger:
        fcntl.flock(ledger.fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        require(ledger.get('shotreceipt-' + key + '.json') == receipt, 'RECEIPT_MISSING')
        data = ledger.get('shotpair-' + key + '.json')
        claim = ledger.get(f'shotclaim-{key}.json')
        completion = ledger.get(f'shotcomplete-{key}.json')
        require(ledger.get(f'shothold-{key}.json') is None, 'CAPTURE_INCOMPLETE')
    require(
        data and fingerprint(encoded(data)) == receipt['sha256'] and data['version'] == VERSION,
        'PAIR_REJECTED',
    )
    frozen = data['baseline']['frozen']
    fixture = frozen['fixture']
    # An independently pinned pair marks command-managed captures even if
    # their claim and completion disappear. Legacy direct captures lack both.
    if 'capture_request_sha256' in data or claim is not None or completion is not None:
        require(
            isinstance(claim, dict) and isinstance(completion, dict)
            and isinstance(claim.get('request'), dict)
            and data.get('capture_request_sha256') == claim.get('request_sha256')
            == fingerprint(encoded(claim['request'])) == completion.get('request_sha256')
            and claim['request'].get('fixture') == fixture
            and completion.get('receipt_sha256') == receipt_sha256
            and timestamp(receipt['observed_at']) <= timestamp(completion['completed_at'])
            < timestamp(fixture['kickoff']),
            'CAPTURE_INCOMPLETE',
        )
    require(
        key
        == fingerprint(
            encoded([VERSION, fixture['competition'], fixture['provider'], fixture['fixture_id']])
        )
        and timestamp(frozen['frozen_at'])
        <= timestamp(receipt['observed_at'])
        < timestamp(fixture['kickoff']),
        'PAIR_IDENTITY_REJECTED',
    )
    raw = encoded(data['baseline'])
    final = _json(
        outcomes.settle(
            raw,
            result_raw,
            report_sha256=fingerprint(raw),
            result_sha256=result_sha256,
            result_season_year=season,
            line=2.5,
            enabled=True,
        )
    )
    scores = {}
    for arm in ('goals', 'recent'):
        p = data['forecasts'][arm]
        scores[arm] = dict(
            btts_brier=(p['btts'] - final['btts']['yes_won']) ** 2,
            over_2_5_brier=(p['over_2_5'] - final['full_time_match_total']['over_won']) ** 2,
            team_goal_mae=fmean(abs(p[s] - final['result'][s + '_goals']) for s in ('home', 'away')),
        )
    return dict(
        version=VERSION,
        state='RESEARCH_ONLY',
        provider_requests=0,
        competition=fixture['competition'],
        fixture_id=fixture['fixture_id'],
        provenance=data['provenance'],
        scores=scores,
        receipt_sha256=receipt_sha256,
        result_sha256=result_sha256,
    )


def replay_season(competition, source, *, observed_at, year):
    """Retrospective only. Reset the same-season fit each July, excluding the match day."""
    from datetime import date
    from modelfc.btts_model import arithmetic_rates
    from modelfc.goal_totals import GoalAggregates
    from modelfc.history_coverage import validated_sources
    from modelfc.matches import Venue

    require(
        competition in ('SP1', 'I1')
        and type(year) is int and 2000 <= year <= 2099
        and source[0] == f'{competition}_{year%100:02d}{(year+1)%100:02d}.csv',
        'TRIAL_SOURCE_REJECTED',
    )
    before = date(year + 1, 7, 1)
    require(before <= observed_at.date(), 'UNFINISHED_SEASON')
    records, _ = validated_sources(
        competition,
        [source],
        before=before,
        observed_at=observed_at,
        enforce_seasons=True,
        allow_unknown=False,
    )
    matches = sorted(
        (x for x in records if x.venue == Venue.HOME), key=lambda x: (x.match_date, x.team, x.opponent)
    )
    samples = []
    for match in matches:
        prior = [r for r in matches if r.match_date < match.match_date]
        home = [r for r in prior if r.team == match.team]
        away = [r for r in prior if r.opponent == match.opponent]
        if (
            len(prior) < 100
            or min(len(home), len(away)) < 5
            or (match.match_date - prior[-1].match_date).days > 14
        ):
            continue
        aggregates = GoalAggregates(
            len(prior),
            sum(r.goals_for for r in prior),
            sum(r.goals_against for r in prior),
            len(home),
            sum(r.goals_for for r in home),
            sum(r.goals_against for r in home),
            len(away),
            sum(r.goals_against for r in away),
            sum(r.goals_for for r in away),
        )
        preds = paired(prior, match.team, match.opponent, *arithmetic_rates(aggregates))
        preds['league'] = dict(
            home=fmean(r.goals_for for r in prior),
            away=fmean(r.goals_against for r in prior),
            btts=fmean(r.goals_for > 0 and r.goals_against > 0 for r in prior),
            over_2_5=fmean(r.goals_for + r.goals_against > 2 for r in prior),
        )
        samples.append(
            dict(
                day=match.match_date.isoformat(),
                home=match.team,
                away=match.opponent,
                predictions=preds,
                actual=[match.goals_for, match.goals_against],
            )
        )
    return dict(
        state='RETROSPECTIVE',
        version=VERSION,
        competition=competition,
        year=year,
        provider_requests=0,
        source_sha256=source[2],
        eligible=len(samples),
        total=len(matches),
        samples=samples,
    )
