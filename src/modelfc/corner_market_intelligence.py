"""Read-time comparison of normalized offers against frozen corner predictions.

No provider adapter, history reload, writes or new qualification rules. Latest
means latest *observed* per target/book, not a guarantee of a live quote. Stored
observations have already passed ingestion freshness checks; change timestamps
are not heartbeats. Missing selections do not imply withdrawal of earlier offers.
No-vig pairs always come from the same book/line/observation.
"""

from datetime import datetime, timezone
import math
from pathlib import Path
from typing import Any, Iterable

from modelfc import quote_freshness
from modelfc.corner_forecasts import corner_line_probabilities
from modelfc.corner_markets import price_corner_market
from modelfc.corner_opportunities import (
    PRICE_INCONSISTENCY_REVIEW, _prices_are_consistent, _timestamp,
    current_qualification_policy, evaluate_target, load_prediction,
    paired_price_terms, prediction_observations, qualification_decision,
)


DEFAULT_MAX_OBSERVATION_AGE_SECONDS = quote_freshness.MAX_AGE_SECONDS
# Existing normalized availability family identifiers, not provider endpoints.
_TEAM_FAMILIES = {"HOME": "teamtotals-corners-team1", "AWAY": "teamtotals-corners-team2"}
_UNUSABLE_OUTCOMES = {"OUTCOME_UNAVAILABLE", "PRICE_UNUSABLE", "PRICE_OR_TIMESTAMP_UNUSABLE"}


def _availability(offer, observations):
    """Consume newer negative evidence; absence is unknown, never withdrawal.

    Only a returned matching selection with CORNERS_RETURNED confirms usability.
    A RETURNED family alone cannot confirm an older particular line/outcome.
    IDs in normalized issues are scoped to the recorded provider and bookmaker.
    """
    state, reason, checked_at = "UNKNOWN", "AVAILABILITY_UNKNOWN", None
    for observation in observations:
        if (_timestamp(observation["retrieved_at_utc"]), observation["observation_id"]) < (
                _timestamp(offer["retrieved_at_utc"]), offer["observation_id"]):
            continue
        checked_at = observation["retrieved_at_utc"]
        book = observation["availability"].get(offer["bookmaker"], {})
        state, reason = "UNKNOWN", "AVAILABILITY_UNKNOWN"
        if book.get("status") == "BOOKMAKER_UNUSABLE":
            state, reason = "UNAVAILABLE", book["status"]
            continue
        # NO_USABLE_CORNERS aggregates all seen families. Only the relevant
        # family's explicit unusability can invalidate this older quote.
        family = book.get("families", {}).get(_TEAM_FAMILIES.get(offer["team_side"]), {})
        if family.get("status") == "NO_USABLE_PRICES":
            state, reason = "UNAVAILABLE", "NO_USABLE_PRICES"
            continue
        affected = [issue for issue in book.get("issues", [])
                    if issue.get("market_id") == offer["provider_market_id"]
                    and (issue.get("reason") == "MARKET_UNUSABLE"
                         or issue.get("outcome_id") == offer["provider_outcome_id"])]
        negative = sorted(issue["reason"] for issue in affected
                          if issue.get("reason") == "MARKET_UNUSABLE"
                          or issue.get("reason") in _UNUSABLE_OUTCOMES)
        if negative:
            state, reason = "UNAVAILABLE", negative[0]
        elif book.get("status") == "CORNERS_RETURNED" and any(
                selection["selection_id"] == offer["selection_id"]
                and selection["bookmaker"] == offer["bookmaker"]
                for selection in observation["selections"]):
            state, reason = "AVAILABLE", None
    return state, reason, checked_at


def _current_eligibility(offer, observations, as_of, kickoff, max_age):
    availability, reason, checked_at = _availability(offer, observations)
    age = (as_of - _timestamp(offer["retrieved_at_utc"])).total_seconds()
    reasons = []
    if offer["status"] != "SUPPORTED":
        reasons.append(offer["unsupported_reason"] or offer["status"])
    if as_of >= kickoff:
        reasons.append("NOT_PRE_KICKOFF")
    if age > max_age:
        reasons.append("STALE_RETRIEVAL")
    if availability != "AVAILABLE":
        reasons.append(reason)
    current = not reasons
    recommendation_reasons = list(reasons)
    if not offer["qualified"]:
        recommendation_reasons.append("NOT_QUALIFIED")
    if offer["expected_profit"] is None or offer["expected_profit"] <= 0:
        recommendation_reasons.append("NONPOSITIVE_OR_UNAVAILABLE_EV")
    return {**offer, "observation_age_seconds": age,
            "current_availability": availability, "availability_checked_at_utc": checked_at,
            "current_eligible": current, "current_ineligible_reasons": reasons,
            "recommendation_eligible": not recommendation_reasons,
            "recommendation_ineligible_reasons": recommendation_reasons}


