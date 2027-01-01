"""Durable UTC-calendar-month request accounting for prospective collection."""

from datetime import date, datetime, timezone
import json
import os
from pathlib import Path


from modelfc import oddspapi_quota as quota

MONTHLY_ALLOWANCE = 180  # Historic enrollment contract.
EVENT_VERSION = 1


class BudgetError(ValueError):
    """Fixed-code budget integrity or enrollment failure."""


def month_bounds(day: date) -> tuple[date, date]:
    start = day.replace(day=1)
    end = date(start.year + (start.month == 12), 1 if start.month == 12 else start.month + 1, 1)
    return start, end


def validate_calendar_control(control: dict) -> None:
    budget = control.get("budget")
    if control.get("version") != 2 or not isinstance(budget, dict):
        raise BudgetError("CONTROL_INVALID")
    allowance = budget.get("monthly_allowance")
    if type(allowance) is not int or allowance not in (MONTHLY_ALLOWANCE, quota.INTERNAL_CAP):
        raise BudgetError("CONTROL_INVALID")
    expected_budget = {"kind": "UTC_CALENDAR_MONTH", "monthly_allowance": allowance}
    if set(budget) not in (set(expected_budget), {*expected_budget, "transitional_period"}):
        raise BudgetError("CONTROL_INVALID")
    if any(budget.get(name) != value for name, value in expected_budget.items()):
        raise BudgetError("CONTROL_INVALID")
    period = control.get("period")
    if not isinstance(period, dict) or set(period) != {"start", "end", "allowance", "reserved"}:
        raise BudgetError("CONTROL_INVALID")
    try:
        start, end = date.fromisoformat(period["start"]), date.fromisoformat(period["end"])
    except (TypeError, ValueError):
        raise BudgetError("CONTROL_INVALID") from None
    transitional = budget.get("transitional_period")
    if transitional is None:
        valid_dates = month_bounds(start) == (start, end)
    else:
        valid_dates = (isinstance(transitional, dict)
                       and set(transitional) == {"start", "end", "enrolled_reserved"}
                       and transitional["start"] == period["start"]
                       and transitional["end"] == period["end"]
                       and type(transitional["enrolled_reserved"]) is int
                       and 0 <= transitional["enrolled_reserved"] <= period["reserved"]
                       and start < end and month_bounds(start)[1] == end)
    if not valid_dates or period["allowance"] != allowance:
        raise BudgetError("CONTROL_INVALID")
    if type(period["reserved"]) is not int or not 0 <= period["reserved"] <= allowance:
        raise BudgetError("CONTROL_INVALID")


def _event_directory(control_path: Path) -> Path:
    return control_path.parent / "budget-events"


def _event_path(control_path: Path, event_id: str) -> Path:
    if not event_id or any(character not in "abcdefghijklmnopqrstuvwxyz0123456789:-" for character in event_id):
        raise BudgetError("CONTROL_INVALID")
    return _event_directory(control_path) / f"{event_id}.json"


