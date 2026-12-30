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

## December 2026 retrospective results

Keep the current model unchanged. For 2025/26 the blend slightly reduced
error relative to goals alone but failed to beat the running league rate in
either league. This comparison contains no bookmaker or profit evidence.

The free Football-Data archive supplied all four shot fields for all 3,040
fixtures across eight division-seasons and no paired xG. Each season had
20 home teams and 380 distinct home/away pairings. These are fresh archive
copies, with no claim of identity to production files.

| 2025/26 | Scored | Goals Brier | Blend Brier | League Brier | Goals log loss | Blend log loss |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Spain | 361/380 | 0.248686 | 0.248045 | 0.247758 | 0.690518 | 0.689230 |
| Italy | 370/380 | 0.252297 | 0.251993 | 0.250689 | 0.697783 | 0.697152 |
| Pooled | 731/760 | 0.250514 | 0.250043 | 0.249242 | 0.694195 | 0.693240 |

The venue minimum excluded 29 matches. A separate chronological replay
reproduced both model scores to within 1e-12 and added an exploratory
benchmark using the proportion of earlier league fixtures since July 2022
where both teams scored. It updates after each local date and is scored
on the same fixtures. Pool by fixture, retaining league-specific predictions.

Blend minus goals Brier was -0.000470. The approximate 95% interval
[-0.001586, +0.000636] includes zero. Resample 37 ISO calendar weeks jointly
across leagues with replacement, 20,000 draws using NumPy default_rng(358),
weeks in first appearance order with Spain first. Divide each resampled
sum of paired differences by its fixture count, then take the 2.5 and 97.5
percentiles. This describes sampling variation within the season and cannot
account for all dependence between weeks or later CSV corrections.

Earlier walk-forward checks used the same rules starting with 2022/23 history.
Brier changes for Spain were -0.000084 (351 matches in 2023/24) and -0.000309
(370 in 2024/25). Italy recorded +0.001113 (351) and -0.000524 (351).
These checks are exploratory. Keep 2026/27 separate for future validation.

### Source pins

Downloaded from https://football-data.co.uk/mmz4281/{season}/{division}.csv
on 2026-12-30 UTC. Each row below gives SHA-256, local name and retrieval time.

```text
9960837f37a97ae700f876c87b85a8b7a2f5a5d05a53077830c21b9db8880c45  I1_2223.csv  2026-12-30T03:45:29Z
343a89db026fe4204ebeabd663cdfee8d02a45457828fc1cb63fa630ca170723  I1_2324.csv  2026-12-30T03:45:32Z
79d87a5b18771e066ac7419b7876bfd9771a68ca117a9712375d6bc9685abee3  I1_2425.csv  2026-12-30T03:45:34Z
709ae279617d16af226312bcceac941e71241745ddaf950bdac2b83afad4fcbb  I1_2526.csv  2026-12-30T03:45:39Z
53348112526b5165539df240be350083989bb258f30c0ff7cacbc0165ca7e4b3  SP1_2223.csv  2026-12-30T03:45:19Z
5323f596c7ed318e4bce95557a369d809d98501fa499ea5f41350cd45cf3c7d9  SP1_2324.csv  2026-12-30T03:45:21Z
c086e96d6a53f6e6c0fce4e35db0d1728c773b4362323da0161a34769e315a36  SP1_2425.csv  2026-12-30T03:45:24Z
4ca2e285f3ee0702f6bc55fcaa4f5a15cb3aef6220735a1d15398131e21d63f5  SP1_2526.csv  2026-12-30T03:45:27Z
```
