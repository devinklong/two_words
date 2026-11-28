# Daily runbook (live season)

Written 10/20/26, the 2026-27 season opener. Run from the project root.
`scripts/run_daily.py` does steps 2-11 in one command; this doc is the
manual version with checkpoints, for the first run(s) and for debugging.
If a step times out or the terminal hangs, set a query limit first:
`export PGOPTIONS='-c statement_timeout=20000'`, and use `psql -P pager=off`
(or put `\pset pager off` in ~/.psqlrc) so output never waits in a pager.

## Why the order matters

- `game_logs.player_id` has a FK to `nba_players` again (restored 10/20/26).
  A new player missing from `nba_players` makes the whole game-log insert
  fail, so the players load comes BEFORE the game-log load.
- `sync_game_fantasy_scores_weekly_effective` only INSERTS missing rows and
  never updates ones it already wrote. It reads `team_schedule_b2b_flags`
  (a materialized view) for `effective_games_remaining_in_week`. If the
  schedule and that matview are stale when it runs, those rows are wrong
  permanently. So: schedule -> refresh matview -> game logs.
- `team_schedule` only receives PLAYED games from the daily loader, so
  upcoming games come from `load_season_schedule.py`; without them the
  "games remaining" values are wrong at insert time and stay wrong.
- `fantasy_weeks` for 22026 was seeded by hand on 10/20 (week 1 starts
  Mon 2026-10-19). `team_schedule` is built from games, so the real check
  is possible only after the opener lands.

## First morning (Wed 10/21): manual, with checkpoints

1. Backup
   `mkdir -p ~/backups && pg_dump postgres > ~/backups/postgres_$(date +%F)_pre_load.sql && ls -lh ~/backups`

2. Schedules (the live source of "games remaining")
   `python scripts/ingestion/load_season_schedule.py --write`
   `python scripts/ingestion/load_daily_team_schedule.py`
   The daily loader only ever returns games ALREADY PLAYED (verified
   10/21/26: a future date range inserted 0 rows). The season loader pulls
   the full regular-season schedule from nba_api ScheduleLeagueV2 and
   inserts upcoming games with NULL results. Idempotent; safe to rerun daily
   (picks up postponements for unplayed games only, and any games the NBA
   has published since the last run).
   As of 10/21/26 the NBA has published only 80 of 82 games per team (1200
   games): the Emirates NBA Cup knockout games are not scheduled until group
   play ends in late November. The loader skips the TBD placeholder games
   (team id 0), prints how many games are still unscheduled, and its gate
   accepts 78-82 games per team as long as all 30 teams have the SAME count.
   Anything else (uneven counts, missing teams) it refuses to write.
   CHECK: 22026 has 2400 rows (2460 once the schedule is complete) and runs
   through 2027-04-11:
   `psql -d postgres -c "SELECT season_id, MIN(game_date), MAX(game_date), COUNT(*), COUNT(wl) AS played FROM team_schedule GROUP BY 1 ORDER BY 1"`
   If the loader's column auto-detection fails it prints the columns and
   exits without writing; run `--inspect` and send the output.

3. Refresh the b2b matview
   `psql -d postgres -c "REFRESH MATERIALIZED VIEW team_schedule_b2b_flags"`

4. fantasy_weeks (additive, no-op for 2026)
   `psql -d postgres -f schema/tables/fantasy_weeks.sql`
   CHECK: first game's Monday equals the seeded week 1 start:
   `psql -d postgres -c "SELECT MIN(game_date) FROM team_schedule WHERE season_id = '22026'"` should be 2026-10-20 (Mon 10/19 starts week 1).
   If it is EARLIER than 10/20, delete and reseed 22026 (the seed would be wrong).

5. Players (offline, safe to rerun)
   `PYTHONPATH=scripts python scripts/ingestion/load_players.py`

