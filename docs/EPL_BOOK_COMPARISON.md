# Private EPL corner comparison

ModelFC owns this collector and its private report. The existing FanDuel plan and saved evidence remain unchanged. A release alone does not authorize a capture.

## Operator setup for future slates

Use the reviewed collector release with the five-minute retrieval policy for both books. Keep the current day’s files immutable. For a future London matchday prepare two separately pinned version 2 plans using the existing PRIVATE_E0_PREMATCH_REVIEW schema. Use the following paths for the reader.

| File in /etc/modelfc | bookmaker |
| --- | --- |
| epl-private-review.json | fanduel |
| epl-private-review-draftkings.json | draftkings |

Each plan needs the full same frozen slate of 1 to 10 fixtures, matching bindings, reviewed aliases, discovery, prior-day dictionary, candidate and receipt pins, and matching storage paths. Set max_requests to 1 per plan and leave quota_remaining and quota_observed_at null for the scheduled account check. Preserve the approved quota floor. Use the existing offline preflight for each plan before approval. Check book entitlement and budget for both before commissioning. Two tournament requests consume two reservations. Never start a second request from a single authorization. Do not retry a claimed plan.

After separate operator authorization, run the one-shot jobs serially within the same review window. Both must finish before kickoff. Verify the DraftKings tournament response shape and active book key on the first authorized capture before treating coverage as proven. Keep the secondary plan absent for single-book operation. To roll back, disarm future secondary scheduling and restore the previous reader configuration without deleting evidence.

## Reading results

The collector rejects inactive, suspended, explicitly stale, future-dated and incomplete pairs. An unchanged price can qualify until five minutes after retrieval or kickoff, whichever is first. Legacy v1 reports retain the original change-time expiry.

Each book qualifies complete pairs independently. The reader compares the best qualifying choices for each team. Identical fixture, side, line and direction use the higher decimal price. Different lines compete by expected return with the existing tie breakers. The reader ranks at most three distinct team choices after combining both books. A pending book contributes no offers. Inconsistent plan pins fail closed.

Use only epl.offers for current prices. The combined response includes per-book counts and per-fixture summaries. Snapshot offers are historical and may have been observed at different times. No publication or wagering action occurs.
