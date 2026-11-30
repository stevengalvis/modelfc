# Bounded private research runner and evidence reconciliation

Local-only continuation of `c1d12c55595e90e2792e3e96217359719c72861d`.
No study has started. The proposed twelve consecutive calendar weeks remain an
unapproved practical horizon, not a power calculation. BTTS stays research-only.
This does not add any provider/model-service call, timer, production configuration,
publication, qualification contract or allowlist change.

## Three small calls, no service

`pl_corner_research_runner.run_once` is disabled unless explicitly opted in.
Inputs are the same saved calendar, five history byte tuples and reviewed mapping
options used by the existing capture primitive, plus an operation ID, an existing
private registry and a separate existing empty private capture store. No caller
clock is accepted. The unchanged capture primitive validates readiness, computes
local model probabilities/baseline, and records its trusted-host durability receipt.

`record_evidence` is also opt-in: append one reviewed calendar-status or normalized
regulation-final result receipt for one reserved fixture. `inspect_fixture` is a
read-only status/chain view. These are finite library calls, not an execution CLI,
collector, study manager or scheduler. Use only synthetic/disposable inputs in the
current authorized task.

## Identity and reservation boundary

All participating calls must use the **same** private 0700 registry. An exclusive
nonblocking descriptor lock covers its bounded inventory, immutable reservation,
capture call and completion record. A durable intent reserves every selected-day
fixture before any forecast write. The stable identity is E0 + football-data.org +
fixture ID, with ordered teams and original kickoff also pinned. A reverse
ordered-teams/kickoff check rejects another provider ID claiming the same fixture.

Every proposed identity is checked before a duplicate result. Exact overlap returns
DUPLICATE and the original references; mixed overlap returns
BLOCKED_PARTIAL_DUPLICATE with all overlaps and uncovered identities. Both block the
whole batch, write no new capture and must be retained by the caller as coverage
outcomes. Identity conflicts take precedence; there is no automatic partial-batch
capture. Changed kickoff under the same fixture ID cannot create a second forecast.

Same operation and identical request returns the original completion after checking
the original capture store's inode identity and candidate/receipt hashes. Changing
the supplied destination does not move or regenerate the original capture. Changed
inputs under that operation ID conflict. Input/model pins and original timing are
never rewritten. A replaced/missing store is rejected rather than silently adopted.

A durable intent without completion returns INCOMPLETE; it prevents any subsequent
new capture in that registry. No automatic capture retry, migration, deletion or
recovery is implemented. Registry or capture writes with uncertain outcomes raise
ResearchWriteUncertain (or propagate the underlying pre-completion failure); inspect
the same registry/store. If the complete done record already exists, repeat delivery
validates and returns it without a new model call. No receipt is reconstructed.

Limits per call: at most 20 selected fixtures; exactly five history sources, each
bounded by existing MAX_SOURCE_BYTES; calendar at most 2,000,000 bytes; registry at
most 512 records, each below 256 KiB. Capacity failure is explicit, not permission
to rotate into another registry. These technical ceilings do not establish that a
particular twelve-week study fits; capacity and expected evidence volume must be
reviewed with that protocol. No unbounded input stream or directory traversal is
accepted.

## Reviewed append-only evidence

A transition review pin is SHA-256 of canonical `encoded()` bytes of:

```
{operation_id, fixture, candidate_sha256, kind, source_sha256, previous, reason}
```

`fixture` is the exact originally reserved normalized identity; `previous` is null
for the first event, otherwise the exact current event hash. First-event reason is
null; every later transition requires a nonempty reviewed reason. The pin identifies
the reviewed transition, not source authenticity or qualification. Genuine use
still requires separately authenticated original evidence and explicit review;
the synthetic tests compute their own synthetic pins only.

Calendar transitions reuse the strict full E0 calendar/mapping parser, with the
original mapping contract pin. Evidence must not predate the original capture
calendar or the prior chain evidence, and its retrieval cannot be in the future.
Changed ordered teams/IDs or absent fixture is rejected; absence does not prove
cancellation. Changed kickoff records RESCHEDULED; explicit calendar states record
POSTPONED or CANCELED; otherwise status evidence remains PENDING. Original forecast
identity and probabilities do not change.

Results reuse **only** `pl_product_source._result_source`, its pure normalized receipt
validator. No product freeze, qualification, projection, publication or result-writer
function is called. The existing receipt schema binds exact original fixture,
FINISHED/REGULATION status, completion/retrieval times, provider/source hash and
paired goals/corners statistics. Missing corner counts give PENDING. Valid complete
counts give FINAL only when capture had a valid pre-kickoff payload-durability
attestation and no postponed/canceled/rescheduled history. Late or rejected captures
are EXCLUDED_CAPTURE. A conflicting status history yields HELD_STATUS_CONFLICT,
even if a final result arrives; it is retained but not silently treated as eligible.

