# One private EPL team-corner observation

This ModelFC operator command compares an existing, durably saved E0 forecast batch with one FanDuel tournament response. It cannot place bets, activate a product, publish recommendations, settle matches or retry. It does not use the qualified product handoff. No timer or deployment is included.

## Inputs and review

1. Confirm the approved code revision and a safe gap before the next Championship invocation. Use the designated non-root modelfc-runtime identity and existing shared state, lock, budget and private provider store. Keep the production history, scheduler and API untouched. Account for remaining commitments, including BTTS and review calls. Confirm the provider balance separately. A previous preparation approval does not authorize an odds request.
2. Verify the original private registry operation, completion and pre-kickoff durability. Check the candidate against the original registry digest. If the canonical store belongs to another identity, stage an exact verified copy of just the candidate and receipt envelopes in a runtime-owned 0700 directory as 0600 single-link files. Keep their original filenames, original bytes and timestamps in the records. Never recapture, change the registry, backdate, or substitute a preview. Use the existing capture constants CANDIDATE and RECEIPT.
3. Review the original discovery for the selected London date, and an independently reviewed tournament-independent market dictionary from preparation. Each must be an existing verified immutable preparation response in the same canonical private store and under 30 hours old. A dictionary from another day's preparation may be used by explicit digest and date. Never replay an existing preparation claim. Check provider competition, both participant names and IDs, kickoff, active pre-match status and market coverage. The collector derives the bounded research dictionary from the full pinned raw metadata.
4. Create a separate root-controlled 0440 plan with the existing runtime-only read ACL used by acquisition. Use absolute paths. Authenticate the exact plan bytes out of band using SHA-256. Protect the seconds-resolution or finer UTC timestamps and balances with the same review. Never put API keys in the plan, arguments or logs.

The JSON object must contain exactly these fields.

| Fields | Values |
| --- | --- |
| version, purpose, max_requests | 1, PRIVATE_E0_FANDUEL_CORNERS, 1 |
| state_dir, private_dir, capture_dir | Shared ModelFC state, canonical provider-research store, verified private capture directory |
| selected_day, metadata_day | London fixture date and date key used by the reviewed market preparation, YYYY-MM-DD |
| issued_at, expires_at, quota_observed_at | UTC ISO 8601 timestamps with offsets. Issue after the account observation. Both the observation age and the plan lifetime are limited to one hour. |
| quota_remaining, quota_floor | Actual provider balance and explicitly authorized positive minimum remaining on both ledgers after one request |
| candidate_sha256, receipt_sha256 | SHA-256 of acquisition_storage.encoded on each verified inner record, excluding the envelope |
| discovery_sha256, metadata_sha256 | Same inner-record digest for FIXTURE_DISCOVERY and MARKET_METADATA. These differ from the raw payload digests. |
| bindings | Object mapping every decimal source fixture ID string to one unique OddsPapi fixture ID string |
| reviewed_aliases | Empty object for exact names. For each differing fixture only, map its source ID string to an ordered pair of home and away objects. Each has source_id (integer football-data.org team ID), history_name, provider_id (integer OddsPapi participant ID), provider_name. Verify both teams independently. No fuzzy or position-only matching. |

## Preflight and execution

Use the approved isolated release environment with its existing dependencies, trusted source path and bounded runtime. Never run unreviewed code with live credentials. The command is disabled unless a mode is specified.

```sh
python3 -B -m modelfc.pl_shadow_once --authorization "$PLAN" --sha256 "$PIN" --check
```

Require PREFLIGHT_ONLY with the expected fixture count. Check that the complete batch is still pre-match, the next production run has sufficient clearance, and the authorization and quota evidence remain current. The clock window runs from 27 hours until strictly more than two minutes before the earliest kickoff. Preflight cannot confirm credential validity, transport availability or that FanDuel will offer fresh pairs.

Only with explicit live authorization, use the same plan and pin once under the approved runtime credential environment.

```sh
python3 -B -m modelfc.pl_shadow_once --authorization "$PLAN" --sha256 "$PIN" --execute
```

One E0 day claim precedes reservation. The only request is tournament 17, FanDuel. Review the shared ledger and private shadowclaim, shadowpayload and shadowreport records after execution. Keys use guarded_acquisition._name with day, competition E0 and bookmaker fanduel. Keep raw data private. HOLD, timeout, missing output or uncertainty requires inspection without resubmission, reset or refund. Never switch stores to evade the claim.

RECORDED means at least one valid pair. Check coverage separately by fixture, side and line. NO_VALID_PAIRS means no usable comparisons, not a negative model result. A complete end-to-end test also requires an independent final-result review after kickoff and settlement against the original forecasts.

## Separate dictionary acquisition when preparation has no usable definitions

This exception applies only after confirming no suitable reviewed preparation dictionary is available. It never completes or changes a preparation claim. The ordinary plan above still requires its original preparation record. Never retry a failed or uncertain operation. Authorization for the two-request preparation or the FanDuel quote does not authorize a dictionary request.

