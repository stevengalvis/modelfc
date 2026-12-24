"""Read the highest-ranked current E1 team-corner offers for the New York day."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from modelfc import corner_prospective_read

_TIMEZONE = "America/New_York"
_OFFER_FIELDS = (
    "prediction_id", "target_id", "competition", "provider", "provider_fixture_id",
    "home_team", "away_team", "kickoff_utc", "market_type", "team_side", "team",
    "direction", "line", "bookmaker", "american_odds", "decimal_odds",
    "model_probability", "push_probability", "decisive_model_probability",
    "sportsbook_implied_probability", "no_vig_market_probability",
    "no_vig_probability_edge", "expected_profit", "retrieved_at_utc",
)


def read(state_dir: Path) -> dict[str, Any]:
    """Keep the reader's eligibility and order while narrowing the presentation."""
    if not state_dir.is_dir():
        raise OSError("Recommendation storage unavailable")
    ranked = corner_prospective_read.read_recommendations(state_dir)
    now = datetime.now(timezone.utc)
    local_timezone = ZoneInfo(_TIMEZONE)
    today = now.astimezone(local_timezone).date()
    offers = []
    for offer in ranked:
        if offer["competition"] != "E1" or offer["market_type"] != "TEAM_TOTAL":
            continue
        kickoff = datetime.fromisoformat(offer["kickoff_utc"].replace("Z", "+00:00"))
        if kickoff <= now or kickoff.astimezone(local_timezone).date() != today:
            continue
        offers.append({field: offer[field] for field in _OFFER_FIELDS})
        if len(offers) == 3:
            break
    return {
        "status": "OK" if offers else "NO_QUALIFYING_OFFER",
        "date": today.isoformat(),
        "timezone": _TIMEZONE,
        "offers": offers,
    }
