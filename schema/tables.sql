-- schema/tables.sql: every table the pipeline reads or writes that is not created by a script itself. Additive and idempotent: safe to run
-- any time (daily.py runs it), on an empty database or a live one; it never drops anything. Generated from the live schema 11/28/26 (types, defaults,
-- keys and indexes match the database exactly), in foreign-key order.
-- Tables the scripts create for themselves (CREATE TABLE IF NOT EXISTS inside the .py file that owns them): nba_game_log_audit, sleeper_foul_overrides,
-- player_absences, game_score_corrections, game_log_changes, nba_schedule_count_log, nba_player_season_bio, nba_player_season_minutes, nba_draft_history,
-- sleeper_draft_picks, sleeper_drafts, sleeper_game_map, sleeper_injury_runs, sleeper_injury_spells, sleeper_lock_flags, sleeper_player_ids,
-- sleeper_roster_week_totals. hold_value_curve_params_by_tier is created in lock_views.sql (the fit writes it).
-- To change a column: ALTER the live table by hand, then edit it here too, so a fresh database matches.


CREATE TABLE IF NOT EXISTS teams (
    team_id integer NOT NULL,
    abbreviation character varying(3) NOT NULL,
    full_name character varying(50) NOT NULL,
    city character varying(50),
    state character varying(50),
    year_founded integer,
    CONSTRAINT teams_pkey PRIMARY KEY (team_id)
);

CREATE TABLE IF NOT EXISTS nba_players (
    player_id integer NOT NULL,
    full_name character varying(100) NOT NULL,
    first_name character varying(50) NOT NULL,
    last_name character varying(50) NOT NULL,
    is_active boolean NOT NULL,
    CONSTRAINT nba_players_pkey PRIMARY KEY (player_id)
);

-- Single source of truth for "what season is currently live" -- read
-- by ownable_player_pool.sql's bootstrap CTE (SQL) AND
-- scripts/constants.py's get_current_season_id() (Python), so the two
-- can never drift out of sync. Same pattern already established by
-- sleeper_scoring_constants -- a real operational fact lives in the
-- DB, not hardcoded per-file/per-language.
--
-- >>> UPDATE THIS ROW AT THE START OF EACH NEW SEASON: <
--   UPDATE current_season_config SET season_id = '22027', updated_at = now() WHERE id = 1;
-- Safe to re-run: no DROP. The old DROP ... CASCADE also dropped ownable_player_pool, game_lock_signal and nba_player_movers, and reset
-- the season to 22026 mid-season.

CREATE TABLE IF NOT EXISTS current_season_config (
    id integer DEFAULT 1 NOT NULL,
    season_id text NOT NULL,
    updated_at timestamp without time zone DEFAULT now() NOT NULL,
    CONSTRAINT single_row CHECK ((id = 1)),
    CONSTRAINT current_season_config_pkey PRIMARY KEY (id)
);

INSERT INTO current_season_config (id, season_id) VALUES (1, '22026') ON CONFLICT (id) DO NOTHING;

-- Maps each season to its 24 fantasy weeks (21 regular season + 3 playoff),
-- Monday-Sunday, starting from the Monday of the week containing that
-- season's actual first game (per team_schedule). Playoff byes for the top
-- 2 seeds affect WHICH TEAMS play in week 22, not the date boundaries
-- themselves, so this table doesn't need to know about standings/byes at
-- all -- it's purely a date-to-week lookup.
--
-- CHANGED 10/20/26: now ADDITIVE and idempotent. It used to be
-- DROP TABLE IF EXISTS fantasy_weeks CASCADE + rebuild, which silently
-- dropped every view depending on this table (game_fantasy_scores_weekly
-- and everything downstream of it, up to game_lock_signal) every time a
-- new season was added. Now: CREATE TABLE IF NOT EXISTS, and the INSERT
-- skips any (season_id, week_number) that already exists, so rerunning
-- only ever ADDS missing seasons and never touches existing rows or
-- dependent views. To deliberately rebuild a season's weeks, delete just
-- that season's rows first:
--   DELETE FROM fantasy_weeks WHERE season_id = '22026';

CREATE TABLE IF NOT EXISTS fantasy_weeks (
    season_id character varying(10) NOT NULL,
    week_number integer NOT NULL,
    week_start_date date NOT NULL,
    week_end_date date NOT NULL,
    is_playoff_week boolean NOT NULL,
    CONSTRAINT fantasy_weeks_pkey PRIMARY KEY (season_id, week_number)
);

