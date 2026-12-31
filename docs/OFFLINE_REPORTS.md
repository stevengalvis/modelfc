# Offline credit and timing reports

Run from a checkout with project dependencies installed. Each command accepts one JSON document of up to 4 MiB on standard input and prints JSON. Neither command authenticates the inputs, authorizes work, reserves credits, calls a provider or schedules jobs.

## Monthly credit simulation

Run `PYTHONPATH=src python3 -m modelfc.offline_reports credits < month.json`. Supply pending obligations only, with globally unique fixture identifiers and timezone-aware timestamps. Grouping requires an identical UTC instant, window and bookmaker. Multiple fixtures of one tournament already cost one quote request in the baseline. Only synchronized tournaments contribute savings. The comparison does not replace fixture-based contracts automatically.

Reproduce the five-date example below. The default uses one representative obligation per EPL slate and book per slot because fixture counts do not change tournament cost. To model the upper bound, set codes to all five in the comment. Additional leagues in that scenario are synthetic and preparation costs are held constant for comparison. Replace the assumptions with actual schedules, authorized coverage and remaining balances for a real projection.

```sh
python3 - <<'PY' | PYTHONPATH=src python3 -m modelfc.offline_reports credits
from datetime import datetime, timedelta, timezone
import json
codes = ["E0"]  # or ["E1", "E0", "SP1", "I1", "MLS"]
books = {"fanduel": 0, "draftkings": 45}
due = []
for day, hour, minute in [(1,20,0), (2,12,30), (3,14,0), (5,19,30), (6,19,30)]:
    start = datetime(2027, 1, day, hour, minute, tzinfo=timezone.utc)
    for window, lead in [("early",90), ("late",30)]:
        for book, offset in books.items():
            at = start - timedelta(minutes=lead) + timedelta(seconds=offset)
            for code in codes:
                due.append(dict(competition=code, fixture_id=f"{code}-{day}",
                                kickoff=start.isoformat(), bookmaker=book,
                                window=window, at=at.isoformat()))
print(json.dumps(dict(month="2027-01", due=due, entitlements=dict.fromkeys(books, codes),
                      preparation_requests=10, protected_requests=144, buffer=1,
                      shared_remaining=180, provider_remaining=71)))
PY
```

The example assumes local rollover and no provider reset. Use null for an unknown balance. Both balances must cover the protected demand, the buffer and the modeled requests. Count unrelated obligations only once. The conservative example protects 120 fixture requests and 24 discovery requests, plus one unused credit. The EPL plan needs 20 quotes and 10 preparation requests, requiring 175 credits in each balance. The five-league scenario compares 100 separate quotes with 20 batched quotes. No savings are booked against the existing trial.

## Historical timing comparison

Run `PYTHONPATH=src python3 -m modelfc.offline_reports timing < windows.json`. Supply an object with early and late keys containing the two complete, independently verified private EPL combined views for the same pinned slate. Keep these files private. Use the epl object from each saved research result, including snapshot_offers, books and fixtures. See tests/test_epl_timing_report.py for synthetic examples.

The report compares the displayed top three selections at each window using the fixture, team side, line and direction. Positive late_minus_early means the best qualifying decimal price rose. A bookmaker switch is recorded separately. These historical prices cannot establish execution or returns.

Missing book or line coverage can change the ranking. The report withholds net change and marks unmatched rows unconfirmed if the slate is incomplete. It excludes price changes for fixtures without full coverage in both windows. A shortlist change alone cannot establish a change in the number of qualifying lines.
