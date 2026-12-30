"""Offline tests for the aggregate-only shooting comparison."""
from datetime import datetime, timezone
import tempfile
import unittest
from unittest.mock import patch

from modelfc import model_performance, shooting_quality as quality
from modelfc.acquisition_storage import encoded, fingerprint

NOW = datetime(2026, 12, 30, tzinfo=timezone.utc)


def row(**changes):
    goals = dict(btts_brier=.2, over_2_5_brier=.3, team_goal_mae=1)
    value = dict(version=quality.VERSION, state='RESEARCH_ONLY', provider_requests=0,
                 provenance='SUPPLIED', competition='SP1', fixture_id='private-id',
                 scores=dict(goals=goals, recent=dict(goals, btts_brier=.15)),
                 receipt_sha256='a'*64, result_sha256='b'*64)
    return dict(value, **changes)


def raw(*rows, **changes):
    return encoded(dict(dict(competition='SP1', version=quality.VERSION, as_of=NOW.isoformat(),
                             rows=list(rows)), **changes))


class ShootingQuality(unittest.TestCase):
    def test_replay_independent_of_live_inputs(self):
        with tempfile.TemporaryDirectory() as state, patch.object(
                model_performance, '_shooting_projection') as reader:
            result = model_performance.read(state)['recent_shooting']
        reader.assert_not_called()
        spain, italy = result['retrospective']
        self.assertEqual([x['paired_fixtures'] for x in (spain, italy)], [1091, 1091])
        self.assertEqual(spain['metrics']['btts_brier']['delta'], -.00018764)
        self.assertEqual(italy['metrics']['btts_brier']['delta'], .0001966)
        self.assertEqual([r['status'] for r in result['prospective']], ['NOT_PROJECTED']*2)

    def test_paired_isolation_and_privacy(self):
        second = row(fixture_id='other', receipt_sha256='c'*64, result_sha256='d'*64)
        second['scores']['recent']['btts_brier'] = .25
        result = quality.report(lambda league: raw(row(), second), NOW)
        spain, italy = result['prospective']
        self.assertEqual(spain['paired_fixtures'], 2)
        shifted = raw(row(), as_of='2026-12-29T19:00:00-05:00')
        self.assertEqual(quality.report(lambda _: shifted, NOW)['prospective'][0]['as_of'], NOW.isoformat())
        self.assertEqual(spain['metrics']['btts_brier']['delta'], 0)
        self.assertEqual(italy['status'], 'READ_FAILED')
        self.assertNotIn('private-id', str(result))
        self.assertNotIn('a'*64, str(result))
        self.assertEqual(quality.report(lambda league: raw(), NOW)['prospective'][0]['status'],
                         'NO_EVIDENCE')

    def test_reject_invalid_and_duplicate_evidence(self):
        values = [raw(row()) + b' ', raw(row(), as_of='2099-01-01T00:00:00Z'),
                  raw(row(), row()), raw(row(), row(fixture_id='x', result_sha256='c'*64)),
                  raw(row(), row(fixture_id='x', receipt_sha256='c'*64))]
        for change in [dict(provenance='SYNTHETIC'), dict(competition='I1'), dict(extra=True),
                       dict(provider_requests=False), dict(result_sha256='?'), dict(scores={})]:
            values.append(raw(row(**change)))
        for score in [True, -1, 1.1, None]:
            item = row()
            item['scores']['goals']['btts_brier'] = score
            values.append(raw(item))
        for value in values:
            with self.subTest(value=value):
                self.assertEqual(quality.report(lambda _: value, NOW)['prospective'][0]['status'],
                                 'READ_FAILED')

    def test_operator_pin(self):
        data = raw(row())
        with patch.object(model_performance, 'directory', return_value=8), patch.object(
                model_performance.os, 'close'), patch.object(model_performance, 'read_file',
                side_effect=[data, fingerprint(data).encode(), data, b'0'*64]) as read:
            self.assertEqual(model_performance._shooting_projection('SP1'), data)
            self.assertEqual(read.call_args.args[1], 'sp1-recent-shooting.sha256')
            with self.assertRaises(ValueError):
                model_performance._shooting_projection('SP1')
