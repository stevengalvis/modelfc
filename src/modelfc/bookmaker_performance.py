"""Private aggregate comparisons for validated, frozen picks only."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import math

from modelfc import pick_strategies, published_recommendations as pub
from modelfc.corner_markets import american_odds_terms
from modelfc.ledger_storage import LedgerError


# Fixed before the first eligible publication. Never roll this forward on deployment.
TRIAL_START = datetime(2026, 12, 30, tzinfo=timezone.utc)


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
    entry = _prob(offer["no_vig_market_probability"])
    decimal = 1 + american_odds_terms(offer["american_odds"])[0]
    return decimal * fair - 1, (kickoff - at).total_seconds(), fair - entry, decimal * entry - 1


def _selection_probability(offer):
    return _prob(offer["model_probability"] if offer["market_type"] == "BTTS"
                 else offer["decisive_model_probability"])


def _price_diagnostics(matched):
    def describe(values):
        return dict(pairs=len(values),
                    mean_fair_change_pp=100 * math.fsum(v[2] for v in values)/len(values) if values else None,
                    mean_entry_proxy=math.fsum(v[3] for v in values)/len(values) if values else None,
                    mean_later_proxy=math.fsum(v[0] for v in values)/len(values) if values else None)
    return dict(all_matched=describe(matched),
                final_hour=describe([v for v in matched if v[1] <= 3600]),
                earlier=describe([v for v in matched if v[1] > 3600]))


def _calibration(pairs):
    if not pairs:
        return None
    model, book, actual = (math.fsum(values)/len(pairs) for values in zip(*pairs))
    return dict(model=model, bookmaker=book, observed=actual, overprediction_pp=100*(model-actual))


def _edge_band(offer):
    if "no_vig_probability_edge" not in offer:
        return "unavailable"
    edge = offer["no_vig_probability_edge"]
    if type(edge) not in (int, float) or not -1 <= edge <= 1:
        raise ValueError("INVALID_NO_VIG_EDGE")
    if edge < 0:
        return "below_0"
    if edge < .05:
        return "0_to_below_5"
    if edge < .10:
        return "5_to_below_10"
    return "10_plus"


def _group(rows, now, cache, state):
    result = pub._summary(rows)
    if not result["settled"]:
        result["profit_units"] = None
    pairs, later = [], []
    failed = False
    bands = defaultdict(list)
    edge_bands = {name: [] for name in ("below_0", "0_to_below_5", "5_to_below_10", "10_plus")}
    has_corner_edges = False
    later_supported = not rows or rows[0]["offer"]["competition"] != "E0"
    for row in rows:
        offer = row["offer"]
        p = _selection_probability(offer)
        q = _prob(offer["no_vig_market_probability"])
        if row["result"] in ("WIN", "LOSS"):
            pairs.append((p, q, int(row["result"] == "WIN")))
        bands["below_50" if p < .5 else "50_to_below_65" if p < .65 else "65_plus"].append(row)
        if offer["market_type"] == "TEAM_TOTAL" and offer["competition"] in ("E0", "E1"):
            edge_bands.setdefault(_edge_band(offer), []).append(row)
            has_corner_edges = True
        if failed or not later_supported:
            continue
        try:
            movement = _later(row, now, cache, state)
        except Exception:
            failed = True
            later.clear()
            continue
        if movement is not None:
            later.append(movement)
    result.update(scored=len(pairs), scores=_scores(pairs), calibration=_calibration(pairs),
                  movement_detail=None if failed else _price_diagnostics(later),
                  by_model_probability={name: {k: v for k, v in pub._summary(items).items()
                                               if k in ("picks", "settled", "win_rate", "roi")}
                                        for name, items in sorted(bands.items())},
                  later_pairs=None if failed else len(later),
                  later_status="READ_FAILED" if failed else "OBSERVED" if later else "NO_COMPARABLE_PAIR",
                  mean_clv_proxy=math.fsum(v[0] for v in later)/len(later) if later else None,
                  mean_seconds_before_kickoff=math.fsum(v[1] for v in later)/len(later) if later else None)
    if not later_supported:
        result.update(later_status="UNSUPPORTED", later_pairs=None, movement_detail=None)
    if has_corner_edges:
        result["by_no_vig_edge_pp"] = {name: pub._summary(items) for name, items in edge_bands.items()}
        for stats in result["by_no_vig_edge_pp"].values():
            if not stats["settled"]:
                stats["profit_units"] = None
    return result


def _trial(rows, now, cache, state):
    # Filter immutable first picks, never replace skipped offers with a runner-up.
    cohorts = defaultdict(list)
    for row in rows:
        offer = row["offer"]
        if (offer["competition"] != "E1" or
                not TRIAL_START <= pub._time(row["published_at_utc"]) <= now):
            continue
        market, strategy = offer["market_type"], row["strategy"]
        cohorts[market, strategy].append(row)
        if strategy == "best_value" and .5 <= _selection_probability(offer) < .65:
            cohorts[market, "best_value_50_to_below_65"].append(row)
    return [dict(competition="E1", market=market, strategy=strategy,
                 **_group(cohorts[market, strategy], now, cache, state))
            for market in ("TEAM_TOTAL", "BTTS")
            for strategy in ("best_value", "higher_probability", "best_value_50_to_below_65")]


CORNER_START = datetime(2026, 12, 31, tzinfo=timezone.utc)
_CORNER_NAMES = ("all_best_value", "under_3_5", "away_under", "away_under_3_5", "lines_3_5_to_6_5")


def _corner_trial(rows, now, *, start=CORNER_START):
    """Reduce validated strategy rows only. The MCP caller always uses the locked start."""
    report = dict(version="e1-corners-v1", start_utc=start.isoformat(), competition="E1",
                  rule="Overlapping Best Value team corner subsets. Never sum.",
                  status="READ_FAILED", groups={})
    if rows is None:
        return report
    groups = {name: [] for name in _CORNER_NAMES}
    evidence = {}
    for row in rows:
        o = row["offer"]
        if (o["competition"], o["market_type"], row["strategy"]) != ("E1", "TEAM_TOTAL", "best_value"):
            continue
        published = pub._time(row["published_at_utc"])
        if not start <= published <= now:
            continue
        key = row["publication_id"]
        line = o["line"]
        if (key in evidence or published >= pub._time(o["kickoff_utc"])
                or o["direction"] not in ("UNDER", "OVER") or o["team_side"] not in ("HOME", "AWAY")
                or type(line) not in (float, int) or not math.isfinite(line) or line < 0
                or row["result"] not in ("WIN", "LOSS", "PUSH", "PENDING", "SIMULATION_VOID")):
            raise ValueError("INVALID_CORNER_TRIAL")
        evidence[key] = [row["record_hash"], row["result"], row["profit_units"]]
        under = o["direction"] == "UNDER"
        away = o["team_side"] == "AWAY"
        groups["all_best_value"].append(row)
        if under and line == 3.5:
            groups["under_3_5"].append(row)
            if away:
                groups["away_under_3_5"].append(row)
        if under and away:
            groups["away_under"].append(row)
        if 3.5 <= line <= 6.5:
            groups["lines_3_5_to_6_5"].append(row)
    for name, items in groups.items():
        stats = pub._summary(items)
        if not stats["settled"]:
            stats["profit_units"] = None
        pairs = [(_selection_probability(r["offer"]), _prob(r["offer"]["no_vig_market_probability"]),
                  int(r["result"] == "WIN")) for r in items if r["result"] in ("WIN", "LOSS")]
        report["groups"][name] = dict(**stats, scored=len(pairs), scores=_scores(pairs))
    report.update(status="SCHEDULED" if now < start else "TRACKING" if evidence else "NO_PICKS",
                  evidence_sha256=pub._canonical_hash([report["version"], start.isoformat(), sorted(evidence.items())]))
    return report


def read(state):
    now = pub._now()
    corner_trial = _corner_trial(None, now)
    groups, unavailable, cache = [], [], {}
    trial = dict(start_utc=TRIAL_START.isoformat(), status="READ_FAILED", groups=[],
                 rule="E1 first picks by publication time. Subset of Best Value, decisive p in [0.50,0.65). Overlapping arms.")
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
            if label == "strategy":
                trial_groups = _trial(rows, now, cache, state)
                status = "SCHEDULED" if now < TRIAL_START else "TRACKING" if any(
                    item["picks"] for item in trial_groups) else "NO_PICKS"
                trial.update(status=status, groups=trial_groups)
                try:
                    corner_trial = _corner_trial(rows, now)
                except Exception:
                    # Isolate malformed evidence from other reports.
                    corner_trial = _corner_trial(None, now)
            groups.extend(batch)
            if not batch:
                unavailable.append([label, "NO_PICKS"])
        except Exception as exc:
            capacity = isinstance(exc, LedgerError) and str(exc) == pick_strategies.CAPACITY_ERROR
            unavailable.append([label, pick_strategies.CAPACITY_ERROR if capacity else "READ_FAILED"])
    return dict(as_of=now.isoformat(), groups=groups, unavailable=unavailable, prospective_trial=trial,
                corner_trial=corner_trial,
                scope="Validated picks only. Published and independent strategies overlap. Never sum across groups.",
                scoring="Same decisive picks vs no-vig book. Positive improvement favors model. Simulated one-unit ROI includes pushes. Edge bands use the frozen no-vig probability edge in percentage points.",
                movement="Later saved same-book pre-match pair, possibly old, conditional on no push. No confirmed close. Entry decimal from American odds times later fair probability minus one. E0 later-price evidence is unsupported.")
