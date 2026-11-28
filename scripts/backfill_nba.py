"""NBA backfills and repairs: everything that fills in or corrects history rather than loading yesterday. Run from the project root:

    python scripts/backfill_nba.py season 2025-26               every rostered player's box scores for a whole season
    python scripts/backfill_nba.py player "Alex Caruso" 2022-23 one player's season, after an isolated timeout
    python scripts/backfill_nba.py team-stats [--season-id S]   team box scores into team_game_stats
    python scripts/backfill_nba.py fouls [--season-id S]        technical and flagrant fouls from play-by-play (daily.py calls it)
    python scripts/backfill_nba.py minutes [--season-id S] [--since DATE] [--dry-run]   re-round minutes saved truncated
    python scripts/backfill_nba.py absences [--season-id S] [--dry-run]                 rebuild player_absences from the logs
    python scripts/backfill_nba.py bio [--season-id S] [--dry-run]                      age, height, weight, draft slot per season (nba_player_season_bio)
    python scripts/backfill_nba.py season-minutes [--from-season S] [--to-season S] [--dry-run]   season totals and estimated fantasy points since 2013-14
    python scripts/backfill_nba.py draft-history [--from-year Y] [--to-year Y] [--dry-run]        every NBA draft pick since 2014 (nba_draft_history)

Every command is safe to re-run: inserts skip what exists, and fouls and team-stats only visit games not yet done.
Technical and flagrant fouls are scored -2 each (docs/rules.md); a coach's technical has no player id and is skipped, never an error.
"""
import argparse
import re
import sys
import time
import unicodedata

import pandas as pd
from psycopg2.extras import execute_values

from common import get_connection, with_retries
from ingest_nba import (BOX_TIMEOUT, GAME_LOG_COLS, PAUSE, annotate_gaps, clean_team_boxscore, parse_minutes, scoreboard_games,
                        sync_weekly_effective, team_lookup, upsert_game_logs)

PLAYER_LOG_RENAME = {"SEASON_ID": "season_id", "Player_ID": "player_id", "Game_ID": "game_id", "GAME_DATE": "game_date", "WL": "wl",
                     "MIN": "minutes", "FGM": "fgm", "FGA": "fga", "FG3M": "fg3m", "FG3A": "fg3a", "FTM": "ftm", "FTA": "fta",
                     "OREB": "oreb", "DREB": "dreb", "AST": "ast", "STL": "stl", "BLK": "blk", "TOV": "tov", "PF": "pf",
                     "PTS": "pts", "PLUS_MINUS": "plus_minus"}


# --- box scores for a season or one player, from PlayerGameLog ---
def player_season(player_id, season, lookup):
    """One player's season in game_logs shape. MATCHUP reads 'DEN @ PHX' (away) or 'DEN vs. PHX' (home)."""
    from nba_api.stats.endpoints import playergamelog
    raw = with_retries(lambda: playergamelog.PlayerGameLog(player_id=player_id, season=season).get_data_frames()[0], f"player {player_id}")
    if raw.empty:
        return raw
    df = raw.rename(columns=PLAYER_LOG_RENAME)
    df["team_id"] = raw["MATCHUP"].str.split().str[0].map(lookup)
    df["opponent_team_id"] = raw["MATCHUP"].str.split().str[-1].map(lookup)
    df["is_home"] = ~raw["MATCHUP"].str.contains("@")
    return df[GAME_LOG_COLS]


def season_roster(season):
    """{player_id: name} from every team's roster that season (CommonTeamRoster, not today's roster, which is wrong for a past year)."""
    from nba_api.stats.endpoints import commonteamroster
    from nba_api.stats.static import teams
    seen = {}
    for i, t in enumerate(teams.get_teams(), 1):
        try:
            df = with_retries(lambda: commonteamroster.CommonTeamRoster(team_id=t["id"], season=season).get_data_frames()[0], t["full_name"])
            seen.update(zip(df["PLAYER_ID"], df["PLAYER"]))        # a mid-season trade appears on two rosters; the dict dedupes
        except Exception as e:
            print(f"  roster [{i}/30] {t['full_name']}: FAILED, {e}")
        time.sleep(PAUSE)
    return seen


def cmd_season(args):
    lookup, roster = team_lookup(), season_roster(args.season)
    print(f"{len(roster)} players rostered in {args.season}.")
    conn, new, failed = get_connection(), 0, []
    for i, (pid, name) in enumerate(roster.items(), 1):
        try:
            n = upsert_game_logs(conn, player_season(int(pid), args.season, lookup))
            new += n
            print(f"[{i}/{len(roster)}] {name}: {n} rows")
        except Exception as e:
            print(f"[{i}/{len(roster)}] {name}: FAILED, {e}")
            failed.append(name)
            conn.rollback()
        time.sleep(PAUSE)
    conn.close()
    print(f"\nDone: {new} row(s) new or corrected." + (f" {len(failed)} player(s) failed, re-run to retry: {', '.join(failed)}" if failed else ""))