6. Game logs for 10/20 (chains the weekly-effective sync and injuries)
   `python scripts/ingestion/load_daily_game_logs.py 2026-10-20`
   The loader exits 0 even when a game fails, so read its output for
   "game(s) failed". A failure on a foreign key naming a player_id means that
   rookie isn't in `nba_players` yet (nba_api's static list lags behind
   debuts). `run_daily.py` handles this itself: it adds the player with
   `scripts/ingestion/add_player_by_id.py` and reloads, up to 5 rounds (one
   game can hide several rookies; the insert stops at the first). By hand:
   `PYTHONPATH=scripts python scripts/ingestion/add_player_by_id.py ID [ID ...]`
   then rerun this step. (`backfill_single_player.py "Full Name" 2026-27`
   is for backfilling a player's whole season, not for this.)
   CHECKS:
   `psql -d postgres -c "SELECT COUNT(DISTINCT game_id), COUNT(*) FROM game_logs WHERE season_id = '22026'"`
   `psql -d postgres -c "SELECT COUNT(*) FROM game_fantasy_scores_weekly_effective WHERE season_id = '22026'"`
   `psql -d postgres -c "SELECT COUNT(*) FROM gap_reasons WHERE game_date >= '2026-10-20'"` (injuries)
   Skim `cleaning_logs/` for new ambiguous-name files from build_gap_reasons.

7. Players missing from game_logs (usually a no-op)
   `python scripts/ingestion/backfill_missing_players.py`
   CHECK: `psql -d postgres -c "SELECT COUNT(DISTINCT player_id) FROM game_logs WHERE player_id NOT IN (SELECT player_id FROM nba_players)"` = 0

8. Sleeper crosswalk (rookies who have now played), then sync
   `python scripts/sleeper/build_sleeper_player_crosswalk.py`
   `python scripts/sleeper/run_daily_sync.py`
   Any rookie still "Unmatched" (e.g. a name-format mismatch like "AJ" vs
   "A.J.") needs a manual crosswalk row with match_method='manual' (see
   cleaning_logs/). Brandon Williams (sleeper 2397) is ambiguous: 1585 vs
   1630314, only matters if rostered.

9. Independent verification
   `python scripts/verify_current_league_independently.py --week 1`

10. Decision tools (each should run and show sensible output)
   a. Lock signal on 2026 games and which baseline it used:
      `psql -d postgres -c "SELECT player_stats_source, lock_signal, COUNT(*) FROM game_lock_signal WHERE season_id = '22026' GROUP BY 1,2 ORDER BY 1,2"`
      Expect rows with source `rolling` (last 20 games across two seasons),
      about 29 after the opener, not zero. Only players with a pool row AND a
      tier get a signal; rookies and players under 20 games / below the 35
      bar last season get none (by design). Zero rows means the tiers or
      pool chain is empty: see "Tiers borrow rule" below.
   b. Lock calculator on a real 10/20 game (pick a player/game_id from game_logs):
      `python scripts/lock_decision_input.py PLAYER_ID --game-id GAME_ID --season-id 22026 --game-date 2026-10-20`
   c. Waiver wire:
      `python scripts/roster_tools.py free-agents --season-id 22026 --limit 10`
      Rookies won't appear: player_tiers needs 20 games, and the one-year
      fallback has no history for them. That is expected.
   c2. Bid advisor (FAAB price and competition read on the waiver finder's targets):
      `python scripts/roster_tools.py bids --season-id 22026 --limit 10`
      Shows, per free agent, what that tier has cost historically, which
      rivals are "big bidders" (>= 20% of their wins at $10+, at least 3
      such wins) and still have $10+ left, and a suggested bid range. The
      rivals table at the bottom shows why. A heuristic, not a forecast;
      it does not yet consider rival positional need.
      Schedule columns (added 10/21/26): `Left` = games from tomorrow to the end of
      the fantasy week, a Mon..Sun strip ('o' played, 'x' upcoming), and `Tmrw`.
      `--plays-on tomorrow` keeps only players whose team plays tomorrow (to replace a
      drop); `--sort games` puts the most games left first; `--no-schedule` hides it.
      Teams come from `nba_player_current_team`, refreshed daily by
      `scripts/ingestion/load_current_teams.py --write` (nba_api CommonAllPlayers).
      "(last team)" = fell back to his last game's team; "(no NBA team)" = not on a roster.
      Hide retired players with the `nba_player_exclusions` table (see Known behaviors).
   c3. FAAB balances: `psql -d postgres -c "SELECT roster_id, owner_name, budget, budget_used, remaining, other_budget_movement FROM sleeper_faab_balance WHERE season = '2026' ORDER BY roster_id"`
      `remaining` should match the Sleeper app. A nonzero
      `other_budget_movement` means FAAB was traded or a bid is not stored.
   c4. Your lock report (who on your roster played yesterday, LOCK/HOLD/PASS, and where to lock):
      `python scripts/lock_report.py` (add `--date YYYY-MM-DD` for another day, `--filled PG,UTIL` for slots you already locked this week)
      "Lock into" rule: position slots (PG/SG/SF/PF/C) before G/F before UTIL. When a player fits several
      slots in a tier, he goes in the slot with the FEWEST games left for the rest of your roster (e.g. a PG/SG
      goes to SG if your PG-eligible players have more games coming). Biggest score-over-bar gets first pick.
      "Lock right" column (10/23/26): chance that locking the score now is the right call. LOCK rows use history
      (view `nba_lock_win_rate`: how often a score this far above the bar, same tier and games left, was not beaten
      by a later game that week; the Note shows the number of past cases). HOLD/PASS rows use the fitted curve
      (`percentage_to_lock`), which was built only from below-bar scores and so is not valid for LOCK rows.
      Create the view once: `psql -d postgres -f models/nba_lock_win_rate.sql` (the rebuild pipeline recreates it).
      Caveats: the DB has no record of which slots you already locked (hence --filled), and games left
      ignore injuries/rest. Also runs as a log-only smoke step in run_daily.py.
   d. Matchup analysis (your roster_id is 8):
      `python scripts/league_reports.py scout 8 --week 1 --season-id 22026`  (8 = sweetdiddlydee; also set as MY_ROSTER_ID in scripts/run_daily.py)
      Unmatched rookies show "no crosswalk match" until step 8 resolves them.

11. Preflight, then commit
   `python scripts/season_opener_preflight.py --week 1`
   Expected now: game_logs/weekly-effective rows > 0, fantasy_weeks = 24.
   Still-expected WARN: rostered rookies without an nba_player_id.

## After it works: every morning

`python scripts/run_daily.py --dry-run` (read the plan), then `python scripts/run_daily.py`.
It loads yesterday's games, stops at the first failure, writes
`scripts/logs/daily_<date>.log`, and ends with the verifier and preflight.
Run it AFTER the last West Coast game has finished (morning is fine).

## Lock flags, corrections and monitoring (added 10/31/26)

What runs each hour (`run_daily.py --lite`, launchd every 60 min) and each morning (full run, 08:30):
- **Game logs and team results:** re-pulled for a rolling window, 2 days before the game date (10 days on Monday mornings, which re-checks the whole week that
  just closed; `--lookback N` overrides). Anything the NBA corrected overwrites the saved number and is logged in `game_log_changes`.
- **Score corrections:** `log_score_corrections.py` records each corrected player-game's score before and after (`game_score_corrections`), and the saved
  lock rows are refreshed to the corrected score.
- **Lock flags:** `scripts/sleeper/ingest_lock_flags.py` reads Sleeper's own lock flags for the current week (and the last week for 7 days) into
  `sleeper_lock_flags`, matching Sleeper game ids to NBA games in `sleeper_game_map`. `infer_lock_decisions.py` then records them in `nba_lock_decisions` as
  source `sleeper_flag`. `lock_report.py` reads that table, so a lock you make in the app is treated as used within the hour.
- **Week end (Monday morning):** run `python scripts/infer_lock_decisions.py --week N --refinalize` once and read the output. Unflagged slots take the player's last
  game of the week, and every team's nine slots must add up to Sleeper's final total (`fpts`), or the difference must be a logged NBA correction. The morning run
  repeats this automatically for 7 days after a week closes.

Reading `python scripts/health_summary.py` (one line per area; RED exits 1):
- **lock flags:** YELLOW = no refresh for 6 h (Sleeper or the Mac is down); RED = 24 h, or a flagged game could not be matched to an NBA game. Run
  `python scripts/sleeper/ingest_lock_flags.py` by hand and read its message; an unmatched game usually means `team_schedule` has not loaded that day.
- **week N:** RED = a team's locks do not add up to Sleeper's total and no correction explains it; YELLOW = adds up but the lock choice is not proven.
  "N differ only by a later NBA stat correction" is normal: Sleeper froze the pre-correction score.
- **game logs note:** YELLOW from the NBA's own box score: a minutes total that is off, or a team that played with fewer than 8 players (roster size). Both are notes in the
  audit; points and results still match, and there is no fantasy effect. Anything else in the audit is RED.
- **players:** RED = a rostered player has no `nba_player_id`; run `scripts/sleeper/build_sleeper_player_crosswalk.py` and fix by hand if it cannot match.
- **Notifications:** the health step runs with `--notify`, so the Mac shows a notification when something needs you (any RED, or YELLOW on sleeper / lock flags),
  once per change and once when it clears. A run that stops at a failed step sends its own alert. Notifications need the Mac awake and logged in.

Scheduling needs an awake Mac: launchd does not wake a sleeping one, so hours asleep are hours not captured. Lock flags and results are state, not events, so the
next run still reads the right values; what is lost is the hour-level `first_seen_at`. To wake it for the morning run:
`sudo pmset repeat wakeorpoweron MTWRFSU 08:25:00` (cancel with `sudo pmset repeat cancel`). For game nights, keep it plugged in with the lid open, or move the
schedule to an always-on machine (the end state; the pipeline needs no manual steps).

Known open items: Portis Jr. double technical (game 0022600104); NBA corrections later than 10 days; unmatched crosswalk names (Veesaar, Quaintance, Brandon Williams)
until one is rostered; week 1 totals for rosters 5 and 7 differ from Sleeper's by logged corrections.

## Updates 11/4/26: injuries, rulings, absence history, verification

- **Injury feed:** `scripts/sleeper/ingest_player_status.py` (morning run only, Sleeper asks for one read of its players file per day) keeps one row per continuous
  injury spell in `sleeper_injury_spells` (open spell = `ended_at` NULL) and one row per read in `sleeper_injury_runs`. Only `injury_status` counts; Sleeper's `status`
  field holds codes (ACT, FA, RET) that say nothing about health. A reply under 300 players is a bad read and writes nothing. `lock_report.py` leaves anyone
  listed Out or IR out of games left. Health line "injuries": GREEN up to 30 h since the last read, YELLOW to 72 h, RED after.
- **Dropped players:** `sleeper_player_ids` keeps the Sleeper to NBA id of every player ever seen, because roster lookups only hold current players (week 1 roster 5
  could not solve once a dropped player was missing). `infer_lock_decisions.py` builds that map each run.
- **Older weeks are never re-derived:** a week's total is Sleeper's season total minus earlier weeks, so once a later week has closed only the stored value is valid.
  `--refinalize` on an old week used to overwrite week 1 with week 1 plus week 2; `week_totals` now returns the stored value for any week before the newest closed one.
- **When a team will not add up:** `infer_lock_decisions.py --week N --dry-run` prints a "why" for each slot: Sleeper's total, what the best picks add to, and any slot
  where Sleeper reported a value that is none of the player's games.
- **Commissioner rulings:** when the league changes a total by hand, run
  `python scripts/record_ruling.py --week 2 --roster 2 --total 375.75 --note "<reason>"` (add `--dry-run` first). It stores Sleeper's current total, marks the team
  `ruling`, and records the gap to the NBA-truth locks as `explained_diff`. The week-end solve skips ruled teams and the health line counts them as proven.
  Locks always stay NBA truth. Week 2 roster 2 (Folger): Jarace Walker was dropped by a waiver claim before the week closed, Sleeper showed an empty F slot and a
  348.65 total, then the league voted to restore the win and the total became 375.75 (locks 370.35, ruling +5.40).
- **Games-missed history:** `python scripts/build_absence_history.py [--season-id S]` rebuilds `player_absences` (one row per missed team game, kinds `missed`, `dnp`,
  `after_last_game`) and the views `player_absence_runs` and `player_season_availability` for every season in `game_logs`. A missed game is injury, rest, a coach's
  decision or (two-way players, capped at 50 NBA games) a G League assignment; the logs cannot tell them apart. Filter on `is_rotation` (average 18+ minutes over 10+
  games) and expect two-way players to show as missed. Rebuild after any large game-log change.
- **Preseason rows:** never use a `--lookback` that reaches before the season opener. The loader does not filter preseason ids (`0012...`), and 747 preseason box scores
  once landed in `game_logs` as season 22026 (no fantasy scores, 26 games). They were deleted with `DELETE FROM game_logs WHERE game_id LIKE '001%'` and the absence
  history rebuilt. The normal 2-day (10 on Monday) lookback never reaches preseason.
- **Season-to-date check:** `python scripts/verify_season_to_date.py` (read-only, exit 1 on a FAIL) prints one line per layer: audit, games loaded, fantasy scores,
  lock scores, lock flags vs stored locks, each closed week's reconciliation, 9 lock rows per team-week, and the current week so far. Run it after
  `python scripts/run_daily.py` whenever the data was touched by hand. `python scripts/verify_app_screenshots.py --week N` compares a transcribed Sleeper app screen
  (`data/app_screenshots/weekN_slots.csv`) with the stored locks, slot by slot.
- **Trade tools:** `scripts/roster_tools.py trade --block "<player>"` ranks every team by how much its best lineup gains from the player and lists the best one-for-one return;
  `--get "A,B" --give "C"` prices one trade and finds the owner by name. Value is spike level (average plus 1.25 sd). Picks and FAAB are not modeled.
- **League rules (Sleeper settings):** 1 keeper, 3 taxi slots for 2 years (vets allowed, deadline week 4), 3 draft rounds, pick trading on, 2 IR slots (Out and
  not-DTD), FAAB budget 100, trade deadline week 20, no trade review.

Known open items now: Portis Jr. double technical (game 0022600104); NBA corrections later than 10 days; unmatched crosswalk names; week 2 roster 2 locks for Walker,
Risacher and Harden stay "not proven by a total" because of the ruling (scores match the app); player ages and draft data (a loader for `commonplayerinfo` is
proposed, not built); dynasty value backtest over 5 seasons (proposed).

## Do NOT run casually

- `scripts/rebuild_lock_pipeline.py` has no --help: it just runs the whole
  rebuild, DROPs with CASCADE included. After 2026 data enters the database
  its final regression check (LOCK/HOLD/PASS 52.7/24.3/23.0, Jokic
  lock_bar 79.465) will legitimately drift; that is a re-baseline, not a bug.
- Any `.sql` file that starts with `DROP ... CASCADE` (e.g. the
  sleeper_current_league section of roster_ownership_view.sql and the
  game_lock_signal / ownable_player_pool files). A CASCADE silently drops
  everything built on top of the object.
- `models/percentage_to_lock.sql` wipes `hold_value_curve_params_by_tier`;
  rerun `scripts/fit_hold_value_curve_by_tier.py` after it.

## Known behaviors (learned 10/21/26)

- Tiers borrow rule. `player_tiers` ranks a season from players with >= 20
  games, so a season in progress has none and the lock chain used to return
  0 rows. The chain now reads `nba_player_tiers_in_use`
  (`schema/views/nba_player_tiers_in_use.sql`): finished seasons use their own
  tiers; the current season borrows the latest earlier season's tiers until
  100 players are ranked, then switches to its own. The cutover is the
  `< 100` in that file (an assumption; finished seasons rank 155-169).
  `tier_source_season_id` shows which season a tier came from. If the chain
  ever returns 0 rows for the current season again, check
  `SELECT season_id, COUNT(*) FROM nba_player_tiers_in_use GROUP BY 1`.
- Weekly-effective rows used to be insert-only; they now SELF-CORRECT (10/22/26). They copy games-remaining
  counts at insert time, so a week with not-yet-published games (the NBA Cup knockout games, early/mid
  December) was stored too low. The sync SQL now also runs an UPDATE over rows whose week ended within the
  last 21 days and fixes any whose schedule-based columns (games_before/remaining, total team games,
  is_last_game_of_week, effective games remaining) differ from the current schedule. So once the NBA
  publishes the games and the loader has run, the next daily run repairs the last 3 weeks by itself
  (it logs "Corrected N recent weekly-effective row(s)"). Only a fix needed for an OLDER week still takes
  the manual route: `psql -d postgres -c "DELETE FROM game_fantasy_scores_weekly_effective WHERE season_id = '22026' AND game_date >= '<week start>'"`
  then `python scripts/sync_game_fantasy_scores_weekly_effective.py`.
- Rookies and the lock signal. A rookie has no tier until he has a prior
  season (or 100 players are ranked this year), so he gets no LOCK/HOLD call
  and does not appear in the pool. Open design question.
- FAAB. `sleeper_transactions.waiver_bid` holds each claim's bid (from
  Sleeper's settings.waiver_bid; backfilled for 2024-2026 on 10/21/26 with
  `scripts/sleeper/backfill_waiver_bids.py`, and kept current by the daily
  sync). `sleeper_faab_balance` gives budget, used and remaining per roster
  from Sleeper's own `waiver_budget_used` (which also reflects FAAB traded
  between teams). Bids are small in this league: winning bids average $1-5,
  and only Yaak0v, cocohebbles and Pete1771 bid $10+ often (about a third of
  their wins). Streamers (sweetdiddlydee, Crash374, Folger11) used up
  nearly the whole $100 on $1 claims in 2025.
