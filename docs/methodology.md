# Methodology

The chain of math behind the lock calculator, the decisions that shaped it, every test with its result, and the work still to do. Append to the test log and incident sections; do not rewrite history. Research that did not change the model is in [findings.md](findings.md).

## 1. The chain (current)

1. **Score.** Fantasy points per game from nba_api box scores with the league's scoring constants (rules.md).
2. **Pool.** A player is ownable if `mean + 1.25 * stddev >= 35` (ceiling, not raw average: average misses streamer-type spike players). k=1.25, threshold 35 chosen by a sensitivity grid; target pool 150-210 per season. Historical seasons read `player_season_fantasy_stats` directly; the rolling window below applies only to the live season.
3. **Baseline.** Mean and stddev per player: the current season once he has 20+ games, otherwise a rolling window of his last 20 across two seasons. Offseason movers are scaled by 0.90 until 20 games.
4. **Tiers.** Season rank by average inside the pool: top 25 elite, 26-75 mid, 76+ lower (`player_id` tiebreaker, or ties flip between runs). The current season borrows the prior season's tiers until 100 players are ranked.
5. **Lock bar.** `lock_bar = GREATEST(35, mean + 0.5 * stddev)` (function `lock_bar()`). LOCK if score >= bar; PASS if below with no games left; otherwise HOLD. Calibrated by grid search on train seasons 2021-24 and validated on 2024-26: floor 35, multiplier 0.5, edge over a naive flat-median rule +1.71 train / +1.72 validate.
6. **Odds.** HOLD/PASS rows: `percentage_to_lock = 1 - a * (1 - (1 - b)^g)` by tier and effective games left g, a saturating curve fitted per tier on below-bar games only (`calibrate.py fit`). LOCK rows: `nba_lock_win_rate`, the share of past locks at that tier, games left and gap above the bar that no later game beat that week. Effective games left discount a second night of a back-to-back by 0.9805.
7. **Roster lens** (`lineup.py`, used by `lock_report.py`). For each open slot: take your other unlocked, eligible players and their remaining games; fill other open slots first (scarcest first); simulate remaining days from each player's mean and sd (normal, cut at 0); working back from the last day, `V = E[max(best draw that day, V_next)]` is the slot's bar. Today's scores are matched to open slots to maximize margin over the bar (assignment problem): LOCK, HOLD or TAKEN.
8. **Not built:** the opponent-aware bar (section 5, item 9).

## 2. Design history

- **8/3/26** Rejected a self-relative-only design, then a two-layer league bar plus hold-value layer.
- **8/9/26** An absolute bar alone let high-average stars auto-LOCK on ordinary games, so the bar became fully self-relative. This is the deployed logic.
- **8/9/26** Hold-value curve: single pooled curve, then variance buckets, then tier curves (current). Refit after finding the old curve under-predicted hold value by 10-16 points because it was fit on the full population instead of the below-ceiling decisions.
- **8/10/26** Back-to-back fatigue confirmed real (~1.6% drop) and wired in. Injury-return penalty built, tested, rejected (32.5% / 42.5% correct, below a coin flip).
- **8/11/26** Daily ingestion; weekly-effective redesigned from a materialized view into an incrementally synced table; V2 NBA endpoints replaced (they return no data for 2025-26). ScoreboardV3 home/away spot-checked on 43 games, zero mismatches.
- **8/12/26** Team-level context closed negative (findings.md).
- **8/15/26** Sleeper integration complete; Lock-In Mode scoring understood (findings.md).
- **8/16/26** `lock_bar()` centralized; edge re-verified unchanged.
- **8/22-23/26** Season-bootstrap fallback added; its first version silently dropped every historical season (caught by the rebuild regression check, fixed).
- **8/23/26** Technical/flagrant fouls implemented; per-row audit found and fixed the crosswalk suffix bug and 23 stale `team_scores` rows.
- **10/2026** Live season: mover discount, lock flags from Sleeper GraphQL, correction logging, health check, launchd schedule.

## 3. Test log

