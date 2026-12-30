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

Use the same inputs as the saved Spain and Italy goals consumer. Call
`capture(store, evidence, fixture_id, native=raw, native_sha256=pin,
native_retrieved_at=at, enabled=True)` on the local fixture day before kickoff.
The optional reviewed quarantine argument passes through to the consumer.
Use a dedicated owner-only absolute directory (0700, Linux unnamed-file
support). The pair contains the baseline and challenger with the same cutoff.
Both use only previous local dates. A missing shot field, invalid input,
ambiguous venue window or zero league denominator rejects the pair.

Retain the exact returned receipt and receipt_sha256 independently. The
receipt records observation of durable forecast bytes before kickoff. On any
exception hold the pair, preserve evidence and never backfill or overwrite it.
A repeated freeze with another timestamp will conflict. Verify original input
provenance independently. Hashes alone do not authenticate sources.

For a separately verified regulation final use the canonical result bytes
from the Spain and Italy goal settlement contract. Call
`settle(store, receipt, receipt_sha256, result_raw, result_sha256=pin,
season=season_start_year, enabled=True)`. This reads the frozen values and
returns both scores without refitting. Preserve the result pin. Replaying
the same result must not create another statistical sample.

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