- Failed waiver claims are in the table, but the reason they failed
  (outbid, player already taken, roster full) is not stored, so a failed
  bid is not necessarily a losing offer.
- Retired or otherwise unwanted players: neither the NBA nor Sleeper API says who has
  retired, and the static player list keeps them `is_active`. Hide them with:
  `INSERT INTO nba_player_exclusions (nba_player_id, reason) SELECT player_id, 'retired' FROM nba_players WHERE full_name = 'Name Here' ON CONFLICT DO NOTHING;`
  Both the waiver finder and the bid advisor skip those players. Remove the row to bring one back.
- Game logs for a new rookie fail until the player exists in `nba_players`
  (see step 6). Expect this most nights early in the season.

## Team-change (mover) adjustment (added 10/22/26)
Defined in `models/ownable_player_pool.sql` (the single source; `rebuild_lock_pipeline.py` applies it).
The `nba_player_movers` view (players whose team now differs from their last game before this season) is
created in that same file. `ownable_player_pool` multiplies a mover's avg and stddev by 0.90 while his stats are
still 'rolling' (under 20 games this season), so lock bars and the finder's SpikeBar reflect a likely smaller role.
It stops by itself at 20 games. Pool membership is judged on the unadjusted numbers. Tiers are NOT adjusted.
Why 0.90: movers' first 20 games ran ~0.89x their prior season vs ~0.98x for non-movers (4 offseasons, 61 movers).
`waiver_bid_advisor.py` applies the same idea to lineup gains (`--mover-factor`, default 0.90) and marks movers with `*`.
To change the factor, edit the 0.90 in models/ownable_player_pool.sql and rebuild. Do NOT run that file by itself
casually: it starts with `DROP VIEW ... CASCADE`, which drops game_lock_signal and anything downstream;
use `python scripts/rebuild_lock_pipeline.py` so everything is recreated in order.
Check speed after a rebuild: `\timing` then `SELECT COUNT(*) FROM game_lock_signal;`

