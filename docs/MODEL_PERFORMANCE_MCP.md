# Private forecast quality

Call `model_performance` with no arguments on the private research server. No snapshot, network request, provider credits or mutable state are required. The factory server tracks worker health separately.

Read each group independently. E1 corners and both teams to score use the existing validated performance ledger and earliest eligible capture per fixture. E0 corners use separate same-day and next-day cohorts. SP1 and I1 corners use separate optional operator-pinned projections. Other competitions and markets have no supported evidence source yet. Check evidence_at on E0 for the last operator refresh. Missing, unreadable or unprojected evidence is reported separately. An unsettled cohort has no accuracy score.

Count unique settled fixtures before interpreting Brier score, log loss, calibration or team corner error. Lower Brier and log loss are better on comparable predictions. E0, SP1 and I1 use eight correlated team over probabilities per fixture at lines 3.5 through 6.5. The mix of lines differs from E1. Compare with a baseline on identical targets before inferring predictive skill. This tool measures forecast quality only. It cannot establish quote availability, execution, returns or profitability.

## Optional E0 projection

For saved independently verified result receipts, see [offline private EPL corner settlement](EPL_AUTO_SETTLEMENT.md).

Keep the registry and capture stores private. Use a reviewed release compatible with the capture contracts in an offline operator session. Pass the previously verified registry path and pinned RegistryAuthority from the capture operation to `modelfc.model_performance.project_epl(registry, authority)`. Never derive trusted pins from an unverified directory. This validates the capture receipts and result chains. Only verified FINAL outcomes are scored.

Review the returned canonical bytes, fixture counts, cohort cutoffs and settlement counts against the operator ledger. Stage the exact bytes without a trailing newline as a root-owned regular file with group modelfc-runtime and mode 0440, then atomically rename within /etc/modelfc to epl-model-quality.json. Verify readability under the service identity. Rebuild after captures, corrections and settlements. Only the production state root reads this projection. No timer is installed.

## Optional SP1 and I1 projections

An operator independently verifies the frozen forecasts, fixture identities and final corner results before preparing each league's projection. The reader validates the projection's schema and operator pin; it does not fetch, reconstruct or verify the underlying forecast and result evidence. The row hashes are provenance references, not proof that the included values match those sources. Do not infer capture timing or finality from this report alone.

Encode each projection using `modelfc.acquisition_storage.encoded` with exactly the top-level keys `version`, `competition`, and `rows`: version is `si-corners-v1`, competition is `SP1` or `I1`, and rows is a list. Each row has exactly:

- `id`: a unique nonempty string within that league, at most 256 characters.
- `kickoff`: UTC ISO timestamp with seconds and `Z` or `+00:00`.
- `expected`: two finite numbers from 0 to 1000, home then away mean corners.
- `probabilities`: eight numbers from 0 to 1, home overs at 3.5, 4.5, 5.5, 6.5 followed by away overs in the same order. Each side's probabilities must be nonincreasing as the line rises.
- `actual`: null if pending, otherwise two integer counts from 0 to 1000, home then away; settled kickoff must be strictly before read time.
- `forecast_sha256`: lowercase 64-character hexadecimal source reference; `result_sha256` is the same format for a result and null when pending.

Review the canonical bytes and counts against the verified sources. Install each league independently as root-owned regular files, group modelfc-runtime, mode 0440, under `/etc/modelfc`: `sp1-corner-quality.json` and `sp1-corner-quality.sha256`, or `i1-corner-quality.json` and `i1-corner-quality.sha256`. The pin file is exactly the lowercase SHA-256 hex digest of the corresponding JSON bytes, without whitespace or a newline. Stage and atomically rename files within the directory; a read between the two replacements can fail closed until they match. Only the production state root reads these files. No timer or activation is installed.

An absent pair reports `NOT_PROJECTED`, an empty valid projection reports `NO_EVIDENCE`, and an incomplete, mismatched, malformed or unsafe pair reports `READ_FAILED` for that league. Another league's valid group remains available. Probability sample counts cover eight targets per settled fixture; team count errors cover two counts per settled fixture. Log loss follows the existing score's probability clipping at 1e-15. Pending past kickoffs are unresolved; future kickoffs are upcoming. Updates and corrections require a newly reviewed projection and pin.

