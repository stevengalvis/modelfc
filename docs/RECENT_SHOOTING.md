# Private Spain and Italy shooting comparison

No scheduler, provider, market decision, deployment activation or public endpoint.
Use the functions in `modelfc.recent_shooting` independently for SP1 and I1.
The existing same-season goal forecast runs unchanged. Keep synthetic evidence
in a separate directory from operator-reviewed evidence.

## Forward protocol

Use BTTS Brier score as the primary measure. Measure over 2.5 Brier and
mean absolute error per team as secondary diagnostics. Keep every eligible
pair, regardless of price. Compare only the same fixtures, one record per
league and provider fixture ID. Record exclusions separately. Do not use
these outputs for recommendations. Historical CSV corrections can differ
from the bytes available at kickoff.

Run the offline command on the local fixture day before kickoff. With no
`--enabled` flag it returns `DISABLED` and exits without opening inputs or
storage. The enabled command requires `SUPPLIED` provenance and the reviewed
football-data.org fixture ID, kickoff and mapped history names for both teams.
Use the same saved native calendar, normalized calendar, mapping and
current-season history as the Spain and Italy goals consumer. Supply hashes
from the reviewed bundle and original retrieval timestamps. Review provenance
and identity independently of the command. Hashes alone do not authenticate
sources.

```bash
PYTHONPATH=src python3 -m modelfc.si_shooting_capture --enabled \
  --store "$PRIVATE_STORE" --competition "$COMPETITION" \
  --season-year "$SEASON_START_YEAR" --selected-day "$LOCAL_DAY" \
  --fixture-id "$FIXTURE_ID" --home "$HOME_HISTORY_NAME" \
  --away "$AWAY_HISTORY_NAME" --kickoff "$REVIEWED_KICKOFF" \
  --provenance SUPPLIED \
  --native "$NATIVE_FILE" --native-sha256 "$NATIVE_SHA256" \
  --native-retrieved-at "$NATIVE_RETRIEVED_AT" \
  --calendar "$CALENDAR_FILE" --calendar-sha256 "$CALENDAR_SHA256" \
  --mapping "$MAPPING_FILE" --mapping-sha256 "$MAPPING_SHA256" \
  --history "$HISTORY_FILE" --history-sha256 "$HISTORY_SHA256" \
  --history-retrieved-at "$HISTORY_RETRIEVED_AT"
```

Use absolute file paths and a dedicated, existing, owner-only absolute
directory (0700, Linux unnamed-file support). Use this directory exclusively
through the command for forward captures. Keep the directory and its path
stable for the duration of a run. History uses a canonical filename such as
`SP1_2627.csv`. Kickoff and both retrieval times need explicit timezones.
Use `--quarantine-rayo-athletic` only with the independently reviewed
SP1 cancellation bundle. The command delegates to `recent_shooting.capture`
to freeze the baseline and challenger together using only previous local dates.
A missing shot field, invalid input, ambiguous venue window or zero league
denominator rejects the pair.

Retain the returned `receipt` and `receipt_sha256` independently. A completed
capture records that both the pair and receipt were durable before kickoff.
Rerunning with the same pinned bytes, identity, retrieval times and options
in the same store verifies and returns the original pair and receipt, even
after kickoff. A conflict, incomplete attempt, unverifiable record or missed
cutoff returns `HELD` with a nonzero exit status. Preserve the store and the
failure, especially if storage failed while writing the completion record.
Inspect that same store before any further use of the affected fixture.
Never backfill the capture or retry it in another store.

Only score independently retained successful command outputs. Command pairs
bind the request hash and require a matching claim, a matching pre-kickoff
completion and no hold at settlement. Never recover a rejected receipt from disk.
Legacy direct captures without a command claim keep their existing contract.

## Offline settlement

Prepare one JSON manifest per competition. Pin its saved bytes after reviewing
the fixture identities, capture outputs and result sources. The manifest has
three fields:

- `competition` is `SP1` or `I1`.
- `as_of` is an explicit timezone-aware cutoff at or before the current time.
- `entries` is a nonempty array. Each entry contains the string `fixture_id`,
  integer `season_year`, retained `receipt` object and `receipt_sha256`,
  `result_file` basename in the manifest directory, and `result_sha256`.

Use the canonical regulation final bytes from the Spain and Italy goal
settlement contract. Supply the verified actual `completed_at` and original
`retrieved_at`, both with timezones. Leave a fixture pending when its actual
completion time is unavailable. A kickoff offset, a finished-state receipt
time or the current time cannot establish completion. Include only results
retrieved by the cutoff. Keep this bundle and the original private capture
store separate from synthetic fixtures.

```bash
PYTHONPATH=src python3 -m modelfc.si_shooting_settlement --enabled \
  --store "$PRIVATE_STORE" --manifest "$ABSOLUTE_MANIFEST_PATH" \
  --manifest-sha256 "$REVIEWED_MANIFEST_SHA256"
```

The command reads both predictions from the verified capture and calls
`recent_shooting.settle` for scoring. Success writes canonical projection
bytes to stdout with `version`, `competition`, `as_of` and `rows`. Treat each
projection as a complete snapshot of its manifest. Retain the manifest and
its pins. Exact repetitions produce one row per fixture, ordered by fixture
ID, and replaying the same evidence produces byte-identical output. To expand
a snapshot, include its retained evidence in the next reviewed manifest so
conflicting versions of a fixture will be detected. Never append projection
rows from multiple runs.

Missing, invalid or conflicting evidence holds the batch and returns `HELD`
on stderr with a nonzero exit status and empty stdout. Resolve exclusions in
the reviewed manifest before intentionally building a different snapshot.
Without `--enabled` the command returns `DISABLED` before accessing inputs.
The command reads the private store and saved bundle and writes no files.

## Historical comparison

Call `replay_season(competition, source, observed_at=observed_at, year=year)`
with one canonical tuple of filename, bytes, hash and aware original retrieval
time for a completed season. Group samples by competition and starting year.
Use earlier dates in that season alone, at least 100 matches, five venue games
per team and a latest match no more than 14 calendar days earlier. This
approximates the live clock check. It cannot reproduce historical publication
times or calendar availability. Never mix this analysis with forward results.

Average the last five host home games and last five visitor away games for
shots and shots on target, including the corresponding defensive counts.
Smooth each with five league-average games and convert by previous league
goals per attempt on that side. Use 50% unchanged goal rate, 25% shots and
25% on target. Compare independent Poisson projections with the baseline.
The league control uses previous event frequencies and mean goals by venue.
All scores are losses, so lower values are better.
