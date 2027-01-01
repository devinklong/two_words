# Runbook

Day-to-day operation of the live season. Run from the project root. `python scripts/daily.py run` does the whole routine; the manual steps below are for the first run of a season and for debugging. If a step hangs, set `export PGOPTIONS='-c statement_timeout=20000'` and use `psql -P pager=off`.

## What runs by itself

| Job | When | Command |
|---|---|---|
| Morning | every day 08:30 (launchd `com.two_words.morning`) | `daily.py run --keep-going` |
| Lite | every hour (launchd `com.two_words.lite`) | `daily.py run --lite` |

`daily.py schedule --status` shows the jobs; `--install` / `--uninstall` change them. launchd does not wake a sleeping Mac (it runs a missed morning job on wake). To wake it for the morning run: `sudo pmset repeat wakeorpoweron MTWRFSU 08:25:00` (cancel with `sudo pmset repeat cancel`). On game nights keep it plugged in with the lid open; the end state is an always-on machine.

Morning run: loads yesterday's games (date defaults to yesterday in America/Chicago), re-pulls a lookback window (2 days; 10 on Monday mornings, which re-checks the week that just closed), applies corrections, reads Sleeper, infers locks, runs the verifiers and the health check. Lite run: game logs, fouls, Sleeper sync, lock inference. It stops at the first failure (unless `--keep-going`), logs to `scripts/logs/daily_<date>.log`, and a failed step sends its own Mac notification. Overlapping runs skip themselves. `--dry-run` prints the plan.

## Why the order matters

- `game_logs.player_id` has a foreign key to `nba_players`. A new player missing there fails the whole insert, so players load BEFORE game logs. `daily.py` heals an unknown rookie itself (`ingest_nba.py players IDS`, up to 5 rounds, since one game can hide several rookies).
- `sync_weekly_effective.sql` inserts missing rows and also repairs rows whose week ended in the last 21 days if the schedule changed (it logs "Corrected N"). It reads `team_schedule_b2b_flags` (a materialized view). Stale schedule plus stale matview at insert time means wrong rows, so: schedule, refresh matview, game logs.
- `team_schedule` only receives PLAYED games from the daily loader. Upcoming games come from `ingest_nba.py season --write`; without them "games remaining" is wrong at insert time.
- Technical/flagrant fouls must be scanned and the stored scores refreshed after each load, or scores sit 2.00 too high.
- Sleeper's fouls are the ones that score: `verify.py fouls --apply` aligns our counts with Sleeper's where they differ and keeps the NBA count in `sleeper_foul_overrides`.

## First morning of a season (manual, with checkpoints)

1. Backup: `mkdir -p ~/backups && pg_dump two_words > ~/backups/two_words_$(date +%F)_pre_load.sql`
2. Tables and views (additive): `psql -d two_words -f schema/tables.sql` then `psql -d two_words -f schema/league_views.sql`
3. Schedules: `python scripts/ingest_nba.py season --write` then `python scripts/ingest_nba.py schedule`. The season loader pulls the full schedule from ScheduleLeagueV2, skips TBD placeholder games (team id 0) and accepts 78-82 games per team as long as all 30 teams have the same count. The NBA Cup knockout games appear in late Nov to early Dec. Check: `SELECT season_id, MIN(game_date), MAX(game_date), COUNT(*), COUNT(wl) FROM team_schedule GROUP BY 1`.
4. Refresh b2b: `psql -d two_words -c "REFRESH MATERIALIZED VIEW team_schedule_b2b_flags"`
5. Fantasy weeks (additive): `psql -d two_words -f schema/fantasy_weeks.sql`. The first game's Monday must equal the seeded week 1 start; if earlier, reseed.
6. Players: `python scripts/ingest_nba.py players`
7. Games: `python scripts/ingest_nba.py games 2026-10-20`. Read its output for "game(s) failed". It chains the weekly-effective sync and injury reasons.
8. Players missing from game_logs: `python scripts/ingest_nba.py players --missing` (usually a no-op).
9. Sleeper: `python scripts/ingest_sleeper.py crosswalk` then `python scripts/ingest_sleeper.py daily`. Any rookie still unmatched (name format such as "AJ" vs "A.J.") needs a manual crosswalk row with `match_method='manual'`.
10. Verify: `python scripts/verify.py live --week 1`, then `python scripts/verify.py preflight --week 1`.
11. Decision tools: lock signal counts (`SELECT player_stats_source, lock_signal, COUNT(*) FROM game_lock_signal WHERE season_id='22026' GROUP BY 1,2`), `python scripts/lock_report.py`, `python scripts/roster_tools.py free-agents --season-id 22026 --limit 10`, `python scripts/league_reports.py scout 8 --week 1 --season-id 22026`.