def _validate_event(value: object, expected: dict | None = None) -> dict:
    fields = {"version", "event_id", "event_type", "recorded_at_utc", "before", "after"}
    if not isinstance(value, dict) or set(value) not in (fields, fields | {"reset_evidence"}):
        raise BudgetError("CONTROL_INVALID")
    if value["version"] != EVENT_VERSION or value["event_type"] not in ("ENROLLMENT", "MONTH_ROLLOVER", "POLICY_CHANGE"):
        raise BudgetError("CONTROL_INVALID")
    try:
        timestamp = datetime.fromisoformat(value["recorded_at_utc"].replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        raise BudgetError("CONTROL_INVALID") from None
    if timestamp.tzinfo is None:
        raise BudgetError("CONTROL_INVALID")
    for name in ("before", "after"):
        period = value[name]
        if not isinstance(period, dict) or set(period) != {"start", "end", "allowance", "reserved"}:
            raise BudgetError("CONTROL_INVALID")
        try:
            start, end = date.fromisoformat(period["start"]), date.fromisoformat(period["end"])
        except (TypeError, ValueError):
            raise BudgetError("CONTROL_INVALID") from None
        if start >= end or type(period["allowance"]) is not int or type(period["reserved"]) is not int:
            raise BudgetError("CONTROL_INVALID")
        if not 0 <= period["reserved"] <= period["allowance"]:
            raise BudgetError("CONTROL_INVALID")
    before, after = value["before"], value["after"]
    before_start, before_end = date.fromisoformat(before["start"]), date.fromisoformat(before["end"])
    after_start, after_end = date.fromisoformat(after["start"]), date.fromisoformat(after["end"])
    if value["event_type"] == "ENROLLMENT":
        if (before["start"] != after["start"] or before["end"] != after["end"]
                or month_bounds(before_start)[1] != before_end
                or before["allowance"] >= MONTHLY_ALLOWANCE
                or after["allowance"] != MONTHLY_ALLOWANCE
                or before["reserved"] != after["reserved"]):
            raise BudgetError("CONTROL_INVALID")
    elif value["event_type"] == "POLICY_CHANGE":
        if (before["allowance"] != MONTHLY_ALLOWANCE
                or after != dict(before, allowance=quota.INTERNAL_CAP)):
            raise BudgetError("CONTROL_INVALID")
    elif (before["allowance"] not in (MONTHLY_ALLOWANCE, quota.INTERNAL_CAP)
          or after["allowance"] != before["allowance"]
          or after["reserved"] != 0 or month_bounds(after_start) != (after_start, after_end)
          or before_end > after_start):
        raise BudgetError("CONTROL_INVALID")
    requires_reset = value["event_type"] == "MONTH_ROLLOVER" and after["allowance"] == quota.INTERNAL_CAP
    if requires_reset:
        if not quota.valid_reset(value.get("reset_evidence"), before_start, after_start, now=timestamp):
            raise BudgetError("CONTROL_INVALID")
    elif "reset_evidence" in value:
        raise BudgetError("CONTROL_INVALID")
    if expected is not None:
        for name in ("event_id", "event_type", "before", "after"):
            if value[name] != expected[name]:
                raise BudgetError("CONTROL_INVALID")
    return value


def validate_events(control_path: Path) -> list[dict]:
    directory = _event_directory(control_path)
    if not directory.exists():
        return []
    if directory.is_symlink() or not directory.is_dir():
        raise BudgetError("CONTROL_INVALID")
    events = []
    for path in directory.iterdir():
        if path.is_symlink() or not path.is_file() or path.suffix != ".json":
            raise BudgetError("CONTROL_INVALID")
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise BudgetError("CONTROL_INVALID") from None
        events.append(_validate_event(value))
        if path != _event_path(control_path, value["event_id"]):
            raise BudgetError("CONTROL_INVALID")
    return events


def _publish_event(control_path: Path, event: dict) -> None:
    path = _event_path(control_path, event["event_id"])
    if path.parent.exists() and (path.parent.is_symlink() or not path.parent.is_dir()):
        raise BudgetError("CONTROL_INVALID")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = json.dumps(event, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise BudgetError("CONTROL_INVALID") from None
        _validate_event(existing, event)
        return
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def enroll(control_path: Path, control: dict, *, expected_allowance: int,
           expected_reserved: int, now: datetime, save) -> None:
    """Explicitly enroll one active pilot period without refunding reservations."""
    if control.get("version") != 1 or "budget" in control:
        raise BudgetError("ENROLLMENT_INVALID")
    today = now.astimezone(timezone.utc).date()
    period = control.get("period")
    if not isinstance(period, dict) or set(period) != {"start", "end", "allowance", "reserved"}:
        raise BudgetError("ENROLLMENT_INVALID")
    try:
        start, end = date.fromisoformat(period["start"]), date.fromisoformat(period["end"])
    except (TypeError, ValueError):
        raise BudgetError("ENROLLMENT_INVALID") from None
    expected = {"start": start.isoformat(), "end": end.isoformat(),
                "allowance": expected_allowance, "reserved": expected_reserved}
    if (period != expected or not start <= today < end or month_bounds(today)[1] != end
            or month_bounds(start)[1] != end
            or not 0 <= expected_reserved <= expected_allowance < MONTHLY_ALLOWANCE):
        raise BudgetError("ENROLLMENT_INVALID")
    after = dict(expected, allowance=MONTHLY_ALLOWANCE)
    event = {"version": EVENT_VERSION, "event_id": f"enrollment:{start:%Y-%m}",
             "event_type": "ENROLLMENT", "recorded_at_utc": now.astimezone(timezone.utc).isoformat(),
             "before": expected, "after": after}
    _publish_event(control_path, event)
    control["version"] = 2
    control["budget"] = {"kind": "UTC_CALENDAR_MONTH", "monthly_allowance": MONTHLY_ALLOWANCE,
                         "transitional_period": {"start": period["start"], "end": period["end"],
                                                 "enrolled_reserved": expected_reserved}}
    control["period"] = after
    save(control_path, control)


def upgrade_policy(control_path, control, *, expected_reserved, now, save):
    """Advance the cap for the current period, preserving all reservations."""
    validate_calendar_control(control)
    before = control["period"]
    if (before["allowance"] != MONTHLY_ALLOWANCE
            or month_bounds(date.fromisoformat(before["start"])) !=
            (date.fromisoformat(before["start"]), date.fromisoformat(before["end"]))
            or type(expected_reserved) is not int or before["reserved"] != expected_reserved
            or not before["start"] <= now.astimezone(timezone.utc).date().isoformat() < before["end"]):
        raise BudgetError("ENROLLMENT_INVALID")
    rollover_if_needed(control_path, control, now=now, save=save)
    sample = quota.refresh(control_path, now=now, save=save)
    quota.headroom(before, sample, now=now)
    after = dict(before, allowance=quota.INTERNAL_CAP)
    event = {"version": EVENT_VERSION, "event_id": f"policy:{before['start'][:7]}",
             "event_type": "POLICY_CHANGE", "recorded_at_utc": now.astimezone(timezone.utc).isoformat(),
             "before": dict(before), "after": after}
    _publish_event(control_path, event)
    control["period"] = after
    control["budget"] = {"kind": "UTC_CALENDAR_MONTH", "monthly_allowance": quota.INTERNAL_CAP}
    save(control_path, control)


def rollover_if_needed(control_path: Path, control: dict, *, now: datetime, save) -> bool:
    """Advance an enrolled budget directly to the current UTC month, once."""
    validate_calendar_control(control)
    events = validate_events(control_path)
    today = now.astimezone(timezone.utc).date()
    current_start, current_end = month_bounds(today)
    period = control["period"]
    old_start, old_end = date.fromisoformat(period["start"]), date.fromisoformat(period["end"])
    transitional = "transitional_period" in control["budget"]
    expected_event_type = "ENROLLMENT" if transitional else "MONTH_ROLLOVER"
    expected_event_reserved = (control["budget"]["transitional_period"]["enrolled_reserved"]
                               if transitional else 0)
    matching = [event for event in events if (event["event_type"] == expected_event_type
                    or period["allowance"] == quota.INTERNAL_CAP and event["event_type"] == "POLICY_CHANGE")
                and event["after"]["start"] == period["start"]
                and event["after"]["end"] == period["end"]
                and event["after"]["allowance"] == period["allowance"]
                and (event["after"]["reserved"] == expected_event_reserved
                     or event["event_type"] == "POLICY_CHANGE" and event["after"]["reserved"] <= period["reserved"])]
    if len(matching) != 1:
        raise BudgetError("CONTROL_INVALID")
    if old_start <= today < old_end:
        return False
    if today < old_start:
        raise BudgetError("CONTROL_INVALID")
    reset_evidence = None
    if period["allowance"] == quota.INTERNAL_CAP:
        try:
            reset_evidence = quota.confirm_reset(control_path, old_start, current_start, now=now)
        except quota.QuotaError as error:
            raise BudgetError(str(error)) from None
    after = {"start": current_start.isoformat(), "end": current_end.isoformat(),
             "allowance": period["allowance"], "reserved": 0}
    before = dict(period)
    event = {"version": EVENT_VERSION,
             "event_id": f"rollover:{old_start:%Y-%m}:{current_start:%Y-%m}",
             "event_type": "MONTH_ROLLOVER",
             "recorded_at_utc": now.astimezone(timezone.utc).isoformat(),
             "before": before, "after": after}
    if reset_evidence is not None:
        event["reset_evidence"] = reset_evidence
    _publish_event(control_path, event)
    control["period"] = after
    control["budget"].pop("transitional_period", None)
    # Discovery and attempt evidence remain intact. Only a daily discovery is
    # naturally replaced; missed months never mint more than one current period.
    save(control_path, control)
    return True


def rollover_for_acquisition(control_path, control, *, now, save):
    """Refresh account usage at the first eligible acquisition after month end."""
    if (control["period"]["allowance"] == quota.INTERNAL_CAP
            and now.astimezone(timezone.utc).date().isoformat() >= control["period"]["end"]):
        try:
            quota.refresh(control_path, now=now, save=save)
        except quota.QuotaError as error:
            raise BudgetError(str(error)) from None
    return rollover_if_needed(control_path, control, now=now, save=save)