## Schedule growth check (added 10/22/26)
The NBA has published 80 of 82 games per team; the NBA Cup knockout games (24) appear later (likely
late Nov / early Dec). `scripts/check_schedule_growth.py` runs in the daily run (log only), records the
schedule size in `nba_schedule_count_log` when it changes, and prints a WARN when it GROWS. Since the weekly-effective
sync now self-corrects the last 21 days, the WARN is mainly a heads-up that the next daily run will repair rows
(look for "Corrected N ..." in the log); it only requires the manual DELETE + resync if a week older than 3 weeks changed.
Look for it in `scripts/logs/daily_<date>.log` (grep -n "WARN\|Corrected").

## Weekly / occasional

- Weekly: spot-check Sleeper points against the app once real scores exist.
- Open question: how `player_scores` gets live 2026 data (the xlsx was a
  one-time load; `locked_scores_by_slot` has no 2026 rows until it does).
- Watch the 20-game bootstrap flip and the one-year fallback as the season
  progresses.
- Refit hold curves (`fit_hold_value_curve_by_tier.py`) only deliberately.
- Season end: re-verify snapshots, back up.

## Doc / repo cleanup still owed (from 10/20/26)

- Rename `players` -> `nba_players` in docs/schema.md and
  docs/schema_relationship_diagram.md; add a "naming rule" note: anything
  generic gets an `nba_` or `eredivisie_` prefix until the projects are
  split into separate schemas/databases.
- Add the shared-database collision to docs/architecture_risks.md.
- `models/percentage_to_lock.sql`: its tiers join was changed to `nba_player_tiers_in_use` (10/21/26); keep it that way.
- Remove CASCADE from view files; fix stale `players.full_name` joins in
  roster_ownership_view.sql and transactions_view.sql.
- Rename `teams` -> `nba_teams`.
- Refresh the league settings row (`sleeper_leagues.synced_at` is stale).
- Update README/methodology_notes daily-run order to point here.
