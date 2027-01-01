"""Private, immutable completion receipts for the prospective operator runner."""

from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import uuid

from modelfc.btts_prospective import validate_summary as validate_btts_summary
from modelfc.ledger_storage import write_new_record


COUNTERS = ("fixtures_discovered", "captures_created", "captures_existing",
            "captures_skipped_no_team_totals", "captures_with_history_warnings",
            "captures_awaiting_kickoff", "outcomes_created", "outcomes_pending",
            "outcomes_settled", "market_observations_created", "opportunities_created",
            "review_required", "provider_requests")
REASONS = frozenset(("QUOTA_STALE", "QUOTA_DRIFT", "QUOTA_EVIDENCE_INVALID",
                     "QUOTA_RESET_UNCONFIRMED", "QUOTA_CREDENTIAL_MISSING", "QUOTA_READ_FAILED","CALENDAR_EVIDENCE_UNAVAILABLE", "CALENDAR_NO_RELEVANT_FIXTURES",
                     "CALENDAR_FIXTURE_UNMAPPED", "CALENDAR_FIXTURE_MISMATCH", "PERIOD_EXPIRED", "REQUEST_BUDGET", "SATURDAY_BUDGET_RESERVED", "AFTERNOON_LIMIT", "SATURDAY_LIMIT", "WEEKEND_BUDGET", "MIDWEEK_BUDGET_RESERVED", "FIXTURE_NOT_DISCOVERED", "SETTLEMENT_REVIEW",
                     "DISCOVERY_INVALID", "DISCOVERY_INCOMPLETE", "ATTEMPT_INCOMPLETE",
                     "CAPTURE_WINDOW_CLOSED", "FIXTURE_REVIEW", "INSUFFICIENT_HISTORY",
                     "PROVIDER_FAILURE", "PROVIDER_CONFIGURATION", "MARKET_METADATA_INVALID",
                     "PRICE_INCONSISTENCY_REVIEW",
                     "SHADOW_CAPTURE_FAILED",
                     "SHADOW_ASSESSMENT_MISSING",
                     "CONTROL_MISSING", "CONTROL_INVALID", "RELEASE_INVALID",
                     "STORAGE_OR_INTEGRITY_FAILURE"))
RECEIPT_FIELDS = frozenset(("schema_version", "run_id", "started_at_utc",
                            "completed_at_utc", "duration_ms", "completion",
                            "release_sha", "summary", "record_hash"))
NAME = re.compile(r"(\d{8}T\d{6}\d{6}Z)-([0-9a-f]{32})\.json\Z")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
MAX_DAYS = 36600
MAX_FILES_PER_DAY = 1000
MAX_BYTES = 262144


class ReceiptError(ValueError):
    """The authoritative private completion history cannot be verified."""


