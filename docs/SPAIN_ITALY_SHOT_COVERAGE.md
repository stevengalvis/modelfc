# Offline SP1/I1 shot coverage

This separate audit counts the shot coverage of saved Football-Data CSVs for
Spain's SP1 or Italy's I1, one league per run. It does not fetch data, reconcile a
fixture calendar, activate a model, or establish current or complete league
coverage. Synthetic tests are not evidence of real-world coverage.

Supply only locally held evidence with an independently recorded original
retrieval time and reviewed SHA-256 for each file. Do not substitute file mtime,
copy time, or a guessed retrieval time. The timestamp is an operator attestation;
the hash identifies the bytes but does not independently prove their origin or
retrieval time. Use an observation timestamp that is actually supported by the
evidence. The command reads regular, non-symlink files, at most 32 files and
2,000,000 bytes each, and does not modify the originals.

```sh
PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 python3 -m modelfc.spain_italy_shot_coverage \
  --competition SP1 --before YYYY-MM-DD --as-of OBSERVATION_TIMESTAMP \
  --source /REVIEWED/SP1_2526.csv SHA256 ORIGINAL_RETRIEVAL_TIMESTAMP \
  --source /REVIEWED/SP1_2627.csv SHA256 ORIGINAL_RETRIEVAL_TIMESTAMP
```

Use `I1` and canonical `I1_YYZZ.csv` names for Italy. Timestamps must include a
timezone. Each filename must identify consecutive season years and all rows must
have the matching `Div` and July-boundary season. The exclusive cutoff cannot be
later than the observation date in Europe/Madrid for SP1 or Europe/Rome for I1.
All rows must be no later than the original retrieval's local date; retrieval must
not be after observation. The date-only source cannot establish whether a match
finished before an intraday retrieval. The audit validates all supplied rows,
including those on or after the cutoff, and counts only those strictly before it.

The JSON report includes the competition, cutoff, observation timestamp, source
receipts (filename, hash, retrieval timestamp, age and column presence), and
season rows sorted by season. Each fixture is counted once using its home record.
`fixtures` is the observed eligible denominator; `complete_shot_fixtures` requires
all four of HS, AS, HST and AST. `incomplete_shot_fixtures` is the remainder.
For each of those four fields, `known`, `missing` and `zero` count fixtures;
`zero` is included in `known`, while an absent column or blank cell is `missing`.
Missing values are never inferred as zero. A season with no eligible rows has no
season entry; `excluded_at_or_after_cutoff` counts excluded fixtures separately.
`calendar_completeness=NOT_ASSESSED` means denominators cover only supplied rows,
not all expected fixtures. Sources may be absent altogether for other seasons.

The audit calls `history_coverage.validated_sources` with full validation and
requires provenance. Duplicate fixtures, invalid pins, missing provenance, wrong
league or season, inconsistent results, malformed or negative shot counts, and
shots on target greater than shots for either team reject the entire audit. The
full validator also checks other populated statistics, so bad corners or xG can
reject a shot audit. It does not check every conceivable football inconsistency,
including goals exceeding shots. There is no repair or silent exclusion. A rejected
input produces no JSON and exits nonzero with `SHOT_COVERAGE_REJECTED`; inspect
pinned source evidence privately to diagnose the cause. Argument errors are also
nonzero. A successful report is descriptive, not a readiness or activation grant.
