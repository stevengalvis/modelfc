"""Quota-free v4 account usage and fail-closed reconciliation.

Callers hold the prospective runner lock when recording or consuming usage.
"""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from modelfc.odds_calendar import read
from modelfc.providers.oddspapi import BASE_URL, _NoRedirect

PROVIDER_ALLOWANCE = 250
EMERGENCY_RESERVE = 30
INTERNAL_CAP = PROVIDER_ALLOWANCE - EMERGENCY_RESERVE
MAX_AGE = timedelta(minutes=5)


class QuotaError(ValueError):
    """Fixed-code error safe for operational reporting."""


def usage(payload, *, key, now):
    """Extract only sanitized usage from the current authenticated subscription."""
    try:
        current = payload["current_subscription_id"]
        subscriptions = [sub for sub in payload["subscriptions"] if sub["subscription_id"] == current]
        (subscription,) = subscriptions
        count, limit = subscription["request_count"], subscription["request_limit"]
        if (payload["api_key"] != key or not isinstance(current, str) or not current
                or subscription["is_active"] is not True or type(limit) is not int
                or limit != PROVIDER_ALLOWANCE or type(count) is not int or not 0 <= count <= limit):
            raise ValueError
    except (KeyError, ValueError, TypeError):
        raise QuotaError("QUOTA_RESPONSE_INVALID") from None
    return {"observed_at": now.astimezone(timezone.utc).isoformat(),
            "subscription": sha256(current.encode()).hexdigest(),
            "used": count, "limit": limit}


def fetch(*, now, opener=None):
    key = os.environ.get("ODDSPAPI_API_KEY", "").strip()
    if not key:
        raise QuotaError("QUOTA_CREDENTIAL_MISSING")
    opener = opener or build_opener(_NoRedirect())
    req = Request(f"{BASE_URL}/account?" + urlencode({"apiKey": key}), headers={"Accept": "application/json"})
    try:
        with opener.open(req, timeout=10) as response:
            if response.status != 200:
                raise ValueError
            body = response.read(262145)
            if len(body) > 262144:
                raise ValueError
            return usage(json.loads(body), key=key, now=now)
    except (OSError, URLError, ValueError):
        raise QuotaError("QUOTA_READ_FAILED") from None


def _path(control_path, month):
    return control_path.parent / f"provider-usage-{month:%Y-%m}.json"


def _sample(control_path, month):
    path = _path(control_path, month)
    try:
        value = json.loads(read(path, 1024))
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        raise QuotaError("QUOTA_EVIDENCE_INVALID") from None
    try:
        timestamp = datetime.fromisoformat(value["observed_at"])
        if (set(value) != {"observed_at", "subscription", "used", "limit"}
                or timestamp.utcoffset() != timedelta(0)
                or (timestamp.year, timestamp.month) != (month.year, month.month)
                or type(value["used"]) is not int or not 0 <= value["used"] <= PROVIDER_ALLOWANCE
                or type(value["limit"]) is not int or value["limit"] != PROVIDER_ALLOWANCE
                or len(value["subscription"]) != 64
                or any(c not in "0123456789abcdef" for c in value["subscription"])):
            raise ValueError
    except (KeyError, ValueError, TypeError, AttributeError):
        raise QuotaError("QUOTA_EVIDENCE_INVALID") from None
    return value


def refresh(control_path, *, now, save):
    now = now.astimezone(timezone.utc)
    previous = _sample(control_path, now.date())
    if previous and now - datetime.fromisoformat(previous["observed_at"]) < timedelta(seconds=1):
        # Enforce the provider pacing boundary across cooperating processes.
        if now < datetime.fromisoformat(previous["observed_at"]):
            raise QuotaError("QUOTA_EVIDENCE_INVALID")
        return previous
    value = fetch(now=now)
    if previous and (value["subscription"] != previous["subscription"] or value["used"] < previous["used"]):
        raise QuotaError("QUOTA_DRIFT")
    save(_path(control_path, now.date()), value)
    return value


def headroom(period, sample, *, now):
    now = now.astimezone(timezone.utc)
    observed = datetime.fromisoformat(sample["observed_at"])
    if not timedelta(0) <= now - observed <= MAX_AGE or observed.date() < date.fromisoformat(period["start"]):
        raise QuotaError("QUOTA_STALE")
    if now.date() >= date.fromisoformat(period["end"]):
        raise QuotaError("QUOTA_STALE")
    # Reservations can exceed billed usage after interruption. Never refund them.
    if sample["used"] > period["reserved"]:
        raise QuotaError("QUOTA_DRIFT")
    return min(period["allowance"] - period["reserved"],
               sample["limit"] - EMERGENCY_RESERVE - max(period["reserved"], sample["used"]))


def valid_reset(evidence, old_start, new_start, *, now):
    try:
        old, new = evidence["before"], evidence["after"]
        old_at = datetime.fromisoformat(old["observed_at"])
        new_at = datetime.fromisoformat(new["observed_at"])
        return (old_at.utcoffset() == new_at.utcoffset() == timedelta(0)
                and (old_at.year, old_at.month) == (old_start.year, old_start.month)
                and (new_at.year, new_at.month) == (new_start.year, new_start.month)
                and type(old["used"]) is int and 0 < old["used"] <= PROVIDER_ALLOWANCE
                and type(new["used"]) is int and new["used"] == 0
                and old["subscription"] == new["subscription"]
                and old["limit"] == new["limit"] == PROVIDER_ALLOWANCE
                and timedelta(0) <= now - new_at <= MAX_AGE)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def confirm_reset(control_path, old_start, new_start, *, now):
    evidence = {"before": _sample(control_path, old_start),
                "after": _sample(control_path, new_start)}
    if not valid_reset(evidence, old_start, new_start, now=now):
        raise QuotaError("QUOTA_RESET_UNCONFIRMED")
    return evidence