Corrections append to the current reviewed tip with their own original source and
recording times. Stale tips/forks conflict. Repeated identical transition delivery,
including after an uncertain event write, returns the existing event unchanged;
it does not retimestamp it. A different receipt needs a new reviewed transition.
Original forecast bytes and all earlier events remain untouched. No result grading,
ROI, profitability or qualification is produced; FINAL means validated result counts
are available for later research analysis, not that a study has passed.

Missing result evidence is MISSING_RESULT. Missing capture completion is INCOMPLETE.
The private inspection view exposes full event history, capture state and candidate
hash, so current status does not erase an earlier final, missing or conflicting state.
Original source bytes must remain independently retained by the operator; calendar
events store their exact source/bundle hashes and normalized binding, not a new
claim of external authenticity. Result receipts retain their normalized source data.

## Deliberately retained limits and decisions

- Existing whole-day rejection remains unchanged. Postponed/invalid fixtures can
  block all forecasts that day; mixed duplicate batches are also wholly blocked.
  Count every skipped/uncovered fixture explicitly; no claim of complete study
  coverage follows from a successful library call.
- Cross-store protection applies within the one authoritative registry, not across
  independently chosen registries or direct calls to the lower-level primitive.
  The future approved caller must enforce that namespace and access boundary.
- No rescheduled recapture, status-reversal eligibility policy, or automatic pending
  intent recovery is invented. Histories containing postponement/cancellation/
  reschedule remain held. A reviewed decision is required before a different policy
  or subsequent forecast attempt could be implemented.
- The research payload durability claim retains its trusted-host-clock/filesystem
  limitations. Receipt durability may be later; no independent timestamp proof is
  added. Host acceptance and raw-source authenticity were not tested here.
- An approved start/end window, timezone, cadence, denominator/analysis rules,
  environment/permissions/clock, source acquisition authorization and evidence
  custody are still required. No study window or schedule is selected/enforced by
  these primitives. The earlier calibration is complete and is not rerun here.

The existing replay semantics and every production qualification/publication gate
remain unchanged. This local implementation is a review artifact only.

The subsequent [bounded deployability review](EPL_RESEARCH_DEPLOYABILITY_REVIEW.md)
requires pinned `RegistryAuthority` configuration for enabled calls and inspection,
and adds read-only `reconcile_operation`. Its artifact recognition does not clear
pending intents or change study eligibility. Authority is operator-configured;
never automatically enroll a replacement directory on restart.

## Installed application boundary

The follow-on fixed factory operation runs one action as the existing non-root
`modelfc-runtime` account, with the absolute Python interpreter and source path
from the pinned installed release. The factory supplies the single approved
registry pin and job digest and controls which saved inputs and stores the runtime
can reach. Run from a trusted working directory with a controlled environment.

```sh
PYTHONPATH=<release>/src <release-venv>/bin/python -B -P -s -m modelfc <absolute-job.json> <job-sha256>
```

The job is one UTF-8 JSON object of at most 16,384 bytes, hashed as saved. Keys
below are required unless marked optional. Extra and duplicate keys are refused.
All SHA-256 values are lowercase 64-character hex strings. All paths are absolute
and normalized, with no symlinks. A file reference is exactly
`{"path":"<absolute-path>","sha256":"<saved-bytes-sha256>"}`. Referenced files
are nonempty and at most 2,000,000 bytes each. Result receipts have the existing
65,536-byte limit. The adapter uses those exact bytes without rewriting them.

| Keys on every job | Value |
| --- | --- |
| `version` | Integer `1` |
| `action` | `"inspect"`, `"capture"`, or `"append-evidence"` |
| `operation_id` | Original operation identifier, 1–80 ASCII letters, digits, underscores or hyphens |
| `registry` | `{"path":"<absolute-path>","device":<st_dev>,"inode":<st_ino>,"owner":<st_uid>}` with nonnegative integer identity fields from the existing, operator-approved directory |

