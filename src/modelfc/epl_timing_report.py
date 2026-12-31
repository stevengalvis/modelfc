"""Offline comparisons of two retained, validated epl_corner_value._combined views.

The reader ranks up to three picks per window. Changes are shortlist changes,
not a census of all qualifying lines. No current prices or settlement inferred.
"""
from datetime import timedelta
from decimal import Decimal
from math import isfinite
from zoneinfo import ZoneInfo

from modelfc.history_coverage import timestamp
from modelfc.pl_corner_odds import SHADOW_LINES


_BOOKS = ('fanduel', 'draftkings')
_SLOTS = 2 * len(SHADOW_LINES)
_LONDON = ZoneInfo('Europe/London')


def _check(condition):
    if not condition:
        raise ValueError('INVALID_EPL_TIMING_EVIDENCE')


def _fixture(row):
    home, away = row['home'], row['away']
    _check(all(isinstance(name, str) and name.strip() for name in (home, away)) and home != away)
    return timestamp(row['kickoff']), home, away


def _window(view, name):
    _check(view['competition'] == 'E0' and view['bookmaker'] == 'best_available'
           and view['window'] == name and view['policy'] == 'private-e0-higher-probability-v2'
           and view['research_only'] is True and view['publication_allowed'] is False
           and set(view['books']) == set(_BOOKS))
    counts, times, books = {}, {}, {}
    for row in view['fixtures']:
        fixture = _fixture(row)
        book, pairs = row['bookmaker'], row['pairs']
        _check(book in _BOOKS and (fixture, book) not in counts
               and fixture[0].astimezone(_LONDON).date().isoformat() == view['day']
               and type(pairs) is int and 0 <= pairs <= _SLOTS
               and type(row['missing']) is bool and (not row['missing'] or pairs == 0))
        counts[fixture, book] = pairs
    slate = {fixture for fixture, _ in counts}
    _check(len(slate) <= 10 and sum(counts.values()) == view['captured_pairs'])
    for book in _BOOKS:
        info = view['books'][book]
        pairs = sum(counts.get((fixture, book), 0) for fixture in slate)
        _check(info['captured_pairs'] == pairs)
        if info['status'] == 'NOT_CAPTURED':
            _check(info['retrieved_at'] is None and all((f, book) not in counts for f in slate))
        else:
            _check(info['status'] in ('OK', 'EXPIRED', 'NO_QUALIFYING_OFFER', 'NO_FRESH_PAIRS')
                   and slate and all((f, book) in counts for f in slate))
            times[book] = timestamp(info['retrieved_at'])
            start = min(slate)[0] - timedelta(minutes=90 if name == 'early' else 30)
            _check(start <= times[book] < start + timedelta(minutes=5))
        books[book] = dict(captured_pairs=pairs, retrieved_at=info['retrieved_at'])

    picks = {}
    seen = set()
    _check(len(view['snapshot_offers']) <= 3)
    for row in view['snapshot_offers']:
        fixture = _fixture(row)
        side, line, direction = row['side'], row['line'], row['direction']
        book, price = row['bookmaker'], row['decimal_odds']
        probability = row['model_probability']
        _check(side in ('HOME', 'AWAY') and row['team'] == row[side.lower()]
               and line in SHADOW_LINES and direction in ('over', 'under')
               and (fixture, side) not in seen and counts.get((fixture, book), 0) > 0
               and type(price) in (float, int) and isfinite(price) and price > 1
               and type(probability) in (float, int) and 0.65 <= probability <= 1
               and timestamp(row['expires_at']) == min(fixture[0], times[book] + timedelta(minutes=5)))
        seen.add((fixture, side))
        picks[fixture, side, line, direction] = dict(
            bookmaker=book, decimal_odds=price, model_probability=probability,
            minutes_before_kickoff=(fixture[0] - times[book]).total_seconds() / 60)
    return picks, counts, slate, books


def compare_windows(early, late):
    """Compare frozen shortlists. Suppress changes where coverage cannot be proven."""
    try:
        before, first, early_slate, early_books = _window(early, 'early')
        after, second, late_slate, late_books = _window(late, 'late')
        _check(early['day'] == late['day'] and
               (not early_slate or not late_slate or early_slate == late_slate))
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError('INVALID_EPL_TIMING_EVIDENCE') from exc

    slate = early_slate or late_slate
    # Combined views expose pair counts but no line-level availability mask.
    # Even an unchanged partial count can hide a switch to a different line.
    complete = {f for f in slate if all(window.get((f, book)) == _SLOTS
                                       for window in (first, second) for book in _BOOKS)}
    comparable = bool(slate) and complete == slate
    groups = dict(retained=[], gained=[], lost=[], unconfirmed=[])
    for key in sorted(before.keys() | after.keys()):
        fixture, side, line, direction = key
        kickoff, home, away = fixture
        a, b = before.get(key), after.get(key)
        item = dict(kickoff=kickoff.isoformat(), home=home, away=away, side=side,
                    team=home if side == 'HOME' else away, line=line,
                    direction=direction, early=a, late=b)
        if a and b:
            _check(a['model_probability'] == b['model_probability'])
            item['book_changed'] = a['bookmaker'] != b['bookmaker']
            if fixture in complete:
                item['late_minus_early'] = float(Decimal(str(b['decimal_odds'])) -
                                                 Decimal(str(a['decimal_odds'])))
            groups['retained'].append(item)
        elif comparable:
            groups['gained' if b else 'lost'].append(item)
        else:
            # Another fixture's unavailable prices can also affect the top-three cutoff.
            groups['unconfirmed'].append(item)
    matched = [r for r in groups['retained'] if 'late_minus_early' in r]
    deltas = [r['late_minus_early'] for r in matched]
    return dict(day=early['day'], competition='E0', historical_only=True, research_only=True,
                publication_allowed=False, scope='combined_snapshot_shortlist_top_three',
                status='COMPLETE' if comparable else 'INCOMPLETE_COVERAGE',
                books=dict(early=early_books, late=late_books),
                fixtures=len(slate), fully_covered_fixtures=len(complete),
                early_count=len(before), late_count=len(after),
                net_change=len(after) - len(before) if comparable else None,
                price_changes=dict(same_book=sum(not r['book_changed'] for r in matched),
                                   switched_book=sum(r['book_changed'] for r in matched),
                                   improved=sum(d > 0 for d in deltas),
                                   worsened=sum(d < 0 for d in deltas),
                                   unchanged=deltas.count(0),
                                   excluded=len(groups['retained']) - len(deltas)),
                **groups)
