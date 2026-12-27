# Offline team-goal totals research

This operator-only command consumes an existing, independently reviewed E1
(Championship) frozen BTTS forecast. It applies the existing team's frozen goal
rate to regulation-time half-goal totals without fitting a new model. It does
not acquire odds, start services, write state, or publish recommendations.
The shared Python forecast and settlement functions remain available for
reviewed frozen goal records from other leagues; this CLI accepts E1 only.

Supply the exact saved `BttsForecast` JSON bytes and their independently
reviewed SHA-256 pin. A digest establishes byte integrity, not source
authenticity; verify the originating frozen forecast and provenance separately.
Do not construct a forecast from current data to reconstruct a past prediction.

From a repository checkout with ModelFC dependencies installed:

```sh
PYTHONPATH=src python3 -m modelfc.team_goal_totals \
  --forecast-sha256 "$REVIEWED_FORECAST_SHA256" \
  --team-side AWAY --line 1.5 --selection UNDER < reviewed-btts.json
```

Use `HOME` or `AWAY` and `OVER` or `UNDER`; only nonnegative
half-goal lines are accepted. The forecast must already be frozen, must
validate against the existing BTTS contract, and must not exceed 2 MiB.
The result is a JSON record with exact source-byte hash, frozen timestamp,
team-forecast ID, fixture, selected team and both probabilities.
It is explicitly `RESEARCH_ONLY`, `qualified=false`, and `live=false`.
An invalid forecast, pin or line yields a nonzero exit and no forecast.
No league or market qualification, bookmaker availability, or activation is
implied. Settlement is not performed by this command.

The documented CLI is registered in `ops/ci/ENTRYPOINTS.json` as an actual
operator entry point, not an unreachable-module exception.