| Action | Additional keys |
| --- | --- |
| `inspect` | Optional `fixture_id` selects fixture inspection. Alternatively, optional `expected_transition_sha256` selects an event to recognize during operation reconciliation. Omit both for operation reconciliation alone. |
| `capture` | `enabled` (boolean), `store_dir` (existing private capture directory), `calendar` (file reference), `options` (below), and `sources` (exactly five objects, each with `path`, `sha256`, `name` matching `E0_[0-9]{4}.csv`, and `retrieved_at` as an ISO 8601 timestamp with timezone). |
| `append-evidence` | `enabled` (boolean), `fixture_id`, `evidence` (file reference), `kind` (`"calendar"` or `"result"`), `reviewed_transition_sha256`, `previous` (null or current event SHA-256), and `reason` (null or a reviewed string of at most 2,000 characters). Include `options` exactly when `kind` is `"calendar"`. |

Fixture IDs are strings of 1–40 ASCII digits. Calendar `options` holds exactly
`contract` (the file reference of the reviewed mapping contract),
`competition` (`"E0"`), and `season_year` (integer). Capture adds
`selected_day` (`YYYY-MM-DD` in the calendar's existing day semantics).
The original calendar and result receipt retrieval times travel inside the
pinned bytes. The five history receipt times are explicit in the job.
Mutating actions require `enabled: true`; a boolean false returns `DISABLED`
before opening any referenced inputs or stores.

The process writes one bounded JSON object on stdout. Its required fields are
`version` (1), `action` and `operation_id` (strings or null until validated),
`state` (string), `provider_requests` (0), and `reason` (null or a fixed
diagnostic string). Depending on the action and artifacts present, it may include:

- State strings `capture_state`, `artifact_state`, and `expected_event_state`.
- SHA-256 strings `intent_sha256`, `request_sha256`, `candidate_sha256`,
  `event_sha256`, `reviewed_transition_sha256`, and `durability_receipt_sha256`.
  The event hash identifies the appended event, fixture chain tip, or matching
  reconciled event as applicable. The receipt hash covers canonical receipt bytes.
- Integer counts `event_count`, `overlaps_count`, and `uncovered_count`.

| Exit | Meaning |
| --- | --- |
| 0 | The action returned a library result. Read the state for the outcome, including exclusions, duplicates, missing evidence or an inspection `HOLD`. |
| 2 | Disabled or rejected. Fixed reasons are `USAGE`, `INVALID_JOB`, `ENABLE_REQUIRED`, `RUNTIME_DEPENDENCY_MISSING`, `JOB_MISSING`, `JOB_UNREADABLE`, `JOB_HASH_MISMATCH`, `INPUT_MISSING`, `INPUT_UNREADABLE`, `INPUT_HASH_MISMATCH`, `REGISTRY_MISSING`, `REGISTRY_BUSY`, `REGISTRY_REJECTED`, `STORE_MISSING`, `STORE_BUSY`, `RUNNER_REJECTED`, or `RUNNER_FAILURE`. |
| 3 | Mutation may be incomplete or its durability uncertain. State is `INCOMPLETE` or `UNCERTAIN`, with reason `RECONCILIATION_REQUIRED`. Preserve the job, source bytes, receipt times, operation ID, registry and capture store. Inspect the same operation and, for an append, supply the original transition pin. |

Treat an abnormal termination or absent result after dispatch of a mutating job
as uncertain. Keep originals available for reconciliation and use the existing
recovery table. A zero exit from inspection reports the artifacts observed.

### Minimal host prerequisites

- Pinned installed ModelFC release containing this module, with its locked Python
  runtime dependencies and Europe/London timezone data. The runtime account needs
  read/traverse access to the release and execute access to the interpreter.
- Existing operator-approved registry with the recorded device, inode, owner and
  absolute path. The registry and each used capture directory must be mode
  `0700`, owned by `modelfc-runtime`, with existing records mode `0600`.
  Inspect needs search/read and an exclusive directory lock on the registry and
  any linked capture store. Append additionally needs registry write access.
  Capture additionally needs registry write access and write access to an
  existing clean private destination for a new operation.
- Saved job and inputs must be readable by the runtime, singly linked regular
  files owned by root or the runtime, with group/other write bits clear.
  Ancestors must pass the existing ownership, traversal and symlink guards.
  Restrict read ACLs to the runtime and authorized evidence custodian. Retain the
  job digest, independent registry configuration and original inputs.
- Capture needs an existing writable private scratch parent for the history
  adapter, a healthy host clock, and the existing Linux private-store
  filesystem support for directory locking, `O_TMPFILE`, `/proc/self/fd`
  linking, and file/directory `fsync`. Append uses the same write primitives.

If any prerequisite is absent, the operator supplies it through the existing
host setup and retains the approved registry pins. This entrypoint creates no
directory or registry authority. Installed release availability, the account,
the registry pins, filesystem/clock acceptance and original authenticated inputs
are host prerequisites whose current status requires operator verification.