def _hash(record):
    canonical = json.dumps({key: value for key, value in record.items() if key != "record_hash"},
                           sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _duration_ms(start, end):
    elapsed = end - start
    return elapsed.days * 86_400_000 + elapsed.seconds * 1000 + elapsed.microseconds // 1000


def _timestamp(value):
    if not isinstance(value, str):
        raise ReceiptError("invalid receipt timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ReceiptError("invalid receipt timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise ReceiptError("invalid receipt timestamp")
    return parsed.astimezone(timezone.utc)


def validate(record, *, path=None, now=None):
    if (not isinstance(record, dict)
            or type(record.get("schema_version")) is not int
            or record["schema_version"] not in (1, 2)
            or set(record) != (RECEIPT_FIELDS | ({"fixture_diagnostics"} if record["schema_version"] == 2 else set()))):
        raise ReceiptError("invalid receipt schema")
    if not isinstance(record["run_id"], str) or not re.fullmatch(r"[0-9a-f]{32}", record["run_id"]):
        raise ReceiptError("invalid receipt identity")
    if not isinstance(record["release_sha"], str) or not re.fullmatch(r"[0-9a-f]{40}", record["release_sha"]):
        raise ReceiptError("invalid receipt release")
    start, end = _timestamp(record["started_at_utc"]), _timestamp(record["completed_at_utc"])
    if start > end or (now is not None and end > now):
        raise ReceiptError("invalid receipt interval")
    if (record["completion"] != "COMPLETED" or type(record["duration_ms"]) is not int
            or record["duration_ms"] != _duration_ms(start, end)):
        raise ReceiptError("invalid receipt completion")
    if record["schema_version"] == 2:
        from modelfc.fixture_diagnostics import validate_diagnostics
        validate_diagnostics(record["fixture_diagnostics"], start=start, end=end)
    summary = record["summary"]
    if (not isinstance(summary, dict) or set(summary) - {"btts_research", "calendar_cohorts"} != {"status", "reasons",
            "prospective_budget_remaining", *COUNTERS}
            or summary["status"] not in ("OK", "PARTIAL", "FAIL")
            or not isinstance(summary["reasons"], list)
            or len(summary["reasons"]) > len(REASONS)
            or any(not isinstance(reason, str) for reason in summary["reasons"])
            or len(summary["reasons"]) != len(set(summary["reasons"]))
            or any(reason not in REASONS for reason in summary["reasons"])
            or (summary["status"] == "OK") != (not summary["reasons"])):
        raise ReceiptError("invalid receipt summary")
    if "calendar_cohorts" in summary:
        from modelfc.odds_calendar import validate_decisions
        validate_decisions(summary["calendar_cohorts"], start=start, end=end)
    if "btts_research" in summary:
        try:
            validate_btts_summary(summary["btts_research"])
        except ValueError:
            raise ReceiptError("invalid BTTS research summary") from None
    if (any(type(summary[key]) is not int or summary[key] < 0 for key in COUNTERS)
            or (summary["prospective_budget_remaining"] is not None and
                (type(summary["prospective_budget_remaining"]) is not int or
                 summary["prospective_budget_remaining"] < 0))):
        raise ReceiptError("invalid receipt counters")
    if (not isinstance(record["record_hash"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", record["record_hash"])):
        raise ReceiptError("invalid receipt hash")
    try:
        expected = _hash(record)
    except (ValueError, TypeError):
        raise ReceiptError("invalid receipt hash") from None
    if not hmac.compare_digest(record["record_hash"], expected):
        raise ReceiptError("receipt hash mismatch")
    if path is not None:
        filename = end.strftime("%Y%m%dT%H%M%S%fZ") + "-" + record["run_id"] + ".json"
        if path.name != filename or path.parent.name != end.date().isoformat():
            raise ReceiptError("receipt path does not match identity")
    return record


def publish(state, *, started, completed, summary, release_sha, fixture_diagnostics=None):
    """Publish only after run_once completes, while its runner lock is held."""
    run_id = uuid.uuid4().hex
    record = {"schema_version": 1, "run_id": run_id,
              "started_at_utc": started.isoformat(),
              "completed_at_utc": completed.isoformat(),
              "duration_ms": _duration_ms(started, completed),
              "completion": "COMPLETED", "release_sha": release_sha,
              "summary": summary}
    if fixture_diagnostics is not None:
        from modelfc.fixture_diagnostics import validate_diagnostics
        try:
            validate_diagnostics(fixture_diagnostics, start=started, end=completed)
        except ValueError:
            # Diagnostic faults cannot invalidate already completed business work.
            fixture_diagnostics = dict(fixture_diagnostics, status='INCOMPLETE', events=[])
        record.update(schema_version=2, fixture_diagnostics=fixture_diagnostics)
    record["record_hash"] = _hash(record)
    validate(record)
    if len(json.dumps(record).encode()) > MAX_BYTES:
        raise ReceiptError("receipt size limit")
    root = Path(state) / "prospective" / "run-receipts"
    day = root / completed.date().isoformat()
    new_root, new_day = not root.exists(), not day.exists()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    day.mkdir(mode=0o700, exist_ok=True)
    for directory in (root, day):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ReceiptError("invalid private receipt directory")
    if new_root:
        _sync_directory(root.parent)
    if new_day:
        _sync_directory(root)
    path = day / (completed.strftime("%Y%m%dT%H%M%S%fZ") + "-" + run_id + ".json")
    try:
        write_new_record(path, record)
        _sync_directory(day)
    except OSError:
        # Status cannot read while the caller holds runner.lock. Remove a new
        # inode whose directory durability could not be established.
        path.unlink(missing_ok=True)
        raise
    return record


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def latest(state, *, now):
    """Scan bounded names, then parse only the newest immutable receipt."""
    root = Path(state) / "prospective" / "run-receipts"
    if not root.exists() and not root.is_symlink():
        return None
    if root.is_symlink() or not root.is_dir():
        raise ReceiptError("invalid receipt root")
    days = []
    with os.scandir(root) as entries:
        for entry in entries:
            if len(days) >= MAX_DAYS or not DAY.fullmatch(entry.name) or not entry.is_dir(follow_symlinks=False):
                raise ReceiptError("invalid receipt directory")
            days.append(entry.name)
    if not days:
        return None
    # A crashed writer may have created today's directory or a temporary file
    # without publishing a receipt. Only published JSON determines the latest day.
    for day in sorted(days, reverse=True):
        directory = root / day
        files = []
        with os.scandir(directory) as entries:
            seen = 0
            for entry in entries:
                seen += 1
                if seen > MAX_FILES_PER_DAY:
                    raise ReceiptError("receipt directory limit exceeded")
                if entry.name.startswith(".record-") and entry.name.endswith(".tmp"):
                    continue
                if not NAME.fullmatch(entry.name) or not entry.is_file(follow_symlinks=False):
                    raise ReceiptError("invalid receipt file")
                files.append(entry.name)
        if files:
            break
    else:
        return None
    if len({NAME.fullmatch(name).group(2) for name in files}) != len(files):
        raise ReceiptError("duplicate receipt identity")
    ordered = sorted(files)
    if len(ordered) > 1 and ordered[-1][:22] == ordered[-2][:22]:
        raise ReceiptError("ambiguous completion order")
    path = directory / ordered[-1]
    return read_record(path, now=now)


def read_record(path, *, now):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES or info.st_size == 0:
            raise ReceiptError("invalid receipt file")
        try:
            record = json.loads(stream.read(MAX_BYTES + 1))
        except (ValueError, UnicodeError):
            raise ReceiptError("invalid receipt JSON") from None
    return validate(record, path=path, now=now)
