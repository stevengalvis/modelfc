# Spain and Italy team-goal totals

`modelfc.spain_italy_team_goals.consume` is an offline library entry point for
one SP1 or I1 regulation team total. It returns canonical JSON bytes marked
`RESEARCH_ONLY`, `qualified=false`, `validated=false` and `live=false`.

Supply the retained unpriced report bytes and their independently reviewed
`forecast_report_sha256`. The requested half-goal line must appear exactly
once in the report's `full_time_match_totals` and pass the existing saved-report
validation. The wrapper uses the frozen rate for the exact `HOME` or `AWAY`
team and records the exact `OVER` or `UNDER` selection.

Pass a `SavedQuotes` with the original FanDuel payload, market metadata,
independent pins and the original retrieval timestamp. Pass the reviewed
cross-provider binding as `binding_raw` with its independent `binding_sha256`.
The binding contains `forecast_id`, `team_forecast_id`, `competition`,
`quote_fixture_id`, `home`, `away`, `kickoff` and `bookmaker` (`fanduel`).
For binding preparation, use the saved-report validator
`spain_italy_priced_goals._load_frozen_report` with the selected line, then use
`team_goal_totals.forecast` with the same side, line and direction to obtain the
selection's `record_id`. Independently verify the fixture join, selection and
evidence provenance before pinning the binding. Hashes establish byte integrity.

The shared consumer enforces freeze-before-retrieval, pre-kickoff use, and
a five-minute retrieval window against the current UTC clock. Changes may
predate retrieval by any interval and must never be later than retrieval.
The paired Over/Under market must be active and free of explicit stale flags
for the exact team and line. Rejected evidence raises an exception. Successful
results retain the original forecast ID, report pin, selection ID, quote
receipt, quote timestamps, snapshot ID and evidence pins.
