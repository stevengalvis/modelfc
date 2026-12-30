# Private EPL timing trial, January 2027

Use five London fixture dates, one frozen slate per date. Reconcile against the latest approved fixtures before binding. Stop on a changed slate or missing prerequisites. Do not substitute dates. All times below are UTC. The planned source is the [league schedule](https://www.premierleague.com/en/news/4713230/seven-boxing-day-matches-confirmed-as-festive-fixtures-are-released).

| Day | Fixtures | Earliest kickoff | Early FD | Late FD |
| --- | ---: | --- | --- | --- |
| Jan 1 | 1 | 20:00 | 18:30 | 19:30 |
| Jan 2 | 7 | 12:30 | 11:00 | 12:00 |
| Jan 3 | 2 | 14:00 | 12:30 | 13:30 |
| Jan 5 | 5 | 19:30 | 18:00 | 19:00 |
| Jan 6 | 4 | 19:30 | 18:00 | 19:00 |

Start DraftKings 45 seconds after FanDuel only after FanDuel exits and the shared runner is free. Skip an unsafe slot. No overlap, retry, backfill or additional refresh. Both authorizations expire five minutes after the window starts. Actual offer freshness ends five minutes after retrieval or at kickoff if earlier. Deliver the private comparison immediately after both jobs. Include book, timestamp and expiry. On partial coverage label the missing book and do not claim the best across both.

## Admission and reserve

- Require a verified release and reader binding, a fresh authorized account check for each book, actual UTC ledger rollover and a reconciled remaining demand forecast for Championship, Spain, Italy, MLS and any other obligations. Protect all remaining nontrial demand plus at least one unused credit in both balances. Use the larger protected requirement as quota_floor in every plan. Check both available balances minus that floor against the entire remaining trial demand before admission and again each date. Unknown demand, entitlement, rollover, reserve or per-request cost means HOLD.
- Cap at six metered requests per date and thirty overall, including failures and uncertain reservations. Track all reservations against the five dates. Do not count speculative batch savings. No automatic live activation, public output or betting.
- Maintain the existing lock, E1 idle and time separation checks, and all protected settlement and Spain/Italy jobs. Use approved one-shots only. The legacy tomorrow scheduler cannot run this trial.

## Preparation and reading

1. Freeze and verify the forecast candidate and receipt for the whole slate before odds. After London midnight use pl_prepare_entry with its existing protected admission and a version 2 preparation authorization, selected_day today, max_requests 1 for discovery only. Review the retained fixture bindings.
2. Use the version 1 PRIVATE_E0_DICTIONARY one-shot on the same date with the same bindings, aliases, paths, discovery and forecast pins. Verify the retained manifest, projection and ready marker before issuing quote plans. One metadata request only. Do not reuse an old plan.
3. Follow [the two-book procedure](EPL_BOOK_COMPARISON.md) with the following trial overrides. Use the same metadata_day as selected_day. Stage four v2 plans, each with max_requests 1, the same frozen inputs and null scheduled quota observations. Set window to early or late. Set expires_at exactly 85 or 25 minutes before earliest kickoff respectively. Use the existing two filenames for early and epl-private-review.late.json and epl-private-review-draftkings.late.json for late. Preflight all four with --check and pin their exact hashes before arming. Verify the reader sees the full set. It switches automatically at T-30. Late execution requires the matching earlier claim for that book. Early takes the existing day slot and late has its own immutable evidence key.
4. Retain the four plan files and underlying claims, payloads and reports by date. Compare same fixture, team, side, line and direction across windows. Count retained, gained, lost and repriced qualifiers, changes in best decimal price and per-book usable pairs. Separate missing coverage from genuine losses. Exclude incomplete pairs from matched price analysis. After settlement report each window separately with identical one-unit assumptions. Never sum overlapping cohorts. Interpret timing relative to the earliest kickoff and report actual minutes to each fixture.
