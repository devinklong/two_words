"""NBA ingestion: everything the morning run pulls from nba_api, in one file. Run from the project root:

    python scripts/ingest_nba.py players [ID ...] [--missing]   new players from the static list (offline); or these ids, or every
                                                         player in game_logs missing from nba_players, from the live endpoint
    python scripts/ingest_nba.py teams [--write]          each player's current team (dry run unless --write)
    python scripts/ingest_nba.py season [--write]         whole-season schedule incl. games not played yet
    python scripts/ingest_nba.py schedule [START [END]]   played games with results; default yesterday
    python scripts/ingest_nba.py games [START [END]]      box scores into game_logs, then weekly sync and gap reasons
    python scripts/ingest_nba.py gaps [START [END]]       injury reason for every missed game

Dates are YYYY-MM-DD. Re-running a date is safe: rows the NBA has since corrected are updated, and every change is
logged in game_log_changes. Rules kept here (docs/rules.md): minutes are rounded, not truncated; one failed game
rolls back alone; every API call retries; a failed day or team exits 1 so daily.py retries; failed games print
"N game(s) failed" and exit 0, which is how daily.py spots an unknown rookie and heals it.
"""
import argparse
import os
import re
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta

import pandas as pd
from psycopg2.extras import NamedTupleCursor, execute_values

from common import REAL_TEAM_IDS, get_connection, nba_season, season_id_for, with_retries

PAUSE = 0.6                  # seconds between nba_api calls
BOX_TIMEOUT = 60             # nba_api's default of 30 is too short for a box score

