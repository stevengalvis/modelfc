# Private forecast quality

Call `model_performance` with no arguments on the private research server. No snapshot, network request, provider credits or mutable state are required. The factory server tracks worker health separately.

Read each group independently. E1 corners and both teams to score use the existing validated performance ledger and earliest eligible capture per fixture. E0 corners use separate same-day and next-day cohorts. Other competitions and markets have no supported evidence source yet. Check evidence_at on E0 for the last operator refresh. Missing, unreadable or unprojected evidence is reported separately. An unsettled cohort has no accuracy score.

Count unique settled fixtures before interpreting Brier score, log loss, calibration or team corner error. Lower Brier and log loss are better on comparable predictions. E0 uses eight correlated team over probabilities per fixture at lines 3.5 through 6.5. The mix of lines differs from E1. Compare with a baseline on identical targets before inferring predictive skill. This tool measures forecast quality only. It cannot establish quote availability, execution, returns or profitability.

## Optional E0 projection

Keep the registry and capture stores private. Use a reviewed release compatible with the capture contracts in an offline operator session. Pass the previously verified registry path and pinned RegistryAuthority from the capture operation to `modelfc.model_performance.project_epl(registry, authority)`. Never derive trusted pins from an unverified directory. This validates the capture receipts and result chains. Only verified FINAL outcomes are scored.

Review the returned canonical bytes, fixture counts, cohort cutoffs and settlement counts against the operator ledger. Stage the exact bytes without a trailing newline as a root-owned regular file with group modelfc-runtime and mode 0440, then atomically rename within /etc/modelfc to epl-model-quality.json. Verify readability under the service identity. Rebuild after captures, corrections and settlements. Only the production state root reads this projection. No timer is installed.

## Release rotation

Before deleting a release pinned by modelfc-research-mcp.service, verify the new physical release and launcher, restart only that service during a quiet period, and confirm its bind mount, release SHA, discovery and readback. A deleted pinned release can cause INVALID_RESEARCH_RELEASE. Keep release validation enabled.

## Comparing frozen picks with the bookmaker

Call `bookmaker_performance` with no parameters. The private reader uses the existing validated publication and strategy histories, including settlement corrections and simulation voids. No new odds, snapshots or bets. The original published series and independent best_value and higher_probability strategies overlap. Never add their returns or sample sizes. Each group is one competition, market and strategy across all available history. Private EPL review candidates are outside these histories.

- **Predictive skill.** Compare Brier score and log loss for the same settled, decisive picks against their saved two-sided, margin-free book probabilities. Positive improvement means lower model loss. Team totals use probabilities conditional on no push. Small or correlated samples and selection effects limit inference.
- **Simulated returns.** Risk one unit per settled pick at its saved price. Pushes return stake. Pending picks and simulation voids stay outside ROI. Confidence bands use decisive probability. Positive historical ROI alone does not establish a durable edge.
- **Price movement.** After kickoff, compare the entry price with the last available matching pre-match pair retrieved strictly after publication. Use the same book, forecast and selection. The proxy is entry decimal odds derived from the American price times the later margin-free probability minus one, conditional on no push. Positive means the entry price beat the later fair price. Report the matched count and mean seconds before kickoff. This is a saved snapshot and may be hours old. A true closing price is unverified. Supported for E1 and SP1 team corners and E1 BTTS. No second quote means no comparison.
- **Missing data.** NO_PICKS and READ_FAILED are distinct. A failed later-price lookup withholds that group's movement and preserves validated settlement scores. Groups with no scored picks have null scores.
