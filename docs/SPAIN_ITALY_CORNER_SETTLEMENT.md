# Offline SP1/I1 corner settlement

Use `modelfc.spain_italy_corner_settlement.settle` for one competition at a time.
ModelFC owns the batch because it checks application evidence and produces
research outcomes. Invoke it explicitly with `enabled=True` and an aware
`as_of` timestamp. Keep that cutoff and the reviewed inputs for replay.

```python
from modelfc.spain_italy_corner_settlement import SettlementInput, settle

batch = settle(
    "SP1",
    [SettlementInput(fixture_id, capture_dir, forecast_pin, ((final_bytes, final_pin),))],
    as_of=cutoff,
    enabled=True,
)
```

Supply one entry per fixture. Each directory is a trusted private capture
store from `spain_italy_corner_capture`. Retain the independently reviewed
forecast SHA-256 and exclude any attempt reported as a capture write with an
uncertain outcome, even if its files are visible. The batch opens the store
read-only and checks the claim, payload, receipt and completion chain. Only
successful predictions with evidence of durability strictly before kickoff
qualify.

Pass independently verified saved final evidence as pairs of exact bytes and
reviewed SHA-256 pins. Establish source authenticity, match completion time,
receipt time and regulation-period counts during review. A digest binds bytes
to a pin. Use `acquisition_storage.encoded` to serialize the reviewed record
with exactly these fields:

- `fixture` contains `competition`, `provider`, `fixture_id`, `kickoff`,
  `home`, `away`, `home_id` and `away_id` as in the captured forecast.
  The kickoff must identify the same instant and carry a timezone offset.
- `season_year` is the integer starting year and `local_date` is the
  ISO match date in Europe/Madrid or Europe/Rome.
- `status` is `FINISHED` and `period` is `REGULATION`.
- `completed_at` and `retrieved_at` are ISO timestamps with offsets.
  Kickoff must be strictly earlier than completion, which must be at or
  before retrieval. Retrieval must be at or before the batch cutoff.
- `corners` contains `home` and `away` nonnegative integer counts, including
  regulation stoppage time.

A fixture with missing or rejected capture evidence is held and omitted.
A valid capture with absent, invalid or conflicting final evidence is held
with both `actual` and `result_sha256` set to null. Exact duplicate result
pairs are replayable. Differing pairs are treated as a conflict even when
their counts agree. Duplicate fixture entries reject the batch before store
access. Hold diagnostics are available in `batch.holds`.

`batch.raw` is canonical JSON with exactly `version` (`si-corners-v1`),
`competition` and `rows`. Rows are ordered by string fixture ID. Each row
contains `id`, `kickoff` (UTC ISO), `expected` (array of means ordered home then away),
`probabilities` (home then away, overs at 3.5, 4.5, 5.5 and 6.5),
`actual` (array of counts ordered home then away or null), `forecast_sha256` and
`result_sha256`. Retain `batch.sha256` alongside the exact bytes. Replaying
the same evidence at the same cutoff yields the same bytes and pin. A later
run with newly reviewed evidence produces a separate artifact.
