# Saved football-data.org season calendars for Spain and Italy

`modelfc.providers.football_data_org_saved.normalize` converts a saved v4
competition-matches response into the existing offline ModelFC `Evidence`
schema. SP1 uses PD/2014 and Europe/Madrid. I1 uses SA/2019 and Europe/Rome.
The resulting Evidence uses ModelFC's registered tournament ID.

```python
evidence = normalize(
    original_response_bytes,
    source_sha256=source_pin,
    retrieved_at=original_receipt_time,
    mapping=reviewed_mapping_bytes,
    mapping_sha256=mapping_pin,
    competition="SP1",
    season_year=season_start_year,
    selected_day=local_match_date,
    as_of=assessment_time,
    provenance="SUPPLIED",
)
result = report({evidence.competition: evidence}, as_of=assessment_time, spain_italy=True)
```

Import `report` from `modelfc.five_league_readiness`. Use the original aware
response-completion timestamp associated with the source hash, or explicitly
pass `retrieved_at=None` when the receipt is unknown. A future receipt rejects.
The report classifies an unknown receipt as UNKNOWN and an old receipt as STALE
under the existing calendar freshness rule. For FINISHED rows the kickoff must
precede the receipt, or the assessment time when the receipt is unknown.

Supply exact lowercase SHA256 pins for the bounded UTF-8 response and mapping.
The response and serialized calendar are each limited by the existing
2,000,000-byte calendar cap. The mapping limit is 20,000 bytes. Use the existing
[SP1/I1 mapping schema](SPAIN_ITALY_SAVED_READINESS.md) with source
`football-data.org`, source competition ID `"2014"` or `"2019"`, the actual
native season ID as a decimal string, the competition timezone and 20
independently reviewed team bindings. Reviewed source IDs and names must match
the native IDs and names exactly. History aliases come from those bindings.
The original response text in Evidence round-trips to the pinned bytes, and the
mapping bytes are carried through unchanged. The caller supplies any separate
history sources through the existing optional `sources` tuple.

The response must declare the requested season filter. Only the optional
`permission` filter is also accepted. It must contain all 380 matches, with
consistent counts, matching competition and season identities, one pair of
declared season dates throughout, and REGULAR_SEASON fixtures with no group.
The shared validator checks kickoff against the declared dates in league-local
time, verifies exact ordered team identities and enforces unique fixture IDs,
380 unique ordered pairs and 38 complete matchdays. Season dates are preserved
verbatim. Opening fixtures outside those dates still reject on this base.
The separate PR314 opening-matchday change owns that exception.

FINISHED requires REGULAR duration, nonnegative integer full-time goals and
a matching winner. Any supplied halftime goals must be consistent with the final
score. TIMED and SCHEDULED map to SCHEDULED. POSTPONED and CANCELLED keep their
statuses. These nonfinal states require null goals and winner. An ordinary
CANCELLED row produces null normalized goals and can block readiness as an
unresolved fixture. Active, awarded and unsupported statuses fail closed.

## Offline operator command

From the repository root, run the registered local-file command once per
league, supplying your independently recorded pins and original receipt time:

```bash
PYTHONPATH=src python3 -B -m modelfc.providers.football_data_org_saved \
  --competition SP1 --season-year 2026 --selected-day "$LOCAL_DAY" \
  --source "$SAVED_RESPONSE" --source-sha256 "$SOURCE_PIN" \
  --mapping "$REVIEWED_MAPPING" --mapping-sha256 "$MAPPING_PIN" \
  --retrieved-at "$ORIGINAL_RECEIPT" --as-of "$ASSESSMENT_TIME" \
  --provenance SUPPLIED
```

Use `--competition I1` for Italy. Both timestamp arguments require explicit
aware ISO-8601 values; if the original receipt is unknown, pass
`--retrieved-at unknown` (and use UNKNOWN provenance when it is unknown).
The command reads bounded local input files, calls the same `normalize`
function and shared readiness report, and prints the report JSON to stdout.
Exit zero means a report was produced, not readiness or authenticity.
Invalid input produces a rejection and nonzero exit. It performs no network
requests, changes no files and intentionally supplies no history or quotes;
use the Python API with separately pinned history inputs for those gates.

## SP1 2026 cancellation quarantine

The native PD/2014 season-2026 fixture 564698 with CANCELLED status, REGULAR
duration, a 0–0 placeholder and DRAW winner fails with
`UNFINISHED_SCORE_REJECTED`. Retain the untouched response, its SHA256 and
original receipt for separate diagnostic review. A separately implemented
quarantine would require explicit opt-in and independent review of the exact
native season and fixture, REGULAR_SEASON stage, round 8 and ordered teams
(Rayo Vallecano home, Athletic Club away) against the original
pinned bytes. It would have to retain all 380 fixture identities, keep this
row CANCELLED with null normalized goals, exclude it from played history, and
keep the Evidence schema unchanged. This adapter has no quarantine mode.

The synthetic tests establish source-to-schema checks. SHA256 pins and supplied
receipts carry provenance claims into the report. The shared gates retain
`normalization_authenticated=false`, `validated=false`, `live=false`, and
unqualified market consumers. Genuine acceptance requires independent review
of the original response, receipt and bindings.
