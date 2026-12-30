# Offline recurring corner settlement planner

Run this ModelFC command explicitly against reviewed saved evidence for E0, SP1
and I1. Each invocation plans one batch. The planner reads private evidence and
returns a report on stdout. It opens no network connections and performs no
registry, capture, stage or publication writes.

```sh
python3 -B -m modelfc.recurring_corner_settlement --execute --inbox "$INBOX" --plan-sha256 "$PLAN_SHA256"
```

Without `--execute` it returns `DISABLED` before reading the inbox. Use an
existing owner-only directory with mode 0700 and regular owner-owned input files
with mode 0600. Keep stdout private. Review and pin the exact bytes of
`recurring-plan.json` (maximum 64 KiB). It has four fields.

| Field | Value |
| --- | --- |
| `version` | `recurring-corners-v1` |
| `as_of` | Offset-aware ISO timestamp bounding evidence observations |
| `e0` | List of reviewed E0 plans from the [EPL settlement contract](EPL_AUTO_SETTLEMENT.md), omitting `stage_dir`. Use a single original registry authority for all operations. |
| `fixtures` | List of reviewed SP1 and I1 fixture entries described below |

Either list may be empty. Use the existing E0 receipt filenames
`<fixture-id>.json` in the inbox or reference an existing pin in the saved
refresh store via the observed CSV plan. For SP1 and I1, each entry contains
`competition`, string `fixture_id`, absolute capture path `store_dir`,
`forecast_sha256`, and `result_sha256` (a list of reviewed result pins).
Save exact final bytes as `<result-pin>.json` in the inbox according to the
[SP1/I1 settlement contract](SPAIN_ITALY_CORNER_SETTLEMENT.md). Use an empty
result list for missing evidence. Establish provenance and exclude uncertain
capture writes during input review.

Repeated declarations collapse to one. Competing E0 plans for an operation
hold that operation. Competing SP1/I1 declarations for a fixture hold that
fixture. Multiple distinct result pins for one SP1/I1 declaration hold its
result. Missing, rejected and conflicting evidence stays held. The E0 planner
checks the frozen operation and reports `EXCLUDED_EXPERIMENT` for the
December 30, 2026 experiment. Other competitions are outside the manifest
contract.

The canonical stdout envelope contains `report` and its SHA-256 `sha256`.
`PLANNED` means the manifest was read. Inspect every operation, fixture and
hold before acting on the report. An E0 operation marked `CHECKED` contains
per-fixture dispositions. `READY` means the validated evidence could propose
a final event at the supplied cutoff. `EXISTING` means the same pinned
evidence is already at the final tip. The SP1 and I1 sections include the
existing settlement batch object, the SHA-256 of its canonical bytes and hold
diagnostics keyed by fixture ID. Invalid or unreadable manifests report
`HOLD` and exit nonzero.

Retain the manifest, pinned evidence and relevant registry snapshot for replay.
The same manifest bytes and unchanged evidence yield the same report bytes.
A changed chain, missing file or later observation can change a disposition.
Re-review and pin any changed input before planning another batch. Treat the
report as a review artifact. Existing settlement commands have their own
authorization and revalidate evidence at execution.
