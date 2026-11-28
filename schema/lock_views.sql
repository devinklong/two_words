-- schema/lock_views.sql: the lock model, below the scoring tree. hold_value_curve_params_by_tier (written by `calibrate.py fit`) -> percentage_to_lock view ->
-- ownable_player_pool -> lock_bar() -> player_injury_return_flags -> game_lock_signal -> nba_lock_win_rate -> nba_lock_decision_outcomes.
-- Views read the fitted curve when queried, so this file can be built before `fit` runs. Like score_views.sql it drops views other views depend on,
-- so it refuses to run alone: use `python scripts/calibrate.py rebuild`.
\if :{?rebuild_lock_pipeline}
\else
\echo 'REFUSING TO RUN: use python scripts/calibrate.py rebuild (needs psql 13+ for this guard)'
\quit
\endif

-- ---------- from models/percentage_to_lock.sql ----------
-- Fits a saturating hold-value curve, hold_wins_pct(k) = a*(1-(1-b)^k), per
-- player tier -- "if this game doesn't clear the lock bar, what's the
-- chance a later game this week beats it, given k games remain?" Feeds a
-- planned real-time tool: enter a completed game, get back a % chance you
-- should lock it. SETUP ORDER: run this file (creates an empty params
-- table), then scripts/fit_hold_value_curve_by_tier.py to populate it --
-- until that script runs, this file's own tail verification queries below
-- will error with "No fitted curve," which is expected, not a bug.
-- No drop: the fitted curves stay in place, so the function below never runs against an empty table, and
-- scripts/fit_hold_value_curve_by_tier.py (next step of the rebuild) refreshes them.
CREATE TABLE IF NOT EXISTS hold_value_curve_params_by_tier (
    tier      TEXT PRIMARY KEY,
    a         NUMERIC NOT NULL,
    b         NUMERIC NOT NULL,
    fitted_at TIMESTAMP NOT NULL DEFAULT now()
);

-- The old BIGINT version of this function was dropped here with CASCADE. It no longer exists, so that statement did nothing and is
-- removed. CREATE OR REPLACE below keeps the dependent view in place (same signature).
CREATE OR REPLACE FUNCTION hold_win_probability_by_tier(games_remaining NUMERIC, p_tier TEXT)
RETURNS NUMERIC AS $$
DECLARE
    a_val NUMERIC;
    b_val NUMERIC;
BEGIN
    IF games_remaining <= 0 THEN
        RETURN 0;
    END IF;

    SELECT a, b INTO a_val, b_val
    FROM hold_value_curve_params_by_tier
    WHERE tier = p_tier;

    IF a_val IS NULL THEN
        RAISE EXCEPTION 'No fitted curve for tier=%. Run scripts/fit_hold_value_curve_by_tier.py first.', p_tier;
    END IF;

    RETURN a_val * (1 - POWER(1 - b_val, games_remaining));
END;
$$ LANGUAGE plpgsql STABLE;

-- Explicit drops, dependents first (live check 11/8/26: game_lock_signal is the only view built on this one).
-- A new dependent makes the second drop fail loudly instead of being silently dropped.
DROP VIEW IF EXISTS game_lock_signal;

DROP VIEW IF EXISTS game_fantasy_scores_weekly_percentage_to_lock;

