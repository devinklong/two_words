-- schema/score_views.sql: the scoring tree. sleeper_scoring_constants (the league's scoring settings) -> game_fantasy_scores -> player_season_fantasy_stats
-- -> player_tiers -> game_fantasy_scores_weekly -> game_fantasy_scores_weekly_context / _full -> nba_player_tiers_in_use.
-- The first statement drops the root with CASCADE on purpose: the whole lock tree sits below it (lock_views.sql recreates it). So this file refuses to run
-- alone; run it only through `python scripts/calibrate.py rebuild`, which checks nothing unexpected hangs off the root first, then runs this file,
-- the weekly-effective sync, lock_views.sql and the hold-curve fit in order.
\if :{?rebuild_lock_pipeline}
\else
\echo 'REFUSING TO RUN: use python scripts/calibrate.py rebuild (needs psql 13+ for this guard)'
\quit
\endif

-- ---------- from schema/views/sleeper_scoring_constants_view.sql ----------
-- Extracts this league's Sleeper-declared scoring settings into typed,
-- named columns keyed by season_id (matches game_logs.season_id format,
-- e.g. '22024'), so game_fantasy_scores can join on season_id directly
-- instead of hardcoding point values per stat category.
--
-- All 14 mapped columns are ROUND(..., 4). Confirmed 8/13/26: fga's raw
-- JSONB value was -.44999...7907104, not a clean -0.45 — an IEEE-754
-- float artifact (-0.45 isn't exactly representable in binary floating
-- point, so it picked up trailing noise somewhere upstream before
-- landing in scoring_settings). Rounding to 4 decimal places clears
-- that noise without risking rounding away a real value — Sleeper's UI
-- doesn't let commissioners configure anything finer than hundredths,
-- so 4 decimals is generous headroom. Applied to all 14 columns, not
-- just fga, in case others carry the same artifact less visibly (one
-- that rounds to the "right" value by luck wouldn't have failed the
-- sanity check below the way fga did).
--
-- NOT included here: bonus_pt_40p, bonus_pt_50p, bonus_ast_15p,
-- bonus_reb_20p. Sleeper does store these as real keys in
-- scoring_settings, but they're intentionally left hardcoded in
-- game_fantasy_scores instead of pulled from here — decision made
-- 8/13/26, this project is league-specific and these 4 aren't expected
-- to change.
--
-- Also not included: ff (flagrant foul), tf (technical foul), fgmi
-- (FG missed), ftmi (FT missed), tpa (3PT attempted) — none of these
-- are used in game_fantasy_scores, since game_logs has no columns to
-- support them (see game_fantasy_scores_view.sql header).
-- CASCADE is deliberate here: this is the root of the lock pipeline, so the drop takes out the whole downstream tree on purpose
-- (11 views, listed in EXPECTED_ROOT_DEPENDENTS in scripts/calibrate.py rebuild). calibrate.py rebuild checks that list
-- BEFORE running this file and stops if a view outside it has been built on this one, then rebuilds the full tree in order.
DROP VIEW IF EXISTS sleeper_scoring_constants CASCADE;

CREATE VIEW sleeper_scoring_constants AS
SELECT
    league_id,
    season,
    ('2' || season) AS season_id,
    ROUND((scoring_settings->>'pts')::numeric, 4)  AS pts_mult,
    ROUND((scoring_settings->>'reb')::numeric, 4)  AS reb_mult,
    ROUND((scoring_settings->>'oreb')::numeric, 4) AS oreb_mult,
    ROUND((scoring_settings->>'ast')::numeric, 4)  AS ast_mult,
    ROUND((scoring_settings->>'stl')::numeric, 4)  AS stl_mult,
    ROUND((scoring_settings->>'blk')::numeric, 4)  AS blk_mult,
    ROUND((scoring_settings->>'to')::numeric, 4)   AS tov_mult,
    ROUND((scoring_settings->>'fgm')::numeric, 4)  AS fgm_mult,
    ROUND((scoring_settings->>'fga')::numeric, 4)  AS fga_mult,
    ROUND((scoring_settings->>'ftm')::numeric, 4)  AS ftm_mult,
    ROUND((scoring_settings->>'fta')::numeric, 4)  AS fta_mult,
    ROUND((scoring_settings->>'tpm')::numeric, 4)  AS fg3m_mult,
    ROUND((scoring_settings->>'dd')::numeric, 4)   AS dd_bonus,
    ROUND((scoring_settings->>'td')::numeric, 4)   AS td_bonus
FROM sleeper_leagues;

-- ---------- from schema/views/game_fantasy_scores_view.sql ----------
-- Computes fantasy_score per game per player, using the league's exact
-- Sleeper scoring settings — pulled from sleeper_scoring_constants
-- (sourced from sleeper_leagues.scoring_settings) instead of hardcoded
-- numbers, so this view stays correct if the league's scoring settings
-- ever change. Formula verified against a known real result: Nikola
-- Jokić vs Phoenix, 3/7/25 (31 pts, 21 reb, 22 ast, 3 stl, 0 blk, 4 tov,
-- 13/22 fg, 2/3 ft, 3 fg3m) computes to exactly 113.1, matching the
-- confirmed actual Sleeper score of 113.10.
--
-- Pre-2024 seasons (game_logs goes back to 2021-22, Sleeper league data
-- only exists 2024+): LEFT JOIN + COALESCE falls back to the original
-- hardcoded constants for any season_id with no matching
-- sleeper_scoring_constants row, so backtest calibration on the full
-- 5-season set keeps computing exactly as before. 2024+ seasons pull
-- live from Sleeper.
--
-- Double-double / triple-double logic: a "double-double" is 2+ of
-- {pts, reb, ast, stl, blk} >= 10; a "triple-double" is 3+ of the same
-- categories >= 10. CONFIRMED (via the Jokić test case) that these
-- bonuses STACK — a triple-double game gets both the double-double
-- bonus AND the triple-double bonus, not one replacing the other.
--
-- The 40/50-point and 15-assist/20-rebound bonuses are intentionally
-- LEFT HARDCODED (+2/+2/+1/+1), not pulled from
-- sleeper_scoring_constants, even though Sleeper does store real keys
-- for them (bonus_pt_40p, bonus_pt_50p, bonus_ast_15p, bonus_reb_20p) —
-- decision made 8/13/26, this project is league-specific and these
-- aren't expected to change.
--
-- TECHNICAL/FLAGRANT FOUL PENALTY — ADDED 8/23/26, closing a
-- previously-accepted limitation. This league's real Sleeper
-- scoring_settings docks -2.0 per technical foul (tf) and -2.0 per
-- flagrant foul (ff) — confirmed directly against real games, not
-- assumed (see docs/architecture_risks.md's tech-foul investigation).
-- Same treatment as the 40/50-pt bonuses above: hardcoded rather than
-- pulled from sleeper_scoring_constants, since that table's mapped
-- columns don't currently include tf/ff and the real value is
-- confirmed stable. Sourced from player_technical_flagrant_fouls
-- (backfilled via scripts/backfill_technical_flagrant_fouls.py from
-- PlayByPlayV3) rather than game_logs, since game_logs has no column
-- distinguishing a technical/flagrant from an ordinary personal foul.
-- LEFT JOIN + COALESCE(..., 0): a player with zero technicals/
-- flagrants that game (the overwhelming majority) simply isn't in the
-- fouls table at all — same "no row = no penalty" pattern the rest of
-- this view already uses for optional joins.
--
-- Known limitation, now resolved above — kept here as a historical
-- note: this view previously did NOT include technical/flagrant foul
-- penalties at all, since game_logs has no columns distinguishing them
-- from ordinary personal fouls. Games with a technical/flagrant used
-- to score slightly higher here than the real Sleeper result; that gap
-- is now closed for any game covered by the backfill.
-- CASCADE is deliberate: game_fantasy_scores is the base of the lock pipeline tree, which calibrate.py rebuild drops and
-- recreates whole (it checks for unexpected dependent views before running this file).
DROP VIEW IF EXISTS game_fantasy_scores CASCADE;

CREATE VIEW game_fantasy_scores AS
WITH stat_lines AS (
    SELECT
        gl.game_id,
        gl.player_id,
        gl.team_id,
        gl.opponent_team_id,
        gl.season_id,
        gl.game_date,
        gl.is_home,
        gl.wl,
        gl.minutes,
        gl.pts,
        (gl.oreb + gl.dreb) AS reb,
        gl.oreb,
        gl.dreb,
        gl.ast,
        gl.stl,
        gl.blk,
        gl.tov,
        gl.fgm,
        gl.fga,
        gl.ftm,
        gl.fta,
        gl.fg3m,
        gl.fg3a,
        gl.plus_minus,
        (
            (gl.pts >= 10)::INT +
            ((gl.oreb + gl.dreb) >= 10)::INT +
            (gl.ast >= 10)::INT +
            (gl.stl >= 10)::INT +
            (gl.blk >= 10)::INT
        ) AS double_digit_categories,
        COALESCE(tff.technical_fouls, 0) AS technical_fouls,
        COALESCE(tff.flagrant_fouls, 0)  AS flagrant_fouls,
        COALESCE(ssc.pts_mult, 0.5)    AS pts_mult,
        COALESCE(ssc.reb_mult, 1.5)    AS reb_mult,
        COALESCE(ssc.oreb_mult, 0.5)   AS oreb_mult,
        COALESCE(ssc.ast_mult, 2)      AS ast_mult,
        COALESCE(ssc.stl_mult, 3)      AS stl_mult,
        COALESCE(ssc.blk_mult, 3)      AS blk_mult,
        COALESCE(ssc.tov_mult, -1)     AS tov_mult,
        COALESCE(ssc.fgm_mult, 1)      AS fgm_mult,
        COALESCE(ssc.fga_mult, -0.45)  AS fga_mult,
        COALESCE(ssc.ftm_mult, 1)      AS ftm_mult,
        COALESCE(ssc.fta_mult, -0.5)   AS fta_mult,
        COALESCE(ssc.fg3m_mult, 0.5)   AS fg3m_mult,
        COALESCE(ssc.dd_bonus, 3)      AS dd_bonus,
        COALESCE(ssc.td_bonus, 5)      AS td_bonus
    FROM game_logs gl
    LEFT JOIN sleeper_scoring_constants ssc
        ON ssc.season_id = gl.season_id
    LEFT JOIN player_technical_flagrant_fouls tff
        ON tff.player_id = gl.player_id AND tff.game_id = gl.game_id
)
SELECT
    game_id,
    player_id,
    team_id,
    opponent_team_id,
    season_id,
    game_date,
    is_home,
    wl,
    minutes,
    pts,
    reb,
    oreb,
    dreb,
    ast,
    stl,
    blk,
    tov,
    fgm,
    fga,
    ftm,
    fta,
    fg3m,
    fg3a,
    plus_minus,
    double_digit_categories,
    (double_digit_categories >= 2) AS is_double_double,
    (double_digit_categories >= 3) AS is_triple_double,
    technical_fouls,
    flagrant_fouls,
    ROUND(
        pts_mult  * pts
      + reb_mult  * reb
      + oreb_mult * oreb
      + ast_mult  * ast
      + stl_mult  * stl
      + blk_mult  * blk
      + tov_mult  * tov
      + fgm_mult  * fgm
      + fga_mult  * fga
      + ftm_mult  * ftm
      + fta_mult  * fta
      + fg3m_mult * fg3m
      + CASE WHEN double_digit_categories >= 2 THEN dd_bonus ELSE 0 END  -- double-double bonus
      + CASE WHEN double_digit_categories >= 3 THEN td_bonus ELSE 0 END  -- triple-double bonus (stacks)
      + CASE WHEN pts >= 40 THEN 2 ELSE 0 END                            -- 40+ points bonus (hardcoded, see header)
      + CASE WHEN pts >= 50 THEN 2 ELSE 0 END                            -- 50+ points bonus (hardcoded, stacks)
      + CASE WHEN ast >= 15 THEN 1 ELSE 0 END                            -- 15+ assists bonus (hardcoded)
      + CASE WHEN reb >= 20 THEN 1 ELSE 0 END                            -- 20+ rebounds bonus (hardcoded)
      + (technical_fouls * -2.0)                                        -- technical foul penalty (hardcoded, confirmed 8/23/26)
      + (flagrant_fouls * -2.0)                                         -- flagrant foul penalty (hardcoded, confirmed 8/23/26)
    , 2) AS fantasy_score
FROM stat_lines;

-- ---------- from schema/views/player_season_fantasy_stats_view.sql ----------
-- Per-player, per-season fantasy score statistics, built on top of the
-- FULL NBA player universe (not yet scoped to this league's owned/rostered
-- pool — that requires Sleeper roster data, not yet integrated). Season-
-- scoped rather than career-long, since a player's role/usage can change
-- meaningfully year to year (trades, injuries, aging curves) — a career
-- average would blur together very different eras of the same player.
--
-- This is groundwork for both layers of the lock/hold model:
--   - League-relative layer: eventually needs re-scoping to just the
--     ~160-210 players actually ownable in this league (10 teams x 16
--     active roster spots, plus IR/taxi slots that don't score), not the
--     full ~500-540 active players per season used here.
--   - Player-relative layer: this view's avg/stddev per player IS the
--     direct input for testing the "+1 stdev above mean" lock threshold
--     hypothesis, regardless of league ownership scope.
DROP VIEW IF EXISTS player_season_fantasy_stats;

CREATE VIEW player_season_fantasy_stats AS
SELECT
    gfs.player_id,
    p.full_name,
    gfs.season_id,
    COUNT(*) AS games_played,
    ROUND(AVG(gfs.fantasy_score), 2) AS avg_fantasy_score,
    ROUND(STDDEV_SAMP(gfs.fantasy_score), 2) AS stddev_fantasy_score,
    ROUND(MIN(gfs.fantasy_score), 2) AS min_fantasy_score,
    ROUND(MAX(gfs.fantasy_score), 2) AS max_fantasy_score,
    ROUND(AVG(gfs.fantasy_score) + STDDEV_SAMP(gfs.fantasy_score), 2) AS mean_plus_1sd
FROM game_fantasy_scores gfs
JOIN nba_players p ON p.player_id = gfs.player_id
GROUP BY gfs.player_id, p.full_name, gfs.season_id;

-- ---------- from models/player_tiers.sql ----------
-- Season-relative quality tiers within the ownable pool (top 25 = elite,
-- 26-75 = mid, 76+ = lower), defined once and reused everywhere tiering
-- is needed instead of copy-pasted CTEs drifting out of sync.
DROP VIEW IF EXISTS player_tiers;

CREATE VIEW player_tiers AS
WITH ranked_pool AS (
    SELECT
        player_id, season_id, avg_fantasy_score, stddev_fantasy_score,
        -- player_id tiebreaker: without it, ties on avg_fantasy_score can
        -- flip rank/tier assignment between separate runs of the same data
        ROW_NUMBER() OVER (PARTITION BY season_id ORDER BY avg_fantasy_score DESC, player_id) AS rank_in_season
    FROM player_season_fantasy_stats
    WHERE games_played >= 20
      AND avg_fantasy_score + 1.25 * stddev_fantasy_score >= 35
)
SELECT
    player_id, season_id, avg_fantasy_score, stddev_fantasy_score, rank_in_season,
    CASE
        WHEN rank_in_season <= 25 THEN '1_elite'
        WHEN rank_in_season <= 75 THEN '2_mid'
        ELSE '3_lower'
    END AS tier
FROM ranked_pool;

-- ---------- from schema/views/game_fantasy_scores_weekly_view.sql ----------
-- Joins fantasy_weeks onto game_fantasy_scores so every game carries its
-- season-scoped fantasy week_number, week_start_date/end_date, and whether
-- it falls in a playoff week. Join key: same season_id, and game_date
-- falling inside that week's Monday-Sunday range.
DROP VIEW IF EXISTS game_fantasy_scores_weekly;

CREATE VIEW game_fantasy_scores_weekly AS
SELECT
    gfs.*,
    fw.week_number,
    fw.week_start_date,
    fw.week_end_date,
    fw.is_playoff_week
FROM game_fantasy_scores gfs
JOIN fantasy_weeks fw
    ON fw.season_id = gfs.season_id
    AND gfs.game_date BETWEEN fw.week_start_date AND fw.week_end_date;

-- ---------- from schema/views/game_fantasy_scores_weekly_context_view.sql ----------
-- Adds weekly game-count context to every row in game_fantasy_scores_weekly:
-- how many of that player's TEAM's scheduled games (per team_schedule, not
-- game_logs) fall before/after this game within the same fantasy week.
-- Uses team_schedule deliberately, not game_logs, since the count needs to
-- reflect the team's actual remaining games that week regardless of
-- whether the player personally plays in all of them (DNPs, injuries,
-- coach's decisions shouldn't shrink this count — the SLOT still has
-- games scheduled, which is what matters for hold-value).
--
-- This is the direct input for the sliding lock-threshold design: early in
-- the week with games remaining, the bar to lock should be higher (more
-- chances to beat it later); on the last remaining game, the bar should be
-- lower (no more chances this week).
DROP VIEW IF EXISTS game_fantasy_scores_weekly_context;

CREATE VIEW game_fantasy_scores_weekly_context AS
SELECT
    gfsw.*,
    (
        SELECT COUNT(*)
        FROM team_schedule ts
        WHERE ts.team_id = gfsw.team_id
          AND ts.season_id = gfsw.season_id
          AND ts.game_date < gfsw.game_date
          AND ts.game_date BETWEEN gfsw.week_start_date AND gfsw.week_end_date
    ) AS games_before_in_week,
    (
        SELECT COUNT(*)
        FROM team_schedule ts
        WHERE ts.team_id = gfsw.team_id
          AND ts.season_id = gfsw.season_id
          AND ts.game_date > gfsw.game_date
          AND ts.game_date BETWEEN gfsw.week_start_date AND gfsw.week_end_date
    ) AS games_remaining_in_week,
    (
        SELECT COUNT(*)
        FROM team_schedule ts
        WHERE ts.team_id = gfsw.team_id
          AND ts.season_id = gfsw.season_id
          AND ts.game_date BETWEEN gfsw.week_start_date AND gfsw.week_end_date
    ) AS total_team_games_this_week
FROM game_fantasy_scores_weekly gfsw;

-- Convenience column, split out separately since it depends on the ones
-- above and keeping it in a second view avoids repeating all 3 subqueries
DROP VIEW IF EXISTS game_fantasy_scores_weekly_full;

CREATE VIEW game_fantasy_scores_weekly_full AS
SELECT
    *,
    (games_remaining_in_week = 0) AS is_last_game_of_week
FROM game_fantasy_scores_weekly_context;

-- ---------- from schema/views/nba_player_tiers_in_use.sql ----------
-- nba_player_tiers_in_use: the tiers the lock chain should use for each season.
-- Added 10/21/26; rewritten 10/21/26 (first version timed out: correlated
-- subqueries re-ran the player_tiers ranking once per row).
-- player_tiers ranks a season from player_season_fantasy_stats (players with
-- >= 20 games), so it has NO rows for a season in progress. The lock chain
-- (game_fantasy_scores_weekly_percentage_to_lock -> game_lock_signal)
-- inner-joined player_tiers and returned 0 rows for the whole 2026-27 opener.
-- This view fills the gap without changing any finished season.
--
-- Rule: a season uses its own tiers, unless it is the current season
-- (current_season_config id = 1) AND fewer than 100 players have been ranked
-- so far; then it borrows the most recent earlier season's tiers.
-- Why a minimum and not "any rows": a handful of players reach 20 games first
-- (mid-November), and ranking them only against each other would label the 5
-- best-so-far '1_elite' and drop everyone else. 100 is an ASSUMPTION (finished
-- seasons rank 155-169); change MIN_RANKED (the two "< 100" below) to move the cutover.
--
-- tier_source_season_id shows which season the tier actually came from.
-- player_tiers is read ONCE (MATERIALIZED) because it is an expensive window query.
-- Safe to re-run: CREATE OR REPLACE with the same columns/types.
CREATE OR REPLACE VIEW nba_player_tiers_in_use AS
WITH tiers AS MATERIALIZED (
    SELECT player_id, season_id, avg_fantasy_score, stddev_fantasy_score, rank_in_season, tier
    FROM player_tiers
),
own_counts AS (
    SELECT season_id, COUNT(*) AS n_ranked FROM tiers GROUP BY season_id
),
-- zero or one row: the current season, only if it is not yet ranked enough
borrow AS (
    SELECT c.season_id::varchar AS target_season_id,
           (SELECT MAX(oc.season_id) FROM own_counts oc WHERE oc.season_id < c.season_id) AS source_season_id
    FROM current_season_config c
    WHERE c.id = 1
      AND COALESCE((SELECT oc.n_ranked FROM own_counts oc WHERE oc.season_id = c.season_id), 0) < 100
)
-- own tiers for every season except one that is borrowing
SELECT t.player_id, t.season_id, t.avg_fantasy_score, t.stddev_fantasy_score,
       t.rank_in_season, t.tier, t.season_id AS tier_source_season_id
FROM tiers t
WHERE t.season_id NOT IN (SELECT target_season_id FROM borrow)
UNION ALL
-- the borrowing season gets the source season's tiers
SELECT t.player_id, b.target_season_id, t.avg_fantasy_score, t.stddev_fantasy_score,
       t.rank_in_season, t.tier, t.season_id AS tier_source_season_id
FROM borrow b
JOIN tiers t ON t.season_id = b.source_season_id;
