"""Refresh current-season Football-Data CSVs, preserving validated local history."""

import argparse
from contextlib import contextmanager
import csv
from datetime import date, datetime, timezone
import fcntl
from http.client import HTTPException
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
from tempfile import NamedTemporaryFile
from urllib.request import build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
import hashlib

from modelfc import refresh_attempts, refresh_reporting

from modelfc.corner_data import CornerDataConfig, load_data_config
from modelfc.providers.football_data import load_corner_observations


MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024


def current_season(today: date) -> str:
    start = today.year if today.month >= 7 else today.year - 1
    return f"{start % 100:02d}{(start + 1) % 100:02d}"


class DeliveryFailure(OSError):
    """No complete source body was delivered."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HTTPError(req.full_url, code, 'redirect refused: one GET ceiling', headers, fp)


def urlopen(url, timeout):
    # No redirects, HEAD, conditional cache, or application retries.
    return build_opener(NoRedirect()).open(url, timeout=timeout)


def download_csv(url: str, *, metadata: dict | None = None) -> bytes:
    requested = datetime.now(timezone.utc).isoformat()
    with urlopen(url, timeout=45) as response:
        # No conditional-cache substitution: a 304 is not acquisition of bytes.
        # Never mint a new retrieval timestamp for a retained old CSV.
        if getattr(response, "status", 200) != 200:
            raise ValueError("result evidence requires an HTTP 200 acquisition")
        payload = response.read(MAX_DOWNLOAD_BYTES + 1)
        if metadata is not None:
            from modelfc.refresh_result_evidence import HEADERS
            metadata.update(schema_version=1, url=url, response_url=response.geturl(),
                http_status=response.status, requested_at_utc=requested,
                retrieved_at_utc=datetime.now(timezone.utc).isoformat(),
                headers={key: response.headers[key] for key in HEADERS if key in response.headers})
    if len(payload) > MAX_DOWNLOAD_BYTES:
        raise ValueError("download exceeds 20 MiB limit")
    return payload


def atomic_write(path: Path, payload: bytes, *, validator_read_user: str | None = None, public_history_read_user: str | None = None) -> None:
    """Publish one complete file on the same filesystem, cleaning up on error."""
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as target:
            temporary = Path(target.name)
            target.write(payload)
            target.flush()
            os.fsync(target.fileno())
        if validator_read_user is not None:
            prepare_read_acl(temporary, validator_read_user)
        if public_history_read_user is not None:
            if public_history_read_user != "modelfc-api" or re.fullmatch(r"E1_[0-9]{4}\.csv", path.name) is None:
                raise ValueError("invalid public history ACL target")
            prepare_read_acl(temporary, public_history_read_user)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def prepare_read_acl(path: Path, user: str, *, remove: bool = False) -> None:
    """Set or revoke one named user read ACL; never change publication scope."""
    try:
        uid = pwd.getpwnam(user).pw_uid
        option, entry = ('-x', f'u:{uid}') if remove else ('-m', f'u:{uid}:r--')
        subprocess.run(['/usr/bin/setfacl', option, entry, '--', str(path)],
                       check=True, timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (KeyError, OSError, subprocess.SubprocessError):
        raise ValueError('read ACL preparation failed; replacement not published') from None


@contextmanager
def refresh_lock(state: Path, *, wait=False):
    state.mkdir(parents=True, exist_ok=True)
    with (state / "refresh-run.lock").open("a") as run_lock:
        try:
            fcntl.flock(run_lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as error:
            raise ValueError("another refresh is already running for this data directory") from error
        with (state / "refresh.lock").open("a") as data_lock:
            try:
                # Forecast readers hold a shared lock here until their source
                # hashes are saved. Wait for them instead of dropping a
                # scheduled refresh; the separate run lock still rejects a
                # second refresh process immediately.
                fcntl.flock(data_lock, fcntl.LOCK_EX)
                yield
            finally:
                fcntl.flock(data_lock, fcntl.LOCK_UN)


def snapshot(path: Path, league: str, season: str, today: date) -> dict:
    """Validate identities, completed scores and dates as well as corner values."""
    observations = load_corner_observations(path)
    if not observations:
        raise ValueError("no completed matches with usable corner pairs")
    start_year = today.year if today.month >= 7 else today.year - 1
    if season != current_season(today):
        raise ValueError("refresh only supports the current European season")
    first, last = date(start_year, 7, 1), date(start_year + 1, 7, 1)
    values = {}
    seen = set()
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        required = {"Div", "Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG", "FTR", "HC", "AC"}
        if not required.issubset(reader.fieldnames or ()):
            raise ValueError("missing division, result or corner columns")
        for row in reader:
            if (row["Div"] or "").strip() != league:
                raise ValueError(f"unexpected division; expected {league}")
            match_date = datetime.strptime((row["Date"] or "").strip(), "%d/%m/%Y").date()
            if not first <= match_date < last or match_date > today:
                raise ValueError(f"match date {match_date} outside current season or in the future")
            home, away = ((row[key] or "").strip() for key in ("HomeTeam", "AwayTeam"))
            if not home or not away or home == away:
                raise ValueError("invalid team identities")
            identity = (match_date, home, away)
            if identity in seen:
                raise ValueError(f"duplicate fixture: {identity}")
            seen.add(identity)
            scores = [(row[key] or "").strip() for key in ("FTHG", "FTAG")]
            if any(not score.isascii() or not score.isdecimal() for score in scores):
                raise ValueError(f"incomplete or invalid final score: {identity}")
            hg, ag = map(int, scores)
            expected = "H" if hg > ag else "A" if ag > hg else "D"
            if (row["FTR"] or "").strip() != expected:
                raise ValueError(f"inconsistent final result: {identity}")
            hc, ac = ((row[key] or "").strip() for key in ("HC", "AC"))
            if hc or ac:
                values[identity] = (int(hc), int(ac))
    return values


E1_TEAM_NAME_ALIASES = {"Sheffield Utd": "Sheffield United"}


def _canonical_snapshot(
    values: dict[tuple[date, str, str], tuple[int, int]], league: str,
) -> tuple[dict[tuple[date, str, str], tuple[int, int]], dict[tuple[date, str, str], tuple[date, str, str]]]:
    if league != "E1":
        return values, {key: key for key in values}
    canonical: dict[tuple[date, str, str], tuple[int, int]] = {}
    raw_keys: dict[tuple[date, str, str], tuple[date, str, str]] = {}
    for key, corners in values.items():
        match_date, home, away = key
        norm = (match_date, E1_TEAM_NAME_ALIASES.get(home, home), E1_TEAM_NAME_ALIASES.get(away, away))
        if norm in canonical:
            raise ValueError(f"duplicate canonical fixture: {norm}")
        canonical[norm] = corners
        raw_keys[norm] = key
    return canonical, raw_keys


def refresh_league(config: CornerDataConfig, league: str, today: date, state: Path,
                   *, validator_read_user: str | None = None, public_history_read_user: str | None = None, retain_result_evidence: bool = False, retain_pl_result_evidence: bool = False) -> dict:
    season = current_season(today)
    target = config.directory / f"{league}_{season}.csv"
    # SP1 and I1 join E1 and E0 on the direct host to avoid www redirects (ZEN-58).
    host = "football-data.co.uk" if league in ("E1", "E0", "SP1", "I1") else "www.football-data.co.uk"
    url = f"https://{host}/mmz4281/{season}/{league}.csv"
    acquisition = {} if (retain_result_evidence and league == "E1") or (retain_pl_result_evidence and league == "E0") else None
    try:
        payload = download_csv(url, metadata=acquisition) if acquisition is not None else download_csv(url)
    except HTTPError:
        raise
    except (OSError, HTTPException) as error:
        raise DeliveryFailure(str(error)) from error
    with NamedTemporaryFile(dir=config.directory, suffix=".csv") as staging:
        staging.write(payload)
        staging.flush()
        incoming = snapshot(Path(staging.name), league, season, today)
    old_bytes = target.read_bytes() if target.exists() else None
    previous = snapshot(target, league, season, today) if old_bytes is not None else {}
    inc_canonical, inc_raw = _canonical_snapshot(incoming, league)
    prev_canonical, prev_raw = _canonical_snapshot(previous, league)
    missing = prev_canonical.keys() - inc_canonical.keys()
    if missing:
        raise ValueError(f"download would remove {len(missing)} existing corner fixtures; kept local file")
    changed = old_bytes is None or hashlib.sha256(old_bytes).digest() != hashlib.sha256(payload).digest()
    if public_history_read_user is not None and public_history_read_user != "modelfc-api":
        raise ValueError("invalid public history reader")
    if public_history_read_user is not None and league == "E1":
        # A former public current file must not retain API access as history.
        prior_day = date(today.year - 1, today.month, 1)
        prior = config.directory / f"E1_{current_season(prior_day)}.csv"
        if prior.exists():
            if prior.is_symlink() or not prior.is_file():
                raise ValueError("invalid former public history file")
            prepare_read_acl(prior, public_history_read_user, remove=True)
    if changed:
        if old_bytes is not None:
            backups = state / "backups"
            backups.mkdir(exist_ok=True)
            atomic_write(backups / target.name, old_bytes)
        if public_history_read_user is not None and league == "E1":
            atomic_write(target, payload, validator_read_user=validator_read_user,
                         public_history_read_user=public_history_read_user)
        elif validator_read_user is not None and league in ("E1", "SP1"):
            atomic_write(target, payload, validator_read_user=validator_read_user)
        else:
            atomic_write(target, payload)
    retained = None
    if acquisition is not None:
        try:
            if league == 'E0':
                from modelfc.pl_refresh_evidence import retain
            else:
                from modelfc.refresh_result_evidence import retain
            acquisition.update(filename=target.name, file_sha256=hashlib.sha256(payload).hexdigest())
            retained = {'status': 'RETAINED', 'sha256': retain(state, acquisition, payload)}
        except (OSError, ValueError, KeyError, TypeError):
            # A provenance failure cannot roll back or relabel a published CSV.
            retained = {'status': 'REJECTED', 'reason': 'RESULT_EVIDENCE_RETENTION_FAILED'}
    latest = max(key[0] for key in incoming)
    return {
        **({"result_evidence": retained} if retained is not None else {}),
        "league": league, "file": str(target), "source": url,
        "file_sha256": hashlib.sha256(payload).hexdigest(),
        "status": "updated" if changed else "unchanged",
        "matches": len(incoming), "added": len(inc_canonical.keys() - prev_canonical.keys()),
        "corrected": sum(
            inc_canonical[key] != prev_canonical[key] or inc_raw[key] != prev_raw[key]
            for key in inc_canonical.keys() & prev_canonical.keys()
        ),
        "latest_match": latest.isoformat(),
        "stale": (today - latest).days > config.max_age_days,
    }


def preserve_settlement_block(row, prior):
    """Publication/transport failure is not adjudication of known final scores."""
    if prior.get('settlement_eligibility') in ('FINAL_SCORE_CONFLICT', 'CALENDAR_UNVERIFIED', 'UNVERIFIED_FINAL_STATES'):
        return {**row, **{key: prior[key] for key in ('settlement_eligibility',
            'final_score_conflicts', 'unverified_result_keys', 'calendar_sha256', 'calendar_retrieved_at_utc') if key in prior}}
    return row


def refresh_data(config: CornerDataConfig, today: date | None = None,
                 *, validator_read_user: str | None = None, public_history_read_user: str | None = None,
                 retain_result_evidence: bool = False, retain_pl_result_evidence: bool = False,
                 selection=None, trigger="baseline-or-manual", assess_result=None) -> dict:
    today = today or datetime.now(timezone.utc).date()
    config.directory.mkdir(parents=True, exist_ok=True)
    state = config.directory / "data" / "corner-refresh"
    # Capped overlaps must wait: dropping the baseline would lose UNKNOWN
    # leagues when the E1-only morning job wins the lock. Recheck cap inside.
    with refresh_lock(state, wait=refresh_attempts.enabled(state)):
        capped = refresh_attempts.enabled(state)
        # Selection executes under publication lock, immediately before reserve.
        selected = tuple(selection() if selection else config.leagues)
        if len(set(selected)) != len(selected) or not set(selected) <= set(config.leagues):
            raise ValueError("invalid refresh league selection")
        if selection and not capped:
            raise ValueError("morning dispatch requires shared daily attempt cap")
        previous = {}
        if (state / "status.json").exists():
            try:
                saved = json.loads((state / "status.json").read_text())
                if saved.get('season') == current_season(today):
                    previous = {r['league']: {**r, 'checked_at': r.get('checked_at')}
                                for r in saved['results']}
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                # A broken summary cannot prevent baseline recovery. Unselected
                # leagues remain explicitly unknown; never synthesize provenance.
                previous = {}
        results, invocation = [], []
        for league in config.leagues:
            if league not in selected:
                retained = previous.get(league, {"league": league, "status": "unknown"})
                if assess_result and retained['status'] in ('updated', 'unchanged'):
                    retained = {**retained, **assess_result(league)}
                results.append(retained)
                invocation.append({"league": league, "status": "NOT_SELECTED"})
                continue
            terminal, reserved = refresh_attempts.reserve(state, league, trigger) if capped else (None, True)
            if not reserved:
                if terminal.exists():
                    completed = json.loads(terminal.read_text())
                    saved_result = completed['result']
                    if completed['league'] != league or saved_result['league'] != league:
                        raise ValueError('conflicting attempt receipt')
                    retained = previous.get(league, {})
                    if retained.get('checked_at') == saved_result.get('checked_at') and retained.get('file_sha256') == saved_result.get('file_sha256'):
                        saved_result = retained
                else:
                    # No terminal outcome was observed: retain known history,
                    # rather than replacing last_failure with this unknown attempt.
                    prior = previous.get(league, {})
                    saved_result = refresh_reporting.retain_history(
                        {"league": league, "status": "failed", "checked_at": None,
                         "error": refresh_reporting.INTERRUPTED_ATTEMPT}, prior)
                saved_result = preserve_settlement_block(saved_result, previous.get(league, {}))
                if assess_result and saved_result['status'] in ('updated', 'unchanged'):
                    saved_result = {**saved_result, **assess_result(league)}
                results.append(saved_result)
                invocation.append({"league": league, "status": "DAILY_CAP_CONSUMED"})
                continue
            try:
                row = refresh_league(config, league, today, state, validator_read_user=validator_read_user,
                    public_history_read_user=public_history_read_user,
                    **({"retain_result_evidence": True} if retain_result_evidence else {}),
                    **({"retain_pl_result_evidence": True} if retain_pl_result_evidence else {}))
                delivery = "VALIDATED_SOURCE_RESPONSE"
                row = preserve_settlement_block(row, previous.get(league, {}))
                if assess_result:
                    row.update(assess_result(league))
            except HTTPError as error:
                row = {"league": league, "status": "failed", "error": str(error)}
                delivery = "HTTP_RESPONSE_REJECTED"
            except DeliveryFailure as error:
                row = {"league": league, "status": "failed", "error": str(error)}
                delivery = "DELIVERY_FAILED"
            except (OSError, HTTPException) as error:
                row = {"league": league, "status": "failed", "error": str(error)}
                delivery = "PUBLICATION_FAILED"
            except (ValueError, csv.Error) as error:
                row = {"league": league, "status": "failed", "error": str(error)}
                delivery = "SOURCE_OR_PUBLICATION_REJECTED"
            if row['status'] == 'failed':
                row = preserve_settlement_block(row, previous.get(league, {}))
            row = {**row, "checked_at": datetime.now(timezone.utc).isoformat()}
            row = refresh_reporting.retain_history(row, previous.get(league, {}))
            if terminal:
                refresh_attempts.finish(terminal, {"league": league, "delivery": delivery, "result": row})
            results.append(row)
            invocation.append({"league": league, "status": delivery})
        report = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "season": current_season(today), "max_age_days": config.max_age_days,
            "results": results, "invocation": invocation,
        }
        atomic_write(state / "status.json", (json.dumps(report, indent=2) + "\n").encode())
    return report


def format_report(report: dict, today: date, max_age_days: int) -> tuple[str, bool]:
    summary = refresh_reporting.summarize(report, today, max_age_days)
    lines = [f"Last refresh invocation: {report.get('checked_at', 'UNKNOWN')}",
             f"Invocation status: {summary['invocation_status']}; dataset health: {summary['dataset_health']}"]
    states = {row['league']: row for row in summary['leagues']}
    unhealthy = summary['dataset_health'] != 'HEALTHY'
    for item in report["results"]:
        state = states[item['league']]
        lines.append(f"{item['league']}: invocation {state['invocation_outcome']}; "
                     f"dataset {state['dataset_health']}; last attempt {item.get('checked_at') or 'UNKNOWN'}")
        for name in ('last_success', 'last_failure'):
            statuses = refresh_reporting.SUCCESS if name == 'last_success' else ('failed',)
            history = item.get(name) or (item if item.get('status') in statuses else None)
            if history:
                lines.append(f"{item['league']}: {name} {history.get('checked_at') or 'UNKNOWN'}; "
                             f"{history['status']}" + (f"; {history['error']}" if history.get('error') else ''))
            else:
                lines.append(f"{item['league']}: {name} UNKNOWN")
        if item["status"] == "unknown":
            lines.append(f"{item['league']}: UNKNOWN: no saved refresh result")
            unhealthy = True
            continue
        if item["status"] == "failed":
            lines.append(f"{item['league']}: FAILED: {item['error']}")
            unhealthy = True
            continue
        if item.get('settlement_eligibility') in ('FINAL_SCORE_CONFLICT', 'CALENDAR_UNVERIFIED', 'UNVERIFIED_FINAL_STATES'):
            lines.append(f"{item['league']}: settlement blocked: {item['settlement_eligibility']}")
            unhealthy = True
        if state['dataset_health'] == 'UNKNOWN':
            lines.append(f"{item['league']}: UNKNOWN: missing or invalid dated evidence")
            continue
        age = (today - date.fromisoformat(item["latest_match"])).days
        stale = age > max_age_days
        unhealthy |= stale
        lines.append(
            f"{item['league']}: {item['status']}; {item['matches']} matches; "
            f"added {item['added']}; corrected {item['corrected']}; "
            f"latest {item['latest_match']} ({age} days old)"
            + ("; STALE" if stale else "")
        )
    return "\n".join(lines), unhealthy


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("corner_data.json"))
    parser.add_argument("--validator-read-user", help="grant read ACLs on published E1/SP1 CSVs before rename")
    parser.add_argument("--public-history-read-user", choices=("modelfc-api",), help="grant current E1 read ACL before rename")
    parser.add_argument("--retain-result-evidence", action="store_true", help="retain private E1 fetch provenance; no settlement or extra requests")
    parser.add_argument("--retain-pl-result-evidence", action="store_true", help="retain private E0 fetch provenance; no settlement or extra requests")
    parser.add_argument("--status", action="store_true", help="show saved results without downloading; recalculate data age")
    args = parser.parse_args()
    try:
        config = load_data_config(args.config)
        if args.status:
            path = config.directory / "data" / "corner-refresh" / "status.json"
            report = json.loads(path.read_text(encoding="utf-8"))
        else:
            report = refresh_data(config, validator_read_user=args.validator_read_user, public_history_read_user=args.public_history_read_user,
                **({"retain_result_evidence": True} if args.retain_result_evidence else {}),
                **({"retain_pl_result_evidence": True} if args.retain_pl_result_evidence else {}))
        text, unhealthy = format_report(report, datetime.now(timezone.utc).date(), config.max_age_days)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(text)
    if unhealthy:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
