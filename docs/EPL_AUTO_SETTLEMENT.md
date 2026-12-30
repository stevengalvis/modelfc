# Offline private EPL corner settlement

Use this opt-in command from a reviewed ModelFC release after the matches. It
appends evidence to the original private E0 research registry and stages a
private model-quality snapshot for review. It performs zero provider requests.
The December 30, 2026 experiment is excluded. No credentials are needed.

## Prepare the private inputs

Use the original registry authority and operation from the forecast freeze.
Check the pre-kickoff durability receipt. Independently verify each original
result source against the frozen football-data.org fixture ID, competition,
home and away teams, kickoff, regulation-final status, completion and retrieval
times, and both regulation corner counts. Retain the original bytes separately.
The command checks the supplied pins and contract. The operator establishes
provenance and independent verification before authorizing the plan.

Prepare distinct, existing, operator-owned 0700 inbox and stage directories
outside deployment or served paths. Place each approved receipt in the inbox as
`<fixture-id>.json`, owned by the operator with mode 0600. Use exact canonical
JSON bytes from `modelfc.acquisition_storage.encoded`. A receipt has these fields.

| Fields | Values |
| --- | --- |
| `fixture` | Exact original registry fixture object with competition, provider, provider_fixture_id, home_team, away_team and kickoff_utc |
| `status`, `period` | `FINISHED`, `REGULATION` |
| `completed_at`, `retrieved_at` | Original UTC instants with offsets, after the frozen kickoff and in chronological order |
| `home_corners`, `away_corners` | Verified regulation counts, integers from 0 to 1000 |
| `home_goals`, `away_goals` | Use null for both when supplying only corner results |
| `provider`, `source_sha256` | Result source name and SHA-256 of the separately retained original result bytes |

Write a 0600 `plan.json` in the same inbox. Independently check the SHA-256 of
the exact plan bytes. The plan has these fields.

| Field | Value |
| --- | --- |
| `purpose` | `PRIVATE_E0_CORNER_SETTLEMENT_V1` |
| `registry` | Original authority object with absolute `path` and integer `device`, `inode` and `owner` |
| `stage_dir` | Absolute private stage directory path |
| `operation_id` | Original registry operation ID |
| `candidate_sha256`, `durability_sha256` | SHA-256 of each original capture inner record's canonical bytes, excluding the storage envelope |
| `selected_day`, `next_day` | Original London fixture date in YYYY-MM-DD and original cutoff flag. Use false for a same-day freeze. |
| `receipts` | Object keyed by fixture ID. Each entry has `receipt_sha256` for the canonical receipt bytes, `source_sha256` for the original source bytes and `previous` for the reviewed pending chain tip's event hash, or null for a new chain. Omit entries whose evidence is unavailable. |

## Run and inspect

```sh
python3 -B -m modelfc.pl_auto_settlement --execute --inbox "$INBOX" --plan-sha256 "$PLAN_SHA256"
```

Without `--execute` the command reports `DISABLED` and reads no files.
`STAGED` reports counts by outcome. `RECORDED` is a new final event and
`EXISTING` is the same receipt already at the final chain tip. Review every
`HELD_*` count. Missing receipts or counts, invalid receipts, stale chain tips,
and conflicting status or final evidence receive no automatic event. Review
conflicting evidence through the manual evidence process. The projection uses
the existing accepted final tips, including any previously settled fixture for
which this batch held an alternate receipt.

The command validates the proposed full E0 projection before writing. An
incomplete or ineligible capture elsewhere in the registry can block projection
under the existing quality rules. The snapshot keeps the frozen probabilities
and expected counts and separates same-day and next-day cohorts. Its timestamp
is the latest included evidence observation or capture durability observation.
The reported file is an immutable 0600 store envelope in the stage directory.
The canonical bytes of its inner `record` match `projection_sha256`. Review
these bytes privately. The command performs no installation or publication.

A nonzero exit reports `HOLD`. Inspect the registry, authorities, input pins and
stage before retrying. An interrupted write may have left some immutable final
events in the registry. The exact plan can be replayed after resolving an I/O
failure. It reuses matching final tips with their original timestamps, and
makes the private snapshot visible atomically only after syncing the registry. Previous
snapshots remain available by content identity. Keep both directories private
and retain the plan and all source receipts for audit.

## Use a pinned E0 refresh CSV