def cmd_player(args):
    from nba_api.stats.static import players
    found = players.find_players_by_full_name(args.name)
    if not found:                      # the static list lags on very recent players: fall back to the live current-season list
        from nba_api.stats.endpoints import commonallplayers
        df = commonallplayers.CommonAllPlayers(is_only_current_season=1).get_data_frames()[0]
        df = df[df["DISPLAY_FIRST_LAST"].str.lower() == args.name.lower()]
        found = [{"full_name": r["DISPLAY_FIRST_LAST"], "id": r["PERSON_ID"]} for _, r in df.iterrows()]
    if len(found) != 1:
        sys.exit(f"{len(found)} players match '{args.name}': " + "; ".join(f"{m['full_name']} ({m['id']})" for m in found))
    conn = get_connection()
    n = upsert_game_logs(conn, player_season(int(found[0]["id"]), args.season, team_lookup()))
    print(f"{found[0]['full_name']} {args.season}: {n} row(s) new or corrected.")
    year = int(args.season[:4])
    annotate_gaps(conn, f"{year}-10-01", f"{year + 1}-09-30", int(found[0]["id"]))      # only this player's gaps in that season
    print(f"Weekly-effective sync: {sync_weekly_effective(conn)} new row(s).")
    conn.close()


# --- team box scores, one scoreboard call per date and one box score per game ---
def cmd_team_stats(args):
    from nba_api.stats.endpoints import boxscoretraditionalv3
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""SELECT DISTINCT gl.game_date, gl.season_id FROM game_logs gl
                   WHERE NOT EXISTS (SELECT 1 FROM team_game_stats t WHERE t.game_id = gl.game_id)
                     AND (%s::text IS NULL OR gl.season_id = %s) ORDER BY gl.game_date""", (args.season_id, args.season_id))
    dates = cur.fetchall()                                       # a date half done is picked up again: any missing game qualifies it
    print(f"{len(dates)} date(s) need team stats.")
    new, failed = 0, []
    for i, (day, season_id) in enumerate(dates, 1):
        try:
            games = with_retries(lambda: scoreboard_games(day.isoformat()), f"scoreboard {day}")
        except Exception as e:
            failed.append((str(day), f"scoreboard: {e}"))
            continue
        for g in games:
            try:
                frames = with_retries(lambda: boxscoretraditionalv3.BoxScoreTraditionalV3(
                    game_id=g["game_id"], timeout=BOX_TIMEOUT).get_data_frames(), f"box score {g['game_id']}")
                rows = clean_team_boxscore(frames[2], g["game_id"], day.isoformat(), season_id, g["home_team_id"], g["visitor_team_id"])
                execute_values(cur, f"INSERT INTO team_game_stats ({', '.join(rows.columns)}) VALUES %s ON CONFLICT (game_id, team_id) DO NOTHING",
                               list(rows.itertuples(index=False, name=None)))
                new += cur.rowcount
                conn.commit()
            except Exception as e:
                failed.append((g["game_id"], str(e)))
                conn.rollback()
            time.sleep(PAUSE)
        print(f"[{i}/{len(dates)}] {day}: {len(games)} game(s)")
    conn.close()
    print(f"\nDone: {new} row(s) inserted.")
    if failed:
        print(f"{len(failed)} failure(s), re-run to retry:\n" + "\n".join(f"  {r}: {e}" for r, e in failed))


# --- technical and flagrant fouls: only play-by-play tells them from ordinary personal fouls ---
TECHNICAL = {"Technical", "Hanging Technical"}                  # each -2; every label was checked against real Sleeper scores
FLAGRANT = {"Flagrant Type 1", "Flagrant Type 2"}               # each -2
# No penalty, left out on purpose: Defense 3 Second, Delay Technical, Too Many Players Technical (team-level), Double Personal, Flopping.
DOUBLE = re.compile(r"Double Technical\s*-\s*(.+?),\s*(.+?)\s*\(")   # the row's personId is the first player; the second is only in the text
INITIAL = re.compile(r"^([A-Z])\.\s*(.+)$")                      # 'K. Johnson': the NBA's way to tell two same-surname players apart
SUFFIX = re.compile(r"\s+(jr\.?|sr\.?|ii|iii|iv)$", re.IGNORECASE)    # the play text says 'Portis Jr.', nba_players says 'Bobby Portis'


def fold(text):
    """Schröder -> Schroder, Jokić -> Jokic, so a name in the play text matches the name in nba_players."""
    return "".join(c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c))


def second_player(valid, guess):
    """The other player in a Double Technical, matched by surname among players who logged THIS game only. None if 0 or 2+ match."""
    initial, last = None, guess
    if m := INITIAL.match(guess):
        initial, last = m.groups()
    last = SUFFIX.sub("", last)
    found = [(pid, name) for pid, name in valid.items() if fold(last).lower() in name.lower()]
    if initial and len(found) > 1:
        found = [(pid, name) for pid, name in found if name.strip()[0].upper() == initial.upper()]
    return found[0][0] if len(found) == 1 else None


def count_game(game_id, valid):
    """{player_id: {technical, flagrant}} for one game. A personId not in valid is a coach or official and is skipped."""
    from nba_api.stats.endpoints import playbyplayv3
    df = with_retries(lambda: playbyplayv3.PlayByPlayV3(game_id=game_id).get_data_frames()[0], f"play-by-play {game_id}")
    counts = {}

    def bump(pid, kind):
        if pid in valid:
            counts.setdefault(pid, {"technical": 0, "flagrant": 0})[kind] += 1

    for _, row in df[df["actionType"].str.contains("foul", case=False, na=False)].iterrows():
        kind = row["subType"]
        if kind in TECHNICAL:
            bump(row["personId"], "technical")
        elif kind in FLAGRANT:
            bump(row["personId"], "flagrant")
        elif kind == "Double Technical":
            bump(row["personId"], "technical")
            m = DOUBLE.search(row["description"] or "")
            second = second_player(valid, m.group(2).strip()) if m else None
            if second is not None:
                bump(second, "technical")
            elif m:
                print(f"  WARNING: second player '{m.group(2).strip()}' in a Double Technical not resolved, game {game_id}; skipped, not guessed")
    return counts


def cmd_fouls(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""SELECT DISTINCT gl.game_id FROM game_logs gl
                   WHERE NOT EXISTS (SELECT 1 FROM technical_flagrant_scan_log s WHERE s.game_id = gl.game_id)
                     AND (%s::text IS NULL OR gl.season_id = %s)""", (args.season_id, args.season_id))
    games = [r[0] for r in cur.fetchall()]
    print(f"{len(games)} game(s) to scan.")
    cur.execute("SELECT to_regclass('sleeper_foul_overrides')")
    has_overrides = cur.fetchone()[0] is not None    # the Sleeper compare creates this table; before that there is nothing to keep fresh
    tech = flag = 0
    failed = []
    for i, gid in enumerate(games, 1):
        try:
            cur.execute("SELECT gl.player_id, p.full_name FROM game_logs gl JOIN nba_players p USING (player_id) WHERE gl.game_id = %s", (gid,))
            counts = count_game(gid, {pid: fold(name) for pid, name in cur.fetchall()})
            for pid, c in counts.items():
                cur.execute("""INSERT INTO player_technical_flagrant_fouls (player_id, game_id, technical_fouls, flagrant_fouls)
                               VALUES (%s, %s, %s, %s) ON CONFLICT (player_id, game_id) DO UPDATE SET
                               technical_fouls = EXCLUDED.technical_fouls, flagrant_fouls = EXCLUDED.flagrant_fouls""",
                            (int(pid), gid, c["technical"], c["flagrant"]))
                tech, flag = tech + c["technical"], flag + c["flagrant"]
                if has_overrides:    # a rescan changes what the NBA says; the override must remember the new count or verify.py fouls will judge by the old one
                    cur.execute("UPDATE sleeper_foul_overrides SET nba_technical = %s, nba_flagrant = %s WHERE player_id = %s AND game_id = %s",
                                (c["technical"], c["flagrant"], int(pid), gid))
            cur.execute("INSERT INTO technical_flagrant_scan_log (game_id) VALUES (%s) ON CONFLICT (game_id) DO NOTHING", (gid,))
            conn.commit()                  # the scan log moves only with the counts, so a failed game is simply tried again next run
        except Exception as e:
            failed.append((gid, str(e)))
            conn.rollback()
        if i % 25 == 0:
            print(f"  [{i}/{len(games)}] scanned")
        time.sleep(PAUSE)
    conn.close()
    print(f"\nDone: {len(games) - len(failed)}/{len(games)} games scanned; {tech} technical and {flag} flagrant foul(s) recorded.")
    for gid, err in failed:
        print(f"  failed {gid}: {err}")