GAME_LOG_COLS = ["game_id", "player_id", "team_id", "opponent_team_id", "season_id", "game_date", "is_home", "wl", "minutes",
                 "fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "oreb", "dreb", "ast", "stl", "blk", "tov", "pf", "pts", "plus_minus"]
TEAM_BOX_COLS = [c for c in GAME_LOG_COLS if c not in ("player_id", "wl", "minutes")]
SCHEDULE_COLS = ["game_id", "season_id", "team_id", "opponent_team_id", "game_date", "is_home", "wl", "pts", "plus_minus"]
BOX_RENAME = {"personId": "player_id", "fieldGoalsMade": "fgm", "fieldGoalsAttempted": "fga", "threePointersMade": "fg3m",
              "threePointersAttempted": "fg3a", "freeThrowsMade": "ftm", "freeThrowsAttempted": "fta",
              "reboundsOffensive": "oreb", "reboundsDefensive": "dreb", "assists": "ast", "steals": "stl", "blocks": "blk",
              "turnovers": "tov", "foulsPersonal": "pf", "points": "pts", "plusMinusPoints": "plus_minus"}


# --- cleaning: nba_api frames into the table shapes ---
def parse_minutes(v):
    """'31:39' -> 32. Rounded to the nearest minute (30 s or more rounds up) to match the NBA's own season totals."""
    if v is None or v == "" or (isinstance(v, float) and pd.isna(v)):
        return None
    s = str(v)
    if ":" not in s:
        return int(round(float(s)))
    whole, seconds = s.split(":", 1)
    return int(float(whole)) + (1 if float(seconds) >= 30 else 0)


def _tag(df, game_id, game_date, season_id, home_id, visitor_id):
    """Add the columns a box score does not carry (opponent, home flag, game keys) and rename to table names."""
    df["team_id"] = df["teamId"]
    df["opponent_team_id"] = df["teamId"].map(lambda t: visitor_id if t == home_id else home_id)
    df["is_home"] = df["teamId"] == home_id
    df["game_id"], df["game_date"], df["season_id"] = game_id, game_date, season_id
    return df.rename(columns=BOX_RENAME)


def clean_boxscore(players, teams, game_id, game_date, season_id, home_id, visitor_id):
    """BoxScoreTraditionalV3 player frame (index 0) + team frame (index 2) -> game_logs rows. DNPs carry a comment and are dropped."""
    df = players[players["comment"].isna() | (players["comment"].str.strip() == "")].copy()
    pts = teams.set_index("teamId")["points"].to_dict()          # the team totals decide W/L, not summed player rows
    if len(pts) == 2:
        other = dict(zip(pts, reversed(list(pts))))
        df["wl"] = df["teamId"].map(lambda t: "W" if pts[t] > pts[other[t]] else "L")
    else:
        df["wl"] = None                                           # unexpected shape: leave blank rather than guess
    df = _tag(df, game_id, game_date, season_id, home_id, visitor_id)
    df["minutes"] = df["minutes"].map(parse_minutes)
    return df[GAME_LOG_COLS]


def clean_team_boxscore(teams, game_id, game_date, season_id, home_id, visitor_id):
    """The same team frame as raw counting stats for team_game_stats (percentages are derivable, so dropped)."""
    return _tag(teams.copy(), game_id, game_date, season_id, home_id, visitor_id)[TEAM_BOX_COLS]


# --- pulling from nba_api ---
def team_lookup():
    from nba_api.stats.static import teams
    return {t["abbreviation"]: t["id"] for t in teams.get_teams()}


def scoreboard_games(day):
    """Final games on a day (ISO date) -> [{game_id, home_team_id, visitor_team_id}].
    V3 has no home/away column, so it comes from the game-leaders frame (index 3), checked against gameCode."""
    from nba_api.stats.endpoints import scoreboardv3
    frames = scoreboardv3.ScoreboardV3(game_date=day).get_data_frames()
    header, leaders = frames[1], frames[3]
    final = header[header["gameStatusText"].str.startswith("Final")]["gameId"]       # startswith: overtime says 'Final/OT'
    games = []
    for gid in final:
        rows = leaders[leaders["gameId"] == gid]
        home, away = rows[rows["leaderType"] == "home"], rows[rows["leaderType"] == "away"]
        if home.empty or away.empty:
            print(f"WARNING: game {gid} has no home or away leader row, skipped")
            continue
        games.append({"game_id": gid, "home_team_id": home.iloc[0]["teamId"], "visitor_team_id": away.iloc[0]["teamId"]})
    return games


def fetch_schedule(team_id, season, lookup, date_from=None, date_to=None):
    """One team's played games (MM/DD/YYYY bounds optional) in team_schedule shape."""
    from nba_api.stats.endpoints import leaguegamefinder
    raw = leaguegamefinder.LeagueGameFinder(team_id_nullable=team_id, season_nullable=season, season_type_nullable="Regular Season",
                                            date_from_nullable=date_from, date_to_nullable=date_to).get_data_frames()[0]
    if raw.empty:
        return raw
    return pd.DataFrame({"game_id": raw["GAME_ID"], "season_id": raw["SEASON_ID"], "team_id": raw["TEAM_ID"],
                         "opponent_team_id": raw["MATCHUP"].str.split().str[-1].map(lookup), "game_date": raw["GAME_DATE"],
                         "is_home": ~raw["MATCHUP"].str.contains("@"), "wl": raw["WL"], "pts": raw["PTS"],
                         "plus_minus": raw["PLUS_MINUS"]})[SCHEDULE_COLS]


# --- writing: upserts that return rows new or changed ---
def upsert_game_logs(conn, df):
    """Insert new box-score rows and correct changed ones; each changed value goes to game_log_changes (old and new)."""
    if df.empty:
        return 0
    df = df.drop_duplicates(subset=["game_id", "player_id"], keep="last")
    values = [c for c in GAME_LOG_COLS if c not in ("game_id", "player_id")]
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS game_log_changes (changed_at timestamptz NOT NULL DEFAULT now(), game_id text NOT NULL,
                   player_id text NOT NULL, column_name text NOT NULL, old_value text, new_value text)""")
    cur.execute("CREATE TEMP TABLE _incoming (LIKE game_logs) ON COMMIT DROP")
    execute_values(cur, f"INSERT INTO _incoming ({', '.join(GAME_LOG_COLS)}) VALUES %s", list(df.itertuples(index=False, name=None)))
    pairs = ", ".join(f"('{c}', g.{c}::text, i.{c}::text)" for c in values)
    cur.execute(f"""INSERT INTO game_log_changes (game_id, player_id, column_name, old_value, new_value)
                    SELECT g.game_id::text, g.player_id::text, c.col, c.old_v, c.new_v
                    FROM game_logs g JOIN _incoming i USING (game_id, player_id)
                    CROSS JOIN LATERAL (VALUES {pairs}) AS c(col, old_v, new_v) WHERE c.old_v IS DISTINCT FROM c.new_v""")
    sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in values)
    old_row, new_row = (", ".join(f"{p}{c}" for c in values) for p in ("game_logs.", "EXCLUDED."))
    cur.execute(f"""INSERT INTO game_logs ({', '.join(GAME_LOG_COLS)}) SELECT {', '.join(GAME_LOG_COLS)} FROM _incoming
                    ON CONFLICT (game_id, player_id) DO UPDATE SET {sets} WHERE ({old_row}) IS DISTINCT FROM ({new_row})""")
    n = cur.rowcount
    conn.commit()
    cur.close()
    return n


def upsert_schedule(conn, df):
    """Insert new team-game rows and update changed ones. A blank incoming result never erases a saved one."""
    if df.empty:
        return 0
    df = df.drop_duplicates(subset=["game_id", "team_id"], keep="last")
    new = {c: (f"COALESCE(EXCLUDED.{c}, team_schedule.{c})" if c in ("wl", "pts", "plus_minus") else f"EXCLUDED.{c}")
           for c in ("opponent_team_id", "game_date", "is_home", "wl", "pts", "plus_minus")}
    cur = conn.cursor()
    execute_values(cur, f"""INSERT INTO team_schedule ({', '.join(SCHEDULE_COLS)}) VALUES %s
                    ON CONFLICT (game_id, team_id) DO UPDATE SET {', '.join(f'{c} = {v}' for c, v in new.items())}
                    WHERE ({', '.join(f'team_schedule.{c}' for c in new)}) IS DISTINCT FROM ({', '.join(new.values())})""",
                   list(df.itertuples(index=False, name=None)))
    n = cur.rowcount
    conn.commit()
    cur.close()
    return n


def sync_weekly_effective(conn):
    """Copy any game_logs row missing from game_fantasy_scores_weekly_effective (INSERT, then UPDATE of recent rows whose
    schedule counts changed). The .sql file holds the logic; only the part above its first divider is the sync."""
    path = os.path.join(os.path.dirname(__file__), "..", "schema", "tables", "sync_game_fantasy_scores_weekly_effective.sql")
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM game_fantasy_scores_weekly_effective")
    before = cur.fetchone()[0]
    cur.execute(open(path).read().split("-- =========================")[0])
    corrected = cur.rowcount
    conn.commit()
    cur.execute("SELECT COUNT(*) FROM game_fantasy_scores_weekly_effective")
    after = cur.fetchone()[0]
    cur.close()
    if corrected > 0:
        print(f"  Corrected {corrected} recent weekly-effective row(s) whose schedule-based numbers had changed.")
    return after - before


# --- gap reasons: why a player missed a game, from the NBA injury report ---
def annotate_gaps(conn, date_from=None, date_to=None, player_id=None):
    from nbainjuries import injury
    where = [f"g.{col} {op} %s" for col, op, v in (("game_date", ">=", date_from), ("game_date", "<=", date_to),
                                                      ("player_id", "=", player_id)) if v]
    params = [v for v in (date_from, date_to, player_id) if v]
    cur = conn.cursor(cursor_factory=NamedTupleCursor)       # rows read as g.player_id, g.last_name and so on
    cur.execute("""SELECT g.player_id, p.first_name, p.last_name, g.team_id, g.game_id, g.game_date
                   FROM team_schedule_gaps g JOIN nba_players p ON p.player_id = g.player_id"""
                + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY g.game_date", params)
    gaps = cur.fetchall()
    cur.close()
    if not gaps:
        print("No gaps to annotate.")
        return 0
    reports, rows, ambiguous = {}, [], []
    for g in gaps:
        key = str(g.game_date)[:10]
        if key not in reports:                                    # one report per date, fetched at 5:30 pm
            d = pd.Timestamp(key)
            try:
                reports[key] = injury.get_reportdata(datetime(d.year, d.month, d.day, 17, 30), return_df=True)
            except Exception as e:
                print(f"  Report unavailable for {key}: {e}")
                reports[key] = None
            time.sleep(0.5)
        rep = reports[key]
        status = reason = None
        if rep is not None and not rep.empty:
            name = rep["Player Name"]
            match = rep[name.str.contains(g.last_name, case=False, na=False, regex=False)
                        & name.str.contains(g.first_name, case=False, na=False, regex=False)]
            if len(match) > 1:                                    # still ambiguous: log it, never guess
                ambiguous.append((g.player_id, g.first_name, g.last_name, key, len(match)))
            elif len(match) == 1:
                status, reason = match["Current Status"].iloc[0], match["Reason"].iloc[0]
        rows.append((int(g.player_id), int(g.team_id), g.game_id, key, status, reason, status is not None))
    cur = conn.cursor()
    execute_values(cur, """INSERT INTO gap_reasons (player_id, team_id, game_id, game_date, status, reason, is_explained)
                           VALUES %s ON CONFLICT (player_id, game_id) DO NOTHING""", rows)
    conn.commit()
    cur.close()
    print(f"{sum(r[6] for r in rows)}/{len(rows)} gaps matched an injury report; the rest are coach's decisions or unmatched.")
    if ambiguous:
        os.makedirs("cleaning_logs", exist_ok=True)
        path = "cleaning_logs/ambiguous_gap_matches.csv"
        pd.DataFrame(ambiguous, columns=["player_id", "first_name", "last_name", "game_date", "num_matches"]).to_csv(
            path, mode="a", header=not os.path.exists(path), index=False)
        print(f"{len(ambiguous)} ambiguous match(es) appended to {path} for review.")
    return len(rows)


# --- daily commands: one function per day, a runner that keeps going past a failed day ---
def games_for_day(day):
    from nba_api.stats.endpoints import boxscoretraditionalv3
    games = with_retries(lambda: scoreboard_games(day.isoformat()), "scoreboard")
    print(f"{len(games)} completed game(s) on {day}.")
    conn, new, failed = get_connection(), 0, []
    for i, g in enumerate(games, 1):
        try:
            frames = with_retries(lambda: boxscoretraditionalv3.BoxScoreTraditionalV3(
                game_id=g["game_id"], timeout=BOX_TIMEOUT).get_data_frames(), f"box score {g['game_id']}")
            rows = clean_boxscore(frames[0], frames[2], g["game_id"], day.isoformat(), season_id_for(day),
                                  g["home_team_id"], g["visitor_team_id"])
            n = upsert_game_logs(conn, rows)
            new += n
            print(f"[{i}/{len(games)}] {g['game_id']}: {n} row(s) new or corrected")
        except Exception as e:
            print(f"[{i}/{len(games)}] {g['game_id']}: FAILED, {e}")
            failed.append((g["game_id"], str(e)))
            conn.rollback()                # without this one bad insert aborts every later game in the transaction
        time.sleep(PAUSE)
    annotate_gaps(conn, day.isoformat(), day.isoformat())      # both bounds: exactly this day, not the rest of the season
    conn.close()
    if failed:                         # daily.py reads these lines to heal an unknown rookie, so the wording is fixed
        print(f"{len(failed)} game(s) failed:")
        print("\n".join(f"  - {gid}: {err}" for gid, err in failed))
    return new


def schedule_for_day(day):
    lookup = team_lookup()
    from nba_api.stats.static import teams
    conn, new, failed = get_connection(), 0, []
    stamp = day.strftime("%m/%d/%Y")                           # nba_api's date format
    for i, t in enumerate(teams.get_teams(), 1):
        try:
            df = with_retries(lambda: fetch_schedule(t["id"], nba_season(day), lookup, stamp, stamp), t["full_name"])
            n = upsert_schedule(conn, df)
            new += n
            if n:
                print(f"[{i}/30] {t['full_name']}: {n} row(s) new or updated")
        except Exception as e:
            print(f"[{i}/30] {t['full_name']}: FAILED, {e}")
            failed.append(t["full_name"])
            conn.rollback()
        time.sleep(PAUSE)
    conn.close()
    if failed:
        raise RuntimeError(f"{len(failed)} team(s) failed: {', '.join(failed)}")
    return new


def run_days(fn, args):
    """Run fn(day) for START..END (default yesterday), keep going past a failed day, exit 1 at the end if any failed."""
    start = date.fromisoformat(args[0]) if args else date.today() - timedelta(days=1)
    end = date.fromisoformat(args[1]) if len(args) > 1 else start
    if start > end:
        sys.exit(f"start {start} is after end {end}")
    total, bad = 0, []
    for n in range((end - start).days + 1):
        day = start + timedelta(days=n)
        print(f"\n=== {day} ===")
        try:
            total += fn(day)
        except Exception as e:
            print(f"DAY FAILED {day}: {type(e).__name__}: {e}")
            bad.append(str(day))
    print(f"\nDone: {total} row(s) new or changed over {(end - start).days + 1} day(s).")
    return bad


def cmd_games(args):
    bad = run_days(games_for_day, args.dates)
    conn = get_connection()
    print(f"Weekly-effective sync (catches up any missing row, not just this range): {sync_weekly_effective(conn)} new row(s).")
    conn.close()
    if bad:
        sys.exit(f"{len(bad)} day(s) could not be loaded: {', '.join(bad)}")


def cmd_schedule(args):
    bad = run_days(schedule_for_day, args.dates)
    if bad:
        sys.exit(f"{len(bad)} day(s) had failed teams: {', '.join(bad)}")


def cmd_gaps(args):
    conn = get_connection()
    annotate_gaps(conn, *(args.dates + [None, None])[:2])
    conn.close()


# --- players and current teams ---
def add_players(conn, ids):
    """Insert these NBA player ids from the live endpoint: rookies newer than nba_api's bundled static list."""
    from nba_api.stats.endpoints import commonplayerinfo
    cur = conn.cursor()
    for pid in ids:
        r = with_retries(lambda: commonplayerinfo.CommonPlayerInfo(player_id=pid, timeout=60).get_data_frames()[0], f"player {pid}")
        if r.empty:
            sys.exit(f"commonplayerinfo returned nothing for {pid}")
        r = r.iloc[0]
        cur.execute("INSERT INTO nba_players (player_id, full_name, first_name, last_name, is_active) VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT (player_id) DO NOTHING", (int(pid), r["DISPLAY_FIRST_LAST"], r["FIRST_NAME"], r["LAST_NAME"],
                                                            str(r["ROSTERSTATUS"]) in ("Active", "1")))
        print(f"Added {pid}: {r['DISPLAY_FIRST_LAST']}")
    conn.commit()
    cur.close()


def cmd_players(args):
    conn = get_connection()
    ids = list(args.ids)
    if args.missing:                                 # in game_logs but not in nba_players: a first game that failed the foreign key
        cur = conn.cursor()
        cur.execute("""SELECT DISTINCT gl.player_id FROM game_logs gl
                       LEFT JOIN nba_players p ON p.player_id = gl.player_id WHERE p.player_id IS NULL""")
        ids += [r[0] for r in cur.fetchall()]
        cur.close()
        print(f"{len(ids)} player(s) in game_logs missing from nba_players." if ids else "No missing players.")
    if ids:
        add_players(conn, ids)
        if args.missing:                             # their games may have been skipped while they were unknown
            print(f"Weekly-effective sync: {sync_weekly_effective(conn)} new row(s).")
    elif not args.missing:
        from nba_api.stats.static import players
        rows = [(p["id"], p["full_name"], p["first_name"], p["last_name"], p["is_active"]) for p in players.get_players()]
        cur = conn.cursor()
        execute_values(cur, "INSERT INTO nba_players (player_id, full_name, first_name, last_name, is_active) VALUES %s "
                            "ON CONFLICT (player_id) DO NOTHING", rows)
        print(f"{len(rows)} players in the static list; {cur.rowcount} new.")
        conn.commit()
    conn.close()


def cmd_teams(args):
    from nba_api.stats.endpoints import commonallplayers
    season = nba_season(date.today())
    df = with_retries(lambda: commonallplayers.CommonAllPlayers(is_only_current_season=1, league_id="00", season=season,
                                                                timeout=60).get_data_frames()[0], "current teams")
    rows = [(int(r.PERSON_ID), int(r.TEAM_ID or 0), int(r.ROSTERSTATUS or 0)) for r in df.itertuples()]
    on_team = [r for r in rows if r[1] in REAL_TEAM_IDS]
    print(f"{len(rows)} players for {season}; {len(on_team)} on an NBA team.")
    problems = ([f"only {len(on_team)} players with a team (expected 400+)"] if len(on_team) < 400 else []) \
        + ([f"{len({r[1] for r in on_team})} teams (expected 30)"] if len({r[1] for r in on_team}) != 30 else [])
    if problems and not args.force:
        sys.exit("SANITY GATE FAILED, nothing written: " + "; ".join(problems))
    if not args.write:
        return print("Dry run. Re-run with --write.")
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM nba_player_current_team")         # a snapshot: a player who left the list keeps no stale team
    execute_values(cur, "INSERT INTO nba_player_current_team (player_id, team_id, roster_status) VALUES %s", rows)
    conn.commit()
    print(f"nba_player_current_team now has {len(rows)} rows.")
    conn.close()


# --- full season schedule, including games not played yet ---
def find_col(cols, *patterns):
    return next((c for p in patterns for c in cols if re.fullmatch(p, c, re.IGNORECASE)), None)


def season_rows(df, season_id):
    """ScheduleLeagueV2 -> [(game_id, season_id, team_id, opponent_id, date, is_home)], two rows per game. Regular season only
    (gameId starts 002); games with a team that is not one of the 30 franchises (NBA Cup TBD) are skipped for a later run."""
    cols = list(df.columns)
    gid, day = find_col(cols, "gameId"), find_col(cols, "gameDateEst", "gameDate")
    home, away = find_col(cols, r"home.*team.*id"), find_col(cols, r"away.*team.*id")
    if None in (gid, day, home, away):
        sys.exit(f"schedule feed changed shape, no column found for one of gameId/date/home/away. Columns: {cols}")
    reg = df[df[gid].astype(str).str.startswith("002")].copy()
    reg["d"] = pd.to_datetime(reg[day], errors="coerce").dt.date
    rows, skipped = [], 0
    for g, d, h, a in zip(reg[gid].astype(str), reg["d"], reg[home].astype(int), reg[away].astype(int)):
        if h in REAL_TEAM_IDS and a in REAL_TEAM_IDS:
            rows += [(g, season_id, h, a, d, True), (g, season_id, a, h, d, False)]
        else:
            skipped += 1
    problems = [f"{int(reg['d'].isna().sum())} games with an unparseable date"] if reg["d"].isna().any() else []
    return rows, problems, skipped


def cmd_season(args):
    from nba_api.stats.endpoints import scheduleleaguev2
    sid = "2" + args.season[:4]
    frames = with_retries(lambda: scheduleleaguev2.ScheduleLeagueV2(season=args.season, timeout=60).get_data_frames(), "season schedule")
    df = next((f for f in frames if "gameId" in f.columns), None)
    if df is None:
        sys.exit("no frame with a gameId column in the schedule feed")
    rows, problems, skipped = season_rows(df, sid)
    per_team = Counter(r[2] for r in rows)
    counts = set(per_team.values())
    if len(per_team) != 30:
        problems.append(f"{len(per_team)} teams (expected 30)")
    # While the NBA publishes the Cup knockouts, teams legitimately differ by a game or two (22 teams at 82, 8 at 81 on 11/28/26);
    # a truncated feed shows up as a team below 78 or a spread wider than that.
    if counts and (min(counts) < 78 or max(counts) > 82 or max(counts) - min(counts) > 2):
        problems.append(f"games per team out of range: {dict(sorted(Counter(per_team.values()).items()))} (expected 78 to 82, within 2 of each other)")
    print(f"{len(rows) // 2} games with known teams for {args.season}; {skipped} placeholder game(s) skipped "
          f"(NBA Cup knockouts, filled in after group play, so re-run daily).")
    if problems and not args.force:
        sys.exit("SANITY GATE FAILED, nothing written: " + "; ".join(problems))
    if not args.write:
        return print("Dry run. Re-run with --write.")
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT team_id FROM teams")
    unknown = {r[2] for r in rows} - {r[0] for r in cur.fetchall()}
    if unknown:
        sys.exit(f"team ids not in the teams table, nothing written: {sorted(unknown)}")
    cur.execute("SELECT COUNT(*) FROM team_schedule WHERE season_id = %s", (sid,))
    before = cur.fetchone()[0]
    execute_values(cur, """INSERT INTO team_schedule (game_id, season_id, team_id, opponent_team_id, game_date, is_home) VALUES %s
                           ON CONFLICT (game_id, team_id) DO UPDATE SET game_date = EXCLUDED.game_date,
                           opponent_team_id = EXCLUDED.opponent_team_id, is_home = EXCLUDED.is_home
                           WHERE team_schedule.wl IS NULL""", rows)      # moves an unplayed game, never touches a recorded result
    conn.commit()
    cur.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE wl IS NULL) FROM team_schedule WHERE season_id = %s", (sid,))
    after, unplayed = cur.fetchone()
    print(f"team_schedule {sid}: {before} -> {after} rows ({after - before} new); {unplayed} unplayed, {after - unplayed} with results.")
    conn.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("players")
    p.add_argument("ids", nargs="*", type=int, help="NBA player ids to add live; none = load the static list")
    p.add_argument("--missing", action="store_true", help="add every player found in game_logs but not in nba_players")
    p.set_defaults(fn=cmd_players)
    p = sub.add_parser("teams")
    p.add_argument("--write", action="store_true")
    p.add_argument("--force", action="store_true", help="write even if the sanity gate fails")
    p.set_defaults(fn=cmd_teams)
    p = sub.add_parser("season")
    p.add_argument("--season", default=nba_season(date.today()), help="nba_api season string, e.g. 2026-27")
    p.add_argument("--write", action="store_true")
    p.add_argument("--force", action="store_true", help="write even if the sanity gate fails")
    p.set_defaults(fn=cmd_season)
    for name, fn in (("schedule", cmd_schedule), ("games", cmd_games), ("gaps", cmd_gaps)):
        p = sub.add_parser(name)
        p.add_argument("dates", nargs="*", help="START [END], YYYY-MM-DD")
        p.set_defaults(fn=fn)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
