"""Synthetic historical evidence only."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from unittest import TestCase

from modelfc.epl_timing_report import compare_windows


def window(name, book='fanduel', price=1.80, line=4.5, *, partial=False, absent=False):
    kickoff = datetime(2027, 1, 1, 20, tzinfo=timezone.utc)
    start = kickoff - timedelta(minutes=90 if name == 'early' else 30)
    fixture = dict(home='Leeds', away='Everton', kickoff=kickoff.isoformat())
    books, fixtures = {}, []
    for idx, source in enumerate(('fanduel', 'draftkings')):
        if absent and idx:
            books[source] = dict(status='NOT_CAPTURED', captured_pairs=0, retrieved_at=None)
            continue
        pairs = 7 if partial and idx else 8
        books[source] = dict(status='EXPIRED', captured_pairs=pairs,
                             retrieved_at=(start + timedelta(seconds=45 * idx)).isoformat())
        fixtures.append(dict(fixture, bookmaker=source, missing=False, pairs=pairs))
    picks = []
    if price:
        retrieved = datetime.fromisoformat(books[book]['retrieved_at'])
        picks.append(dict(fixture, bookmaker=book, decimal_odds=price, team='Leeds', side='HOME',
                          direction='over', line=line, model_probability=.70,
                          expires_at=(retrieved + timedelta(minutes=5)).isoformat()))
    return dict(window=name, day='2027-01-01', competition='E0', bookmaker='best_available',
                policy='private-e0-higher-probability-v2', research_only=True, publication_allowed=False,
                captured_pairs=sum(row['pairs'] for row in fixtures), books=books, fixtures=fixtures,
                snapshot_offers=picks, offers=[])


class TimingReportTests(TestCase):
    def test_cross_book_price_moves_and_historical_scope(self):
        for price, reason in [(1.85, 'improved'), (1.80, 'unchanged'), (1.75, 'worsened')]:
            first = window('early')
            first['offers'] = [{'unrelated': 'live'}]
            original = deepcopy(first)
            result = compare_windows(first, window('late', 'draftkings', price))
            self.assertEqual(first, original)
            self.assertTrue(result['historical_only'])
            self.assertFalse(result['publication_allowed'])
            self.assertNotIn('offers', result)
            self.assertEqual(result['net_change'], 0)
            self.assertEqual(result['price_changes'][reason], 1)
            pick, = result['retained']
            self.assertTrue(pick['book_changed'])
            self.assertEqual(result['price_changes']['switched_book'], 1)
            self.assertEqual(result['price_changes']['same_book'], 0)
            self.assertEqual(pick['late_minus_early'], round(price - 1.8, 2))
            self.assertEqual(pick['late']['minutes_before_kickoff'], 29.25)
            self.assertEqual(pick['early']['minutes_before_kickoff'], 90)
            self.assertEqual(result, json.loads(json.dumps(result)))

    def test_same_book_move(self):
        result = compare_windows(window('early'), window('late', price=1.88))
        self.assertEqual(result['price_changes']['same_book'], 1)
        self.assertFalse(result['retained'][0]['book_changed'])

    def test_changed_line_direction_and_side_are_not_price_moves(self):
        for change in [dict(line=5.5), dict(direction='under'), dict(side='AWAY', team='Everton')]:
            second = window('late')
            second['snapshot_offers'][0].update(change)
            report = compare_windows(window('early'), second)
            self.assertEqual(len(report['lost']), 1)
            self.assertEqual(len(report['gained']), 1)
            self.assertFalse(report['retained'])
            self.assertEqual(report['net_change'], 0)

    def test_missing_book_or_pair_excludes_apparent_losses_and_price_moves(self):
        for gap in [dict(absent=True), dict(partial=True)]:
            late = window('late', price=None, **gap)
            result = compare_windows(window('early'), late)
            self.assertEqual(result['status'], 'INCOMPLETE_COVERAGE')
            self.assertIsNone(result['net_change'])
            self.assertFalse(result['lost'])
            self.assertEqual(len(result['unconfirmed']), 1)
            result = compare_windows(window('early'), window('late', **gap))
            self.assertEqual(result['price_changes']['excluded'], 1)
            self.assertNotIn('late_minus_early', result['retained'][0])

    def test_full_coverage_distinguishes_new_pick_from_loss(self):
        for first, second, delta in [(None, 1.80, 1), (1.80, None, -1), (None, None, 0)]:
            result = compare_windows(window('early', price=first), window('late', price=second))
            self.assertEqual(result['net_change'], delta)

    def test_missing_window_cannot_be_counted_as_zero_qualifiers(self):
        late = window('late', price=None)
        late.update(fixtures=[], captured_pairs=0)
        for info in late['books'].values():
            info.update(status='NOT_CAPTURED', captured_pairs=0, retrieved_at=None)
        result = compare_windows(window('early'), late)
        self.assertIsNone(result['net_change'])
        self.assertEqual(len(result['unconfirmed']), 1)

    def test_reject_inconsistent_inputs(self):
        for change in [dict(day='2027-01-02'), dict(window='early'), dict(publication_allowed=True),
                       dict(policy='legacy'), dict(captured_pairs=100)]:
            with self.assertRaises(ValueError):
                compare_windows(window('early'), dict(window('late'), **change))
        for change in [dict(team='Unknown'), dict(model_probability=.8), dict(decimal_odds=float('nan')),
                       dict(expires_at='2027-01-02T00:00:00Z'), dict(line=10.5)]:
            late = window('late')
            late['snapshot_offers'][0].update(change)
            with self.assertRaises(ValueError):
                compare_windows(window('early'), late)
        late = window('late')
        late['snapshot_offers'] *= 2
        with self.assertRaises(ValueError):
            compare_windows(window('early'), late)
