# Rules

What the pipeline must keep true. Most of these exist because a silent wrong number once got through.

## League and scoring

- League "Two Words": Sleeper NBA dynasty, 10 teams, Lock-In Mode. Each starter contributes ONE game per week: the game the manager locks, or the week's last game if unlocked. My roster is 8 (`sweetdiddlydee`). Season ids look like `22026`; the fantasy week runs Monday to Sunday, 24 weeks.
- Slots: PG, SG, G, SF, PF, F, C, UTIL, UTIL (nine score, six bench). G takes PG/SG/G, F takes SF/PF/F, UTIL takes anyone.
- Settings: 1 keeper, 3 taxi slots, 2 IR slots, FAAB budget 100, trade deadline week 20, no trade review.
- Fantasy score per game: pts 0.5, reb 1.5, oreb 0.5, ast 2, stl 3, blk 3, tov -1, fgm 1, fga -0.45, ftm 1, fta -0.5, fg3m 0.5; double-double +3, triple-double +5 (both stack); 40+ points +2, 50+ points +2 more, 15+ assists +1; technical -2 and flagrant -2 each. The constants come from Sleeper's scoring settings (`sleeper_scoring_constants`); the four bonuses and the foul penalties are hardcoded in `game_fantasy_scores`.
- Verified against real Sleeper scores (Jokic vs PHX 3/7/25 = 113.10). Technical and flagrant fouls were a known gap until 8/23/26; they come from play-by-play, each subtype checked against real Sleeper scores or the rulebook, never guessed from label text ("Defense 3 Second" contains "T.Foul" but carries no penalty).

## Truth sources

- NBA box scores are the truth for what a player scored. Sleeper is the truth for who is on which roster and which slot is locked. Sleeper's matchup points are NOT a record: they drift, lag, and have changed days after a week closed.
- A team's week total is the sum of its nine locked games. Sleeper's season total (`fpts`) does not drift, so a closed week is proven by finding the combination of games that adds to it to the cent. Where the NBA corrected a stat after Sleeper froze its number, the gap must equal a logged correction (`explained_diff`) or it stays red.
- Locks always stay NBA truth. A commissioner ruling that changes a total by hand is recorded as an explained difference, never fitted into the locks.
- Everything is automatic. No hand-entered lock, score or screenshot is part of the pipeline. (The 2024-25 and 2025-26 history was hand-verified against the app once; that is closed.)

## Code and data

- One subcommand per job, one file per area. Shared code lives in `common.py`; never redefine the connection or constants elsewhere.
- Formulas live in views, raw stats in tables. `lock_bar()` is one Postgres function; nothing copies the formula.
- `rebuild_lock_pipeline` guard: `schema/score_views.sql` and `schema/lock_views.sql` drop views other views depend on, so they refuse to run unless `calibrate.py rebuild` passes the guard variable. Run the whole rebuild or nothing.
- `calibrate.py rebuild` checks that nothing unexpected hangs off the root before it drops with CASCADE, rebuilds in order, then compares against known-good numbers (Jokic lock bar 79.465; LOCK/HOLD/PASS split near 52.8/24.3/22.9). After new data the split legitimately drifts; that is a re-baseline.
- `verify.py cascade` lists what every `DROP ... CASCADE` would take down. Run it after editing any `.sql`.
- `verify.py golden` freezes finished results (seasons 22021-22025 plus 22026 weeks 1-2) in `tests/golden/expected.json` and proves a refactor or rebuild changed nothing. Re-record only on purpose.
- Current-state-only tables (`sleeper_rosters`, `sleeper_users`) are never joined into a view that decides a result or label. Results use `roster_id` only; owner names are a separate display layer.
- Ingestion: every API call retries with backoff; one failed game rolls back alone; a failed day exits 1 so `daily.py` retries; a rookie missing from `nba_players` is added by id and the load re-run. Minutes are rounded, not truncated. Loaders upsert and log every changed value in `game_log_changes`; never use a lookback that reaches the preseason (ids starting `001`).
- Multi-step Sleeper loads (`league`) are one all-or-nothing transaction.
- Sleeper JSONB is checked with `jsonb_typeof`, not raw casts (a JSON null is not SQL NULL; `fga` once arrived as -.44999...).
- `daily.py` steps run in a fixed order and stop at the first failure so a broken load cannot feed the next step. Order is explained in the runbook.
- Database: the project lives in its own database, `two_words` (moved out of the shared `postgres` on 11/28/26). `postgres` still holds the other projects (eredivisie_scout, data_sci schema): never touch it. Develop against `two_words_dev`.
- Constants (train/validate seasons, replacement level 30, max week 24) live in `common.py`.
- Verification means checking every season and every row class, not just the new case: the pool regression of 8/23/26 passed a check that only looked at the current season.

## Known assumptions

- Replacement level is a flat 30 (a decision, not derived).
- Scores are modeled as normal; tested and adequate (see methodology).
- The 0.90 mover discount and the 100-player tier cutover are rough priors.
