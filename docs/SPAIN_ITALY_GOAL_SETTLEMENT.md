# Offline Spain and Italy goals settlement

ModelFC owns this research-only library boundary. `settle` accepts a retained
unpriced SP1 or I1 report and a separately reviewed regulation-time final
result. It does not fetch data, fit a model, write files, calculate returns or
publish to a ledger. It is not connected to live operation.

Before calling it, independently retain and review the exact report bytes and
their SHA256 pin. Retain and independently review the exact canonical
`GoalObservation` bytes and their separate SHA256 pin. The result's
`completed_at` must be the actual, explicitly evidenced match completion time;
the calendar's finished-state receipt or a CSV receipt is not a completion
time. The result's `retrieved_at` must be the original result receipt. Both
timestamps must be timezone-aware. A history-only `ObservedFinalGoals` record
cannot be used as a settlement result.

Canonical result bytes are produced using the existing wire encoding:

```python
from dataclasses import asdict
from modelfc.acquisition_storage import encoded
from modelfc.goal_totals import _wire

result_raw = encoded(_wire(asdict(reviewed_goal_observation)))
```

For example, after independently recording the two pins and result season:

```python
from modelfc.spain_italy_goal_settlement import settle

outcome_bytes = settle(report_raw, result_raw,
    report_sha256=reviewed_report_sha256,
    result_sha256=reviewed_result_sha256,
    result_season_year=reviewed_result_season_start_year,
    line=2.5, enabled=True)
```

The saved-report validator checks the frozen forecast and selected line. The
wrapper checks the exact canonical result bytes, all fixture fields including
provider, fixture ID, ordered teams, competition, timezone and kickoff, plus
regulation FT status and score. `result_season_year` is the independently
reviewed start year (for example, 2026 for 2026/27); it must match the season
derived by the report validator from the forecast's league-local cutoff and
history filename. `GoalObservation` itself has no season field, so the result
pin does not bind this separate assertion: reviewers must verify the result's
season against its original evidence. No season or actual completion time is
inferred from a receipt.

The result must have been completed after kickoff and retrieved no earlier than
completion. Its retrieval must be no later than the actual system clock read
by the wrapper; there is no caller-supplied as-of override. Ensure the system
clock is accurate. Postponed, cancelled, mismatched, future, malformed,
noncanonical or incorrectly pinned inputs are rejected. The selected line
must be a half-goal line present in the retained report. Match totals use the
shared `goal_totals.settle`; BTTS labels use the exact regulation score.

The return value is immutable canonical JSON bytes containing the report pin,
forecast ID, result pin, result record, season, settlement clock and outcome
labels. It is always `RESEARCH_ONLY`, `validated=false`, `live=false`, with
zero provider requests. Pins and timestamps establish structural consistency,
not authenticity or evidence that the stated completion time is real. The
caller is responsible for independent source review and retention. These
synthetic checks do not establish genuine data validation or live acceptance.