# --- minutes: games saved before 11/9/26 had their seconds dropped instead of rounded ---
def cmd_minutes(args):
    from nba_api.stats.endpoints import boxscoretraditionalv3
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""SELECT game_id FROM game_logs WHERE season_id = %s AND game_id LIKE '002%%'
                   AND (%s::date IS NULL OR game_date >= %s::date) GROUP BY 1 ORDER BY min(game_date), 1""",
                (args.season_id, args.since, args.since))
    games = [r[0] for r in cur.fetchall()]                       # '002' = regular season: the preseason is never touched
    cur.execute("SELECT game_id, player_id, minutes FROM game_logs WHERE season_id = %s AND game_id LIKE '002%%'", (args.season_id,))
    stored = {}
    for gid, pid, m in cur.fetchall():
        stored.setdefault(gid, {})[pid] = m
    changes, failed, before, after = [], [], 0, 0
    for i, gid in enumerate(games, 1):
        try:
            df = with_retries(lambda: boxscoretraditionalv3.BoxScoreTraditionalV3(game_id=gid, timeout=BOX_TIMEOUT).get_data_frames()[0], gid)
        except Exception as e:
            failed.append(f"{gid}: {e}")
            continue
        real = {int(p): parse_minutes(m) for p, m in zip(df["personId"], df["minutes"]) if parse_minutes(m) is not None}
        for pid, old in stored[gid].items():
            new = real.get(pid)
            before += old or 0
            after += new if new is not None else (old or 0)
            if new is not None and new != old:
                changes.append((new, gid, pid))
        if i % 25 == 0:
            print(f"  {i}/{len(games)} games read")
        time.sleep(PAUSE)
    print(f"season {args.season_id}: {len(games)} games read, {len(changes)} row(s) need a different minutes value; "
          f"total minutes {before:,} stored -> {after:,} rounded.")
    if failed:
        print(f"{len(failed)} game(s) unreadable and left alone (run again): " + "; ".join(failed[:3]))
    if args.dry_run:
        print("Dry run, nothing written.")
    elif changes:
        cur.executemany("UPDATE game_logs SET minutes = %s WHERE game_id = %s AND player_id = %s", changes)
        print(f"Updated {len(changes)} row(s) in game_logs; only the minutes column is touched.")
        cur.execute("""SELECT 1 FROM information_schema.columns
                       WHERE table_name = 'game_fantasy_scores_weekly_effective' AND column_name = 'minutes'""")
        if cur.fetchone():                 # the stored fantasy table keeps its own copy of minutes in some builds
            cur.execute("""UPDATE game_fantasy_scores_weekly_effective e SET minutes = g.minutes FROM game_logs g
                           WHERE g.game_id = e.game_id AND g.player_id = e.player_id AND g.season_id = %s
                             AND e.minutes IS DISTINCT FROM g.minutes""", (args.season_id,))
            print(f"Updated {cur.rowcount} row(s) in game_fantasy_scores_weekly_effective (its own copy of minutes).")
        conn.commit()
    conn.close()


# --- absences: every team game a player missed, from the logs and the schedule ---
ABSENCE_DDL = [
    """CREATE TABLE IF NOT EXISTS player_absences (
        player_id integer NOT NULL, season_id text NOT NULL, team_id integer NOT NULL, game_id text NOT NULL,
        game_date date NOT NULL, team_game_no integer NOT NULL, kind text NOT NULL, PRIMARY KEY (player_id, game_id))""",
    "CREATE INDEX IF NOT EXISTS player_absences_season ON player_absences (season_id, player_id)",
    """CREATE OR REPLACE VIEW player_absence_runs AS
       WITH x AS (SELECT *, team_game_no - row_number() OVER (PARTITION BY player_id, season_id, team_id ORDER BY team_game_no) AS grp
                  FROM player_absences)
       SELECT player_id, season_id, team_id, min(game_date) AS first_missed, max(game_date) AS last_missed, count(*) AS games,
              bool_or(kind = 'after_last_game') AS open_ended
       FROM x GROUP BY player_id, season_id, team_id, grp""",
    """CREATE OR REPLACE VIEW player_season_availability AS
       SELECT l.player_id, l.season_id, l.team_id, l.games_played, COALESCE(a.missed, 0) AS missed, COALESCE(a.dnp, 0) AS dnp,
              COALESCE(a.trailing, 0) AS trailing, COALESCE(r.longest_run, 0) AS longest_run, l.avg_minutes,
              (l.avg_minutes >= 18 AND l.games_played >= 10) AS is_rotation
       FROM (SELECT player_id, season_id, team_id, count(*) AS games_played, round(avg(minutes), 1) AS avg_minutes
             FROM game_logs WHERE minutes > 0 GROUP BY 1,2,3) l
       LEFT JOIN (SELECT player_id, season_id, team_id, count(*) FILTER (WHERE kind = 'missed') AS missed,
                         count(*) FILTER (WHERE kind = 'dnp') AS dnp, count(*) FILTER (WHERE kind = 'after_last_game') AS trailing
                  FROM player_absences GROUP BY 1,2,3) a USING (player_id, season_id, team_id)
       LEFT JOIN (SELECT player_id, season_id, team_id, max(games) AS longest_run FROM player_absence_runs GROUP BY 1,2,3) r
              USING (player_id, season_id, team_id)""",
]
# kind: 'missed' = no log between his first and last game with that team; 'dnp' = a log with 0 or NULL minutes; 'after_last_game' = team games
# after his last game, only for his last team of the season (season-ending injury, release, or a current absence: the logs cannot tell them apart).
# Games before his first game with a team are never counted. A missed game is injury, rest or a coach's decision; filter on is_rotation.
ABSENCE_BUILD = """
WITH sched AS (SELECT game_id, team_id, game_date, row_number() OVER (PARTITION BY team_id ORDER BY game_date, game_id) AS team_game_no
               FROM team_schedule WHERE season_id = %(s)s AND wl IS NOT NULL),