## Release rotation

Before deleting a release pinned by modelfc-research-mcp.service, verify the new physical release and launcher, restart only that service during a quiet period, and confirm its bind mount, release SHA, discovery and readback. A deleted pinned release can cause INVALID_RESEARCH_RELEASE. Keep release validation enabled.

## Comparing frozen picks with the bookmaker

Call `bookmaker_performance` with no parameters. The private reader uses the existing validated publication and strategy histories, including settlement corrections and simulation voids. No new odds, snapshots or bets. The original published series and independent best_value and higher_probability strategies overlap. Never add their returns or sample sizes. Each group is one competition, market and strategy across all available history. Private EPL review candidates are outside these histories.

- **Predictive skill.** Compare Brier score and log loss for the same settled, decisive picks against their saved two-sided, margin-free book probabilities. Positive improvement means lower model loss. Team totals use probabilities conditional on no push. Small or correlated samples and selection effects limit inference.
- **Simulated returns.** Risk one unit per settled pick at its saved price. Pushes return stake. Pending picks and simulation voids stay outside ROI. Confidence bands use decisive probability. Positive historical ROI alone does not establish a durable edge.
- **Price movement.** After kickoff, compare the entry price with the last available matching pre-match pair retrieved strictly after publication. Use the same book, forecast and selection. The proxy is entry decimal odds derived from the American price times the later margin-free probability minus one, conditional on no push. Positive means the entry price beat the later fair price. Report the matched count and mean seconds before kickoff. This is a saved snapshot and may be hours old. A true closing price is unverified. Supported for E1 and SP1 team corners and E1 BTTS. No second quote means no comparison.
- **Missing data.** NO_PICKS and READ_FAILED are distinct. A failed later-price lookup withholds that group's movement and preserves validated settlement scores. Groups with no scored picks have null scores.

## Championship prospective comparison from 2026-12-30 00:00 UTC

Read bookmaker_performance.prospective_trial. The start is inclusive by immutable publication timestamp. All three groups use the same start. The historical results that suggested this band stay outside this comparison. The call calculates the test from existing validated strategy records without another timer, publication, provider request or quote refresh. It leaves private EPL review and all other leagues unchanged.

Within each E1 market, compare Best Value, Higher Probability and the subset of Best Value whose decisive probability is at least 50% and strictly below 65%. BTTS uses the selected side probability. No replacement is chosen when the first pick misses the band. Strategy groups overlap. Never sum them. Track unique fixtures, pending and settled counts, simulated one-unit ROI and paired Brier and log loss separately. Review after 100 settled picks in the filtered group per market as an operational checkpoint only. Do not automatically change production based on a positive result.

Calibration uses decisive outcomes only. Positive overprediction_pp means average predicted probability exceeded observed win rate. For matched later pairs, compare entry and later proxies using the same entry payout. Fair probability change is later minus entry in percentage points. An unchanged fair probability can still give a negative proxy because the entry price includes margin. The final-hour split refers to the later snapshot. These comparisons are descriptive and coverage may be selective.

## E1 Best Value corner filters v1

Read `bookmaker_performance.corner_trial`. The inclusive cutoff is 2026-12-31 00:00 UTC
by original publication. Earlier picks informed the design and stay out of the forward test.
Use the already validated first Best Value team corner pick for each team. Never substitute
another pick. Compare all eligible picks with four overlapping subsets.

* Under 3.5 on either team
* Away team unders at any line
* Away team under 3.5
* Either direction on either team from 3.5 through 6.5 inclusive

Never add groups. Track settled count and distinct fixtures alongside one-unit simulated ROI
(pushes included) and paired Brier and log loss against the no-vig book (wins and losses only).
A positive return alone does not establish better forecasts. These are exploratory comparisons.
No automatic promotion, staking, new capture, timer or model call.

The evidence digest binds the version, cutoff, sorted publication IDs, validated record hashes,
outcomes and profits. Compare digests only for successful TRACKING reports. Unchanged evidence
can skip narrative review. A settlement correction changes the digest. SCHEDULED precedes the
cutoff, NO_PICKS means no eligible records, and READ_FAILED means evidence is unavailable.
Version any rule changes separately. The existing probability trial and EPL review are independent.

