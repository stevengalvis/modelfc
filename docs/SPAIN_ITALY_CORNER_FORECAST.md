# Private same-day Spain and Italy corner forecasts

The opt-in consumer returns team corner over/under probabilities at 3.5, 4.5,
5.5 and 6.5 for one scheduled La Liga (SP1) or Serie A (I1) fixture. It reads
local files and prints JSON to standard output. It does not write files, call
providers, collect prices, calculate EV, publish results, or activate a league
or market. Treat the output as private, unqualified research evidence.

## Prepare the saved inputs

- Independently review and pin the original football-data.org PD or SA season
  response, the complete team mapping from native IDs and names to exact CSV
  labels, and the normalized calendar described in the
  [saved calendar guide](FOOTBALL_DATA_ORG_SP1_I1_SAVED.md). Keep the original
  timezone-aware receipt time for the native response.
- Supply the current season and four preceding seasons of Football-Data CSVs,
  each with its independent SHA-256 pin and original timezone-aware receipt
  time. Use canonical basenames such as `SP1_2223.csv` through `SP1_2627.csv`
  for a 2026 start year. For Italy use `I1`. Receipt times must be known and
  no later than the observation. The current CSV receipt must be at most 14
  days old and strictly after the kickoff of each reconciled prior fixture.
- Use the exact native fixture ID and current league-local date (Europe/Madrid
  or Europe/Rome). Use `SUPPLIED` for reviewed inputs and `SYNTHETIC` for test
  fixtures. Input pins and receipts are caller assertions and do not
  independently authenticate the source or acquisition time.

## Run the consumer

```bash
PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 python3 -m modelfc.spain_italy_corner_forecast \
  --enabled --competition SP1 --season-year 2026 --selected-day "$LOCAL_DAY" \
  --fixture-id "$FIXTURE_ID" --provenance SUPPLIED \
  --native "$NATIVE_FILE" --native-sha256 "$NATIVE_PIN" \
  --native-retrieved-at "$NATIVE_RECEIPT" \
  --calendar "$CALENDAR_FILE" --calendar-sha256 "$CALENDAR_PIN" \
  --mapping "$MAPPING_FILE" --mapping-sha256 "$MAPPING_PIN" \
  --source "$CSV_2223" "$PIN_2223" "$RECEIPT_2223" \
  --source "$CSV_2324" "$PIN_2324" "$RECEIPT_2324" \
  --source "$CSV_2425" "$PIN_2425" "$RECEIPT_2425" \
  --source "$CSV_2526" "$PIN_2526" "$RECEIPT_2526" \
  --source "$CSV_2627" "$PIN_2627" "$RECEIPT_2627"
```