span AS (SELECT player_id, team_id, min(game_date) AS first_d, max(game_date) AS last_d FROM game_logs WHERE season_id = %(s)s GROUP BY 1, 2),
last_team AS (SELECT DISTINCT ON (player_id) player_id, team_id FROM span ORDER BY player_id, last_d DESC)
INSERT INTO player_absences (player_id, season_id, team_id, game_id, game_date, team_game_no, kind)
SELECT sp.player_id, %(s)s, sp.team_id, s.game_id, s.game_date, s.team_game_no,
       CASE WHEN g.player_id IS NOT NULL THEN 'dnp' WHEN s.game_date > sp.last_d THEN 'after_last_game' ELSE 'missed' END
FROM span sp
JOIN sched s ON s.team_id = sp.team_id AND s.game_date >= sp.first_d
LEFT JOIN game_logs g ON g.game_id = s.game_id AND g.player_id = sp.player_id
LEFT JOIN last_team lt ON lt.player_id = sp.player_id AND lt.team_id = sp.team_id
WHERE (g.player_id IS NULL OR COALESCE(g.minutes, 0) = 0) AND (s.game_date <= sp.last_d OR lt.team_id IS NOT NULL)
ON CONFLICT DO NOTHING"""


def cmd_absences(args):
    conn = get_connection()
    cur = conn.cursor()
    for ddl in ABSENCE_DDL:
        cur.execute(ddl)
    cur.execute("SELECT DISTINCT season_id FROM game_logs WHERE season_id IS NOT NULL ORDER BY 1")
    for (season,) in [r for r in cur.fetchall() if not args.season_id or r[0] == args.season_id]:
        cur.execute("DELETE FROM player_absences WHERE season_id = %s", (season,))         # each season is rebuilt from scratch
        cur.execute(ABSENCE_BUILD, {"s": season})
        cur.execute("SELECT kind, count(*), count(DISTINCT player_id) FROM player_absences WHERE season_id = %s GROUP BY 1 ORDER BY 1", (season,))
        print(f"season {season}: " + (", ".join(f"{k}: {n} games ({p} players)" for k, n, p in cur.fetchall()) or "no absences"))
    if args.dry_run:
        conn.rollback()
        print("(dry run, rolled back)")
    else:
        conn.commit()
    conn.close()


# --- the distilled history tables behind the age and pick-value work (analysis.py reads them) ---
# One NBA request per season (or per draft class), upserted, safe to re-run. Nothing in the lock pipeline reads these tables.

BIO_DDL = """CREATE TABLE IF NOT EXISTS nba_player_season_bio (
    player_id      integer NOT NULL,
    season_id      text    NOT NULL,
    player_name    text,
    age            numeric,
    height_inches  numeric,
    weight_lbs     numeric,
    draft_year     integer,
    draft_round    integer,
    draft_number   integer,
    country        text,
    college        text,
    loaded_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (player_id, season_id))"""


def season_label(season_id):
    """'22024' -> '2024-25'"""
    start = int(str(season_id)[1:])
    return f"{start}-{str(start + 1)[-2:]}"


def num(v):
    """A number, or None for blanks and words like 'Undrafted'."""
    try:
        if v is None or v != v:   # None or NaN
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def fetch_bio(season_id, tries=3):
    from nba_api.stats.endpoints import leaguedashplayerbiostats
    last = None
    for attempt in range(tries):
        try:
            df = leaguedashplayerbiostats.LeagueDashPlayerBioStats(
                season=season_label(season_id), season_type_all_star="Regular Season", per_mode_simple="Totals", timeout=60
            ).get_data_frames()[0]
            return df
        except Exception as e:   # the NBA's stats site drops requests now and then
            last = e
            time.sleep(3 * (attempt + 1))
    raise SystemExit(f"season {season_id}: the NBA request failed {tries} times ({last})")


def cmd_bio(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT season_id, count(DISTINCT player_id) FROM game_logs WHERE season_id LIKE '2%%' GROUP BY 1 ORDER BY 1")
    in_logs = dict(cur.fetchall())
    seasons = [args.season_id] if args.season_id else list(in_logs)
    if not args.dry_run:
        cur.execute(BIO_DDL)

    for sid in seasons:
        df = fetch_bio(sid)
        rows = []
        for r in df.to_dict("records"):
            as_int = lambda v: int(num(v)) if num(v) is not None else None
            rows.append((int(r["PLAYER_ID"]), str(sid), r.get("PLAYER_NAME"), num(r.get("AGE")), num(r.get("PLAYER_HEIGHT_INCHES")),
                         num(r.get("PLAYER_WEIGHT")), as_int(r.get("DRAFT_YEAR")), as_int(r.get("DRAFT_ROUND")), as_int(r.get("DRAFT_NUMBER")),
                         r.get("COUNTRY") or None, r.get("COLLEGE") or None))
        no_age = sum(1 for x in rows if x[3] is None)
        if not args.dry_run:
            cur.executemany("""INSERT INTO nba_player_season_bio (player_id, season_id, player_name, age, height_inches, weight_lbs,
                                   draft_year, draft_round, draft_number, country, college)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                               ON CONFLICT (player_id, season_id) DO UPDATE SET player_name = EXCLUDED.player_name, age = EXCLUDED.age,
                                   height_inches = EXCLUDED.height_inches, weight_lbs = EXCLUDED.weight_lbs, draft_year = EXCLUDED.draft_year,
                                   draft_round = EXCLUDED.draft_round, draft_number = EXCLUDED.draft_number, country = EXCLUDED.country,
                                   college = EXCLUDED.college, loaded_at = now()""", rows)
            conn.commit()
        print(f"season {sid} ({season_label(sid)}): {len(rows)} players from the NBA, {in_logs.get(sid, 0)} in game_logs"
              + (f", {no_age} without an age" if no_age else "") + (" (dry run, nothing written)" if args.dry_run else ""))
        time.sleep(1.5)

    if not args.dry_run:
        cur.execute("""SELECT g.season_id, count(DISTINCT g.player_id) FROM game_logs g
                       LEFT JOIN nba_player_season_bio b ON b.player_id = g.player_id AND b.season_id = g.season_id
                       WHERE g.season_id = ANY(%s) AND b.age IS NULL GROUP BY 1 ORDER BY 1""", ([str(s) for s in seasons],))
        missing = cur.fetchall()
        print("every player in game_logs for those seasons has an age" if not missing
              else "players in game_logs with no age: " + ", ".join(f"{s}: {n}" for s, n in missing))
    cur.close(); conn.close()


# est_fantasy_points applies this league's Sleeper scoring to season totals (per-stat values, +3 per double-double, +5 per triple-double). It is an
# ESTIMATE: the 40/50-point, 15-assist and 20-rebound bonuses and the -2 technicals cannot be rebuilt from totals. Compare seasons with each other,
# never against the exact scores in game_fantasy_scores.
MINUTES_DDL = """CREATE TABLE IF NOT EXISTS nba_player_season_minutes (
    player_id          integer NOT NULL,
    season_id          text    NOT NULL,
    player_name        text,
    team_abbreviation  text,
    age                numeric,
    games              integer NOT NULL,
    minutes            numeric NOT NULL,
    pts integer, oreb integer, dreb integer, ast integer, stl integer, blk integer, tov integer,
    fgm integer, fga integer, fg3m integer, fg3a integer, ftm integer, fta integer, pf integer,
    plus_minus         integer,
    double_doubles     integer,
    triple_doubles     integer,
    est_fantasy_points numeric,
    loaded_at          timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (player_id, season_id))"""
STATS = ["PTS", "OREB", "DREB", "AST", "STL", "BLK", "TOV", "FGM", "FGA", "FG3M", "FG3A", "FTM", "FTA", "PF", "PLUS_MINUS", "DD2", "TD3"]


def whole(v):
    """A whole number; blanks and NaN count as 0."""
    try:
        return 0 if v is None or v != v else int(round(float(v)))
    except (TypeError, ValueError):
        return 0


def estimate_fantasy(r):
    """This league's scoring on season totals (see the comment above for what it leaves out). Same values as game_fantasy_scores."""
    reb = whole(r["OREB"]) + whole(r["DREB"])
    return round(0.5 * whole(r["PTS"]) + 1.5 * reb + 0.5 * whole(r["OREB"]) + 2 * whole(r["AST"]) + 3 * whole(r["STL"]) + 3 * whole(r["BLK"]) - whole(r["TOV"])
                 + whole(r["FGM"]) - 0.45 * whole(r["FGA"]) + whole(r["FTM"]) - 0.5 * whole(r["FTA"]) + 0.5 * whole(r["FG3M"])
                 + 3 * whole(r["DD2"]) + 5 * whole(r["TD3"]), 2)