### Recent shooting form in Spain and Italy

The separate `recent_shooting` field compares the five-game venue shooting
variant with the existing goals model on identical fixtures. A negative delta
(recent minus goals, after rounding means to eight decimals) favors recent form.
The two Brier scores cover BTTS and over 2.5 goals. Team goal MAE averages
absolute errors over both teams. These metrics say nothing about returns.

`retrospective` is a fixed reference from the eight [saved seasons](ATTACK_COMPARISON.md).
To reproduce it offline, in the order listed, run `recent_shooting.replay_season`
with each filename, bytes, listed hash and retrieval timestamp, first calendar
year of each season and observation time 2026-12-30T14:00:00Z. Serialize the list
with Python json.dumps, sort_keys=True, separators=(',', ':'), default ASCII
escaping and a final LF. Check SHA-256 against `replay_sha256`. For each league
pool all eligible samples, calculate each arm's squared probability errors
against both teams scoring and total goals above 2.5, and mean absolute team
error as in `recent_shooting.settle`. Average by fixture. No live history reads
or model refits occur in MCP.

`prospective` is opt-in. The operator must verify the original pre-kickoff
receipts, supplied provenance and independent finals through the observation
time before pinning a complete league batch. Use acquisition_storage.encoded
with exactly version (si-recent-shooting-v1), competition (SP1 or I1), as_of
(UTC ISO observation time) and rows (unmodified successful recent_shooting.settle
outputs, one per fixture). Install under /etc/modelfc as sp1-recent-shooting.json
or i1-recent-shooting.json with matching .sha256 replacing .json, same root-owned
0440 and bare digest rules as the corner projections. MCP trusts operator
verification of individual times and evidence. It validates the projection pin,
schema, observation time and uniqueness, returning aggregates only. Missing,
empty and invalid files give NOT_PROJECTED, NO_EVIDENCE and READ_FAILED
respectively for that league. No collector or automatic installation is enabled.

### Private EPL team corner prices

Call `current_corner_value` with no arguments. Top-level offers and status
still refer to the Championship. Read `epl.status` and `epl.offers` for up to
three unexpired private FanDuel candidates across the seven-match review.
Rank is descending hypothetical net profit per unit, then no-vig edge,
probability, decimal odds, lower line, direction and team. The collector
selects at most one per team. These are research estimates.

`epl.fixtures[].snapshot_prices` shows both prices, model probabilities and
no-vig probabilities at capture. `snapshot_offers` preserves the ranking at
decision time. Neither is a current recommendation. Check each expiry again
before use. V1 expires 15 minutes after the oldest change, V2 five minutes
after retrieval, both capped at kickoff. The separate audit cannot supply
picks. NOT_CONFIGURED means no production review plan, NOT_CAPTURED means no
saved report, READ_FAILED means inaccessible or inconsistent evidence.
NO_FRESH_PAIRS, NO_QUALIFYING_OFFER and EXPIRED return empty current lists.

The MCP runtime must already have read access to the protected
`/etc/modelfc/epl-private-review.json` and the private capture and provider
stores. The trusted collector supplies market mappings, qualification and
the decision. The reader verifies the plan, linked receipts, paired prices
and model values without fetching odds, loading the full dictionary,
changing files or rerunning selection. No raw payload or paths are returned.

## Prospective shooting staging for SP1 and I1

Use `python -m modelfc.si_shooting_stage --execute --league SP1 --source FILE --pin HEX --stage DIR`
with the exact canonical settlement projection, its independently verified
SHA-256 and a separate private directory. Use I1 for Italy. Without
`--execute` this command is disabled. Both directories must be mode 0700
and the input mode 0600, owned by the operator.

The command uses the prospective reader to check each cumulative snapshot.
Keep the same stage directory between runs. New versions must advance the
cutoff and retain every scored fixture unchanged. Repeating the latest
snapshot returns EXISTING. Each numbered directory contains the exact
`sp1-recent-shooting.json` and `sp1-recent-shooting.sha256` pair (or I1
equivalents). Keep the history intact. Review the receipt and both files
before separately installing a matched pair for the private reader.
Staging neither changes the live MCP service nor acquires results.