Append `--quarantine-rayo-athletic` only if the pinned calendar was built
with the [reviewed SP1 cancellation quarantine](FOOTBALL_DATA_ORG_SP1_I1_SAVED.md#sp1-2026-cancellation-quarantine).
The quarantined fixture still contributes no played history and blocks the
consumer if the calendar gate finds it unresolved in the past.

The command reconstructs the calendar from original bytes and requires an
exact match to the supplied calendar and pin. The calendar must be fresh and
pass the existing unresolved-fixture gate. The actual system clock must be
strictly before kickoff at the start and end of preparation. There is no
override for the observation time. For Python callers, the entry point is
`modelfc.spain_italy_corner_forecast.consume`.

The current-season history reconciles in both directions against finished
native results before the selected league-local day, including ordered team
labels, regulation goals and complete corner counts. Same-day rows never
enter the model. Earlier seasons supply complete corner observations using
exact CSV labels. The consumer does not establish historical season
completeness or infer cross-season aliases.

## Read the result

- `RESEARCH_ONLY` means the existing venue-opponent corner model produced
  probabilities. Output binds the fixture, freeze time, cutoff, source pins
  and receipts, model settings and implementation hashes. The model input pin
  identifies the sorted observations, and the evidence pin hashes the
  canonical result before the pin is inserted.
- `SKIPPED` means there were fewer than 100 complete league team observations
  or fewer than five relevant home or away venue observations. The command
  returns the evidence and reasons without a prediction. Both result states
  exit zero.
- Invalid inputs or computation failures produce a nonzero exit and no JSON.
  The command writes a fixed rejection diagnostic to standard error.

## Private durable capture

`modelfc.spain_italy_corner_capture.capture` is a separate Python-only,
explicitly enabled wrapper around `consume`. It has no scheduler, provider client,
public ledger, or activation path. Supply the same `Evidence`, fixture ID,
native bytes, pin, receipt and quarantine option as the consumer, plus
`store_dir` and `enabled=True`. With the default `enabled=False` it does not
open the store or run the model. The store must already exist at an absolute,
trusted path, be owned by the current user and have mode `0700`. Reserve one
private store per capture attempt; it is not a shared fixture registry.

```python
from modelfc.spain_italy_corner_capture import capture

result = capture(store_dir, evidence, fixture_id, native=native_bytes,
                 native_sha256=native_pin, native_retrieved_at=native_receipt,
                 enabled=True)
```

An exclusive nonblocking directory lock serializes each store. The immutable
claim binds competition, fixture, season, all supplied source bytes, pins and
receipts, options, model configuration and implementation hashes. The payload
retains the consumer's exact canonical JSON bytes, including its evidence pin,
model-input hash, actual league and venue observation counts and skip reasons.
The receipt binds the payload after file and directory fsync; a separate
completion record binds the receipt and records the host clock after its file
and directory fsync. `PAYLOAD_DURABLE_PRE_KICKOFF` requires both those writes
to have completed strictly before kickoff. `SKIPPED` preserves a timely
insufficient-history result without a prediction; `LATE_EXCLUDED` is never a
prematch capture, including when a write finishes exactly at kickoff. The
completion record itself attests the earlier payload and receipt writes, not its
own completion time. Timing depends on the trusted host clock and caller-supplied
source receipt times; neither authenticates the provider.

An identical request replays the stored bytes without recomputation or a new
clock observation, even after kickoff. Changed input, fixture, model or code
conflicts. An incomplete store stays `INCOMPLETE` and no missing observation is
reconstructed. A `CaptureWriteUncertain` exception means **hold the attempt**:
inspect the same store and do not automatically retry, even if a complete record
is visible. A failure during the first claim write may leave no visible file,
so the caller must retain that hold outside the store; an empty directory alone
cannot prove no write was attempted. Clock rollback after writing also produces
this hold. Recovery or a new attempt requires separate operator review. Nothing
here authorizes provider calls, live use, scheduling or publication.

## Offline odds discovery rehearsal

Call spain_italy_odds_binding.bind with three original byte strings, their independently
reviewed SHA-256 pins in order, an aware as_of and enabled=True. Inputs are a verified
capture result, a saved list of discovery fixtures, and a reviewed JSON object with
competition, season_year, mapping_sha256, tournament_id, slug and teams. Each of the
20 teams maps source_id (native string) and history_name to participant_id (integer)
and participant_name. Check the provider roster against the native calendar before
pinning. Never infer a tournament ID from synthetic tests.

MATCHED_OFFLINE verifies one ordered fixture identity. It cannot authenticate the
source, prove bookmaker coverage or qualify a price. The caller must check provenance
and the original capture store. Future pricing must verify both sides of a market,
bookmaker identity, status and shared retrieval freshness. No provider registration,
network calls or scheduling occur here.

Run from a reviewed checkout with the original evaluation timestamp. Omitting
the flag leaves the command disabled.

```sh
PYTHONPATH=src python3 -B -m modelfc.spain_italy_odds_binding --enabled \
  --capture "$CAPTURE" --capture-sha256 "$CAPTURE_SHA" \
  --discovery "$DISCOVERY" --discovery-sha256 "$DISCOVERY_SHA" \
  --review "$REVIEW" --review-sha256 "$REVIEW_SHA" --as-of "$EVALUATED_AT"
```

## Private offline bookmaker comparison

Use the original output of a successful durable capture and verify it against
the private capture store before pinning the export. Hold any capture attempt
with an uncertain write. Supply the discovery and review files described
above, plus the original saved OddsPapi FanDuel fixture prices and their saved
market metadata. Independently record SHA-256 pins for all five files, the
original price retrieval time and the intended pre-kickoff evaluation time.
Pins identify the reviewed bytes. Durability and source provenance depend on
the trusted capture host and retained observations.

```sh
PYTHONPATH=src python3 -B -m modelfc.spain_italy_corner_comparison --enabled \
  --capture "$CAPTURE" --capture-sha256 "$CAPTURE_SHA" \
  --discovery "$DISCOVERY" --discovery-sha256 "$DISCOVERY_SHA" \
  --review "$REVIEW" --review-sha256 "$REVIEW_SHA" \
  --response "$RESPONSE" --response-sha256 "$RESPONSE_SHA" \
  --metadata "$METADATA" --metadata-sha256 "$METADATA_SHA" \
  --retrieved-at "$PRICE_RETRIEVED_AT" --as-of "$EVALUATED_AT"
```

The Python entry point is `modelfc.spain_italy_corner_comparison.compare`.
Pass the same five inputs as bytes, a `pins` mapping keyed by their argument
names, aware `retrieved_at` and `as_of` datetimes, and `enabled=True`.
Both entry points default to `DISABLED` and skip evidence reads in that state.

The capture completion must precede the original retrieval. Evaluation must
be before kickoff and within 300 seconds of retrieval, inclusive. Price
change timestamps are checked against retrieval and can precede it by more
than 300 seconds. A full-time over/under pair from the same FanDuel market is
required for each home and away team corner line from 3.5 through 6.5.
Missing, stale, inactive, contradictory or ambiguous evidence holds the
entire comparison. The command prints a `HOLD` record and exits 1 in that case.

A successful command prints a deterministic, versioned `RESEARCH_ONLY` JSON
record with the source pins, native and bookmaker-provider fixture identities,
retrieval and evaluation times, and 16 comparison rows. Each row gives the
frozen probability, the saved quote, the reciprocal decimal price normalized
by the pair's total implied probability, and the frozen probability minus
that no-vig market probability. Keep the output private. The entry point
reads local files and writes only to stdout.