def fetch_season_totals(season_id, tries=3):
    from nba_api.stats.endpoints import leaguedashplayerstats
    last = None
    for attempt in range(tries):
        try:
            return leaguedashplayerstats.LeagueDashPlayerStats(
                season=season_label(season_id), season_type_all_star="Regular Season", per_mode_detailed="Totals", timeout=60
            ).get_data_frames()[0]
        except Exception as e:   # the NBA's stats site drops requests now and then
            last = e
            time.sleep(3 * (attempt + 1))
    raise SystemExit(f"season {season_id}: the NBA request failed {tries} times ({last})")


def cmd_season_minutes(args):
    conn = get_connection()
    cur = conn.cursor()
    if not args.to_season:
        cur.execute("SELECT season_id FROM current_season_config WHERE id = 1")
        args.to_season = cur.fetchone()[0]
    if not args.dry_run:
        cur.execute(MINUTES_DDL)
    seasons = [f"2{y}" for y in range(int(args.from_season[1:]), int(args.to_season[1:]) + 1)]

    for sid in seasons:
        rows = []
        for r in fetch_season_totals(sid).to_dict("records"):
            games = whole(r.get("GP"))
            if games <= 0:
                continue
            age = r.get("AGE")
            rows.append((int(r["PLAYER_ID"]), sid, r.get("PLAYER_NAME"), r.get("TEAM_ABBREVIATION"),
                         None if age is None or age != age else float(age), games, round(float(r.get("MIN") or 0), 1),
                         *[whole(r.get(k)) for k in STATS], estimate_fantasy(r)))
        if not args.dry_run:
            cur.executemany("""INSERT INTO nba_player_season_minutes (player_id, season_id, player_name, team_abbreviation, age, games, minutes,
                                   pts, oreb, dreb, ast, stl, blk, tov, fgm, fga, fg3m, fg3a, ftm, fta, pf, plus_minus,
                                   double_doubles, triple_doubles, est_fantasy_points)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                               ON CONFLICT (player_id, season_id) DO UPDATE SET player_name = EXCLUDED.player_name,
                                   team_abbreviation = EXCLUDED.team_abbreviation, age = EXCLUDED.age, games = EXCLUDED.games, minutes = EXCLUDED.minutes,
                                   pts = EXCLUDED.pts, oreb = EXCLUDED.oreb, dreb = EXCLUDED.dreb, ast = EXCLUDED.ast, stl = EXCLUDED.stl,
                                   blk = EXCLUDED.blk, tov = EXCLUDED.tov, fgm = EXCLUDED.fgm, fga = EXCLUDED.fga, fg3m = EXCLUDED.fg3m,
                                   fg3a = EXCLUDED.fg3a, ftm = EXCLUDED.ftm, fta = EXCLUDED.fta, pf = EXCLUDED.pf, plus_minus = EXCLUDED.plus_minus,
                                   double_doubles = EXCLUDED.double_doubles, triple_doubles = EXCLUDED.triple_doubles,
                                   est_fantasy_points = EXCLUDED.est_fantasy_points, loaded_at = now()""", rows)
            conn.commit()
        total_min = sum(x[6] for x in rows)
        print(f"season {sid} ({season_label(sid)}): {len(rows)} players, {sum(x[5] for x in rows):,} player-games, {total_min:,.0f} minutes"
              + (" (dry run, nothing written)" if args.dry_run else ""))
        time.sleep(1.5)

    if not args.dry_run:
        # cross-check against the game-by-game data where both exist: games and minutes should agree closely
        cur.execute("""SELECT m.season_id, sum(m.games), sum(g.games), round(sum(m.minutes)), sum(g.minutes)
                       FROM nba_player_season_minutes m
                       JOIN (SELECT season_id, player_id, count(*) AS games, sum(minutes) AS minutes FROM game_logs
                             WHERE season_id LIKE '2%%' GROUP BY 1, 2) g USING (season_id, player_id)
                       WHERE m.season_id = ANY(%s) GROUP BY 1 ORDER BY 1""", (seasons,))
        rows = cur.fetchall()
        if rows:
            print("\ncheck against game_logs (same players, seasons in both):")
            for sid, mg, gg, mm, gm in rows:
                print(f"  {sid}: games {mg:,} here vs {gg:,} in game_logs; minutes {float(mm):,.0f} here vs {float(gm):,.0f} in game_logs")
    cur.close(); conn.close()