The same command opts into saved refresh evidence when the pinned plan uses
`purpose: PRIVATE_E0_OBSERVED_SETTLEMENT_V1`. Keep the registry and capture
fields above, and replace `receipts` with these fields.

| Field | Value |
| --- | --- |
| `state` | Absolute state directory read by the E0 refresh evidence loader |
| `refresh_sha256` | Reviewed envelope hash accepted by `pl_refresh_evidence.load` |
| `previous` | Object keyed by fixture ID with each reviewed pending tip hash. Use an empty object for fresh chains. |

The E0 refresh evidence loader is required for this plan. Keep the staging
directory outside the refresh state. The command checks the CSV bytes against
the saved file hash and matches E0 and the frozen season, London date, exact
London kickoff, and ordered history names from the reviewed calendar mapping.
Missing, ambiguous, or conflicting rows are held. Both full-time scores and
both corner counts are required, with a consistent full-time result code.

An accepted row appends an `OBSERVED_FINAL` event. The saved retrieval time
bounds when the final was observed. The event carries the CSV envelope and file
hashes, the matched row, and the original candidate and durability bindings.
The private quality snapshot uses its corner counts. Replay of the same
observation retains the original event and snapshot.

## Optional post-refresh consumer for private MCP

This command is disabled by default. It has no network client. Never run it
from a mutable deployment as root. Use a separately reviewed root-owned copy
of the release and its isolated interpreter with no network access. Run only
after the existing baseline refresh has exited. Leave the original refresh,
morning selection and any experiment units independent of its exit status.

For a single approved operation, create a root-owned 0600 control.json in
a separate 0700 inbox. Pin its exact bytes in the operator service. Include
only these four fields.

* `plan` is the reviewed observed CSV plan above without refresh_sha256.
  Use /var/lib/modelfc/history/data/corner-refresh for state.
* `refresh_identity` is the reviewed [device, inode, uid] of that directory.
  Verify the actual refresh writer and the protected parent directories first.
* `projection_sha256` pins the entire installed epl-model-quality.json file.
* `expires_at` is an offset-aware deadline for this operation.

With separate authorization, provision the E0 retention control documented
in PL_SAVED_CALENDAR.md and a separate systemd path unit watching PathChanged
on /var/lib/modelfc/history/data/corner-refresh/status.json. Its oneshot
service should use PrivateNetwork=yes, Restart=no and this fixed invocation
with reviewed literal values substituted before installation.

```sh
"$REVIEWED_PYTHON" -I -B -m modelfc.pl_refresh_settlement --execute --inbox "$INBOX" --control-sha256 "$CONTROL_SHA256"
```

A validated, uncorrected E0 delivery within one hour supplies the dynamic
evidence pin. Skipped deliveries, conflicts, missing rows or the protected
2026-12-30 operation hold the batch. No fallback fetch occurs. The command
checks the registry and stages the projection under its lock. It only extends
the existing rows and atomically installs the verified private snapshot with
mode 0440 and group modelfc-runtime. Use one publisher. Verify both cutoffs
through model_performance. On HOLD inspect the immutable registry before any
replay. A partially completed write may already have appended events.
Only replay with the same delivery and authorized control. A different CSV
after an interrupted write requires review. Disable the path unit after the
operation. No units are installed or enabled by this change.

## Repeated deliveries for reviewed EPL operations

The optional offline command `python -m modelfc.pl_recurring_refresh` defaults to
DISABLED. It creates no schedule and makes no provider requests. Keep the existing
single-operation watcher separate. Never include the Dec 30, 2026 experiment.

For one delivery, use a root-owned private inbox containing mode 0600
`recurring.json`. Start from the single-operation control above. Keep
`projection_sha256`, `refresh_identity` and `expires_at`. Replace `plan` with
`plans` (1 to 32 distinct reviewed operations sharing a registry and private
stage directory) and add `"version":"e0-recurring-refresh-v1"`. Omit the
refresh pin inside each plan. The command binds all plans to the same original
uncorrected E0 refresh, at most one hour old.

An authorized root operator can use `--execute --inbox DIR --control-sha256 HEX`
with the independently reviewed digest of the exact control bytes. The command
locks the registry and checks every plan before appending evidence. A missing
or conflicting final holds that entire operation. Other complete operations
can install together in one projection. Check the per-operation states even
on nonzero exit. On interruption, verify the delivery and replay the same
control against that delivery. Never delete evidence to force a retry.
For each subsequent delivery, pin the current projection and include only
unresolved operations. A new cohort requires separate projection review.
