"""Opt-in offline planning for single-book tournament requests."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from modelfc.acquisition_planner import LEAGUES, MAX_TOURNAMENTS, Fixture, utc
from modelfc.corner_prospective_budget import MONTHLY_ALLOWANCE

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
    plan = _group_batches(due, entitlements)
    for name, reserve in (("SHARED", shared_reserve), ("PROVIDER", provider_reserve)):
        if not isinstance(reserve, RequestReserve):
            raise ValueError(f"MISSING_{name}_RESERVE")
        if plan.batches and reserve.remaining - len(plan.batches) < reserve.floor:
            raise ValueError(f"INSUFFICIENT_{name}_RESERVE")

    return plan


def _group_batches(due, entitlements) -> BatchPlan:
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


def simulate_month(
    due: Iterable[DueObligation],
    *,
    month: str,
    entitlements: Mapping[str, Iterable[str]],
    preparation_requests: int,
    protected_requests: int,
    shared_remaining: int | None,
    provider_remaining: int | None,
    buffer: int = 1,
) -> dict:
    """Compare prospective costs of supplied slots in one UTC month (YYYY-MM).

    Supply pending slots only. Preparation is additional to quote demand in both
    scenarios. Protect unrelated outstanding work once, using the higher demand
    across reset horizons. Never assume a rollover or use modeled savings to
    authorize a request. Missing balances keep the projection on HOLD.
    """
    if (type(month) is not str or len(month) != 7 or not month.isascii()
            or month[4] != "-" or not month[:4].isdigit() or month[:4] == "0000"
            or not month[5:].isdigit() or not 1 <= int(month[5:]) <= 12):
        raise ValueError("INVALID_MONTH")
    if (any(type(n) is not int or n < 0 for n in (preparation_requests, protected_requests, buffer))
            or buffer < 1):
        raise ValueError("INVALID_DEMAND_OR_BUFFER")
    balances = {"shared": shared_remaining, "provider": provider_remaining}
    if (any(n is not None and (type(n) is not int or n < 0) for n in balances.values())
            or (shared_remaining is not None and shared_remaining > MONTHLY_ALLOWANCE)):
        raise ValueError("INVALID_REMAINING")

    plan = _group_batches(due, entitlements)
    by_book = {book: dict(unbatched_quotes=0, batched_quotes=0) for book in BOOKMAKERS}
    for batch in plan.batches:
        if batch.slot.at_utc.date().isoformat()[:7] != month:
            raise ValueError("CAPTURE_OUTSIDE_MONTH")
        by_book[batch.bookmaker]["unbatched_quotes"] += len(batch.tournament_ids)
        by_book[batch.bookmaker]["batched_quotes"] += 1

    batched = preparation_requests + len(plan.batches)
    saved = plan.requests_saved
    floor = protected_requests + buffer
    required = floor + batched
    return dict(
        month=month, preparation_requests=preparation_requests, by_bookmaker=by_book,
        unbatched_requests=batched + saved, batched_requests=batched, requests_saved=saved,
        protected_requests=protected_requests, buffer=buffer, quota_floor=floor,
        required_remaining=required,
        balances={key: dict(remaining=n, headroom=None if n is None else n - required,
                            shortfall=None if n is None else max(0, required - n))
                  for key, n in balances.items()},
        status="FITS" if all(n is not None and n >= required for n in balances.values()) else "HOLD",
        authorized=False, provider_requests=0, reservations_written=0,
    )
