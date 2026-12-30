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

    def test_durability_boundaries_both_leagues(self):
        kickoff = NOW + timedelta(minutes=30)
        just_before = kickoff - timedelta(microseconds=1)
        one_us = timedelta(microseconds=1)
        for code in ('SP1', 'I1'):
            with self.subTest(league=code, case='latest_valid_pre_kickoff'):
                e, key, kwargs = inputs(code)
                clock = [NOW, NOW, just_before, just_before]
                with TemporaryDirectory() as root, patch.object(trial.goals, '_now', side_effect=clock):
                    pair = trial.capture(root, e, key, enabled=True, **kwargs)
                    self.assertEqual(pair['state'], 'RECORDED')
                    self.assertEqual(pair['receipt']['observed_at'], just_before.isoformat())
                    self.assertEqual(len(list(Path(root).glob('shotpair-*'))), 1)
                    self.assertEqual(len(list(Path(root).glob('shotreceipt-*'))), 1)
                    self.assertEqual(score(root, pair)['state'], 'RESEARCH_ONLY')

            for label, writing in (
                ('before_frozen_at', NOW - one_us),
                ('at_kickoff', kickoff),
                ('after_kickoff', kickoff + one_us),
            ):
                with self.subTest(league=code, case=f'writing_{label}'):
                    e, key, kwargs = inputs(code)
                    clock = [NOW, NOW, writing]
                    with TemporaryDirectory() as root, patch.object(trial.goals, '_now', side_effect=clock):
                        with self.assertRaisesRegex(ValueError, 'WINDOW_CLOSED'):
                            trial.capture(root, e, key, enabled=True, **kwargs)
                        self.assertFalse(list(Path(root).iterdir()))

            for label, observed in (
                ('rollback_1us', just_before - one_us),
                ('at_kickoff', kickoff),
                ('after_kickoff', kickoff + one_us),
            ):
                with self.subTest(league=code, case=f'observed_{label}'):
                    e, key, kwargs = inputs(code)
                    clock = [NOW, NOW, just_before, observed]
                    with TemporaryDirectory() as root, patch.object(trial.goals, '_now', side_effect=clock):
                        with self.assertRaisesRegex(ValueError, 'DURABILITY_UNCONFIRMED'):
                            trial.capture(root, e, key, enabled=True, **kwargs)
                        self.assertFalse(list(Path(root).glob('shotreceipt-*')))
                        self.assertEqual(len(list(Path(root).glob('shotpair-*'))), 1)

            for label, tampered_at in (
                ('before_frozen_at', NOW - one_us),
                ('at_kickoff', kickoff),
            ):
                with self.subTest(league=code, case=f'settle_tampered_{label}'):
                    args = inputs(code)
                    with TemporaryDirectory() as root:
                        pair = freeze(root, args)
                        receipt_key = pair['receipt']['key']
                        tampered = dict(pair['receipt'], observed_at=tampered_at.isoformat())
                        rpath = Path(root) / f'shotreceipt-{receipt_key}.json'
                        rpath.chmod(0o600)
                        rpath.write_bytes(encoded({'sha256': fingerprint(encoded(tampered)), 'record': tampered}))
                        forged = dict(pair, receipt=tampered, receipt_sha256=fingerprint(encoded(tampered)))
                        with self.assertRaisesRegex(ValueError, 'PAIR_IDENTITY_REJECTED'):
                            score(root, forged)

    def test_changed_inputs_on_replay_no_overwrite(self):
        for code in ('SP1', 'I1'):
            with self.subTest(league=code), TemporaryDirectory() as root:
                args = inputs(code)
                pair = freeze(root, args)
                key = pair['receipt']['key']
                pair_path = Path(root) / f'shotpair-{key}.json'
                receipt_path = Path(root) / f'shotreceipt-{key}.json'
                pair_bytes = pair_path.read_bytes()
                receipt_bytes = receipt_path.read_bytes()

                self.assertEqual(pair, freeze(root, args))
                self.assertEqual(pair_path.read_bytes(), pair_bytes)
                self.assertEqual(receipt_path.read_bytes(), receipt_bytes)

                changed_shots = inputs(
                    code,
                    change=lambda lines: lines.__setitem__(1, lines[1].replace(',10,8,4,3', ',11,8,4,3')),
                )
                with self.assertRaisesRegex(ValueError, 'RECORD_CONFLICT'):
                    freeze(root, changed_shots)
                self.assertEqual(pair_path.read_bytes(), pair_bytes)
                self.assertEqual(receipt_path.read_bytes(), receipt_bytes)

                with self.assertRaisesRegex(ValueError, 'RECORD_CONFLICT'):
                    freeze(root, args, NOW + timedelta(seconds=5))
                self.assertEqual(pair_path.read_bytes(), pair_bytes)
                self.assertEqual(receipt_path.read_bytes(), receipt_bytes)

                scored = score(root, pair)
                self.assertEqual(scored['state'], 'RESEARCH_ONLY')
                self.assertEqual(scored['competition'], code)

    def test_cross_league_receipt_substitution(self):
        def result_raw(root, pair):
            key = pair['receipt']['key']
            stored = json.loads((Path(root) / f'shotpair-{key}.json').read_bytes())['record']
            f = stored['baseline']['frozen']['fixture']
            fixture = totals.GoalFixture(**dict(f, kickoff=trial.timestamp(f['kickoff'])))
            final = totals.GoalObservation(
                fixture,
                2,
                1,
                fixture.kickoff + timedelta(hours=2),
                fixture.kickoff + timedelta(hours=3),
                'c' * 64,
            )
            return encoded(totals._wire(asdict(final)))

        with TemporaryDirectory() as sp1_root, TemporaryDirectory() as i1_root:
            sp1_pair = freeze(sp1_root, inputs('SP1'))
            i1_pair = freeze(i1_root, inputs('I1'))
            self.assertNotEqual(sp1_pair['receipt']['key'], i1_pair['receipt']['key'])

            sp1_final = result_raw(sp1_root, sp1_pair)
            i1_final = result_raw(i1_root, i1_pair)

            with patch.object(trial.outcomes, '_now', return_value=NOW + timedelta(hours=4)):
                with self.assertRaisesRegex(ValueError, 'RECEIPT_MISSING'):
                    trial.settle(
                        sp1_root,
                        i1_pair['receipt'],
                        i1_pair['receipt_sha256'],
                        i1_final,
                        result_sha256=fingerprint(i1_final),
                        season=2026,
                        enabled=True,
                    )
                with self.assertRaisesRegex(ValueError, 'RECEIPT_MISSING'):
                    trial.settle(
                        i1_root,
                        sp1_pair['receipt'],
                        sp1_pair['receipt_sha256'],
                        sp1_final,
                        result_sha256=fingerprint(sp1_final),
                        season=2026,
                        enabled=True,
                    )
                with self.assertRaisesRegex(ValueError, 'RECEIPT_CHANGED'):
                    trial.settle(
                        sp1_root,
                        i1_pair['receipt'],
                        sp1_pair['receipt_sha256'],
                        sp1_final,
                        result_sha256=fingerprint(sp1_final),
                        season=2026,
                        enabled=True,
                    )
                with self.assertRaisesRegex(ValueError, 'RECEIPT_CHANGED'):
                    trial.settle(
                        i1_root,
                        sp1_pair['receipt'],
                        i1_pair['receipt_sha256'],
                        i1_final,
                        result_sha256=fingerprint(i1_final),
                        season=2026,
                        enabled=True,
                    )
                with self.assertRaises(ValueError):
                    trial.settle(
                        sp1_root,
                        sp1_pair['receipt'],
                        sp1_pair['receipt_sha256'],
                        i1_final,
                        result_sha256=fingerprint(i1_final),
                        season=2026,
                        enabled=True,
                    )

                sp1_key = sp1_pair['receipt']['key']
                i1_key = i1_pair['receipt']['key']
                sp1_pair_path = Path(sp1_root) / f'shotpair-{sp1_key}.json'
                original_sp1_bytes = sp1_pair_path.read_bytes()
                sp1_pair_path.chmod(0o600)
                sp1_pair_path.write_bytes((Path(i1_root) / f'shotpair-{i1_key}.json').read_bytes())
                with self.assertRaisesRegex(ValueError, 'PAIR_REJECTED'):
                    trial.settle(
                        sp1_root,
                        sp1_pair['receipt'],
                        sp1_pair['receipt_sha256'],
                        sp1_final,
                        result_sha256=fingerprint(sp1_final),
                        season=2026,
                        enabled=True,
                    )
                sp1_pair_path.write_bytes(original_sp1_bytes)
                self.assertEqual(score(sp1_root, sp1_pair)['competition'], 'SP1')
                self.assertEqual(score(i1_root, i1_pair)['competition'], 'I1')

    def test_capture_rejects_same_day_and_future_history(self):
        for code in ('SP1', 'I1'):
            for delta in (0, 1):
                target_day = NOW.date() + timedelta(days=delta)
                with self.subTest(league=code, delta_days=delta), TemporaryDirectory() as root:
                    def bump_date(lines, d=target_day):
                        parts = lines[-1].split(',')
                        parts[1] = f'{d:%d/%m/%Y}'
                        lines[-1] = ','.join(parts)

                    args = inputs(code, change=bump_date)
                    with self.assertRaises(ValueError):
                        freeze(root, args)
                    self.assertFalse(list(Path(root).iterdir()))

    @staticmethod
    def _result_wire(
        root,
        pair,
        *,
        fixture_overrides=None,
        home_goals=2,
        away_goals=1,
        completed_at=None,
        retrieved_at=None,
    ):
        key = pair['receipt']['key']
        stored = json.loads((Path(root) / f'shotpair-{key}.json').read_bytes())['record']
        f = dict(stored['baseline']['frozen']['fixture'])
        if fixture_overrides:
            f.update(fixture_overrides)
        kickoff = trial.timestamp(f['kickoff'])
        done = kickoff + timedelta(hours=2) if completed_at is None else completed_at
        seen = kickoff + timedelta(hours=3) if retrieved_at is None else retrieved_at
        payload = dict(
            fixture=f,
            home_goals=home_goals,
            away_goals=away_goals,
            completed_at=done,
            retrieved_at=seen,
            source_sha256='c' * 64,
            period='REGULATION',
            status='FT',
        )
        return encoded(totals._wire(payload))

    def test_wrong_league_final_with_matching_fixture_id(self):
        for code, other in (('SP1', 'I1'), ('I1', 'SP1')):
            with self.subTest(league=code, wrong_league=other), TemporaryDirectory() as root, patch(
                'socket.socket', side_effect=AssertionError('network')
            ):
                pair = freeze(root, inputs(code))
                before = {p.name: p.read_bytes() for p in Path(root).iterdir()}
                raw = self._result_wire(root, pair, fixture_overrides={'competition': other})
                with patch.object(trial.outcomes, '_now', return_value=NOW + timedelta(hours=4)):
                    with self.assertRaisesRegex(ValueError, 'SETTLEMENT_IDENTITY_REJECTED'):
                        trial.settle(
                            root,
                            pair['receipt'],
                            pair['receipt_sha256'],
                            raw,
                            result_sha256=fingerprint(raw),
                            season=2026,
                            enabled=True,
                        )
                self.assertEqual(before, {p.name: p.read_bytes() for p in Path(root).iterdir()})

    def test_wrong_result_pin(self):
        for code in ('SP1', 'I1'):
            with self.subTest(league=code), TemporaryDirectory() as root, patch(
                'socket.socket', side_effect=AssertionError('network')
            ):
                pair = freeze(root, inputs(code))
                before = {p.name: p.read_bytes() for p in Path(root).iterdir()}
                raw = self._result_wire(root, pair)
                altered = self._result_wire(root, pair, home_goals=1, away_goals=1)
                for case, bad_pin in (('wrong_hex', 'd' * 64), ('other_result', fingerprint(altered))):
                    with self.subTest(pin=case), patch.object(
                        trial.outcomes, '_now', return_value=NOW + timedelta(hours=4)
                    ):
                        with self.assertRaisesRegex(ValueError, 'RESULT_PIN_REJECTED'):
                            trial.settle(
                                root,
                                pair['receipt'],
                                pair['receipt_sha256'],
                                raw,
                                result_sha256=bad_pin,
                                season=2026,
                                enabled=True,
                            )
                self.assertEqual(before, {p.name: p.read_bytes() for p in Path(root).iterdir()})

    def test_impossible_chronology(self):
        for code in ('SP1', 'I1'):
            with self.subTest(league=code), TemporaryDirectory() as root, patch(
                'socket.socket', side_effect=AssertionError('network')
            ):
                pair = freeze(root, inputs(code))
                key = pair['receipt']['key']
                stored = json.loads((Path(root) / f'shotpair-{key}.json').read_bytes())['record']
                kickoff = trial.timestamp(stored['baseline']['frozen']['fixture']['kickoff'])
                before = {p.name: p.read_bytes() for p in Path(root).iterdir()}
                cases = (
                    ('completed_at_kickoff', kickoff, kickoff + timedelta(hours=3), 'RESULT_CHRONOLOGY_REJECTED'),
                    (
                        'completed_before_kickoff',
                        kickoff - timedelta(minutes=1),
                        kickoff + timedelta(hours=3),
                        'RESULT_CHRONOLOGY_REJECTED',
                    ),
                    (
                        'retrieved_before_completed',
                        kickoff + timedelta(hours=2),
                        kickoff + timedelta(hours=1),
                        'RESULT_CHRONOLOGY_REJECTED',
                    ),
                    (
                        'retrieved_after_settlement',
                        kickoff + timedelta(hours=2),
                        NOW + timedelta(hours=5),
                        'SETTLEMENT_RESULT_NOT_YET_KNOWN',
                    ),
                )
                for label, completed_at, retrieved_at, expected in cases:
                    with self.subTest(case=label):
                        raw = self._result_wire(
                            root, pair, completed_at=completed_at, retrieved_at=retrieved_at
                        )
                        with patch.object(trial.outcomes, '_now', return_value=NOW + timedelta(hours=4)):
                            with self.assertRaisesRegex(ValueError, expected):
                                trial.settle(
                                    root,
                                    pair['receipt'],
                                    pair['receipt_sha256'],
                                    raw,
                                    result_sha256=fingerprint(raw),
                                    season=2026,
                                    enabled=True,
                                )
                self.assertEqual(before, {p.name: p.read_bytes() for p in Path(root).iterdir()})

    def test_repeat_scoring_without_refitting(self):
        for code in ('SP1', 'I1'):
            with self.subTest(league=code), TemporaryDirectory() as root, patch(
                'socket.socket', side_effect=AssertionError('network')
            ):
                pair = freeze(root, inputs(code))
                before = {p.name: p.read_bytes() for p in Path(root).iterdir()}
                with (
                    patch.object(trial.goals, 'consume', side_effect=AssertionError('refit')),
                    patch.object(trial, 'paired', side_effect=AssertionError('refit')),
                ):
                    first = score(root, pair)
                    second = score(root, pair)
                self.assertEqual(first, second)
                self.assertEqual(first['state'], 'RESEARCH_ONLY')
                self.assertEqual(first['provider_requests'], 0)
                self.assertEqual(first['competition'], code)
                self.assertEqual(first['provenance'], 'SYNTHETIC')
                self.assertEqual(first['receipt_sha256'], pair['receipt_sha256'])
                self.assertEqual(before, {p.name: p.read_bytes() for p in Path(root).iterdir()})