CREATE TABLE IF NOT EXISTS team_schedule (
    game_id character varying(20) NOT NULL,
    season_id character varying(10),
    team_id integer NOT NULL,
    opponent_team_id integer,
    game_date date NOT NULL,
    is_home boolean,
    wl character(1),
    pts integer,
    plus_minus numeric,
    CONSTRAINT team_schedule_pkey PRIMARY KEY (game_id, team_id),
    CONSTRAINT team_schedule_opponent_team_id_fkey FOREIGN KEY (opponent_team_id) REFERENCES teams(team_id),
    CONSTRAINT team_schedule_team_id_fkey FOREIGN KEY (team_id) REFERENCES teams(team_id)
);
CREATE INDEX IF NOT EXISTS idx_team_schedule_team_season_date ON team_schedule (team_id, season_id, game_date);

CREATE TABLE IF NOT EXISTS team_game_stats (
    game_id text NOT NULL,
    team_id bigint NOT NULL,
    opponent_team_id bigint NOT NULL,
    season_id text NOT NULL,
    game_date date NOT NULL,
    is_home boolean NOT NULL,
    fgm integer NOT NULL,
    fga integer NOT NULL,
    fg3m integer NOT NULL,
    fg3a integer NOT NULL,
    ftm integer NOT NULL,
    fta integer NOT NULL,
    oreb integer NOT NULL,
    dreb integer NOT NULL,
    ast integer NOT NULL,
    stl integer NOT NULL,
    blk integer NOT NULL,
    tov integer NOT NULL,
    pf integer NOT NULL,
    pts integer NOT NULL,
    plus_minus numeric,
    CONSTRAINT team_game_stats_pkey PRIMARY KEY (game_id, team_id)
);
CREATE INDEX IF NOT EXISTS idx_team_game_stats_team_season_date ON team_game_stats (team_id, season_id, game_date);

CREATE TABLE IF NOT EXISTS game_logs (
    game_id character varying(20) NOT NULL,
    player_id integer NOT NULL,
    team_id integer NOT NULL,
    opponent_team_id integer NOT NULL,
    season_id character varying(10),
    game_date date NOT NULL,
    is_home boolean,
    wl character(1),
    minutes integer,
    fgm integer,
    fga integer,
    fg3m integer,
    fg3a integer,
    ftm integer,
    fta integer,
    oreb integer,
    dreb integer,
    ast integer,
    stl integer,
    blk integer,
    tov integer,
    pf integer,
    pts integer,
    plus_minus numeric,
    CONSTRAINT game_logs_pkey PRIMARY KEY (game_id, player_id),
    CONSTRAINT game_logs_opponent_team_id_fkey FOREIGN KEY (opponent_team_id) REFERENCES teams(team_id),
    CONSTRAINT game_logs_player_id_fkey FOREIGN KEY (player_id) REFERENCES nba_players(player_id),
    CONSTRAINT game_logs_team_id_fkey FOREIGN KEY (team_id) REFERENCES teams(team_id)
);

CREATE TABLE IF NOT EXISTS gap_reasons (
    player_id integer NOT NULL,
    team_id integer NOT NULL,
    game_id character varying(20) NOT NULL,
    game_date date NOT NULL,
    status character varying(50),
    reason character varying(200),
    is_explained boolean NOT NULL,
    CONSTRAINT gap_reasons_pkey PRIMARY KEY (player_id, game_id),
    CONSTRAINT gap_reasons_player_id_fkey FOREIGN KEY (player_id) REFERENCES nba_players(player_id),
    CONSTRAINT gap_reasons_team_id_fkey FOREIGN KEY (team_id) REFERENCES teams(team_id)
);

CREATE TABLE IF NOT EXISTS game_fantasy_scores_weekly_effective (
    game_id character varying(20) NOT NULL,
    player_id integer NOT NULL,
    team_id integer,
    opponent_team_id integer,
    season_id character varying(10),
    game_date date,
    is_home boolean,
    wl character(1),
    minutes integer,
    pts integer,
    reb integer,
    oreb integer,
    dreb integer,
    ast integer,
    stl integer,
    blk integer,
    tov integer,
    fgm integer,
    fga integer,
    ftm integer,
    fta integer,
    fg3m integer,
    fg3a integer,
    plus_minus numeric,
    double_digit_categories integer,
    is_double_double boolean,
    is_triple_double boolean,
    fantasy_score numeric,
    week_number integer,
    week_start_date date,
    week_end_date date,
    is_playoff_week boolean,
    games_before_in_week bigint,
    games_remaining_in_week bigint,
    total_team_games_this_week bigint,
    is_last_game_of_week boolean,
    effective_games_remaining_in_week numeric,
    CONSTRAINT game_fantasy_scores_weekly_effective_pkey PRIMARY KEY (player_id, game_id)
);
CREATE INDEX IF NOT EXISTS idx_gfswe_player_season_week_date ON game_fantasy_scores_weekly_effective (player_id, season_id, week_number, game_date);

