# Private forecast quality

Call `model_performance` with no arguments on the private research server. No snapshot, network request, provider credits or mutable state are required. The factory server tracks worker health separately.

Read each group independently. E1 corners and both teams to score use the existing validated performance ledger and earliest eligible capture per fixture. E0 corners use separate same-day and next-day cohorts. Other competitions and markets have no supported evidence source yet. Check evidence_at on E0 for the last operator refresh. Missing, unreadable or unprojected evidence is reported separately. An unsettled cohort has no accuracy score.

Count unique settled fixtures before interpreting Brier score, log loss, calibration or team corner error. Lower Brier and log loss are better on comparable predictions. E0 uses eight correlated team over probabilities per fixture at lines 3.5 through 6.5. The mix of lines differs from E1. Compare with a baseline on identical targets before inferring predictive skill. This tool measures forecast quality only. It cannot establish quote availability, execution, returns or profitability.

## Optional E0 projection

Keep the registry and capture stores private. Use a reviewed release compatible with the capture contracts in an offline operator session. Pass the previously verified registry path and pinned RegistryAuthority from the capture operation to `modelfc.model_performance.project_epl(registry, authority)`. Never derive trusted pins from an unverified directory. This validates the capture receipts and result chains. Only verified FINAL outcomes are scored.

Review the returned canonical bytes, fixture counts, cohort cutoffs and settlement counts against the operator ledger. Stage the exact bytes without a trailing newline as a root-owned regular file with group modelfc-runtime and mode 0440, then atomically rename within /etc/modelfc to epl-model-quality.json. Verify readability under the service identity. Rebuild after captures, corrections and settlements. Only the production state root reads this projection. No timer is installed.

## Release rotation

Before deleting a release pinned by modelfc-research-mcp.service, verify the new physical release and launcher, restart only that service during a quiet period, and confirm its bind mount, release SHA, discovery and readback. A deleted pinned release can cause INVALID_RESEARCH_RELEASE. Keep release validation enabled.