## Your tools

- **Lock report** `python scripts/lock_report.py [--date D] [--filled PG,UTIL]`: who on your roster played, LOCK/HOLD/PASS, which slot to lock into (position slots before G/F before UTIL; among ties the slot with the fewest games left for the rest of your roster), and "Lock right" (history for LOCK rows, fitted curve for HOLD/PASS rows). Locks already made are read from `nba_lock_decisions`, which the hourly run fills from Sleeper's flags, so a lock made in the app counts within the hour.
- **Free agents / bids / trades** `roster_tools.py free-agents | bids | trade`: spike-threat ranking, FAAB price and competition read (heuristic, `--plays-on tomorrow`, `--sort games`), and trade pricing by lineup gain (`--block "<player>"`, `--get/--give`). Value is spike level, avg + 1.25 sd; picks and FAAB are not modeled.
- **League** `league_reports.py standings [--check] | luck | scout ROSTER --week N`.
- **FAAB**: `SELECT roster_id, owner_name, budget, budget_used, remaining, other_budget_movement FROM sleeper_faab_balance WHERE season='2026'`. `remaining` should match the app; nonzero `other_budget_movement` means FAAB was traded or a bid is not stored.
- Retired players: neither API says who retired. Hide with `INSERT INTO nba_player_exclusions (nba_player_id, reason) SELECT player_id,'retired' FROM nba_players WHERE full_name='Name' ON CONFLICT DO NOTHING;`
- **Season-to-date check** `python scripts/verify.py season` (exit 1 on a FAIL): audit, games loaded and scored, lock scores, flags vs stored locks, each closed week's reconciliation, 9 lock rows per team-week.

## Health (`python scripts/daily.py health`)

One line per area, GREEN / YELLOW / RED; exit 1 only on RED. `--notify` shows a Mac notification when the set of problems changes (and once when it clears).
- **game logs**: the last `verify.py audit`; any check with issues is RED. A minutes total off or a team with under 8 players in the NBA's own box score is a YELLOW note (no fantasy effect).
- **foul scan**: played games not yet scanned (not counting today) is RED.
- **sleeper**: newest matchup snapshot over 6 h YELLOW, 24 h RED.
- **lock flags**: no refresh for 6 h YELLOW, 24 h RED; a flagged game that cannot be matched to an NBA game is RED (usually `team_schedule` has not loaded that day). Run `ingest_sleeper.py flags` by hand and read its message.
- **injuries**: 30 h YELLOW, 72 h RED.
- **players**: a rostered player without `nba_player_id` is RED: run `ingest_sleeper.py crosswalk`, fix by hand if it cannot match.
- **weeks**: RED when a team's locks do not add to Sleeper's total and no correction explains it; YELLOW when they add up but the lock choice is not proven. "N differ only by a later NBA stat correction" is normal.

## Week end (Monday morning)

The morning run repeats this for 7 days after a week closes, and for any older closed week in which a team still does not reconcile (a late NBA correction; it uses the stored total, see methodology), but read it once: `python scripts/locks.py infer --week N --refinalize`. Before a gap is treated as a league ruling, the morning run re-loads that week's games from the NBA (`locks.py repull`, at most once per 3 days) so a correction made after the daily lookback is caught; only a team that still does not add up is a ruling candidate. A gap of exactly one cent (either way) is rounding, not a correction: every stored score is a multiple of 0.05, Sleeper cuts totals to hundredths, and a week's total is its season total minus earlier weeks, so a cent cut off one week comes back the next (roster 9, weeks 9 and 10). It is accepted only when one combination of games fits, and stored as `explained_diff`. Flagged slots are fixed; unflagged slots take the player's last game; every team's nine slots must add to Sleeper's final total (`fpts`) or the gap must be a logged NBA correction. When one will not add up: `locks.py infer --week N --dry-run` prints a "why" per slot. Older weeks never re-read Sleeper's total (a week's total is Sleeper's season total minus earlier weeks), so only the stored value is valid once a later week has closed; they are re-derived against that stored total only while a team does not reconcile.

When the league changes a total by hand (commissioner ruling): `python scripts/locks.py ruling --week 2 --roster 2 --total 375.75 --note "<reason>" [--dry-run]`. It stores Sleeper's current total, marks the team `ruling`, and records the gap to the NBA-truth locks as `explained_diff`. The week-end solve skips ruled teams. (Week 2, roster 2: Walker was dropped by a waiver claim before the week closed, Sleeper showed 348.65, then the league restored the win at 375.75; locks 370.35, ruling +5.40.)

## Rebuilding the lock tree

