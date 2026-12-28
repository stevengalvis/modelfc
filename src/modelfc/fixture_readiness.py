"""Read the sanitized version 1 E1 fixture projection for public display."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import stat
from typing import Any
from zoneinfo import ZoneInfo

LIMIT = 2_000_000
_FRESH_FOR = timedelta(hours=6)
_LONDON = ZoneInfo("Europe/London")
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                        r"(?:\.[0-9]{1,6})?(?:Z|\+00:00)")
_TEAM = re.compile(r"[A-Za-z][A-Za-z .'-]{0,79}")
_ACTIVE = {"IN_PLAY", "PAUSED", "SUSPENDED"}
_STATUSES = _ACTIVE | {"SCHEDULED", "TIMED", "POSTPONED", "CANCELLED", "FINISHED"}


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("INVALID_PROJECTION")


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        raise ValueError("INVALID_TIMESTAMP")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    _require(len(value) == len(pairs))
    return value


def _read_bounded(path: str | Path) -> bytes:
    # Walk by directory descriptor so symlinked ancestors are rejected too.
    parts = Path(path).absolute().parts
    _require(len(parts) > 1 and ".." not in parts)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(parts[0], directory_flags)
    try:
        for component in parts[1:-1]:
            child = os.open(component, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)

    try:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_size <= LIMIT)
        with os.fdopen(os.dup(fd), "rb") as stream:
            raw = stream.read(LIMIT + 1)
    finally:
        os.close(fd)
    _require(len(raw) <= LIMIT)
    return raw


def _validate_fixture(fixture: Any, retrieved: datetime, generated: datetime) -> datetime:
    _require(isinstance(fixture, dict) and set(fixture) == {
        "fixture_id", "home_team", "away_team", "kickoff_utc", "status", "markets",
    })
    fixture_id = fixture["fixture_id"]
    _require(type(fixture_id) is int and fixture_id > 0)

    home, away = fixture["home_team"], fixture["away_team"]
    for team in (home, away):
        _require(isinstance(team, str) and _TEAM.fullmatch(team) is not None and team == team.rstrip())
    _require(home != away)

    kickoff = _timestamp(fixture["kickoff_utc"])
    status = fixture["status"]
    _require(isinstance(status, str) and status in _STATUSES)
    if status in _ACTIVE:
        _require(kickoff <= retrieved)
    if status == "FINISHED":
        _require(kickoff < retrieved)

    markets = fixture["markets"]
    _require(isinstance(markets, list) and len(markets) == 2)
    for market, expected in zip(markets, ("CORNER", "BTTS")):
        _require(isinstance(market, dict) and set(market) == {"market", "state", "frozen_at_utc"})
        _require(market["market"] == expected)
        frozen = market["frozen_at_utc"]
        if market["state"] == "RECORDED":
            freeze_time = _timestamp(frozen)
            _require(freeze_time < kickoff and freeze_time <= generated)
        else:
            _require(market["state"] == "NOT_RECORDED" and frozen is None)
    return kickoff


def _projection(raw: bytes, observed: datetime) -> tuple[dict[str, Any], datetime]:
    saved = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    _require(isinstance(saved, dict) and set(saved) == {
        "version", "generated_at_utc", "calendar_retrieved_at_utc", "fixtures",
    })
    _require(type(saved["version"]) is int and saved["version"] == 1)
    generated = _timestamp(saved["generated_at_utc"])
    retrieved = _timestamp(saved["calendar_retrieved_at_utc"])
    _require(retrieved <= generated <= observed)

    fixtures = saved["fixtures"]
    _require(isinstance(fixtures, list) and len(fixtures) == 552)
    ids, pairs, teams = set(), set(), set()
    order = []
    for fixture in fixtures:
        kickoff = _validate_fixture(fixture, retrieved, generated)
        fixture_id = fixture["fixture_id"]
        pair = (fixture["home_team"], fixture["away_team"])
        _require(fixture_id not in ids and pair not in pairs)
        ids.add(fixture_id)
        pairs.add(pair)
        teams.update(pair)
        order.append((kickoff, fixture_id))
    # With 24 distinct teams and no self-pairings, 552 distinct ordered pairs
    # cover every home/away pairing in the E1 double round robin.
    _require(len(teams) == 24)

    # Legacy exports are ordered by London date then ID. Also accept the
    # public kickoff/ID order, which can differ for matches on the same day.
    legacy_order = [(kickoff.astimezone(_LONDON).date(), fixture_id) for kickoff, fixture_id in order]
    public_order = sorted(order)
    _require(order == public_order or legacy_order == sorted(legacy_order))
    saved["fixtures"] = [fixture for _, fixture in sorted(zip(order, fixtures), key=lambda row: row[0])]
    return saved, retrieved


def public_status(path: str | Path | None = None, *, observed: datetime | None = None) -> dict[str, Any]:
    """Return saved E1 readiness without opening any acquisition or ledger data."""
    observed = observed if observed is not None else datetime.now(timezone.utc)
    if observed.utcoffset() is None:
        raise ValueError("OBSERVATION_TIME_REQUIRES_TIMEZONE")
    observed = observed.astimezone(timezone.utc)
    result = {
        "version": 1, "observed_at_utc": observed.isoformat(),
        "generated_at_utc": None, "calendar_retrieved_at_utc": None,
        "calendar_state": "MISSING", "reason": "PROJECTION_NOT_CONFIGURED",
        "competitions": ["E1", "E0"], "e0_state": "CALENDAR_ADAPTER_REQUIRED",
        "history_coverage": "NOT_ASSESSED", "fixtures": [],
    }
    if not path:
        return result
    try:
        saved, retrieved = _projection(_read_bounded(path), observed)
    except (OSError, ValueError, OverflowError, RecursionError):
        return {**result, "calendar_state": "UNAVAILABLE", "reason": "PROJECTION_UNAVAILABLE"}

    return {
        **result, **saved,
        "calendar_state": "FRESH" if observed - retrieved <= _FRESH_FOR else "STALE",
        "reason": None,
    }