| Date | Test | Result | Decision |
|---|---|---|---|
| 8/12/26 | Team-level inputs (pace, ratings, home/away, B2B), 22 tests | None survived confound control | v2.0 closed; nothing wired in |
| 8/2026 | Injury-return penalty | 32.5% / 42.5% correct, below coin flip | Rejected; kept as data only |
| 8/15/26 | Floor/multiplier grid search, train 2021-24 | Best floor 35, mult 0.5, edge +1.712 over naive | Adopted; centralized in `lock_bar()` |
| 8/16/26 | Re-verification after centralizing | Edge 1.72 on validation, same split | Confirmed |
| 10/20/26 | Fit of `hold_win_probability_by_tier` | Fitted on below-bar games only | Valid for HOLD/PASS rows, not LOCK rows |
| 10/22/26 | Mover discount, 4 offseasons | Movers ~0.89x vs non-movers ~0.98x of prior-season average in first 20 games | 0.90 on pool/advisor |
| 10/23/26 | `nba_lock_win_rate` | Elite, 1 game left, gap bucket a-d: 0.83 / 0.87 / 0.92 / 0.99 | Used for "Lock right" on LOCK rows |
| 10/26/26 | Floor grid 33-37, mult 0.25/0.5/0.75 | At mult 0.5: 1.689 / 1.701 / 1.712 / 1.685 / 1.644; 0.25 within ~0.05; 0.75 worse | 35 kept; peak is flat (33-36 within 0.03) |
| 10/26/26 | Pool threshold 30/35/40 x floors 30/35/40 | Floor 35 best in every pool (edges 1.25 / 1.71 / 2.45; pools 659 / 476 / 319) | Floor not an artifact of the pool rule |
| 10/25/26 | Roster lens self-test, replay of 10/24 | 8 scores for 6 slots: best 6 LOCK, 2 TAKEN | Allocation fix shipped |
| 10/27/26 | Week 1 matchup totals, Sleeper API vs app | 9 of 10 teams differed; one total moved 389.75 -> 395.95 -> 353.7 in a day | API matchup points are not a final record; app and `fpts` are |
| 10/27/26 | Sleeper `fpts` vs app, week 1 | 9 of 10 exact to the cent | `fpts` is the final week total |
| 10/27/26 | Frozen-slot rule, rosters 7 and 8 | Without best-game gate 2 of 4 wrong; with gate + never-swapped 17 of 18 right | Gate and rule kept (since superseded by flags) |
| 10/27/26 | Week-end total check on rosters 7, 8 | Unique combination = the app's nine locked games | Used as the week-end step |
| 10/28/26 | Technical/flagrant scan on new season | 0 of 43 games scanned; after scan + refresh (50 rows lowered) 2.00 offsets gone | Scan + refresh added to daily run |
| 10/29/26 | Game-log audit coverage | 3 of 81 games audited (blank results) | Loaders now upsert with a change log; 81 of 81 |
| 10/30/26 | Week 1 solve on values Sleeper reported after close | One combination per team for 10 of 10; checksum alone had picked wrong games for 4 rosters | Observed values primary, checksum fallback |
| 10/30/26 | Totals vs NBA corrections | Daniels -2.00; Clingan -2.00, Reed +3.00 | Database follows the NBA box score; gap stored as `explained_diff` |
| 10/31/26 | Sleeper GraphQL `starters_games` vs 64 proven locks | 64 agree, 0 disagree; 26 unflagged slots = last game of week | Flag adopted (`sleeper_flag`) |
| 10/31/26 | App screenshots, 90 week 1 slots | 87 exact; 3 differ by corrections above | Week 1 accepted as proven |
| 11/2/26 | Week 2 vs app, 89 filled slots | 89 of 89 match; nine teams add to league total | Accepted |
| 11/4/26 | `verify.py season` | audit clean; 107 games loaded and scored; 199/199 lock scores; 149/149 flags; weeks 1-2 reconcile 10 of 10 | Passed |
| 11/7/26 | Normal-scores assumption (`analysis.py distribution`, 49,913 pool player-games) | skew 0.31, excess kurtosis 0.10; shares of locks beaten later within 4.2 points of the normal model in every group (within 2.2 in most) | Normal model adequate; no change |

## 4. Incidents and what they taught

