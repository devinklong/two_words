# Findings

Research and investigations that are finished. Nothing here changes day-to-day operation; it records what was tried, what was found, and why the model looks the way it does. The full original write-ups (including the long v3.2 log and the Step 6 comparison tables) are in git history at tag `pre-refactor`. The reports behind these numbers are in `scripts/analysis.py`.

## 1. Team-level context (v2.0, closed 8/12/26, negative)

Question: do team pace or ratings, opponent defense, home/away or back-to-back add anything to the player-based call? Tested own and opponent effects separately, pooled, within-player, then a targeted backtest on close calls (within 3 points of the bar).

| Variable | Test | Result | Verdict |
|---|---|---|---|
| pace vs off rating; off vs def rating | correlation | \|r\| <= 0.12 | independent, no confound |
| opponent def rating vs percentage_to_lock | correlation + 5 buckets | corr 0.0025; swing -0.0071 | dead |
| own back-to-back vs percentage_to_lock | stratified by games remaining | naive +0.0636, controlled -0.0002 | confound (schedule timing) |
| own back-to-back vs fantasy score | stratified by tier | -0.439 naive, -0.444 controlled | real; already in the 0.9805 factor |
| home/away vs fantasy score | stratified | +0.806 naive, +0.807 controlled | real but ~0.06 SD; too small |
| own off rating vs fantasy score | pooled swing +3.29; within-player | swing collapsed to -0.257, flipped | confound (team composition) |
| opponent def rating | within-player swing +2.19 (88% kept) | targeted backtest on 5,518 close calls: 50.4% correct (~0.6 SE) | not significant |
| opponent pace | within-player swing +1.83 (95% kept) | targeted backtest: 51.0% (~1.5 SE) | not significant |

Two metrics survived every confound check and still failed to beat a coin flip at the level of actual decisions. Nothing was wired in.

## 2. Sleeper Lock-In Mode and the unstable matchup points (8/14/26)

The league runs Lock-In Mode: one game per starter per week counts. The project first rebuilt weekly totals by summing every game, which is structurally wrong for this format; those views were retired.

For 2025-26 weeks 1-18, Sleeper's public matchups endpoint returned values that did not match the app (one reconstruction totaled 1065.00 against the app's 453.45). 2024-25 and 2025-26 weeks 19-24 matched. Theories tested and ruled out: retroactive recalculation with current rosters (2024-25 would then be worse); season status differences (both complete); roster churn (the least active roster failed too); IR/taxi moves (the reserve field was NULL for every roster); a bug in our own fetch code (a from-scratch independent script found 195 mismatches between two pulls minutes apart). Mid-season scoring-settings changes could not be tested. The root cause stayed unconfirmed.

Resolution: the 2025-26 weeks were hand-entered from the app and verified, and a full audit against the League History pages found 6 discrepancies (2 typos, 4 real errors in what had been assumed correct 2024-25 data). Both seasons then matched the app on W-L-T and points for/against for every team. Later, a per-row audit found 23 more stale rows (after a re-sync, 3 pre-existing anomalies and 20 in 2025-26 weeks 21-22), all fixed.

What carried forward as rules: Sleeper points are not a record; results use roster ids only; the live pipeline proves each week against `fpts` and NBA scores (rules.md). Later (10/31/26) Sleeper's GraphQL `starters_games` removed the need to guess locks.

## 3. Correctness risks found and closed (8/15-8/23/26, 11 of 11)

1. `lock_bar` formula copied across ~10 files: centralized into `lock_bar()`; exact split, Jokic bar and edge unchanged.
2. `sleeper_transactions` never diff-tested: 0 mismatches across 538 / 902 / 51 transactions in the three leagues.
3. Sleeper JSONB trusted structurally: shape checks with `jsonb_typeof` (`fga` float artifact; JSON null is not SQL NULL).
4. CASCADE rebuild chains manual: one tree, one command (`calibrate.py rebuild`), objects checked directly (not by exit code), final regression check.
5. `sleeper_matchup_points_latest` existence unconfirmed: confirmed, and now in `league_views.sql`.
6. Ingestion scripts committed per step: Sleeper league load is one all-or-nothing transaction (forced-failure test: zero rows persisted).
7. Crosswalk name collisions: 891 players, 0 exact collisions; superseded by 11.
8. Constants scattered: `common.py`. The refactor surfaced a false-mismatch bug (Decimal vs float compared with `==`); 0 real mismatches after rounding both sides.
9. `ownable_player_pool` bootstrap silently dropped every historical season (`game_lock_signal` fell from ~122,573 rows to ~9,509). Caught by the rebuild's Jokic check; the original verification only looked at the current season.
10. `sleeper_matchup_points_snapshots` drifted stale for a completed season (166/240 rows) until a per-row audit; aggregate season totals had hidden it.
11. Crosswalk Jr./Sr. suffix bug: four players mapped to the wrong NBA id (Jaren Jackson Jr., Jabari Smith Jr., Kevin Porter Jr., Orlando Robinson). 15 transcription typos in the old hand-entered sheet were also fixed.

Patch list (6 consistency items: centralize `lock_bar`, rename `_lock_signal` to `_percentage_to_lock`, deduplicate pool/tier CTEs, deployment tracking, subfolder scripts, floating tests) was closed 8/17/26 and is superseded by the refactor.

## 4. Sleeper integration (v3.0, closed 8/15/26)

Nine steps: raw ingestion, player crosswalk (394 matched), scoring settings as config, roster/transaction/matchup tables, relationship diagram, opponent scouting, free-agent finder. Also built: playoff bracket resolver and transaction summary views (retired in the refactor). Finding: `free_agent` transactions are drop-only in this league; `waiver` covers adds and drops.

## 5. Position-based scoring (v3.2, closed 8/25/26)

Data foundation: the crosswalk's position came from Sleeper's singular `position`; the `fantasy_positions` array shows 268 of 394 players (68%) are multi-position-eligible. Fixed with `sleeper_player_fantasy_positions`.

- Position barely predicts scoring overall; most tests were significant only through sample size.
- The apparent elite-Center premium is carried by 2-3 outliers (Jokic, with Embiid and AD supporting), not the position. Embiid played 23% of games in 2024-25 and AD 24% in 2025-26; Jokic played 79-94% every season.
- Single-position eligibility carries a real elite-tier scoring edge independent of those outliers.
- Real locked decisions (2 seasons): the Center slot is the highest-scoring slot at every tier but elite, because Centers have a fatter right tail; owners lock with the same discipline at every position.
- Clearing your own spike bar correlates with winning at every slot, largest at Center. This validates the lock bar's premise.
- Weekly co-movement between slots is modest once between-team skill is controlled for (pooling doubled it); the residual is mostly shared schedule density, partly same-team stacking. Stacking raises weekly variance but not win rate.
- Practical: pay for specific outlier players, not the Center position; discount Embiid/AD averages; flexible G/F over a replacement Center on average scoring, but a replacement Center is a fair speculative hold; use stacking as a risk lever, not a win-rate lever. A usage-rate explanation for the eligibility finding was never checked.
- Lesson: a Postgres incident during this work is why the CASCADE guards exist.

## 6. Other research reports

- `analysis.py age-curve`, `minutes-by-age`: age curve from the same players in back-to-back seasons.
- `analysis.py picks`, `picks-proxy`: what each rookie-draft slot of this league turned into against the replacement line (ranks 91-110). Verdict: not enough rookie history for the project's usual statistical bar.
- `analysis.py ceiling-penalty`: ceiling penalty by tier.
- `analysis.py distribution`: the normal-scores check (methodology.md).