`DB_NAME=two_words_dev python scripts/calibrate.py rebuild` (sandbox first). It runs `schema/score_views.sql`, the weekly-effective sync (and checks it caught up), `schema/lock_views.sql`, the hold-curve fit, then the regression check. Do not run `score_views.sql` or `lock_views.sql` by hand: they refuse without the guard. Do not run any `.sql` that starts with `DROP ... CASCADE` casually. After new data the regression split drifts a little: re-baseline, not a bug. Run `verify.py golden` after a rebuild. The rebuild refits the hold curve on all data, so `percentage_to_lock` drifts a little as games are added (11/28/26: elite a 0.8806 -> 0.8836); golden therefore freezes only what finished seasons fix (scores, locks, lock bars), not anything that depends on the fit. Refit hold curves (`calibrate.py fit`) only deliberately. After editing any `.sql`: `verify.py cascade`.

## Known behaviors

- **Tiers borrow rule.** `player_tiers` ranks a season from players with 20+ games, so a season in progress has none. `nba_player_tiers_in_use` lets finished seasons use their own tiers; the current season borrows the latest earlier season's until 100 players are ranked (finished seasons rank 155-169). If the chain returns 0 rows: `SELECT season_id, COUNT(*) FROM nba_player_tiers_in_use GROUP BY 1`.
- **Rookies** have no tier until a prior season exists or 100 players are ranked, so no LOCK/HOLD call. Open design question.
- **Mover adjustment.** A player on a new team since last season keeps his rolling stats times 0.90 (avg and sd) until 20 games this season (0.89x vs 0.98x of the prior-season average across 4 offseasons, 61 movers). Pool membership uses unadjusted numbers; tiers are not adjusted. Defined in `schema/lock_views.sql` (`nba_player_movers`, `ownable_player_pool`); change the 0.90 there and rebuild; `roster_tools.py --mover-factor` should match.
- **Schedule growth.** `verify.py schedule` logs schedule size changes in `nba_schedule_count_log` and warns when it grows (the Cup games). The sync then repairs the last 3 weeks itself. For an older week: delete its weekly-effective rows from the week start and re-run `psql -f schema/sync_weekly_effective.sql`.
- **FAAB.** `sleeper_transactions.waiver_bid` holds each claim's bid; `sleeper_faab_balance` comes from Sleeper's `waiver_budget_used`. Winning bids average $1-5; only Yaak0v, cocohebbles and Pete1771 bid $10+ often. Failed claims are stored without a reason.
- **Preseason rows.** 747 preseason box scores once landed in `game_logs` as season 22026; they were deleted (`game_id LIKE '001%'`). Never use a lookback reaching before the opener.
- **Injury feed.** `ingest_sleeper.py status` (morning only; Sleeper wants one read of its players file per day) keeps one row per continuous spell in `sleeper_injury_spells`. Only `injury_status` counts; `status` holds codes (ACT, FA, RET). A reply under 300 players is a bad read and writes nothing. Anyone Out or IR is left out of games left.
- **Dropped players.** `sleeper_player_ids` keeps every Sleeper-to-NBA id ever seen, because roster lookups only hold current players.
- **Absence history.** `python scripts/backfill_nba.py absences` rebuilds `player_absences` and the absence views. A missed game is injury, rest, coach's decision or G League assignment (two-way players); the logs cannot tell them apart. Filter on `is_rotation` (18+ min average over 10+ games).

## Open items

- Crosswalk gaps: Henri Veesaar and Jayden Quaintance unmatched; seven players have no Sleeper id, so their fouls cannot be checked against Sleeper (Hardaway Jr., Niang, Caleb Martin, Terance Mann, Thybulle, Jaron Pierre Jr., Malik Dia). Brandon Williams (Sleeper 2397) is ambiguous (1585 vs 1630314), only matters if rostered.
- Commissioner rulings are recorded by hand (`locks.py ruling --total`), on purpose: Sleeper's matchup feed never carries the ruled total (week 2 roster 2 shows 348.65 and drifting values, never 375.75), so it cannot be read back, and only a person can tell a ruling from a bug. The repull step rules out a missed NBA correction first.
- Week-closing checks: write the Monday review as a `verify.py` step that fails loudly (every team proven or ruled, no unmatched flags) so nobody has to read the output.
- Portis Jr. double technical (game 0022600104) is unresolved by the scan.
- The old NBA tables and views were dropped from the shared `postgres` database on 1/1/2027 (backup: `~/Archive/postgres_before_drop_2026-12-22.dump`). Left there on purpose: `sleeper_leagues` and `player_scores` (older league data with a foreign key between them), plus the `eredivisie_scout` objects and the `data_sci` schema. Decide whether to move `player_scores` into `two_words`.
- `backfill_nba.py team-stats` and `season` are untested since the refactor.
- Weekly: spot-check Sleeper points against the app. Season end: re-verify, back up. Watch the 20-game bootstrap flip.
