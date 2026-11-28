-- schema/league_views.sql: the views over league data and schedules that nothing in the scoring/lock tree depends on: fantasy_matchups, sleeper_current_league,
-- roster_ownership, transaction_players(_detail), historical_matchup_results, sleeper_faab_balance, sleeper_matchup_points_latest, team_schedule_gaps,
-- team_game_advanced_stats, the b2b materialized view and nba_week_reconciliation (plus the sleeper_roster_week_totals table it reads).
-- Additive and safe to run any time (daily.py does): every view is CREATE OR REPLACE inside one transaction. If a view's column list ever has to
-- change, DROP that view by hand first (Postgres refuses to replace a view with a different column list).
BEGIN;

-- ---------- from schema/views/matchups_view.sql ----------
-- No DROP ... CASCADE: CREATE OR REPLACE keeps every view built on this one in place, so re-running this file is safe. If a column ever has to
-- change name, type or position, Postgres refuses with an error; drop the dependents by hand in that case (never with CASCADE).
-- fantasy_matchups: pairs each roster with its opponent for a given
-- week, self-joining sleeper_matchups on (league_id, week, matchup_id).
-- LEFT JOIN, not INNER -- a bye week (odd number of teams, or a
-- matchup_id with no counterpart row) still produces a row with
-- opponent_roster_id = NULL instead of disappearing.
CREATE OR REPLACE VIEW fantasy_matchups AS
SELECT
    m1.league_id,
    m1.week,
    m1.matchup_id,
    m1.roster_id,
    m2.roster_id AS opponent_roster_id
FROM sleeper_matchups m1
LEFT JOIN sleeper_matchups m2
    ON m2.league_id = m1.league_id
   AND m2.week = m1.week
   AND m2.matchup_id = m1.matchup_id
   AND m2.roster_id != m1.roster_id;

-- ---------- from schema/views/roster_ownership_view.sql ----------
-- sleeper_current_league: resolves "current" dynasty league_id dynamically
-- instead of hardcoding one. Since this is a dynasty league, the chain
-- (previous_league_id) never really resets year to year — so "current"
-- is just whichever league_id isn't anyone's previous_league_id (the
-- head of the chain). Self-updating every season: no rewrite needed
-- when the 2027-28 league_id shows up next year, or once matchups
-- actually start for 2026-27.
--
-- Confirmed 8/13/26: rosters count as "current" as soon as the rookie
-- draft happens, even before matchups start — the 2026-27 league is
-- correctly "current" under this definition the moment it exists,
-- regardless of matchup/week status.
-- No DROP ... CASCADE: CREATE OR REPLACE keeps every view built on this one in place, so re-running this file is safe. If a column ever has to
-- change name, type or position, Postgres refuses with an error; drop the dependents by hand in that case (never with CASCADE).
CREATE OR REPLACE VIEW sleeper_current_league AS
SELECT sl.*
FROM sleeper_leagues sl
WHERE NOT EXISTS (
    SELECT 1 FROM sleeper_leagues sl2
    WHERE sl2.previous_league_id = sl.league_id
);

