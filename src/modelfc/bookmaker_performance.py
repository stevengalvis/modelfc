"""Private aggregate comparisons for validated, frozen picks only."""
from collections import defaultdict
from datetime import timedelta
import math

from modelfc import pick_strategies, published_recommendations as pub
from modelfc.corner_markets import american_odds_terms
from modelfc.ledger_storage import LedgerError


def _prob(value):
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError("INVALID_PROBABILITY")
    return value


def _scores(pairs):
    if not pairs:
        return None

    def loss(index):
        errors = [abs(pair[index] - pair[2]) for pair in pairs]
        return (math.fsum(e**2 for e in errors) / len(errors),
                -math.fsum(math.log(max(1e-15, 1-e)) for e in errors) / len(errors))

    model, book = loss(0), loss(1)
    return dict(model_brier=model[0], book_brier=book[0], brier_improvement=book[0]-model[0],
                model_log_loss=model[1], book_log_loss=book[1], log_loss_improvement=book[1]-model[1])


def _later(row, now, cache, state):
    """Last comparable snapshot at kickoff. Never infer a true closing price."""
    offer = row["offer"]
    kickoff = pub._time(offer["kickoff_utc"])
    if kickoff > now or offer["competition"] == "E0" or row["result"] == "SIMULATION_VOID":
        return None
    cutoff = kickoff - timedelta(microseconds=1)
    if offer["market_type"] == "TEAM_TOTAL":
        key = ("corner", offer["prediction_id"])
        if key not in cache:
            cache[key] = pub.get_market_intelligence(state, offer["prediction_id"], as_of=cutoff,
                                                      qualification_policy=row["qualification_policy"])
        matches = [o for t in cache[key]["targets"] for o in t["offers"]
                   if all(o[k] == offer[k] for k in ("target_id", "bookmaker", "team_side", "line", "direction"))
                   and o["status"] == "SUPPORTED" and o["current_availability"] == "AVAILABLE"]
    elif offer["competition"] == "E1":
        if "btts" not in cache:
            cache["btts"] = pub.btts.records(state)
        key = ("btts", offer["forecast_id"])
        if key not in cache:
            records = tuple(r for r in cache["btts"] if pub.btts.digest(r.forecast) == offer["forecast_id"])
            cache[key] = pub.btts.research_views(records, "E1", as_of=cutoff)
        matches = [pub.btts.offer(c, offer["side"], cutoff) for c in cache[key]
                   if c.bookmaker == offer["bookmaker"] and c.current_status in ("AVAILABLE", "STALE")]
    else:
        return None
    if len(matches) != 1 or matches[0]["no_vig_market_probability"] is None:
        return None
    later = matches[0]
    at = pub._time(later["retrieved_at_utc"])
    if not pub._time(row["published_at_utc"]) < at < kickoff:
        return None
    fair = _prob(later["no_vig_market_probability"])
    return ((1 + american_odds_terms(offer["american_odds"])[0]) * fair - 1,
            (kickoff - at).total_seconds())


def _group(rows, now, cache, state):
    result = pub._summary(rows)
    if not result["settled"]:
        result["profit_units"] = None
    pairs, later = [], []
    failed = False
    bands = defaultdict(list)
    for row in rows:
        offer = row["offer"]
        p = _prob(offer["model_probability"] if offer["market_type"] == "BTTS"
                  else offer["decisive_model_probability"])
        q = _prob(offer["no_vig_market_probability"])
        if row["result"] in ("WIN", "LOSS"):
            pairs.append((p, q, int(row["result"] == "WIN")))
        bands["below_50" if p < .5 else "50_to_below_65" if p < .65 else "65_plus"].append(row)
        if failed:
            continue
        try:
            movement = _later(row, now, cache, state)
        except Exception:
            failed = True
            later.clear()
            continue
        if movement is not None:
            later.append(movement)
    result.update(scored=len(pairs), scores=_scores(pairs),
                  by_model_probability={name: {k: v for k, v in pub._summary(items).items()
                                               if k in ("picks", "settled", "win_rate", "roi")}
                                        for name, items in sorted(bands.items())},
                  later_pairs=None if failed else len(later),
                  later_status="READ_FAILED" if failed else "OBSERVED" if later else "NO_COMPARABLE_PAIR",
                  mean_clv_proxy=math.fsum(x for x, _ in later)/len(later) if later else None,
                  mean_seconds_before_kickoff=math.fsum(t for _, t in later)/len(later) if later else None)
    return result


def read(state):
    now = pub._now()
    groups, unavailable, cache = [], [], {}
    for label, directory in (("published", pub.DIRECTORY), ("strategy", pick_strategies.DIRECTORY)):
        try:
            def bounded(records):
                if records:
                    pick_strategies._source_budget(state)
                return records
            rows = pub.read(state, directory_name=directory, as_of=now, record_filter=bounded)["publications"]
            subsets = defaultdict(list)
            for row in rows:
                o = row["offer"]
                if o["competition"] not in ("E0", "E1", "SP1"):
                    raise ValueError("UNKNOWN_COMPETITION")
                subsets[o["competition"], o["market_type"], row.get("strategy", label)].append(row)
            batch = [dict(competition=c, market=m, strategy=s, **_group(items, now, cache, state))
                     for (c, m, s), items in sorted(subsets.items())]
            groups.extend(batch)
            if not batch:
                unavailable.append([label, "NO_PICKS"])
        except Exception as exc:
            capacity = isinstance(exc, LedgerError) and str(exc) == pick_strategies.CAPACITY_ERROR
            unavailable.append([label, pick_strategies.CAPACITY_ERROR if capacity else "READ_FAILED"])
    return dict(as_of=now.isoformat(), groups=groups, unavailable=unavailable,
                scope="Validated picks only. Published and independent strategies overlap. Never sum across groups.",
                scoring="Same decisive picks vs no-vig book. Positive improvement favors model. Simulated one-unit ROI includes pushes.",
                movement="Later saved same-book pre-match pair, possibly old, conditional on no push. No confirmed close. Entry decimal from American odds times later fair probability minus one. E0 unsupported.")