CREATE VIEW game_fantasy_scores_weekly_percentage_to_lock AS
SELECT
    gfsw.*,
    pt.tier,
    -- effective_games_remaining_in_week (B2B-discounted, fractional), NOT
    -- the raw count -- a future back-to-back correctly counts as slightly
    -- less than a full chance. games_remaining_in_week itself is still
    -- exposed unchanged via gfsw.* for game_lock_signal's PASS boundary,
    -- which deliberately uses the RAW count (a game doesn't disappear).
    ROUND(1 - hold_win_probability_by_tier(gfsw.effective_games_remaining_in_week, pt.tier), 4) AS percentage_to_lock
FROM game_fantasy_scores_weekly_effective gfsw
JOIN nba_player_tiers_in_use pt
    ON pt.player_id = gfsw.player_id AND pt.season_id = gfsw.season_id;

-- ---------- from models/ownable_player_pool.sql ----------
-- START movers
-- Players whose current NBA team differs from the team of their last game before
-- this season (cutoff = Sept 1 of the current season's start year). Empty if the
-- nba_player_current_team snapshot is empty. team_id 0 = not on a roster, ignored.
CREATE OR REPLACE VIEW nba_player_movers AS
WITH cutoff AS (
    SELECT make_date(substr(season_id, 2)::int, 9, 1) AS d
    FROM current_season_config
    WHERE id = 1
), last_prev AS (
    SELECT DISTINCT ON (g.player_id) g.player_id, g.team_id AS old_team
    FROM game_logs g, cutoff
    WHERE g.game_date < cutoff.d
    ORDER BY g.player_id, g.game_date DESC
)
SELECT l.player_id, l.old_team, c.team_id AS new_team
FROM last_prev l
JOIN nba_player_current_team c
  ON c.player_id = l.player_id AND c.team_id <> l.old_team AND c.team_id <> 0;

-- END movers
-- Explicit drops, dependents first (live check 11/8/26: game_lock_signal is the only view built on this one and nothing is built on it).
-- A new dependent view will make the second drop fail loudly instead of being silently dropped by CASCADE.
DROP VIEW IF EXISTS game_lock_signal;

DROP VIEW IF EXISTS ownable_player_pool;

CREATE VIEW ownable_player_pool AS
WITH current_season_stats AS (
    -- Players with a real, validated season-long profile for the
    -- CURRENT live season specifically -- the default source once
    -- available for that season.
    SELECT
        player_id,
        season_id AS current_season_id,
        avg_fantasy_score,
        stddev_fantasy_score,
        'season' AS stats_source
    FROM player_season_fantasy_stats
    WHERE season_id = (SELECT season_id FROM current_season_config WHERE id = 1)
      AND games_played >= 20
),
ranked_games AS (
    SELECT
        gfs.player_id,
        gfs.game_date,
        gfs.fantasy_score,
        FIRST_VALUE(gfs.season_id) OVER (
            PARTITION BY gfs.player_id ORDER BY gfs.game_date DESC
        ) AS current_season_id,
        ROW_NUMBER() OVER (
            PARTITION BY gfs.player_id ORDER BY gfs.game_date DESC
        ) AS games_ago
    FROM game_fantasy_scores gfs
    -- bounded lookback: only the two most recent real seasons are
    -- eligible, mirroring get_spike_profile()'s one-year fallback cap
    WHERE gfs.season_id IN (
        SELECT DISTINCT season_id FROM game_fantasy_scores
        ORDER BY season_id DESC LIMIT 2
    )
),
rolling_stats AS (
    -- Fallback ONLY for the current live season -- computed for
    -- everyone, but only actually used below for players
    -- current_season_stats didn't already cover for the CURRENT
    -- season specifically.
    SELECT
        player_id,
        current_season_id,
        ROUND(AVG(fantasy_score), 2) AS avg_fantasy_score,
        ROUND(STDDEV(fantasy_score), 2) AS stddev_fantasy_score,
        'rolling' AS stats_source
    FROM ranked_games
    WHERE games_ago <= 20
      AND current_season_id = (SELECT season_id FROM current_season_config WHERE id = 1)
    GROUP BY player_id, current_season_id
    HAVING COUNT(*) >= 20
),
current_season_bootstrapped AS (
    SELECT * FROM current_season_stats
    UNION ALL
    SELECT r.player_id, r.current_season_id, r.avg_fantasy_score,
           r.stddev_fantasy_score, r.stats_source
    FROM rolling_stats r
    WHERE NOT EXISTS (
        SELECT 1 FROM current_season_stats c WHERE c.player_id = r.player_id
    )
),
-- RESTORED 8/23/26: every season OTHER than the current live one reads
-- player_season_fantasy_stats directly, exactly as this view worked
-- before the #9 bootstrap was added -- completely unaffected by any of
-- the bootstrap logic above.
historical_seasons AS (
    SELECT
        player_id,
        season_id AS current_season_id,
        avg_fantasy_score,
        stddev_fantasy_score,
        'season' AS stats_source
    FROM player_season_fantasy_stats
    WHERE season_id != (SELECT season_id FROM current_season_config WHERE id = 1)
      AND games_played >= 20
),
all_seasons AS (
    SELECT * FROM historical_seasons
    UNION ALL
    SELECT * FROM current_season_bootstrapped
),
-- ADDED 10/22/26: team-change adjustment (see header). factor 1.0 = no change.
adjusted AS (
    SELECT
        a.player_id,
        a.current_season_id,
        a.avg_fantasy_score AS raw_avg,
        a.stddev_fantasy_score AS raw_stddev,
        a.stats_source,
        CASE WHEN a.stats_source = 'rolling' AND m.player_id IS NOT NULL
             THEN 0.90 ELSE 1.0 END AS factor
    FROM all_seasons a
    LEFT JOIN nba_player_movers m ON m.player_id = a.player_id
)
SELECT
    player_id,
    current_season_id AS season_id,
    ROUND(raw_avg * factor, 2) AS avg_fantasy_score,
    ROUND(raw_stddev * factor, 2) AS stddev_fantasy_score,
    stats_source,
    ROUND(raw_avg * factor + 1.25 * raw_stddev * factor, 2) AS eligibility_ceiling
FROM adjusted
WHERE raw_avg + 1.25 * raw_stddev >= 35;

-- ---------- from models/lock_bar_function.sql ----------
-- lock_bar(): single source of truth for the self-relative lock
-- threshold formula. Centralizes what was previously hand-copied
-- across ~9 files (see docs/patch_list.md #1) -- each carrying its own
-- "MUST match game_lock_signal.sql exactly" comment, with no way to
-- verify that promise held. Mirrors percentage_to_lock.sql's
-- hold_win_probability_by_tier() pattern: a real callable function,
-- not a re-derived expression.
--
-- floor/ceiling_multiplier are PARAMETERS with defaults, not hardcoded
-- constants -- callers that just want the validated production formula
-- (floor=35, ceiling_multiplier=0.5, confirmed via the Phase 2 grid
-- search, see methodology_notes.md) call lock_bar(avg, stddev) with no
-- extra args. Callers that are deliberately testing OTHER floor/mult
-- values (grid_search_lock_decision.py, validate_lock_decision.py,
-- analysis.py ceiling-penalty) pass them explicitly. Same
-- function, same formula shape, both use cases covered without
-- duplicating the expression itself anywhere.
--
-- DEPLOY THIS FILE BEFORE game_lock_signal.sql -- same deploy-order
-- relationship percentage_to_lock.sql has with game_lock_signal.sql.
DROP FUNCTION IF EXISTS lock_bar(NUMERIC, NUMERIC, NUMERIC, NUMERIC);

CREATE OR REPLACE FUNCTION lock_bar(
    avg_score NUMERIC,
    stddev_score NUMERIC,
    floor_val NUMERIC DEFAULT 35,
    ceiling_multiplier NUMERIC DEFAULT 0.5
)
RETURNS NUMERIC AS $$
    SELECT GREATEST(floor_val, avg_score + ceiling_multiplier * stddev_score);
$$ LANGUAGE sql IMMUTABLE;

-- ---------- from models/player_injury_return_flags.sql ----------
-- Flags a player's single return game after an injury-explained absence
-- (gap_reasons.reason IS NOT NULL) -- flags only THAT game, not a window,
-- since the effect was found to be sharply front-loaded and fade by game 3.
-- Currently exposed as data only in game_lock_signal (not used in the
-- decision) after a tested lock_bar penalty was found net-negative.
-- No DROP ... CASCADE: game_lock_signal is built on this view, and CASCADE would silently drop it. CREATE OR REPLACE keeps the
-- dependent in place; if the column list ever has to change, Postgres refuses loudly and the change goes through calibrate.py rebuild.
CREATE OR REPLACE VIEW player_injury_return_flags AS
WITH injury_gaps AS (
    SELECT player_id, team_id, game_date AS gap_date
    FROM gap_reasons
    WHERE reason IS NOT NULL  -- adjust if this isn't the right injury-vs-coach's-decision flag
),
next_game_after_gap AS (
    SELECT ig.player_id, ig.team_id, ig.gap_date,
        MIN(gl.game_date) AS candidate_return_date
    FROM injury_gaps ig
    JOIN game_logs gl
        ON gl.player_id = ig.player_id AND gl.team_id = ig.team_id
        AND gl.game_date > ig.gap_date
    GROUP BY ig.player_id, ig.team_id, ig.gap_date
)
SELECT DISTINCT
    player_id,
    team_id,
    candidate_return_date AS game_date,
    TRUE AS is_return_game
FROM next_game_after_gap nga
-- collapses a multi-game absence to one true return game, not one row per missed game
WHERE NOT EXISTS (
    SELECT 1 FROM injury_gaps ig2
    WHERE ig2.player_id = nga.player_id AND ig2.team_id = nga.team_id
      AND ig2.gap_date > nga.gap_date AND ig2.gap_date < nga.candidate_return_date
);

-- ---------- from models/game_lock_signal.sql ----------
-- Deployed LOCK/HOLD/PASS decision. LOCK requires clearing the GREATER of
-- an absolute floor (35) and the player's own mean + 0.5*stddev -- a flat
-- bar alone let high-average stars auto-LOCK on ordinary games, so the bar
-- is self-relative per player instead. Both constants were grid-searched
-- (scripts/grid_search_lock_decision.py) against a held-out validate split,
-- not guessed.
--
-- CENTRALIZED 8/15/26 (docs/patch_list.md #1): the formula itself now
-- lives in lock_bar() (models/lock_bar_function.sql), not hand-written
-- here. This view is the reason that function's defaults (floor=35,
-- ceiling_multiplier=0.5) exist -- calling lock_bar(avg, stddev) with no
-- extra args reproduces exactly what used to be hardcoded inline.
-- DEPLOY ORDER: lock_bar_function.sql, then this file.
--
-- SIMPLIFIED 8/22/26: dropped the separate join to
-- player_season_fantasy_stats entirely -- ownable_player_pool already
-- exposes avg_fantasy_score/stddev_fantasy_score directly (needed for
-- its own eligibility_ceiling calculation), so this view never needed
-- a second source for the same numbers. One join instead of two, and
-- ownable_player_pool.sql is now the only file that needs to know
-- about the season-bootstrap logic (see its header for the full
-- rationale -- season-bound stats once a player has 20+ games this
-- season, rolling last-20-games window otherwise). Because most
-- players are on the 'season' source for most of the season, the
-- LOCK/HOLD/PASS distribution should closely track the historical
-- 52.7/24.2/23.0 baseline once the season is underway -- expect
-- visible drift only early in a new season or for individual players
-- on 'rolling' due to a recent trade/injury.
--
-- An injury-return lock_bar penalty was built and tested here (8/10/26)
-- and REJECTED after a targeted backtest showed it was wrong more often
-- than right on the exact decisions it changed (see
-- tests/injuries/injury_penalty_targeted_check.sql for the full writeup).
-- is_return_game is kept as an exposed data column only -- same treatment
-- percentage_to_lock gets -- in case a differently-scoped correction is
-- worth trying later.
-- Nothing is built on this view (live check 11/8/26), so no CASCADE: a new dependent will make this fail loudly.
DROP VIEW IF EXISTS game_lock_signal;

CREATE VIEW game_lock_signal AS
SELECT
    gfswls.*,
    opp.avg_fantasy_score AS player_avg_fantasy_score,
    opp.stddev_fantasy_score AS player_stddev_fantasy_score,
    opp.stats_source AS player_stats_source,
    COALESCE(pirf.is_return_game, FALSE) AS is_return_game,
    lock_bar(opp.avg_fantasy_score, opp.stddev_fantasy_score) AS lock_bar,
    CASE
        WHEN gfswls.fantasy_score >= lock_bar(opp.avg_fantasy_score, opp.stddev_fantasy_score)
            THEN 'LOCK'
        WHEN gfswls.games_remaining_in_week = 0 THEN 'PASS'
        ELSE 'HOLD'
    END AS lock_signal
FROM game_fantasy_scores_weekly_percentage_to_lock gfswls
JOIN ownable_player_pool opp
    ON opp.player_id = gfswls.player_id AND opp.season_id = gfswls.season_id
LEFT JOIN player_injury_return_flags pirf
    ON pirf.player_id = gfswls.player_id
    AND pirf.team_id = gfswls.team_id
    AND pirf.game_date = gfswls.game_date;

-- ---------- from models/nba_lock_win_rate.sql ----------
-- nba_lock_win_rate: how often locking a score AT OR ABOVE the player's lock bar turned out to be right,
-- from history. "Right" = no later game in the same fantasy week beat that score (a later game he did not
-- play counts as not beating it). Split by tier, games left in the week (1-4) and how far above the bar
-- the score was (bucket a 0-5, b 5-10, c 10-15, d 15+ points). Added 10/23/26.
--
-- Why this exists: hold_win_probability_by_tier / percentage_to_lock is fitted ONLY on games BELOW the bar
-- (see scripts/fit_hold_value_curve_by_tier.py), so it is the right odds for HOLD rows and the wrong ones
-- for LOCK rows (a LOCK showed ~43% with one game left; the history says 83-98%).
-- Same population rules as the fit script: player_season_fantasy_stats with 20+ games and spike >= 35,
-- tier by rank in season (25 / 75), lock_bar(avg, sd, 35, 0.5). Games with few cases (k=4) are sparse:
-- consumers should cap k at 3.
--
-- Depends on: player_season_fantasy_stats, game_fantasy_scores_weekly_effective, lock_bar().
-- scripts/calibrate.py rebuild recreates it after game_lock_signal.
CREATE OR REPLACE VIEW nba_lock_win_rate AS
WITH ranked_pool AS (
    SELECT player_id, season_id, avg_fantasy_score, stddev_fantasy_score,
           ROW_NUMBER() OVER (PARTITION BY season_id ORDER BY avg_fantasy_score DESC, player_id) AS rank_in_season
    FROM player_season_fantasy_stats
    WHERE games_played >= 20 AND avg_fantasy_score + 1.25 * stddev_fantasy_score >= 35
), tiered_pool AS (
    SELECT *,
           CASE WHEN rank_in_season <= 25 THEN '1_elite' WHEN rank_in_season <= 75 THEN '2_mid' ELSE '3_lower' END AS tier,
           lock_bar(avg_fantasy_score, stddev_fantasy_score, 35, 0.5) AS lock_bar
    FROM ranked_pool
), full_week_games AS (
    SELECT g.player_id, g.season_id, g.week_number, g.game_date, g.games_remaining_in_week,
           g.fantasy_score, tp.tier, tp.lock_bar
    FROM game_fantasy_scores_weekly_effective g
    JOIN tiered_pool tp ON tp.player_id = g.player_id AND tp.season_id = g.season_id
), with_future AS (
    SELECT *,
           MAX(fantasy_score) OVER (PARTITION BY player_id, season_id, week_number ORDER BY game_date DESC
                                    ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS best_remaining_score
    FROM full_week_games
)
SELECT tier,
       games_remaining_in_week AS games_left,
       CASE WHEN fantasy_score - lock_bar < 5 THEN 'a 0-5'
            WHEN fantasy_score - lock_bar < 10 THEN 'b 5-10'
            WHEN fantasy_score - lock_bar < 15 THEN 'c 10-15'
            ELSE 'd 15+' END AS above_bar,
       COUNT(*) AS n,
       ROUND(1 - AVG((COALESCE(best_remaining_score, -1) > fantasy_score)::int), 3) AS lock_was_right
FROM with_future
WHERE fantasy_score >= lock_bar AND games_remaining_in_week BETWEEN 1 AND 4
GROUP BY 1, 2, 3;

-- ---------- from models/nba_lock_decision_outcomes.sql ----------
-- nba_lock_decision_outcomes: every lock in nba_lock_decisions (all teams) with what happened to that player afterward.
-- For each lock: the games the same player played LATER that fantasy week (the ones the lock gave up on),
-- the best of them, and whether the lock turned out right. Safe to re-run (CREATE OR REPLACE).
--   later_games         games he played after the locked game that week (0 = nothing left to give up)
--   best_later_score    his best score in those games
--   lock_was_right      locked score >= every later score (TRUE also when there were no later games)
--   points_given_up     how much better the best later game was (0 if the lock was right)
--   followed_model      the model said LOCK when you locked (bar/signal are the values frozen at lock time)
--   week_closed         the fantasy week is over, so later_games is complete (open weeks can still grow)
-- Example: how often do locks at/above the bar hold up, by team?
--   SELECT roster_id, COUNT(*), ROUND(AVG((lock_was_right)::int),3) FROM nba_lock_decision_outcomes
--   WHERE week_closed AND followed_model GROUP BY 1 ORDER BY 3 DESC;
CREATE OR REPLACE VIEW nba_lock_decision_outcomes AS
SELECT d.league_id, d.roster_id, d.season_id, d.week_number, d.slot,
       d.player_name, d.nba_player_id, d.game_date AS locked_game_date,
       d.fantasy_score AS locked_score, d.lock_bar, d.fantasy_score - d.lock_bar AS gap_over_bar,
       d.model_signal, d.model_percentage_to_lock, d.tier, d.stats_source, d.games_left_effective,
       (d.model_signal = 'LOCK') AS followed_model,
       d.source, d.recorded_at,
       COALESCE(l.later_games, 0)          AS later_games,
       l.best_later_score,
       (l.best_later_score IS NULL OR d.fantasy_score >= l.best_later_score) AS lock_was_right,
       GREATEST(COALESCE(l.best_later_score, 0) - d.fantasy_score, 0)        AS points_given_up,
       (w.week_end_date < CURRENT_DATE)    AS week_closed
FROM nba_lock_decisions d
LEFT JOIN fantasy_weeks w ON w.season_id = d.season_id AND w.week_number = d.week_number
LEFT JOIN LATERAL (
    SELECT COUNT(*) AS later_games, MAX(e.fantasy_score) AS best_later_score
    FROM game_fantasy_scores_weekly_effective e
    WHERE e.player_id = d.nba_player_id AND e.season_id = d.season_id
      AND e.week_number = d.week_number AND e.game_date > d.game_date
) l ON TRUE;
