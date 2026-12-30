"""Opt-in offline planning for single-book tournament requests."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from modelfc.acquisition_planner import LEAGUES, MAX_TOURNAMENTS, Fixture, utc

BOOKMAKERS = ("fanduel", "draftkings")
TOURNAMENT_IDS = tuple(league.tournament_id for league in LEAGUES)
COMPETITIONS = frozenset(league.competition for league in LEAGUES)


def batch_parameters(tournament_ids: Iterable[int], *, bookmaker: str) -> dict[str, str | int]:
    """Build the tournament query for one book and distinct registered IDs."""
    if type(bookmaker) is not str or bookmaker not in BOOKMAKERS:
        raise ValueError("INVALID_BOOKMAKER")
    try:
        ids = tuple(tournament_ids)
    except TypeError:
        raise ValueError("INVALID_TOURNAMENT_IDS") from None
    if (not 1 <= len(ids) <= MAX_TOURNAMENTS
            or any(type(tid) is not int or tid not in TOURNAMENT_IDS for tid in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("INVALID_TOURNAMENT_IDS")
    return {
        "tournamentIds": ",".join(str(tid) for tid in TOURNAMENT_IDS if tid in ids),
        "bookmaker": bookmaker,
        "language": "en",
        "verbosity": 3,
    }


@dataclass(frozen=True)
class CaptureSlot:
    at_utc: datetime
    window: str

    def __post_init__(self):
        object.__setattr__(self, "at_utc", utc(self.at_utc))
        if type(self.window) is not str or not self.window or self.window != self.window.strip():
            raise ValueError("INVALID_CAPTURE_WINDOW")


@dataclass(frozen=True)
class DueObligation:
    fixture: Fixture
    bookmaker: str
    slot: CaptureSlot

    def __post_init__(self):
        if (not isinstance(self.fixture, Fixture)
                or type(self.bookmaker) is not str or self.bookmaker not in BOOKMAKERS
                or not isinstance(self.slot, CaptureSlot)
                or self.slot.at_utc >= self.fixture.kickoff_utc):
            raise ValueError("INVALID_DUE_OBLIGATION")


@dataclass(frozen=True)
class RequestReserve:
    remaining: int
    floor: int

    def __post_init__(self):
        if any(type(value) is not int or value < 0 for value in (self.remaining, self.floor)):
            raise ValueError("INVALID_REQUEST_RESERVE")


@dataclass(frozen=True)
class Batch:
    slot: CaptureSlot
    bookmaker: str
    tournament_ids: tuple[int, ...]
    obligations: tuple[DueObligation, ...]

    @property
    def parameters(self) -> dict[str, str | int]:
        return batch_parameters(self.tournament_ids, bookmaker=self.bookmaker)


@dataclass(frozen=True)
class BatchPlan:
    batches: tuple[Batch, ...]

    @property
    def requests_saved(self) -> int:
        """Savings against one request per tournament, book and capture slot."""
        return sum(len(batch.tournament_ids) - 1 for batch in self.batches)


def plan_batches(
    due: Iterable[DueObligation],
    *,
    entitlements: Mapping[str, Iterable[str]],
    shared_reserve: RequestReserve,
    provider_reserve: RequestReserve,
) -> BatchPlan:
    """Group caller-selected due obligations by exact UTC instant, window and book.

    Entitlements list authorized competition codes per bookmaker. Any uncovered
    obligation or inadequate reserve rejects the whole plan. Each planned request
    costs one unit against each reserve. Planning does not debit either balance.
    """
    if not isinstance(entitlements, Mapping):
        raise ValueError("INVALID_ENTITLEMENTS")
    authorized = {}
    for book, competitions in entitlements.items():
        try:
            codes = frozenset(competitions)
        except TypeError:
            raise ValueError("INVALID_ENTITLEMENTS") from None
        if book not in BOOKMAKERS or codes - COMPETITIONS:
            raise ValueError("INVALID_ENTITLEMENTS")
        authorized[book] = codes

    groups = defaultdict(set)
    identities = {}
    slot_kickoffs = {}
    for obligation in due:
        if not isinstance(obligation, DueObligation):
            raise ValueError("INVALID_DUE_OBLIGATION")
        fixture, book, slot = obligation.fixture, obligation.bookmaker, obligation.slot
        if fixture.competition not in authorized.get(book, ()):
            raise ValueError("MISSING_ENTITLEMENT")
        identity = (fixture.competition, fixture.tournament_id)
        kickoff_key = (slot, fixture.fixture_id)
        if (identities.setdefault(fixture.fixture_id, identity) != identity
                or slot_kickoffs.setdefault(kickoff_key, fixture.kickoff_utc)
                != fixture.kickoff_utc):
            raise ValueError("CONFLICTING_FIXTURE")
        groups[slot, book].add(obligation)

    for name, reserve in (("SHARED", shared_reserve), ("PROVIDER", provider_reserve)):
        if not isinstance(reserve, RequestReserve):
            raise ValueError(f"MISSING_{name}_RESERVE")
        if groups and reserve.remaining - len(groups) < reserve.floor:
            raise ValueError(f"INSUFFICIENT_{name}_RESERVE")

    batches = []
    for slot, book in sorted(groups, key=lambda key: (
        key[0].at_utc, key[0].window, BOOKMAKERS.index(key[1])
    )):
        obligations = groups[slot, book]
        ids = {item.fixture.tournament_id for item in obligations}
        batches.append(Batch(
            slot, book, tuple(tid for tid in TOURNAMENT_IDS if tid in ids),
            tuple(sorted(obligations, key=lambda item: (
                TOURNAMENT_IDS.index(item.fixture.tournament_id),
                item.fixture.kickoff_utc,
                item.fixture.fixture_id,
            ))),
        ))
    return BatchPlan(tuple(batches))