CREATE TABLE IF NOT EXISTS player_technical_flagrant_fouls (
    player_id integer NOT NULL,
    game_id character varying(20) NOT NULL,
    technical_fouls integer DEFAULT 0 NOT NULL,
    flagrant_fouls integer DEFAULT 0 NOT NULL,
    CONSTRAINT player_technical_flagrant_fouls_pkey PRIMARY KEY (player_id, game_id),
    CONSTRAINT player_technical_flagrant_fouls_player_id_fkey FOREIGN KEY (player_id) REFERENCES nba_players(player_id)
);

CREATE TABLE IF NOT EXISTS technical_flagrant_scan_log (
    game_id character varying(20) NOT NULL,
    scanned_at timestamp without time zone DEFAULT now() NOT NULL,
    CONSTRAINT technical_flagrant_scan_log_pkey PRIMARY KEY (game_id)
);

-- nba_lock_decisions: which player/game you locked into which lineup slot, per fantasy week (added 10/23/26).
-- Written by scripts/locks.py record. Read by scripts/lock_report.py to know which slots are already used.
-- Each row also freezes the model's read at the time (bar, signal, tier, games left), so later analysis can
-- compare what the model said with what you did and with what happened (join game_fantasy_scores_weekly_effective
-- for the scores of the games that came after). One row per slot per week; UTIL is stored as UTIL1 / UTIL2.
-- Additive and idempotent.

CREATE TABLE IF NOT EXISTS nba_lock_decisions (
    league_id text NOT NULL,
    roster_id integer NOT NULL,
    season_id text NOT NULL,
    week_number integer NOT NULL,
    slot text NOT NULL,
    sleeper_player_id text,
    nba_player_id integer,
    player_name text NOT NULL,
    game_id text NOT NULL,
    game_date date NOT NULL,
    fantasy_score numeric NOT NULL,
    lock_bar numeric,
    model_signal text,
    model_percentage_to_lock numeric,
    tier text,
    stats_source text,
    games_left_effective numeric,
    source text DEFAULT 'manual'::text NOT NULL,
    recorded_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT nba_lock_decisions_slot_check CHECK ((slot = ANY (ARRAY['PG'::text, 'SG'::text, 'G'::text, 'SF'::text, 'PF'::text, 'F'::text, 'C'::text, 'UTIL1'::text, 'UTIL2'::text]))),
    CONSTRAINT nba_lock_decisions_pkey PRIMARY KEY (league_id, roster_id, week_number, slot)
);

-- nba_player_current_team: each player's NBA team right now, a snapshot refreshed by
-- scripts/ingestion/load_current_teams.py (nba_api CommonAllPlayers). Added 10/21/26.
-- team_id 0 / roster_status 0 = not on an NBA roster (retired, unsigned, overseas).
-- The waiver tools use it to show which free agents play on which days, because
-- game_logs only knows the team a player LAST PLAYED for (stale after a trade or signing).
-- No FK to nba_players on purpose: a new player can appear here before nba_players has him.
-- Additive and idempotent.

CREATE TABLE IF NOT EXISTS nba_player_current_team (
    player_id integer NOT NULL,
    team_id integer NOT NULL,
    roster_status integer,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT nba_player_current_team_pkey PRIMARY KEY (player_id)
);

-- nba_player_exclusions: players the waiver tools should never show, even though they
-- are unrostered in the league (retired, overseas, out for the season, not worth tracking).
-- Added 10/21/26. Neither the NBA nor Sleeper APIs distinguish a retired player from an
-- unsigned free agent, so this list is maintained by hand:
--   INSERT INTO nba_player_exclusions (nba_player_id, reason)
--   SELECT player_id, 'retired' FROM nba_players WHERE full_name = 'Russell Westbrook'
--   ON CONFLICT DO NOTHING;
-- Remove a row to bring a player back. Read by waiver_wire_finder.get_free_agents(),
-- so waiver_bid_advisor.py inherits it. Additive and idempotent.

CREATE TABLE IF NOT EXISTS nba_player_exclusions (
    nba_player_id integer NOT NULL,
    reason text,
    added_on date DEFAULT CURRENT_DATE NOT NULL,
    CONSTRAINT nba_player_exclusions_pkey PRIMARY KEY (nba_player_id),
    CONSTRAINT nba_player_exclusions_nba_player_id_fkey FOREIGN KEY (nba_player_id) REFERENCES nba_players(player_id)
);

CREATE TABLE IF NOT EXISTS sleeper_leagues (
    league_id text NOT NULL,
    previous_league_id text,
    season text NOT NULL,
    name text,
    status text,
    total_rosters integer,
    roster_positions text[],
    scoring_settings jsonb,
    settings jsonb,
    synced_at timestamp without time zone DEFAULT now() NOT NULL,
    CONSTRAINT sleeper_leagues_pkey PRIMARY KEY (league_id)
);

