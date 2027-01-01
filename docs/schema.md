# Schema

Six files in `schema/` build everything. All are safe to re-run except the two guarded ones, which run only through `calibrate.py rebuild`.

| File | Holds | Re-run |
|---|---|---|
| `tables.sql` | every stored table, foreign-key ordered | additive, safe (`daily.py` runs it) |
| `league_views.sql` | Sleeper-derived views, schedule/advanced-stats views, the back-to-back materialized view, `nba_week_reconciliation` | `CREATE OR REPLACE`, safe (`daily.py` runs it) |
| `fantasy_weeks.sql` | the 24 weeks per season, additive fill | safe |
| `score_views.sql` | the scoring tree, rooted at `sleeper_scoring_constants` | guarded, DROP CASCADE |
| `sync_weekly_effective.sql` | fills `game_fantasy_scores_weekly_effective` and repairs the last 21 days | safe after the views exist |
| `lock_views.sql` | hold-curve table and function, `percentage_to_lock`, pool, `lock_bar()`, signal, win rate, outcomes | guarded |

Some tables are created inline by the script that owns them: `nba_game_log_audit`, `sleeper_foul_overrides`, `player_absences`, `game_score_corrections`, `game_log_changes`, `nba_schedule_count_log`, `nba_player_season_bio`, `nba_player_season_minutes`, `nba_draft_history`, the Sleeper draft and injury tables, `sleeper_game_map`, `sleeper_lock_flags`, `sleeper_player_ids`, `sleeper_roster_week_totals`.

Naming: `nba_players` (was `players`).

## Lock pipeline (one tree)

```mermaid
flowchart TD
    game_logs[("game_logs")] --> gfs("game_fantasy_scores")
    consts("sleeper_scoring_constants") --> gfs
    fouls[("player_technical_flagrant_fouls")] --> gfs
    gfs --> psfs("player_season_fantasy_stats")
    psfs --> tiers("player_tiers")
    gfs --> gfsw("game_fantasy_scores_weekly")
    gfsw --> ctx("weekly_context / _full")
    ctx --> eff[("game_fantasy_scores_weekly_effective")]
    b2b("team_schedule_b2b_flags") --> eff
    tiers --> inuse("nba_player_tiers_in_use")
    eff --> p2l("percentage_to_lock")
    inuse --> p2l
    curve[("hold_value_curve_params_by_tier")] --> p2l
    psfs --> pool("ownable_player_pool")
    movers("nba_player_movers") --> pool
    pool --> signal("game_lock_signal")
    p2l --> signal
    bar["lock_bar()"] --> signal
    signal --> wr("nba_lock_win_rate")
    dec[("nba_lock_decisions")] --> out("nba_lock_decision_outcomes")
    eff --> out
    signal --> report{{"lock_report.py"}}
```

Rectangles are stored tables, rounded shapes are views, hexagons are scripts. The root (`sleeper_scoring_constants`) is dropped with CASCADE on purpose and everything below is rebuilt by `calibrate.py rebuild`; the 11 dependents are listed in `EXPECTED_ROOT_DEPENDENTS`.

## Core tables and keys

- `nba_players(player_id PK)`, `teams(team_id PK)`.
- `game_logs(game_id, player_id)` PK; FKs to `nba_players` and `teams` (team and opponent).
- `team_schedule(team_id, game_id)` PK; `team_game_stats(game_id, team_id)`.
- `gap_reasons(game_id, player_id)`: why a player missed a game.
- `game_fantasy_scores_weekly_effective(game_id, player_id)`: stored scores with games-remaining columns; no enforced FK.
- `fantasy_weeks(season_id, week_number)`; `hold_value_curve_params_by_tier(tier)`; `current_season_config`.
- `nba_lock_decisions`: one row per team-week-slot (player, game, score, and a `source` such as `sleeper_flag`, `checksum`, `manual`, `ruling` or `unverified`).
- `sleeper_leagues`, `sleeper_rosters`, `sleeper_users`, `sleeper_matchups`, `sleeper_transactions`: keyed by `league_id` (rosters and users are current state only). `sleeper_player_crosswalk(sleeper_player_id -> nba_player_id)` with `sleeper_player_fantasy_positions`. `sleeper_matchup_points_snapshots` is an append-only change log used only to infer locks.
- `nba_player_current_team`, `nba_player_exclusions`.
- `player_scores(league_id, week, roster_id, sleeper_player_id)` PK; FK to `sleeper_leagues`: each player's points per league, week and roster. Loaded once (8/24/2026, moved here from the old `postgres` database); static history, no current script refreshes it.

## Regenerating the constraint list

```bash
psql two_words -c "
SELECT tc.table_name, tc.constraint_type, kcu.column_name, ccu.table_name AS references_table
FROM information_schema.table_constraints tc
JOIN information_schema.key_column_usage kcu USING (constraint_name)
LEFT JOIN information_schema.constraint_column_usage ccu
  ON tc.constraint_name = ccu.constraint_name AND tc.constraint_type = 'FOREIGN KEY'
WHERE tc.constraint_type IN ('PRIMARY KEY','FOREIGN KEY') ORDER BY 1, 2 DESC;"
```
