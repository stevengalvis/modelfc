# Offline Spain and Italy saved-price goals consumer

Use the [offline unpriced goals command](SPAIN_ITALY_GOALS_CONSUMER.md) to freeze the reviewed inputs first.

## Attach reviewed saved FanDuel prices

First retain the exact successful unpriced command output and independently
record its SHA256 pin **before** obtaining prices. Then supply a separately
retained OddsPapi response and filtered market metadata (each individually
pinned), the original aware quote receipt time, and an independently reviewed,
pinned JSON binding with fields `forecast_id`, `competition`,
`quote_fixture_id`, `home`, `away`, `kickoff` (the forecast's UTC ISO
timestamp), and `bookmaker` (exactly `fanduel`). The same line must be
present in the retained unpriced report.

```bash
PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 python3 -m modelfc.spain_italy_priced_goals \
  --enabled --forecast "$FORECAST_FILE" --forecast-sha256 "$FORECAST_PIN" \
  --payload "$QUOTE_FILE" --payload-sha256 "$QUOTE_PIN" \
  --metadata "$METADATA_FILE" --metadata-sha256 "$METADATA_PIN" \
  --binding "$BINDING_FILE" --binding-sha256 "$BINDING_PIN" \
  --retrieved-at "$QUOTE_RECEIPT" --line 2.5
```

This command reconstructs and verifies the retained immutable forecast, its
record ID and shared model implementation hash. It does not refit or change
its freeze timestamp. The quote receipt must be strictly after the freeze;
changes cannot postdate retrieval. The receipt must be at most five minutes old at
the real clock time, before kickoff. The consumer requires a complete
unambiguous BTTS pair and full-time match-total pair for the selected line.
Inputs are bounded, and only explicit local files are read. The output
includes the exact forecast report pin and paired probabilities/prices,
not EV, recommendations, qualification, settlement, or activation. It remains
`RESEARCH_ONLY`, `validated=false`, `live=false`. Invalid evidence exits
nonzero with a fixed rejection message. Pins and supplied timestamps are not
independent authentication of origin; do not backdate or replace the
already-retained forecast report.
