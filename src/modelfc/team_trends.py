"""Offline comparisons of a team's observed E1 or E0 match history."""

import csv
import io
import re

from modelfc.acquisition_planner import utc
from modelfc.history_coverage import CoverageRejected, validated_sources


class TeamTrendsRejected(ValueError):
    """Fixed diagnostic without source paths or row contents."""


def _valid_season(season):
    return (
        isinstance(season, str)
        and re.fullmatch(r"[0-9]{4}/[0-9]{4}", season) is not None
        and 0 < int(season[:4]) == int(season[5:]) - 1
    )


def _summarize(season, rows):
    matches = len(rows)
    observed_dates = None
    if matches:
        dates = [row.match_date for row in rows]
        observed_dates = {"earliest": min(dates).isoformat(), "latest": max(dates).isoformat()}

    result = {"season": season, "observed_dates": observed_dates, "matches": matches}
    limitations = [] if matches else ["NO_MATCHES"]
    for direction in ("for", "against"):
        goals = f"goals_{direction}"
        goals_total = sum(getattr(row, goals) for row in rows)
        result[f"{goals}_total"] = goals_total
        result[f"{goals}_rate"] = goals_total / matches if matches else None

        corners = f"corners_{direction}"
        values = [value for row in rows if (value := getattr(row, corners)) is not None]
        known = len(values)
        missing = matches - known
        corners_total = sum(values) if known else None
        result[f"known_{corners}_matches"] = known
        result[f"missing_{corners}_matches"] = missing
        result[f"{corners}_total"] = corners_total
        result[f"{corners}_rate"] = corners_total / known if known else None
        if missing:
            limitations.append(f"INCOMPLETE_{corners.upper()}")
        if not known:
            limitations.append(f"NO_KNOWN_{corners.upper()}")

    result["limitations"] = sorted(limitations)
    return result


def compare_team_seasons(competition, sources, *, team, seasons, before, observed_at):
    """Compare two requested seasons using pinned CSV bytes and a local date cutoff.

    Sources use the history coverage contract: filename, bytes, SHA-256 pin,
    and original retrieval time as a timezone-aware datetime.
    """
    if not isinstance(competition, str) or competition not in ("E1", "E0"):
        raise TeamTrendsRejected("COMPETITION_REJECTED")
    if not isinstance(team, str) or not team or team != team.strip() or not team.isprintable():
        raise TeamTrendsRejected("TEAM_REJECTED")
    if (
        not isinstance(seasons, (tuple, list))
        or len(seasons) != 2
        or not all(_valid_season(season) for season in seasons)
        or seasons[0] == seasons[1]
    ):
        raise TeamTrendsRejected("SEASONS_REJECTED")

    try:
        observed = utc(observed_at)
    except (ValueError, TypeError, OverflowError):
        raise TeamTrendsRejected("OBSERVED_AT_REJECTED") from None

    try:
        records, provenance = validated_sources(
            competition, sources, before=before, observed_at=observed,
            allow_unknown=False, enforce_seasons=True,
        )
    except (CoverageRejected, OverflowError):
        raise TeamTrendsRejected("HISTORY_VALIDATION_REJECTED") from None

    # The shared adapter accepts implicit or whitespace-normalized English Div.
    # Require exact source identity on the same bytes whose pins were validated.
    try:
        for _, raw, _, _ in sources:
            reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
            if "Div" not in (reader.fieldnames or ()) or any(
                row.get("Div") != competition for row in reader
            ):
                raise TeamTrendsRejected("SOURCE_DIV_REJECTED")
    except TeamTrendsRejected:
        raise
    except (csv.Error, ValueError, TypeError):
        raise TeamTrendsRejected("SOURCE_DIV_REJECTED") from None

    cohorts = {season: [] for season in seasons}
    for row in records:
        if row.match_date < before and row.team == team and row.season in cohorts:
            cohorts[row.season].append(row)

    try:
        baseline, target = [_summarize(season, cohorts[season]) for season in seasons]
    except OverflowError:
        raise TeamTrendsRejected("RATE_OUT_OF_RANGE") from None

    matches_delta = target["matches"] - baseline["matches"]
    comparison = {
        "baseline_season": baseline["season"],
        "target_season": target["season"],
        "matches_delta": matches_delta,
        "unequal_sample_sizes": matches_delta != 0,
    }
    for field in ("goals_for_rate", "goals_against_rate", "corners_for_rate", "corners_against_rate"):
        start, end = baseline[field], target[field]
        comparison[f"{field}_delta"] = end - start if start is not None and end is not None else None

    return {
        "version": 1,
        "competition": competition,
        "team": team,
        "before_date_exclusive": before.isoformat(),
        "observed_at_utc": observed.isoformat(),
        "research_only": True,
        "publication_allowed": False,
        "provider_requests": 0,
        "seasons": [baseline, target],
        "comparison": comparison,
        "sources": [
            {key: receipt[key] for key in ("filename", "sha256", "retrieved_at_utc")}
            for receipt in sorted(provenance, key=lambda receipt: receipt["filename"])
        ],
    }