CREATE TABLE IF NOT EXISTS sleeper_rosters (
    league_id text NOT NULL,
    roster_id integer NOT NULL,
    owner_id text,
    players text[],
    starters text[],
    settings jsonb,
    synced_at timestamp without time zone DEFAULT now() NOT NULL,
    taxi text[],
    CONSTRAINT sleeper_rosters_pkey PRIMARY KEY (league_id, roster_id),
    CONSTRAINT sleeper_rosters_league_id_fkey FOREIGN KEY (league_id) REFERENCES sleeper_leagues(league_id)
);

CREATE TABLE IF NOT EXISTS sleeper_users (
    league_id text NOT NULL,
    user_id text NOT NULL,
    display_name text,
    is_owner boolean,
    metadata jsonb,
    synced_at timestamp without time zone DEFAULT now() NOT NULL,
    CONSTRAINT sleeper_users_pkey PRIMARY KEY (league_id, user_id),
    CONSTRAINT sleeper_users_league_id_fkey FOREIGN KEY (league_id) REFERENCES sleeper_leagues(league_id)
);

CREATE TABLE IF NOT EXISTS sleeper_matchups (
    league_id text NOT NULL,
    week integer NOT NULL,
    roster_id integer NOT NULL,
    matchup_id integer,
    players text[],
    starters text[],
    synced_at timestamp without time zone DEFAULT now() NOT NULL,
    CONSTRAINT sleeper_matchups_pkey PRIMARY KEY (league_id, week, roster_id),
    CONSTRAINT sleeper_matchups_league_id_fkey FOREIGN KEY (league_id) REFERENCES sleeper_leagues(league_id)
);

CREATE TABLE IF NOT EXISTS sleeper_transactions (
    transaction_id text NOT NULL,
    league_id text NOT NULL,
    type text,
    status text,
    week integer,
    roster_ids integer[],
    adds jsonb,
    drops jsonb,
    created timestamp without time zone,
    synced_at timestamp without time zone DEFAULT now() NOT NULL,
    waiver_bid integer,
    CONSTRAINT sleeper_transactions_pkey PRIMARY KEY (transaction_id),
    CONSTRAINT sleeper_transactions_league_id_fkey FOREIGN KEY (league_id) REFERENCES sleeper_leagues(league_id)
);
CREATE INDEX IF NOT EXISTS idx_sleeper_transactions_league_week ON sleeper_transactions (league_id, week);

CREATE TABLE IF NOT EXISTS sleeper_matchup_points_snapshots (
    league_id text NOT NULL,
    week integer NOT NULL,
    roster_id integer NOT NULL,
    synced_at timestamp with time zone DEFAULT now() NOT NULL,
    points numeric,
    starters_points numeric[],
    players_points jsonb,
    starters text[],
    CONSTRAINT sleeper_matchup_points_snapshots_pkey PRIMARY KEY (league_id, week, roster_id, synced_at)
);

CREATE TABLE IF NOT EXISTS sleeper_player_crosswalk (
    sleeper_player_id text NOT NULL,
    nba_player_id integer,
    sleeper_full_name text,
    sleeper_team text,
    sleeper_position text,
    match_method text NOT NULL,
    sleeper_metadata jsonb,
    matched_at timestamp without time zone DEFAULT now() NOT NULL,
    CONSTRAINT sleeper_player_crosswalk_nba_player_id_key UNIQUE (nba_player_id),
    CONSTRAINT sleeper_player_crosswalk_pkey PRIMARY KEY (sleeper_player_id),
    CONSTRAINT sleeper_player_crosswalk_nba_player_id_fkey FOREIGN KEY (nba_player_id) REFERENCES nba_players(player_id)
);

CREATE TABLE IF NOT EXISTS sleeper_player_fantasy_positions (
    sleeper_player_id text NOT NULL,
    "position" text NOT NULL,
    CONSTRAINT sleeper_player_fantasy_positions_pkey PRIMARY KEY (sleeper_player_id, "position"),
    CONSTRAINT sleeper_player_fantasy_positions_sleeper_player_id_fkey FOREIGN KEY (sleeper_player_id) REFERENCES sleeper_player_crosswalk(sleeper_player_id) ON DELETE CASCADE
);

-- player_scores: each player's points per league, week and roster. Loaded once (8/24/2026) from the old postgres database;
-- static history, no current script refreshes it.
CREATE TABLE IF NOT EXISTS player_scores (
    league_id text NOT NULL REFERENCES sleeper_leagues(league_id),
    week integer NOT NULL,
    roster_id integer NOT NULL,
    sleeper_player_id text NOT NULL,
    points numeric NOT NULL,
    synced_at timestamp without time zone NOT NULL DEFAULT now(),
    PRIMARY KEY (league_id, week, roster_id, sleeper_player_id)
);
CREATE INDEX IF NOT EXISTS idx_player_scores_league_week ON player_scores (league_id, week);