class TestSeason(unittest.TestCase):
    @staticmethod
    def replay(change=None, year=2026, code='SP1', retrieved_at=NOW):
        rows = ['Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HS,AS,HST,AST']
        for i in range(101):
            day = NOW.date() - timedelta(days=100 - i)
            shots = '10,8,4,3' if i < 95 else '20,8,8,3'
            rows.append(f'{code},{day:%d/%m/%Y},Home,Away,2,1,H,{shots}')
        if change:
            change(rows)
        raw = ('\n'.join(rows) + '\n').encode()
        source = (f'{code}_2627.csv', raw, fingerprint(raw), retrieved_at)
        return trial.replay_season(code, source, year=year, observed_at=NOW + timedelta(days=365))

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

    def test_no_lookahead_both_leagues(self):
        next_day = NOW.date() + timedelta(days=1)
        for code in ('SP1', 'I1'):
            with self.subTest(league=code):
                base = self.replay(code=code)
                self.assertEqual(base['eligible'], 1)
                changed_current = self.replay(
                    lambda r: r.__setitem__(-1, r[-1].replace('2,1,H,20,8,8,3', '0,5,A,0,0,0,0')),
                    code=code,
                )
                self.assertEqual(
                    base['samples'][0]['predictions'], changed_current['samples'][0]['predictions']
                )
                with self.assertRaisesRegex(ValueError, 'SOURCE_CHRONOLOGY_REJECTED'):
                    self.replay(
                        lambda r, c=code: r.append(f'{c},{next_day:%d/%m/%Y},Home,Away,4,4,D,30,30,15,15'),
                        code=code,
                    )
                with_future = self.replay(
                    lambda r, c=code: r.append(f'{c},{next_day:%d/%m/%Y},Home,Away,4,4,D,30,30,15,15'),
                    code=code,
                    retrieved_at=NOW + timedelta(days=2),
                )
                self.assertEqual(with_future['eligible'], 2)
                self.assertEqual(
                    base['samples'][0]['predictions'], with_future['samples'][0]['predictions']
                )

    def test_missing_does_not_turn_into_zero(self):
        def replace(rows, v):
            rows[1] = rows[1].replace('10,8,4,3', v)

        with self.assertRaises(ValueError):
            self.replay(lambda rows: replace(rows, ',8,0,3'))
        self.assertEqual(self.replay(lambda rows: replace(rows, '0,8,0,3'))['eligible'], 1)
