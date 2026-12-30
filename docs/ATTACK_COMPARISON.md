# Offline BTTS comparison for Spain and Italy

Run `modelfc.attack_comparison.compare` separately for SP1 and I1 with the
same pinned sources as `history_coverage.audit_sources`. Each source requires
a canonical filename, original bytes, SHA-256 and aware retrieval timestamp.
The function only returns a private research summary. No scheduling or activation.

Use 2022/23 through 2024/25 for initial history. Predeclare 2025/26 as the
holdout with start 2025-07-01 inclusive and before 2026-07-01 exclusive.
This is a retrospective simulation. A later CSV can contain corrections that
were unavailable at kickoff. Keep prospective evidence separate.

For each fixture use only earlier local dates, with at least 100 complete
prior fixtures and five prior matches per team at the relevant venue.
Each comparison uses identical training rows and scoring fixtures on both sides.
Missing fields exclude training rows. A recorded zero counts. Current match
shots never affect eligibility for scoring that match.

* Baseline uses the arithmetic BTTS goal-rate formula with five prior matches
  of league shrinkage for each attack and opposing defence.
* Shot challenger weights goals 50%, shots 25% and shots on target 25%.
  Each shot rate is converted with the prior league goals per attempt for
  that venue. Skip if a denominator is zero. This measures attacking volume.
  It cannot identify individual shot quality.
* Supplied xG challenger weights goals and HxG/AxG equally where available.
  Absent xG yields no comparison. The two challengers can have different
  samples, so compare each only against its paired goals baseline.

Report scored versus total holdout fixtures, Brier and log loss by league.
Lower scores are better. A zero sample yields null scores. Review coverage
and repeat on another untouched season before considering adoption.
There are no bookmaker prices in this experiment, so it cannot establish ROI.
