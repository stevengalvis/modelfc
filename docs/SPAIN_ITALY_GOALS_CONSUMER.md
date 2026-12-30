# Offline Spain and Italy goals consumer

This explicitly enabled research consumer accepts one SP1 or I1 fixture and
one current-season Football-Data CSV. It reads only supplied local files and
performs no provider requests, quote collection, settlement, or publication.
It produces unpriced BTTS and full-time match-total probabilities. The result
is unqualified, `validated=false`, and `live=false`.

Prepare and independently review these inputs before running:

* The exact Evidence calendar bytes and its SHA256 pin, together with the
  reviewed team mapping bytes and their SHA256 pin. The calendar must be the
  exact output of the native normalizer described in
  [the saved calendar guide](FOOTBALL_DATA_ORG_SP1_I1_SAVED.md).
* The separately supplied original football-data.org season response bytes,
  their SHA256 pin, and the original timezone-aware receipt time. The mapping
  must bind all provider team IDs and names to the CSV names in order.
* The independently supplied original current-season CSV, named exactly
  `SP1_2627.csv` or `I1_2627.csv` for the 2026 season (adjust the year for
  other seasons), its SHA256 pin, and its original aware receipt time. Its
  completed rows must all precede the selected league-local day.
* The exact provider fixture ID, selected local day, season start year, and
  requested half-goal lines. Use `SUPPLIED` provenance for reviewed inputs;
  `SYNTHETIC` is for synthetic examples. Unknown provenance is not eligible.

Run the registered command from the repository root with independently
recorded pins and original receipt times:

```bash
PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 python3 -m modelfc.spain_italy_goals \
  --enabled --competition SP1 --season-year 2026 --selected-day "$LOCAL_DAY" \
  --fixture-id "$FIXTURE_ID" --provenance SUPPLIED \
  --native "$NATIVE_FILE" --native-sha256 "$NATIVE_PIN" \
  --native-retrieved-at "$NATIVE_RECEIPT" \
  --calendar "$CALENDAR_FILE" --calendar-sha256 "$CALENDAR_PIN" \
  --mapping "$MAPPING_FILE" --mapping-sha256 "$MAPPING_PIN" \
  --history "$HISTORY_FILE" --history-sha256 "$HISTORY_PIN" \
  --history-retrieved-at "$HISTORY_RECEIPT" --line 2.5
```

Use `I1` for Italy; repeat `--line` for up to 20 distinct half-goal lines.
Inputs are bounded at 2 MB for each native response, derived calendar and CSV,
and 20 KB for the mapping. Timestamps must include a timezone. There is no
caller-supplied freeze time: the consumer reads the actual local system clock,
requires the selected day to be the current league-local day, and freezes
before the fixture kickoff. Ensure the clock is accurate. Both original receipt
times must be known and no later than that freeze; each must follow the kickoff
of each prior result it describes. The calendar must be fresh and every prior
fixture resolved. The CSV and native results must agree in both directions on
local day, ordered teams and regulation score. The native source supplies
fixture IDs and kickoff times; its finished-state receipt and the CSV receipt
are used as observed evidence, never as match-end times. The shared model also
requires sufficient recent league and venue history. A cold start is rejected.

The command defaults to strict native normalization and requires the resulting
Evidence, including its derived calendar bytes, to match the reviewed supplied
Evidence exactly. If the supplied SP1 2026 calendar was produced with the
[independently reviewed cancellation quarantine](FOOTBALL_DATA_ORG_SP1_I1_SAVED.md#sp1-2026-cancellation-quarantine),
append `--quarantine-rayo-athletic` to the command. In Python, pass
`quarantine_rayo_athletic=True` to `prepare` or `consume`. Use the same
original native bytes, SHA256 pin and receipt that produced the reviewed
calendar. Exact Evidence matching still applies. Fixture 564698 remains
`CANCELLED` with null goals and contributes no played history. If it predates
the selected day, readiness still reports `CALENDAR_PRIOR_UNRESOLVED` and the
consumer rejects the cohort with `CALENDAR_NOT_ELIGIBLE`.

Output contains the frozen model, source and history pins,
receipts, probabilities and implementation hashes. It prints JSON on success;
invalid input is rejected with a nonzero exit. No files are written by the
consumer. It accepts no prices and does not calculate EV or recommendations.
For existing offline saved-price research, retain and independently pin the exact
successful JSON report **before** collecting any quotes. Then follow the
[saved-price goals consumer guide](SPAIN_ITALY_PRICED_GOALS.md) for independently
reviewed fixture binding, original FanDuel quotes and market metadata, and
pre-kickoff receipt/freshness checks. That separate command matches complete
BTTS and match-total price pairs without refitting or regenerating the forecast.
Settlement and live recommendations are not provided by either command.

Pins and caller-supplied receipts are structural evidence, not independent
authentication of the underlying data, identities or acquisition times. The
output is offline research only and does not qualify either market or league.
