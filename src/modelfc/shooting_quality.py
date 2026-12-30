"""Aggregate-only paired research. Never combine replay and prospective observations."""
import re
from statistics import fmean

from modelfc.acquisition_storage import encoded
from modelfc.history_coverage import timestamp
from modelfc.providers.oddspapi_saved_response import _json

VERSION = 'si-recent-shooting-v1'
METRICS = ('btts_brier', 'over_2_5_brier', 'team_goal_mae')
ARMS = ('goals', 'recent')
REPLAY_SHA256 = '82b912e3b78e7e55d8b93fc35dd974b3b6ecec392221f7939df238b2f0f8fd93'
# Rounded paired means from the pinned replay. See MODEL_PERFORMANCE_MCP.md.
REFERENCE = {
    'SP1': (1091, (0.24754310, 0.24585879, 0.86342214), (0.24735546, 0.24571144, 0.87098210)),
    'I1': (1091, (0.24910485, 0.25000585, 0.86595301), (0.24930145, 0.24865168, 0.87316045)),
}


def _require(condition):
    if not condition:
        raise ValueError('INVALID_SHOOTING_PROJECTION')


def _summary(competition, count, goals, recent):
    metrics = {
        key: dict(goals=a, recent=b, delta=round(b-a, 8))
        for key, a, b in zip(METRICS, goals, recent, strict=True)
    }
    return dict(competition=competition, paired_fixtures=count, metrics=metrics)


def _prospective(raw, competition, now):
    data = _json(raw)
    _require(encoded(data) == raw and type(data) is dict
             and set(data) == {'competition', 'version', 'as_of', 'rows'}
             and data['competition'] == competition and data['version'] == VERSION
             and type(data['rows']) is list and timestamp(data['as_of']) <= now)
    ids, receipts, results = set(), set(), set()
    rows = data['rows']
    for row in rows:
        _require(type(row) is dict and set(row) == {
            'version', 'state', 'provider_requests', 'competition', 'fixture_id',
            'provenance', 'scores', 'receipt_sha256', 'result_sha256'}
            and row['version'] == VERSION and row['competition'] == competition
            and row['state'] == 'RESEARCH_ONLY' and row['provenance'] == 'SUPPLIED'
            and type(row['provider_requests']) is int and row['provider_requests'] == 0)
        fid = row['fixture_id']
        _require(type(fid) is str and fid == fid.strip() and 0 < len(fid) <= 256 and fid not in ids)
        ids.add(fid)
        for key, seen in (('receipt_sha256', receipts), ('result_sha256', results)):
            pin = row[key]
            _require(type(pin) is str and re.fullmatch('[a-f0-9]{64}', pin) and pin not in seen)
            seen.add(pin)
        scores = row['scores']
        _require(type(scores) is dict and set(scores) == set(ARMS))
        for arm in scores.values():
            _require(type(arm) is dict and set(arm) == set(METRICS))
            for key, value in arm.items():
                _require(type(value) in (float, int) and 0 <= value <= (1000 if key == 'team_goal_mae' else 1))
    if not rows:
        return dict(competition=competition, status='NO_EVIDENCE')
    means = [[round(fmean(row['scores'][arm][k] for row in rows), 8)
              for k in METRICS] for arm in ARMS]
    return dict(_summary(competition, len(rows), *means), status='OPERATOR_PINNED', as_of=timestamp(data['as_of']).isoformat())


def report(reader, now):
    forward = []
    for league in REFERENCE:
        try:
            if reader is None:
                raise FileNotFoundError
            forward.append(_prospective(reader(league), league, now))
        except FileNotFoundError:
            forward.append(dict(competition=league, status='NOT_PROJECTED'))
        except Exception:
            forward.append(dict(competition=league, status='READ_FAILED'))
    return dict(version=VERSION, replay_sha256=REPLAY_SHA256, replay_seasons='2022/23 to 2025/26',
                retrospective=[_summary(k, *v) for k, v in REFERENCE.items()],
                prospective=forward, interpretation='Recent minus goals. Lower is better. Research only.')