def _best_price(offers):
    available = sorted(offers, key=lambda offer: (
        -offer["decimal_odds"], offer["bookmaker"],
        -_timestamp(offer["retrieved_at_utc"]).timestamp(),
        offer["observation_id"], offer["selection_id"],
    ))
    best = available[0] if available else None
    return {"best_bookmaker": best["bookmaker"] if best else None,
            "best_american_odds": best["american_odds"] if best else None,
            "best_decimal_odds": best["decimal_odds"] if best else None,
            "price_improvement": (best["decimal_odds"] - available[1]["decimal_odds"]
                                  if len(available) > 1 else None)}


def rank_supported_offers(offers: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Research ranking: qualification, EV, edge, decisive probability and price.

    Missing no-vig edges sort last at equal EV. Final ties use stable prediction,
    target and bookmaker IDs, then newest retrieval and evidence IDs. No input
    is mutated. Unsupported/review-required offers never enter the ranking.
    This ranking alone does not establish current or recommendation eligibility.
    """
    return sorted((offer for offer in offers if offer["status"] == "SUPPORTED"),
                  key=lambda offer: (
                      not offer["qualified"], -offer["expected_profit"],
                      -(offer["no_vig_probability_edge"]
                        if offer["no_vig_probability_edge"] is not None else float("-inf")),
                      -offer["decisive_model_probability"], -offer["decimal_odds"],
                      offer["prediction_id"], offer["target_id"], offer["bookmaker"],
                      -_timestamp(offer["retrieved_at_utc"]).timestamp(),
                      offer["observation_id"], offer["selection_id"],
                  ))


def best_recommendations(offers: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """One actionable book per logical target, then the existing value ranking.

    Price selection uses the existing decimal-price/tie semantics, restricted
    to recommendation-eligible offers. Historical/research views are unchanged.
    """
    grouped = {}
    for offer in offers:
        if offer["recommendation_eligible"]:
            grouped.setdefault((offer["prediction_id"], offer["target_id"]), []).append(offer)
    selected = []
    for candidates in grouped.values():
        best = _best_price(candidates)
        selected.append(next(offer for offer in candidates
                             if offer["bookmaker"] == best["best_bookmaker"]))
    return rank_supported_offers(selected)


def _offer(prediction, observation, selection, decisions, *, price_tolerance=None):
    target = evaluate_target(prediction, selection, observation["retrieved_at_utc"])
    consistent = _prices_are_consistent(selection, tolerance=price_tolerance)
    supported = target["status"] == "SUPPORTED" and consistent
    decision = decisions.get(selection["selection_id"]) if supported else None
    value = None
    if supported:
        probability = corner_line_probabilities(
            target["expected_corners"], target["line"],
            prediction["distribution"]["dispersion_size"],
        )
        # American odds are the existing pricing/EV source. Decimal odds are
        # retained for best-price comparison and the existing no-vig policy.
        value = price_corner_market(probability, target["direction"], selection["american_odds"])
    return {
        **{key: target[key] for key in (
            "prediction_id", "target_id", "market_type", "team_side", "team",
            "direction", "line", "model_probability", "push_probability",
            "decisive_model_probability",
        )},
        **{key: selection[key] for key in (
            "bookmaker", "american_odds", "decimal_odds", "selection_id",
            "provider_market_id", "provider_outcome_id", "provider_changed_at",
            "bookmaker_changed_at",
        )},
        "observation_id": observation["observation_id"],
        "retrieved_at_utc": observation["retrieved_at_utc"],
        "provider": observation["fixture"]["provider"],
        "status": target["status"] if consistent else PRICE_INCONSISTENCY_REVIEW,
        "unsupported_reason": target["unsupported_reason"],
        "sportsbook_implied_probability": value.implied_probability if value else None,
        "expected_profit": value.expected_profit if value else None,
        "no_vig_market_probability": decision["no_vig_market_probability"] if decision else None,
        "no_vig_probability_edge": decision["no_vig_probability_edge"] if decision else None,
        "qualified": decision["qualified"] if decision else False,
        "watchlisted": decision["watchlisted"] if decision else False,
    }


def _validated_as_of(as_of, max_observation_age_seconds):
    as_of = as_of or datetime.now(timezone.utc)
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    if (isinstance(max_observation_age_seconds, bool)
            or not isinstance(max_observation_age_seconds, (int, float))
            or not math.isfinite(max_observation_age_seconds) or max_observation_age_seconds <= 0):
        raise ValueError("max_observation_age_seconds must be finite and positive")
    return as_of


def get_market_intelligence(
    state_dir: str | Path, prediction_id: str, *, as_of: datetime | None = None,
    max_observation_age_seconds: float = DEFAULT_MAX_OBSERVATION_AGE_SECONDS,
    qualification_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare latest stored offers, read-only, with optional pre-kickoff replay.

    Historical latest-observed offers survive kickoff. Current offers expire at
    kickoff or when retrieval age exceeds the caller's limit (default 300 seconds,
    inclusive boundary). changedAt never measures freshness. Future observations
    are excluded. Unknown coverage cannot confirm a current offer.
    The existing reader validates source binding and pre-kickoff observation
    semantics. A newer inconsistent offer remains visible for review, but cannot
    win best-book selection or silently resurrect an older price.

    Exact best-price ties: bookmaker lexicographically ascending (DraftKings then
    FanDuel), newest retrieval, then observation/selection IDs ascending. Price
    improvement is the decimal-price difference to the next available book,
    equivalent to additional profit per $1 winning stake; single-book is null.
    """
    as_of = _validated_as_of(as_of, max_observation_age_seconds)
    prediction = load_prediction(state_dir, prediction_id)
    return market_intelligence_from_snapshot(
        prediction, prediction_observations(state_dir, prediction), as_of=as_of,
        max_observation_age_seconds=max_observation_age_seconds,
        qualification_policy=qualification_policy,
    )


def market_intelligence_from_snapshot(
    prediction: dict[str, Any], observations: list[dict[str, Any]], *,
    as_of: datetime | None = None,
    max_observation_age_seconds: float = DEFAULT_MAX_OBSERVATION_AGE_SECONDS,
    qualification_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Derive the existing view from validated, chronologically ordered records.

    The caller owns source validation and snapshot locking. This function never
    reads or writes storage; all predictions in a response can share one as_of.
    """
    as_of = _validated_as_of(as_of, max_observation_age_seconds)
    # Historical callers supply their immutable policy snapshot. Live callers
    # retain the current entrypoint; archived semantics use version dispatch.
    from modelfc.corner_opportunities import qualification_decision_for_policy
    policy = dict(qualification_policy) if qualification_policy is not None else current_qualification_policy()
    decide = qualification_decision_for_policy if qualification_policy is not None else qualification_decision
    price_tolerance = policy["decimal_american_odds_tolerance"] if qualification_policy is not None else None
    observations = [item for item in observations if _timestamp(item["retrieved_at_utc"]) <= as_of]
    latest = {}
    if _timestamp(prediction["created_at_utc"]) <= as_of:
        for observation in observations:
            observed_at = _timestamp(observation["retrieved_at_utc"])
            if observed_at > as_of:
                continue
            decisions = {}
            for sides, implied, total in paired_price_terms(observation, tolerance=price_tolerance):
                for selection in sides.values():
                    target = evaluate_target(prediction, selection, observation["retrieved_at_utc"])
                    if target["status"] == "SUPPORTED":
                        decisions[selection["selection_id"]] = decide(
                            selection, implied, total, target["decisive_model_probability"], policy,
                        )
            for selection in observation["selections"]:
                offer = _offer(prediction, observation, selection, decisions, price_tolerance=price_tolerance)
                key = (offer["target_id"], offer["bookmaker"])
                order = (observed_at, offer["observation_id"], offer["selection_id"])
                if key not in latest or order > latest[key][0]:
                    latest[key] = (order, offer)
    grouped = {}
    latest = {key: (order, _current_eligibility(
        offer, observations, as_of, _timestamp(prediction["fixture"]["kickoff_at"]),
        max_observation_age_seconds,
    )) for key, (order, offer) in latest.items()}
    for _, offer in latest.values():
        grouped.setdefault(offer["target_id"], []).append(offer)
    targets = []
    for identity, offers in sorted(grouped.items()):
        offers.sort(key=lambda offer: offer["bookmaker"])
        targets.append({
            "prediction_id": prediction["prediction_id"], "target_id": identity,
            "offers": offers,
            "latest_observed_best": _best_price(offer for offer in offers if offer["status"] == "SUPPORTED"),
            "current_best": _best_price(offer for offer in offers if offer["current_eligible"]),
        })
    return {
        "prediction_id": prediction["prediction_id"], "as_of_utc": as_of.astimezone(timezone.utc).isoformat(),
        "qualification_policy": policy, "targets": targets,
        "max_observation_age_seconds": max_observation_age_seconds,
        "research_ranked_offers": rank_supported_offers(offer for _, offer in latest.values()),
        "current_eligible_offers": rank_supported_offers(offer for _, offer in latest.values()
                                                       if offer["current_eligible"]),
        "recommendations": rank_supported_offers(offer for _, offer in latest.values()
                                                 if offer["recommendation_eligible"]),
    }