1. Verify both outstanding claims (dictionary and quote) are absent. Confirm sufficient E1 headroom, fresh balances, a safe gap and a separate one-request approval for the dictionary. Use the same protected plan schema with purpose `PRIVATE_E0_DICTIONARY`, metadata_day equal to selected_day and metadata_sha256 set to JSON null. All forecast, discovery and participant checks still apply. Run --check, verify all expected fixtures and then --execute once. Only the fixed English markets endpoint can be called in this mode. No odds or fixture discovery request occurs.
2. Require DICTIONARY_RETAINED. Review the original shadowdictclaim, numbered shadowdictpart records, shadowdictmanifest and shadowdictready in the same provider store. Names use _dictionary_name with selected_day, plus zero-based indexes for parts. The 32 MiB offline source limit applies. Each part carries at most 8 MiB of the exact response. Verify total length and digest after concatenating the decoded parts in order. Check the filtered digest, full-time soccer team-corner definitions, sides, outcomes and lines independently. On any HOLD report stage, leave all records untouched and stop.
3. Only after verification, recheck balances, E1 capacity, time and separate quote permission. Issue a new protected plan with purpose `PRIVATE_E0_FANDUEL_WITH_DICTIONARY`, fresh quota and authorization fields, and metadata_sha256 from DICTIONARY_RETAINED (digest of the inner manifest). Preserve day, forecast, receipt, discovery, provider store, team mapping and shared ledger. Repeat --check then --execute once under the original quote rules. This mode cannot fetch definitions. All modes share the original quote claim gate. A dictionary alone provides no prices.

## Seven-fixture private pre-match review

The opt-in PRIVATE_E0_PREMATCH_REVIEW plan produces a private, time-stamped research shortlist only. No qualified product handoff, publisher, E1 service or recurring preparation is changed. The sample timer is a single UTC date. It cannot run preparation or repeat a quote. Start only the timer after host review. Do not enable a recurring job or start the service manually.

### Freeze and review beforehand

1. On the previous London day, use the reviewed current calendar bundle, five pinned CSVs and original retrieval times. Check all seven fixtures and team IDs independently against the target day's retained discovery. Preview pl_corner_capture.prepare with next_day=True, selected_day set to the target date, and the real current as_of. Require seven complete forecasts without skips. For the actual freeze use pl_corner_research_runner.run_once with the same next_day and selected_day, original registry and authority, new private capture store and unique operation ID, no as_of. Require RECORDED, PAYLOAD_DURABLE_PRE_KICKOFF, and seven matching forecast identities. Never regenerate a prior freeze. This uses the established next-day cutoff, excluding all games on the observation date. Alternatively use the ordinary same-day path only if no attempt was made and current history fully reconciles.
2. Independently verify yesterday's complete shadowdictready, claim, parts and manifest in the canonical provider store. Only the dictionary crosses dates. Confirm the dictionary and target discovery will both be under 30 hours old when the job finishes. The new fixture bindings, reviewed aliases, receipt and candidate belong to the new cohort. The exact plan schema above applies with purpose PRIVATE_E0_PREMATCH_REVIEW, metadata_day one day before selected_day, and metadata_sha256 the approved dictionary manifest digest. The same preflight checks all seven forecast identities and rejects duplicate, moved or mismatched fixtures.
3. Verify the remaining Championship obligations and approved monthly reserve. Set max_requests to 1. Use the approved quota_floor covering all obligations. For scheduled mode only, set both quota_observed_at and quota_remaining to JSON null. This requires a live unmetered GET /v4/account inside the shared lock before reservation. The claim precedes the account check. No fallback to historic balances, retries or replacement claims. Use the real issued_at and expires_at five minutes after the scheduled time. Execution is limited to the final ten minutes before expiry. Expiry must be 10 to 60 minutes before the first kickoff, within 30 hours of issuance. A preflight can run earlier without credentials. It does not prove account eligibility.
4. Stage the exact reviewed release and dependency-locked isolated Python environment with modelfc importable under -I. Use a root-controlled read-only install. Review the service and timer templates in deploy, replacing /opt/REVIEWED_RELEASE and the isolated interpreter path with the accepted physical paths and both PLAN_SHA256 tokens with the hash of the protected /etc/modelfc/epl-private-review.json. Verify imports resolve to the reviewed code, LoadCredential uses the existing protected key, and no other job competes for the window. Check the rendered units with systemd-analyze verify. Run the exact ExecStartPre as modelfc-runtime without credentials. Require PREFLIGHT_ONLY with seven fixtures and zero provider requests. Install the units with no overwrite of unrelated work, reload the manager, start only modelfc-epl-private-review.timer, and verify the next elapse is 2026-12-30 18:50 UTC. Check that the service has not run. To cancel before execution, stop the timer. Leave prior evidence intact.
5. Inspect the service result and the private shadowreport via the original store. private_review.fixtures reports each of the seven teams' matchups. Each eligible side must pass team-total-no-vig-v1, at least 65% model probability, positive model expected profit and freshness at decision time. Keep one per team ranked by expected profit then edge, probability, price and stable line/direction. For new code use retrieval plus five minutes or kickoff, whichever comes first. The Dec 30 experiment remains pinned to 28306a8f and uses the original 15-minute change-time rule. Never present expired rows as current. A missing fixture, no fresh pairs and no qualifying line are separate outcomes. A successful capture can yield zero candidates. Stale pairs include individual timestamp ages for diagnosis and cannot qualify. No raw prices in the journal or Linear. If uncertain, report HOLD without restarting.