- **Frozen-slot locks (10/23-24).** A stale unlocked slot looks exactly like a lock for 2+ days (Holmgren, Queen, George, LeBron). Sleeper's slot points cannot tell locked from unlocked, so statistical inference is off where flags exist.
- **Lock report listed players picked up after the game (10/24).** Exclude waiver claims placed on or after the game's day and later trades.
- **Lens called LOCK on every score (10/25)** when no one had games left; fixed by assigning scores to open slots.
- **Matchup points drift (10/26-28).** After a week closes the endpoint kept changing slot values. A lock is only visible after the player's next game in that endpoint.
- **Technical fouls not scanned for the new season (10/28)** because stored weekly-effective rows never update; fixed with a daily scan and refresh.
- **Loaders froze early data (10/28-30).** Insert-once loaders kept a box score pulled mid-game. Now upsert with a rolling window and `game_log_changes`; `locks.py corrections` turns changes into before/after scores (`game_score_corrections`).
- **stats.nba.com timeouts (10/29-30)** killed range loads; loader retries 5/10/20 s, 60 s timeout, continues past a failed day.
- **Sleeper freezes a pre-correction total; the NBA corrects later (10/30).** Two numbers: NBA is the database truth, Sleeper's final is a frozen record, and every difference must be a logged correction.
- **Emptied slot and settled weeks (10/30).** A slot set to 0 dropped two rosters from the solve (now carried forward); settled weeks are re-derived for 7 days.
- **Sleeper does expose locks (10/31).** `matchup_legs_raw(round, league_id)` (GraphQL, no login) returns `starters_games`: player to game for every manually locked starter. Unlisted starters bank their last game. `scores(date, sport, season, season_type)` maps Sleeper game ids to NBA games.
- **Dropped player and a ruling (11/1-2).** Roster 2's Walker was dropped before week 2 closed; a hand-set total cannot be proven by game scores, so rulings are recorded, not derived.
- **Refinalize corrupted an old week (11/2).** It stored week 1 plus week 2. The solve now refuses to re-derive any week before the newest closed one.
- **Injury feed over-counted (11/2).** 2,132 players marked injured because `status` codes were read as health; only `injury_status` counts (115 after the fix).
- **Preseason games entered game_logs (11/4).** A 20-day lookback reached the preseason; 747 rows deleted.
- **Absence history first cut misleading.** Two-way and G League absences look like injuries; the view carries average minutes and `is_rotation`.
- **Late NBA correction on a closed week (found 12/20).** On 12/1 the NBA took an assist off Peterson (week 3, roster 3), 22 days after the week closed. The week-closing solve only re-derived weeks for 7 days, so `explained_diff` stayed 0 and week 3 sat RED. Fix: a closed week with a team that does not reconcile is re-derived on every run, against the stored total, until the correction explains the gap.
- **Refactor note (11/2026).** After the first sandbox rebuild, weeks 1-2 player scores moved by 2.0 each (a technical/flagrant foul difference). Live failed the same check and sandbox data equalled live, so it was not a regression; the golden record was re-recorded. The `lock_win_rate` golden check was dropped because the view includes the live season.

## 5. Work list

**A. Make the existing calculator trustworthy before touching the matchup**
1. Backtest the roster lens on 2024-25 and 2025-26 locked decisions: success is a higher average banked weekly total than the owner's actual locks. Nothing below is worth tuning until this exists.
2. Confidence intervals on the lock-bar edge (bootstrap by player-season): how far apart must two settings be to matter?
3. Replace normal draws with each player's own game history (out-of-sample version of the 11/7 check, using only earlier games).
4. Availability model: value is points per game times games played (Jokic 62 games = 76% cut the Jokic trade from +28 to about +17 per game).
5. Role and minutes changes: the bar uses rolling averages and lags a role change (Pritchard after Tatum returned). Add with/without-teammate splits and a minutes-trend flag.
6. Slot independence in the lens versus a full joint simulation.
7. Schedule effects (back-to-back, rest days) inside the lens's day-by-day simulation.
8. Reliable lock tracking is now solved by flags; the remaining step is automatic week-closing checks (runbook open items).

**B. Opponent-aware bar (the planned feature).** Goal: maximize P(win the week), not expected points. Needs the opponent's current total and locked slots (from flags for all teams), their remaining games simulated with the same slot logic, your final-total distribution under each lock/hold choice, and a rule that picks the action with the higher P(my total > their total) (behind: accept variance; ahead: bank). Backtest against the plain expected-value rule on 2024-26 weeks. Example 10/25: locking a 34 can be right for the player and wrong for a team behind late in the week.

**Not planned:** draft-pick valuation (too little rookie history; `analysis.py picks` exists for reference); retuning the pool rule (it only decides who gets a signal).

## 6. Limits

- Scores are modeled normal; adequate in sample (11/7), not yet out of sample.
- No minutes or role-change model; the bar lags a role change by a few games.
- Replacement level is a flat 30, a decision pending real waiver data (Sleeper transaction data now exists, so it is buildable).
- Edge is per player-week against a naive rule and an oracle; no confidence intervals yet.
- Open slots depend on recorded locks; the flag removes most of that risk, but a Sleeper outage means the lens runs on stale locks.
- A flag's `first_seen_at` is the first run that saw it, not the lock time.
- A hand-set league total cannot be proven by game scores; it is recorded, not derived.
- Games-missed history cannot separate injury, rest, coach's decision and G League assignment; Sleeper spells give a cause only from 10/31/26.
- Age, draft and contract data exist (`nba_player_season_bio`, `nba_draft_history`) but dynasty value is not modeled; the league has 1 keeper, so age matters less than in a deep dynasty.
- `sleeper_matchup_points_snapshots` for a completed season can go stale silently (found once, 8/23/26); nothing re-checks a completed season periodically.