-- roster_ownership: one row per rostered player in the current league.
-- Unnests sleeper_rosters.players[] (full roster) and cross-references
-- starters[] for a starter/bench flag. Only covers what's actually in
-- sleeper_rosters — no separate taxi/IR distinction, since the raw
-- table doesn't carry one beyond players[] vs starters[].
--
-- LEFT JOINs throughout: a player not yet in sleeper_player_crosswalk
-- (rare, but possible right after a rookie draft if
-- build_sleeper_player_crosswalk.py hasn't been re-run since) shows up
-- with nba_player_id/player_name NULL instead of silently dropping the
-- roster slot — surfaces the gap instead of hiding it.
CREATE OR REPLACE VIEW roster_ownership AS
SELECT
    sr.league_id,
    sr.roster_id,
    su.display_name AS owner_name,
    sr.owner_id,
    sleeper_pid AS sleeper_player_id,
    spc.nba_player_id,
    p.full_name AS player_name,
    (sleeper_pid = ANY(sr.starters)) AS is_starter
FROM sleeper_rosters sr
JOIN sleeper_current_league scl
    ON scl.league_id = sr.league_id
LEFT JOIN sleeper_users su
    ON su.league_id = sr.league_id AND su.user_id = sr.owner_id
CROSS JOIN LATERAL unnest(sr.players) AS sleeper_pid
LEFT JOIN sleeper_player_crosswalk spc
    ON spc.sleeper_player_id = sleeper_pid
LEFT JOIN nba_players p
    ON p.player_id = spc.nba_player_id;

-- ---------- from schema/views/transactions_view.sql ----------
-- transaction_players: one row per player added or dropped in a
-- transaction, unnesting sleeper_transactions.adds/drops (both are
-- JSONB maps of {sleeper_player_id: roster_id}). Handles waivers, free
-- agent adds/drops, AND trades uniformly -- a traded player shows up as
-- an 'add' row for the receiving roster and a 'drop' row for the
-- losing roster, since that's how Sleeper's adds/drops JSON already
-- represents trades. No special-casing needed per transaction type.
--
-- Filters on jsonb_typeof(...) = 'object', not IS NOT NULL/!= '{}' --
-- confirmed 8/14/26 that a pure drop (no adds at all, e.g. losing a
-- waiver claim or a straight cut) gets adds stored as a literal JSON
-- null (from json.dumps(None) in upsert_transactions()), which is NOT
-- SQL NULL and passed the old check, then broke jsonb_each_text
-- ("cannot call jsonb_each_text on a non-object"). jsonb_typeof
-- correctly excludes SQL NULL, JSON null, and non-object types in one
-- check.
-- No DROP ... CASCADE: CREATE OR REPLACE keeps every view built on this one in place, so re-running this file is safe. If a column ever has to
-- change name, type or position, Postgres refuses with an error; drop the dependents by hand in that case (never with CASCADE).
CREATE OR REPLACE VIEW transaction_players AS
SELECT
    t.transaction_id,
    t.league_id,
    t.type AS transaction_type,
    t.status,
    t.week,
    t.created,
    'add'::text AS action,
    tp.key AS sleeper_player_id,
    tp.value::integer AS roster_id
FROM sleeper_transactions t
CROSS JOIN LATERAL jsonb_each_text(t.adds) AS tp(key, value)
WHERE jsonb_typeof(t.adds) = 'object'

UNION ALL

SELECT
    t.transaction_id,
    t.league_id,
    t.type AS transaction_type,
    t.status,
    t.week,
    t.created,
    'drop'::text AS action,
    tp.key AS sleeper_player_id,
    tp.value::integer AS roster_id
FROM sleeper_transactions t
CROSS JOIN LATERAL jsonb_each_text(t.drops) AS tp(key, value)
WHERE jsonb_typeof(t.drops) = 'object';

-- transaction_players_detail: roster_id-pure + player identity (via
-- crosswalk -- that's a name/identity lookup, not an ownership-history
-- problem, safe to keep here). NO owner_name column -- confirmed
-- 8/14/26 the same current-state-applied-to-history issue found in
-- the matchup/standings views applies here too: sleeper_rosters is
-- upserted, current-ownership-only, so joining it directly into a
-- transaction log stamps TODAY's owner onto a possibly-old
-- transaction. See historical_matchup_results_view.sql's architecture
-- note and sleeper_roster_labels_current for the display-layer split.
CREATE OR REPLACE VIEW transaction_players_detail AS
SELECT
    tp.transaction_id,
    tp.league_id,
    tp.transaction_type,
    tp.status,
    tp.week,
    tp.created,
    tp.action,
    tp.roster_id,
    tp.sleeper_player_id,
    p.full_name AS player_name
FROM transaction_players tp
LEFT JOIN sleeper_player_crosswalk spc
    ON spc.sleeper_player_id = tp.sleeper_player_id
LEFT JOIN nba_players p
    ON p.player_id = spc.nba_player_id;

-- ---------- from schema/views/sleeper_matchup_points_latest.sql ----------
-- sleeper_matchup_points_latest: dedupes sleeper_matchup_points_snapshots
-- down to the single most-recent snapshot per (league_id, week,
-- roster_id) -- during a live season with mid-week swaps there can be
-- multiple snapshots per roster/week; this is always "whatever the
-- final recorded value was."
--
-- Confirmed missing from the live DB 8/15/26 -- historical_matchup_
-- results_view.sql references this view directly but it was never
-- actually created (referenced in the file's own header comment as
-- "sleeper_matchup_points_current," but the real query uses this name
-- instead -- the CREATE OR REPLACE VIEW statement for it was simply never written).
-- Same dedup logic verify_matchup_points_independently.py already
-- reimplements inline for its own independent check.
CREATE OR REPLACE VIEW sleeper_matchup_points_latest AS
SELECT DISTINCT ON (league_id, week, roster_id)
    league_id,
    week,
    roster_id,
    points,
    starters_points,
    players_points,
    synced_at
FROM sleeper_matchup_points_snapshots
ORDER BY league_id, week, roster_id, synced_at DESC;

-- ---------- from schema/views/historical_matchup_results_view.sql ----------
-- sleeper_matchup_points_current: dedupes sleeper_matchup_points_snapshots
-- down to the single most-recent snapshot per (league_id, week,
-- roster_id) -- during a live season with mid-week swaps there can be
-- multiple snapshots per roster/week; this is always "whatever the
-- final recorded value was."
-- No DROP ... CASCADE: CREATE OR REPLACE keeps every view built on this one in place, so re-running this file is safe. If a column ever has to
-- change name, type or position, Postgres refuses with an error; drop the dependents by hand in that case (never with CASCADE).
CREATE OR REPLACE VIEW sleeper_roster_labels_current AS
SELECT sr.league_id, sr.roster_id, su.display_name AS current_owner_name
FROM sleeper_rosters sr
LEFT JOIN sleeper_users su ON su.league_id = sr.league_id AND su.user_id = sr.owner_id;

-- historical_matchup_results: who played who, and who won, using
-- Sleeper's own recorded points -- NOT this project's independently-
-- computed fantasy_score. Deliberately separate from
-- fantasy_matchup_results (which stays on game_fantasy_scores_weekly
-- for whatever it's needed for). See sleeper_matchup_points_snapshots's
-- header for why: a daily-lineup league means the real historical
-- winner was decided by whichever player was actually locked in on
-- each specific day, and that information no longer exists anywhere
-- except in Sleeper's own already-computed point totals.
--
-- FIXED 8/26/26 (real, live violation of this project's own
-- architecture rule, caught during a project-status review -- not
-- hypothetical, confirmed present in the deployed file): the previous
-- version joined sleeper_rosters/sleeper_users DIRECTLY (as sr1/su1,
-- sr2/su2), bypassing sleeper_roster_labels_current -- the exact
-- current-state-only display-layer view built two lines above for
-- this purpose. sleeper_rosters/sleeper_users carry no history, so a
-- direct join would silently attach a roster_id's CURRENT owner name
-- to OLD historical results the moment that roster ever changes hands
-- (trade, ownership transfer, league-member replacement) -- likely
-- invisible today only because no such change has happened yet in
-- this league's real history. Now correctly routes through
-- sleeper_roster_labels_current, matching every other correctness-
-- bearing view in this project (transaction_players_detail, etc.).
--
-- No league_id filter -- for 2026-27 (or any week not yet played),
-- sleeper_matchup_points_snapshots simply has no rows yet, so this
-- naturally returns NULL points/result for those rows via the LEFT
-- JOINs below, same as fantasy_matchup_results already does for an
-- unplayed season. Self-updating, no hardcoded league_id list to
-- maintain.
-- CHANGED 11/11/26: a week's points now come from sleeper_roster_week_totals (written by infer_lock_decisions.py: the sum of the nine
-- locked games, solved against Sleeper's season total, which does not drift) whenever a verified total exists, and from Sleeper's
-- matchup points only where none does (a week still in progress, or a past season with no stored totals). Sleeper's matchup points for
-- a finished week drift (a slot can flicker to 0, a closed week has been seen changing days later), so records built on one read of
-- them were wrong for 2026-27: scripts/league_reports.py standings showed the verified totals reproduce Sleeper's official standings to the cent.
-- Same table definition as infer_lock_decisions.py, so this file works on a fresh database too.
CREATE TABLE IF NOT EXISTS sleeper_roster_week_totals (
    league_id text NOT NULL, season_id text NOT NULL, week_number integer NOT NULL, roster_id integer NOT NULL,
    final_points numeric NOT NULL, status text, note text, explained_diff numeric NOT NULL DEFAULT 0,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (league_id, season_id, week_number, roster_id));

CREATE OR REPLACE VIEW historical_matchup_results AS
SELECT
    fm.league_id,
    fm.week,
    fm.roster_id,
    rl1.current_owner_name AS owner_name,
    COALESCE(wt1.final_points, smp1.points) AS team_points,
    fm.opponent_roster_id,
    rl2.current_owner_name AS opponent_owner_name,
    COALESCE(wt2.final_points, smp2.points) AS opponent_points,
    CASE
        WHEN fm.opponent_roster_id IS NULL THEN NULL          -- bye week
        WHEN COALESCE(wt1.final_points, smp1.points) IS NULL
          OR COALESCE(wt2.final_points, smp2.points) IS NULL THEN NULL  -- not played / not synced yet
        WHEN COALESCE(wt1.final_points, smp1.points) > COALESCE(wt2.final_points, smp2.points) THEN 'W'
        WHEN COALESCE(wt1.final_points, smp1.points) < COALESCE(wt2.final_points, smp2.points) THEN 'L'
        ELSE 'T'
    END AS result
FROM fantasy_matchups fm
LEFT JOIN sleeper_matchup_points_latest smp1
    ON smp1.league_id = fm.league_id AND smp1.week = fm.week AND smp1.roster_id = fm.roster_id
LEFT JOIN sleeper_matchup_points_latest smp2
    ON smp2.league_id = fm.league_id AND smp2.week = fm.week AND smp2.roster_id = fm.opponent_roster_id
LEFT JOIN sleeper_roster_week_totals wt1
    ON wt1.league_id = fm.league_id AND wt1.week_number = fm.week AND wt1.roster_id = fm.roster_id
LEFT JOIN sleeper_roster_week_totals wt2
    ON wt2.league_id = fm.league_id AND wt2.week_number = fm.week AND wt2.roster_id = fm.opponent_roster_id
LEFT JOIN sleeper_roster_labels_current rl1
    ON rl1.league_id = fm.league_id AND rl1.roster_id = fm.roster_id
LEFT JOIN sleeper_roster_labels_current rl2
    ON rl2.league_id = fm.league_id AND rl2.roster_id = fm.opponent_roster_id;

-- ---------- from schema/views/sleeper_faab_balance.sql ----------
-- sleeper_faab_balance: FAAB budget, spent and remaining per roster per league/season.
-- Added 10/21/26. One row per (league_id, roster_id), all seasons in the chain.
--
-- Sources:
--   budget            sleeper_leagues.settings->>'waiver_budget'
--   budget_used       sleeper_rosters.settings->>'waiver_budget_used'  (Sleeper's own figure;
--                     it also reflects FAAB traded between teams)
--   spent_on_claims   SUM(waiver_bid) of this roster's COMPLETED waiver claims
--                     (sleeper_transactions; failed claims cost nothing)
-- remaining = budget - budget_used.
-- other_budget_movement = budget_used - spent_on_claims. Normally 0. Nonzero means FAAB was
-- traded or a bid is missing/unstored for that roster (past seasons' rosters hold their final figures).
-- Any column is NULL when its source setting isn't stored; nothing is guessed.
-- Safe to re-run: CREATE OR REPLACE, no dependents.
CREATE OR REPLACE VIEW sleeper_faab_balance AS
WITH bids AS (
    SELECT league_id,
           roster_ids[1] AS roster_id,
           COUNT(*) AS claims,
           COALESCE(SUM(waiver_bid), 0) AS spent_on_claims
    FROM sleeper_transactions
    WHERE type = 'waiver' AND status = 'complete'
    GROUP BY league_id, roster_ids[1]
)
SELECT r.league_id,
       l.season,
       r.roster_id,
       u.display_name AS owner_name,
       (l.settings->>'waiver_budget')::int AS budget,
       (r.settings->>'waiver_budget_used')::int AS budget_used,
       (l.settings->>'waiver_budget')::int - (r.settings->>'waiver_budget_used')::int AS remaining,
       COALESCE(b.claims, 0) AS claims,
       COALESCE(b.spent_on_claims, 0) AS spent_on_claims,
       (r.settings->>'waiver_budget_used')::int - COALESCE(b.spent_on_claims, 0) AS other_budget_movement
FROM sleeper_rosters r
JOIN sleeper_leagues l ON l.league_id = r.league_id
LEFT JOIN sleeper_users u ON u.league_id = r.league_id AND u.user_id = r.owner_id
LEFT JOIN bids b ON b.league_id = r.league_id AND b.roster_id = r.roster_id;

-- ---------- from schema/views/team_schedule_gaps_view.sql ----------
-- Detects games where a player's team played (per team_schedule) but the
-- player has no corresponding row in game_logs — i.e. a DNP, coach's
-- decision, injury, or any other silent absence nba_api's game log endpoint
-- doesn't surface on its own.
--
-- Design note: players has no team_id (team affiliation is time-varying,
-- deliberately not stored there), so a player's team must be inferred from
-- game_logs itself. player_team_windows below derives, per player+team+
-- SEASON, the first and last date they actually logged a game for that
-- team — the JOIN then only checks team_schedule games falling inside that
-- window, for that same season.
--
-- Season scoping is required, not optional, once more than one season is
-- loaded: without it, a player who left a team and later rejoined it (a
-- multi-year stint gap, not unusual across 5 seasons of data) would get a
-- window spanning from their very first game to their very last across
-- every stint — falsely flagging every game the team played in the seasons
-- between as a "gap," even though the player wasn't on the roster then at
-- all. Bounding by season_id keeps each season's window independent.
--
-- Known limitation: still can't catch a DNP on the exact game a player
-- joined or left a team within a season (the window is defined by games
-- they DID log), so a coach's-decision DNP on a player's first day with a
-- new team would be invisible to this — same edge case as before, just
-- documented here again since it hasn't changed.
CREATE OR REPLACE VIEW team_schedule_gaps AS
WITH player_team_windows AS (
    SELECT
        player_id,
        team_id,
        season_id,
        MIN(game_date) AS first_game,
        MAX(game_date) AS last_game
    FROM game_logs
    GROUP BY player_id, team_id, season_id
)
SELECT
    ptw.player_id,
    ts.team_id,
    ts.game_id,
    ts.game_date,
    ts.opponent_team_id,
    ts.is_home,
    ts.season_id
FROM team_schedule ts
JOIN player_team_windows ptw
    ON ptw.team_id = ts.team_id
    AND ptw.season_id = ts.season_id
    AND ts.game_date BETWEEN ptw.first_game AND ptw.last_game
LEFT JOIN game_logs gl
    ON gl.game_id = ts.game_id
    AND gl.player_id = ptw.player_id
WHERE gl.game_id IS NULL
ORDER BY ptw.player_id, ts.game_date;

-- ---------- from schema/tables/team_game_advanced_stats.sql ----------
-- Per-game pace/ORtg/DRtg/NetRtg, computed from team_game_stats' raw
-- counting stats -- no stored percentages, same formula-in-a-view
-- pattern game_fantasy_scores already uses for fantasy_score.
--
-- Possessions estimate (standard simplified form): FGA - OREB + TOV +
-- 0.4*FTA, per team. Pace is the AVERAGE of both teams' estimates for
-- that game (the two should be close but rarely identical -- averaging
-- is the conventional approach, not this project's own invention).
-- Ratings use that same averaged pace as the possessions denominator for
-- both ORtg and DRtg, so they're internally consistent with each other.
--
-- NOT YET VALIDATED against a real published source (same discipline
-- fantasy_score got before being trusted -- see methodology_notes.md).
-- Run the spot check at the bottom against a real site's stated pace/
-- rating for the same game before trusting this for anything beyond
-- exploration.
--
-- PER-GAME ONLY -- this does not answer "is this team's pace/rating
-- currently good," since one game is a tiny, noisy sample. The rolling/
-- season-to-date aggregation (step 3, not yet built) is what's actually
-- meant to inform the HOLD/percentage_to_lock decision -- see
-- methodology_notes.md's v2.0 roadmap for why per-game and rolling are
-- deliberately separate steps.
CREATE OR REPLACE VIEW team_game_advanced_stats AS
WITH game_teams AS (
    SELECT
        tgs.game_id, tgs.team_id, tgs.opponent_team_id, tgs.season_id,
        tgs.game_date, tgs.is_home, tgs.fga, tgs.fta, tgs.oreb, tgs.tov, tgs.pts,
        opp.fga AS opp_fga, opp.fta AS opp_fta, opp.oreb AS opp_oreb,
        opp.tov AS opp_tov, opp.pts AS opp_pts
    FROM team_game_stats tgs
    JOIN team_game_stats opp
        ON opp.game_id = tgs.game_id AND opp.team_id = tgs.opponent_team_id
),
with_possessions AS (
    SELECT
        *,
        (fga - oreb + tov + 0.4 * fta) AS team_poss_est,
        (opp_fga - opp_oreb + opp_tov + 0.4 * opp_fta) AS opp_poss_est
    FROM game_teams
),
with_pace AS (
    SELECT
        *,
        (team_poss_est + opp_poss_est) / 2.0 AS pace_raw
    FROM with_possessions
),
with_ratings AS (
    SELECT
        *,
        (100.0 * pts / NULLIF(pace_raw, 0)) AS off_rating_raw,
        (100.0 * opp_pts / NULLIF(pace_raw, 0)) AS def_rating_raw
    FROM with_pace
)
SELECT
    game_id, team_id, opponent_team_id, season_id, game_date, is_home,
    pts, opp_pts,
    ROUND(team_poss_est::NUMERIC, 2) AS team_possessions_est,
    ROUND(opp_poss_est::NUMERIC, 2) AS opp_possessions_est,
    ROUND(pace_raw::NUMERIC, 2) AS pace,
    ROUND(off_rating_raw::NUMERIC, 2) AS off_rating,
    ROUND(def_rating_raw::NUMERIC, 2) AS def_rating,
    ROUND((off_rating_raw - def_rating_raw)::NUMERIC, 2) AS net_rating
FROM with_ratings;

-- ---------- from schema/materialized/rebuild_materialized_views.sql ----------
-- team_schedule_b2b_flags: each team game with whether it is the first or second night of a back-to-back. Materialized: daily.py REFRESHes it after the
-- schedule loads. Created once here; nothing depends on it except the weekly-effective sync.
CREATE MATERIALIZED VIEW IF NOT EXISTS team_schedule_b2b_flags AS
SELECT
    ts.*,
    (ts.game_date - LAG(ts.game_date) OVER (
        PARTITION BY ts.team_id, ts.season_id ORDER BY ts.game_date
    )) = 1 AS is_second_night_of_b2b,
    (LEAD(ts.game_date) OVER (
        PARTITION BY ts.team_id, ts.season_id ORDER BY ts.game_date
    ) - ts.game_date) = 1 AS is_first_night_of_b2b
FROM team_schedule ts;

CREATE INDEX IF NOT EXISTS idx_b2b_flags_team_season_date
ON team_schedule_b2b_flags (team_id, season_id, game_date);

-- ---------- from models/nba_week_reconciliation.sql ----------
-- Does each team's locked games add up to Sleeper's final score for the week?
-- final_points comes from Sleeper's season total (fpts) via infer_lock_decisions.py (sleeper_roster_week_totals);
-- locked_points is the sum of that team's recorded lock rows, scored from the OFFICIAL NBA box scores as they stand now.
-- Sleeper freezes a week's total when the week ends, so it can hold the score from before a later NBA stat correction.
-- explained_diff is that effect: the (credited minus official) score of the corrected games in the matched combination
-- (see locks.py corrections). reconciled = they match to the cent, either directly or once explained_diff is applied.
-- checksum_status: unique / offset = the lock choice is proven; multi / ambiguous = scores match but several game
-- combinations add up to the same total; no_match = rows written 'unverified' and the totals do not agree.
ALTER TABLE sleeper_roster_week_totals ADD COLUMN IF NOT EXISTS explained_diff numeric NOT NULL DEFAULT 0;

CREATE OR REPLACE VIEW nba_week_reconciliation AS
SELECT t.league_id, t.season_id, t.week_number, t.roster_id, t.final_points,
       COALESCE(SUM(d.fantasy_score), 0) AS locked_points,
       COUNT(d.slot) AS slots,
       ROUND(t.final_points - COALESCE(SUM(d.fantasy_score), 0), 2) AS diff,
       t.explained_diff,
       (ABS(t.final_points - COALESCE(SUM(d.fantasy_score), 0)) < 0.005
        OR (t.explained_diff <> 0
            AND ABS(t.final_points - COALESCE(SUM(d.fantasy_score), 0) - t.explained_diff) < 0.005)) AS reconciled,
       t.status AS checksum_status
FROM sleeper_roster_week_totals t
LEFT JOIN nba_lock_decisions d
       ON d.league_id = t.league_id AND d.season_id = t.season_id
      AND d.week_number = t.week_number AND d.roster_id = t.roster_id
GROUP BY t.league_id, t.season_id, t.week_number, t.roster_id, t.final_points, t.explained_diff, t.status;

COMMIT;