DRAFT_DDL = """CREATE TABLE IF NOT EXISTS nba_draft_history (
    draft_year        integer NOT NULL,
    overall_pick      integer NOT NULL,
    round_number      integer,
    round_pick        integer,
    player_id         integer,
    player_name       text,
    team_abbreviation text,
    loaded_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (draft_year, overall_pick))"""


def to_int(v):
    try:
        return None if v is None or v != v else int(v)
    except (TypeError, ValueError):
        return None


def fetch_draft(year, tries=3):
    from nba_api.stats.endpoints import drafthistory
    last = None
    for attempt in range(tries):
        try:
            return drafthistory.DraftHistory(league_id="00", season_year_nullable=str(year), timeout=60).get_data_frames()[0]
        except Exception as e:   # the NBA's stats site drops requests now and then
            last = e
            time.sleep(3 * (attempt + 1))
    raise SystemExit(f"draft {year}: the NBA request failed {tries} times ({last})")


def cmd_draft_history(args):
    conn = get_connection()
    cur = conn.cursor()
    if args.to_year is None:
        cur.execute("SELECT season_id FROM current_season_config WHERE id = 1")
        args.to_year = int(cur.fetchone()[0][1:])
    if not args.dry_run:
        cur.execute(DRAFT_DDL)

    for year in range(args.from_year, args.to_year + 1):
        rows = []
        for r in fetch_draft(year).to_dict("records"):
            pick = to_int(r.get("OVERALL_PICK"))
            if pick is None:
                continue
            rows.append((year, pick, to_int(r.get("ROUND_NUMBER")), to_int(r.get("ROUND_PICK")), to_int(r.get("PERSON_ID")),
                         r.get("PLAYER_NAME"), r.get("TEAM_ABBREVIATION")))
        firsts = sum(1 for x in rows if x[1] <= 30)
        print(f"{year}: {len(rows)} picks ({firsts} of the first 30)" + (" (dry run, nothing written)" if args.dry_run else ""))
        if not args.dry_run and rows:
            cur.executemany("""INSERT INTO nba_draft_history (draft_year, overall_pick, round_number, round_pick, player_id, player_name,
                                   team_abbreviation)
                               VALUES (%s,%s,%s,%s,%s,%s,%s)
                               ON CONFLICT (draft_year, overall_pick) DO UPDATE SET round_number = EXCLUDED.round_number,
                                   round_pick = EXCLUDED.round_pick, player_id = EXCLUDED.player_id, player_name = EXCLUDED.player_name,
                                   team_abbreviation = EXCLUDED.team_abbreviation, loaded_at = now()""", rows)
            conn.commit()
        time.sleep(1.5)
    cur.close(); conn.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("season")
    p.add_argument("season", help="nba_api season string, e.g. 2025-26")
    p.set_defaults(fn=cmd_season)
    p = sub.add_parser("player")
    p.add_argument("name")
    p.add_argument("season")
    p.set_defaults(fn=cmd_player)
    for name, fn in (("team-stats", cmd_team_stats), ("fouls", cmd_fouls), ("minutes", cmd_minutes), ("absences", cmd_absences)):
        p = sub.add_parser(name)
        p.add_argument("--season-id", default="22026" if name == "minutes" else None, help="e.g. 22026; omitted = every season")
        if name == "minutes":
            p.add_argument("--since", help="only games on or after YYYY-MM-DD")
        if name in ("minutes", "absences"):
            p.add_argument("--dry-run", action="store_true")
        p.set_defaults(fn=fn)
    p = sub.add_parser("bio", help="age, height, weight, draft slot per player per season")
    p.add_argument("--season-id", help="one season, e.g. 22026 (default: every season in game_logs)")
    p.add_argument("--dry-run", action="store_true", help="fetch and report, write nothing")
    p.set_defaults(fn=cmd_bio)
    p = sub.add_parser("season-minutes", help="one row per player per season since 2013-14, with estimated fantasy points")
    p.add_argument("--from-season", default="22013")
    p.add_argument("--to-season", help="default: the season in current_season_config")
    p.add_argument("--dry-run", action="store_true", help="fetch and report, write nothing")
    p.set_defaults(fn=cmd_season_minutes)
    p = sub.add_parser("draft-history", help="every NBA draft pick, both rounds, 2014 onward")
    p.add_argument("--from-year", type=int, default=2014)
    p.add_argument("--to-year", type=int, help="default: the starting year of the season in current_season_config")
    p.add_argument("--dry-run", action="store_true", help="fetch and report, write nothing")
    p.set_defaults(fn=cmd_draft_history)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
