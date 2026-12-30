"""Retrospective, paired BTTS experiments on pinned SP1/I1 history only."""

import math

from modelfc.btts_model import MIN_HISTORY, PRIOR_MATCHES, btts_probabilities
from modelfc.history_coverage import validated_sources
from modelfc.matches import Venue


def _rate(rows, home, away, field, side):
    """Average venue attack and opposing defence, shrunk toward league."""
    total = math.fsum(getattr(row, field + side) for row in rows)
    mean = max(1e-9, total / len(rows))

    def smooth(group):
        value = math.fsum(getattr(row, field + side) for row in group)
        return (value + PRIOR_MATCHES * mean) / (len(group) + PRIOR_MATCHES)

    return (smooth(home) + smooth(away)) / 2


def _score(predictions):
    n = len(predictions)
    if not n:
        return None
    loss = [-math.log(max(1e-15, p if y else 1 - p)) for p, y in predictions]
    return dict(n=n, brier=math.fsum((p-y)**2 for p, y in predictions) / n,
                log_loss=math.fsum(loss) / n)


def _compare(fixtures, start, fields):
    paired, baseline, candidate = [], [], []
    for row in fixtures:
        if row.match_date >= start:
            prior = [r for r in paired if r.match_date < row.match_date]
            home = [r for r in prior if r.team == row.team]
            away = [r for r in prior if r.opponent == row.opponent]
            if len(prior) >= MIN_HISTORY and min(len(home), len(away)) >= 5:
                goals, blended = [], []
                for side in ('_for', '_against'):
                    base = _rate(prior, home, away, 'goals', side)
                    signals = []
                    for field in fields:
                        proxy = _rate(prior, home, away, field, side)
                        if field != 'xg':
                            attempts = sum(getattr(r, field + side) for r in prior)
                            if not attempts:
                                break
                            proxy *= sum(getattr(r, 'goals' + side) for r in prior) / attempts
                        signals.append(proxy)
                    if len(signals) != len(fields):
                        break
                    goals.append(base)
                    blended.append(0.5 * (base + math.fsum(signals) / len(signals)))
                if len(goals) == 2:
                    outcome = row.goals_for > 0 and row.goals_against > 0
                    baseline.append((btts_probabilities(*goals)[0], outcome))
                    candidate.append((btts_probabilities(*blended)[0], outcome))
        if all(getattr(row, f + s) is not None for f in fields for s in ('_for', '_against')):
            paired.append(row)
    return dict(complete_history=len(paired), scored=len(candidate),
                goals_only=_score(baseline), blended=_score(candidate))


def compare(competition, sources, *, start, before, observed_at):
    """Evaluate each challenger against its own common-history baseline."""
    if competition not in ('SP1', 'I1') or start >= before:
        raise ValueError('INVALID_EXPERIMENT_SCOPE')
    records, evidence = validated_sources(competition, sources, before=before,
                                          observed_at=observed_at, allow_unknown=False)
    fixtures = sorted((r for r in records if r.venue is Venue.HOME and r.match_date < before),
                      key=lambda r: (r.match_date, r.team, r.opponent))
    return dict(competition=competition, start=start.isoformat(), before=before.isoformat(),
                sources=evidence, provider_requests=0, retrospective=True,
                holdout=sum(r.match_date >= start for r in fixtures),
                shots=_compare(fixtures, start, ('shots', 'shots_on_target')),
                supplied_xg=_compare(fixtures, start, ('xg',)))
