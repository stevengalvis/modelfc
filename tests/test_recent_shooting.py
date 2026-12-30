import json
import unittest
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from modelfc import goal_totals as totals, recent_shooting as trial
from modelfc.acquisition_storage import encoded, fingerprint
from tests.test_spain_italy_goals import NOW, sample, evidence


def inputs(code='SP1', change=None):
    native, mapping, history, fixture_id = sample(code)
    lines = history.decode().splitlines()
    lines = [lines[0] + ',HS,AS,HST,AST'] + [line + ',10,8,4,3' for line in lines[1:]]
    if change:
        change(lines)
    e, raw, at = evidence(native, mapping, ('\n'.join(lines) + '\n').encode())
    return e, fixture_id, dict(native=raw, native_sha256=fingerprint(raw), native_retrieved_at=at)


def freeze(root, args, when=NOW):
    e, key, kwargs = args
    with patch.object(trial.goals, '_now', return_value=when):
        return trial.capture(root, e, key, enabled=True, **kwargs)


def score(root, pair, *, changed=False):
    key = pair['receipt']['key']
    stored = json.loads((Path(root) / f'shotpair-{key}.json').read_bytes())['record']
    f = stored['baseline']['frozen']['fixture']
    if changed:
        f['fixture_id'] = '99'
    fixture = totals.GoalFixture(**dict(f, kickoff=trial.timestamp(f['kickoff'])))
    final = totals.GoalObservation(
        fixture,
        2,
        1,
        fixture.kickoff + timedelta(hours=2),
        fixture.kickoff + timedelta(hours=3),
        'c' * 64,
    )
    raw = encoded(totals._wire(asdict(final)))
    with patch.object(trial.outcomes, '_now', return_value=NOW + timedelta(hours=4)):
        return trial.settle(
            root,
            pair['receipt'],
            pair['receipt_sha256'],
            raw,
            result_sha256=fingerprint(raw),
            season=2026,
            enabled=True,
        )


class TestRecent(unittest.TestCase):
    def test_disabled(self):
        self.assertEqual(trial.capture(None, None, None)['state'], 'DISABLED')
        self.assertEqual(
            trial.settle(None, None, None, None, result_sha256=None, season=None)['state'], 'DISABLED'
        )

    def test_both_leagues_and_replay(self):
        for code in ('SP1', 'I1'):
            with self.subTest(league=code), TemporaryDirectory() as root, patch(
                'socket.socket', side_effect=AssertionError('network')
            ):
                args = inputs(code)
                pair = freeze(root, args)
                self.assertEqual(pair, freeze(root, args))
                self.assertEqual(pair['provider_requests'], 0)
                self.assertEqual(pair['provenance'], 'SYNTHETIC')
                self.assertAlmostEqual(pair['forecasts']['goals']['home'], 1)
                self.assertAlmostEqual(pair['forecasts']['recent']['home'], 1)
                with patch.object(trial.goals, 'consume', side_effect=AssertionError('refit')):
                    scored = score(root, pair)
                    self.assertEqual(scored, score(root, pair))
                    self.assertEqual(scored['competition'], code)
                    for arm, p in pair['forecasts'].items():
                        self.assertAlmostEqual(scored['scores'][arm]['btts_brier'], (1 - p['btts']) ** 2)
                        self.assertAlmostEqual(
                            scored['scores'][arm]['over_2_5_brier'], (1 - p['over_2_5']) ** 2
                        )
                    with self.assertRaisesRegex(ValueError, 'IDENTITY'):
                        score(root, pair, changed=True)
                    with self.assertRaisesRegex(ValueError, 'RECEIPT'):
                        score(root, dict(pair, receipt_sha256='b' * 64))

    def test_late_or_replaced_history(self):
        with TemporaryDirectory() as root:
            args = inputs()
            with self.assertRaises(ValueError):
                freeze(root, args, NOW + timedelta(minutes=31))
            self.assertFalse(list(Path(root).iterdir()))
            pair = freeze(root, args)
            with self.assertRaises(ValueError):
                freeze(root, args, NOW + timedelta(seconds=5))
            self.assertEqual(score(root, pair)['state'], 'RESEARCH_ONLY')

    def test_rollback_or_late_write_never_receipted(self):
        e, key, kwargs = inputs()
        for observed in (NOW, NOW + timedelta(minutes=30)):
            clock = [NOW, NOW, NOW + timedelta(seconds=1), observed]
            with TemporaryDirectory() as root, patch.object(trial.goals, '_now', side_effect=clock):
                with self.assertRaisesRegex(ValueError, 'DURABILITY_UNCONFIRMED'):
                    trial.capture(root, e, key, enabled=True, **kwargs)
                self.assertFalse(list(Path(root).glob('shotreceipt-*')))
                self.assertEqual(len(list(Path(root).glob('shotpair-*'))), 1)

    def test_missing_and_impossible(self):
        for bad in (',,8,4,3', ',3,8,4,3'):
            with self.subTest(case=bad), TemporaryDirectory() as root:
                args = inputs(
                    change=lambda lines: lines.__setitem__(1, lines[1].replace(',10,8,4,3', bad))
                )
                with self.assertRaises(ValueError):
                    freeze(root, args)
                self.assertFalse(list(Path(root).iterdir()))


class TestSeason(unittest.TestCase):
    @staticmethod
    def replay(change=None, year=2026):
        rows = ['Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HS,AS,HST,AST']
        for i in range(101):
            day = NOW.date() - timedelta(days=100 - i)
            shots = '10,8,4,3' if i < 95 else '20,8,8,3'
            rows.append(f'SP1,{day:%d/%m/%Y},Home,Away,2,1,H,{shots}')
        if change:
            change(rows)
        raw = ('\n'.join(rows) + '\n').encode()
        source = ('SP1_2627.csv', raw, fingerprint(raw), NOW)
        return trial.replay_season('SP1', source, year=year, observed_at=NOW + timedelta(days=365))

    def test_season_century(self):
        with self.assertRaisesRegex(ValueError, 'TRIAL_SOURCE_REJECTED'):
            self.replay(year=1926)

    def test_last_five_and_current_fixture_excluded(self):
        out = self.replay()
        self.assertEqual(out['eligible'], 1)
        p = out['samples'][0]['predictions']
        self.assertAlmostEqual(p['goals']['home'], 2.0)
        self.assertAlmostEqual(p['recent']['home'], 1.0 + (20 + 10.5) / (2 * 10.5))
        self.assertAlmostEqual(p['recent']['away'], 1.0)
        changed = self.replay(lambda r: r.__setitem__(-1, r[-1].replace('20,8,8,3', '0,0,0,0')))
        self.assertEqual(out['samples'], changed['samples'])
        reordered = self.replay(lambda r: r.__setitem__(slice(1, None), r[:0:-1]))
        self.assertEqual(out['samples'], reordered['samples'])

    def test_missing_does_not_turn_into_zero(self):
        def replace(rows, v):
            rows[1] = rows[1].replace('10,8,4,3', v)

        with self.assertRaises(ValueError):
            self.replay(lambda rows: replace(rows, ',8,0,3'))
        self.assertEqual(self.replay(lambda rows: replace(rows, '0,8,0,3'))['eligible'], 1)
