"""scripts/verify.py - every read-only accuracy check in one place (fouls --apply is the one that can write).

  python scripts/verify.py audit    [--season-id 22026]   Box scores vs the official team results, whole season each run; stored in
                                       nba_game_log_audit; exit 1 on issues. Checks: completeness (every played team-game has box
                                       scores, both teams), team points (sum of players == official), result (wl), row points
                                       (pts == 2*(fgm-fg3m) + 3*fg3m + ftm), minutes (240-300, NOTE only: the NBA's own box score can
                                       add up short), roster size (NOTE only), foul scan, scores table. Today's games count as pending.
  python scripts/verify.py schedule --season-id 22026 [--no-write]   Warns when the NBA schedule grew since the last check (Cup
                                       games in December): weekly-effective rows already stored for those weeks are too low.
  python scripts/verify.py week     [--week 1] [--roster-id 8]   For a finished week: does each slot's Sleeper points equal one
                                       real game by that player, and which one (last / first / best / other / none)? Needs internet.
  python scripts/verify.py live     [--week 1]            Re-pulls rosters, matchups and transactions from the Sleeper API with its
                                       own code and diffs them against the database, so a bug in ingest_sleeper.py cannot hide itself.
  python scripts/verify.py season   [--season-id 22026]   Season-to-date: audit, games loaded, scores table, lock scores, lock flags,
                                       closed weeks, lock rows, current week; one PASS / FAIL / NOTE line each. Run the daily load first.
  python scripts/verify.py preflight [--week 1] [--season-id 22026] [--since-minutes N] [--probe]   League config, rosters, matchups,
                                       transactions and nba_api tables for the season opener or any week; levels OK/INFO/WARN/FAIL/SKIP.
  python scripts/verify.py fouls    [--season-id 22026] [--apply] [--all-players]   Compares our technical/flagrant counts (NBA
                                       play-by-play, -2.00 each) with Sleeper's own stat lines. The fantasy score has to equal
                                       Sleeper's, so --apply writes Sleeper's count into player_technical_flagrant_fouls and keeps the
                                       NBA count in sleeper_foul_overrides (self-healing: restored when Sleeper agrees again).
  python scripts/verify.py golden   [--record [--force]]   Freezes completed data (seasons 22021-22025, season 22026 weeks 1-2) in
                                       tests/golden/expected.json and proves a refactor or rebuild did not change it. Also checks
                                       fixed invariants and runs the lineup unit tests. Re-record only on purpose.
  python scripts/verify.py cascade  [--only TEXT]   Read-only: lists what every DROP ... CASCADE in models/, schema/ and scripts/ .sql
                                       files would take down with it in the live database. DATA = a table is dropped, SILENT = other views
                                       vanish and the file does not rebuild them, clean = CASCADE does nothing, absent = not in the database.
Every check exits 1 on a failure, so daily.py can stop and alert.
"""
import argparse
import csv
import hashlib
import json
import re
import subprocess
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from common import get_connection

ROOT = Path(__file__).resolve().parents[1]

# --- shared: status lines and safe queries (preflight and live both use them) ---

TALLY = {"OK": 0, "INFO": 0, "WARN": 0, "FAIL": 0, "SKIP": 0}


def report(status, label, detail=""):
    TALLY[status] += 1
    line = f"[{status:<4}] {label}"
    if detail:
        line += f" -- {detail}"
    print(line)


def run_query(conn, sql, params=None):
    """Returns (rows, cols, err). Rolls back on error so later checks still work."""
    cur = conn.cursor()
    try:
        cur.execute(sql, params or ())
        rows = cur.fetchall()
        cols = [d[0] for d in cur.description] if cur.description else []
        return rows, cols, None
    except Exception as e:  # noqa: BLE001 -- deliberate: SKIP, don't crash
        conn.rollback()
        return None, None, str(e).strip().splitlines()[0]
    finally:
        cur.close()


def q(conn, sql, params=()):
    """(rows, error text): a failed query becomes a SKIP line instead of a crash."""
    rows, _cols, err = run_query(conn, sql, params)
    return rows, err


def section(title):
    print(f"\n=== {title} ===")


def scalar(conn, sql, params=None):
    rows, _, err = run_query(conn, sql, params)
    if err:
        return None, err
    return (rows[0][0] if rows else None), None


# --- audit: box scores vs official team results ---

SOFT_CHECKS = {"minutes", "roster size"}   # reported, but never fail the run

PLAYED = "ts.wl IS NOT NULL AND ts.season_id = %(s)s"

AUDIT_DDL = """CREATE TABLE IF NOT EXISTS nba_game_log_audit (
    run_at timestamptz NOT NULL DEFAULT now(), season_id text NOT NULL, check_name text NOT NULL,
    issues integer NOT NULL, pending integer NOT NULL DEFAULT 0, sample text)"""

CHECKS = {
    "completeness": (
        f"""SELECT ts.game_id || ' team ' || ts.team_id, ts.game_date FROM team_schedule ts
            WHERE {PLAYED} AND NOT EXISTS (SELECT 1 FROM game_logs g WHERE g.game_id = ts.game_id AND g.team_id = ts.team_id)
            UNION ALL
            SELECT ts.game_id || ' has ' || COUNT(*) || ' team row(s)', MIN(ts.game_date) FROM team_schedule ts
            WHERE {PLAYED} GROUP BY ts.game_id HAVING COUNT(*) <> 2""", True),
    "team points": (
        f"""SELECT ts.game_id || ' team ' || ts.team_id || ': players ' || SUM(g.pts) || ' vs official ' || ts.pts, ts.game_date
            FROM team_schedule ts JOIN game_logs g ON g.game_id = ts.game_id AND g.team_id = ts.team_id
            WHERE {PLAYED} GROUP BY ts.game_id, ts.team_id, ts.pts, ts.game_date HAVING SUM(g.pts) <> ts.pts""", True),
    "result": (
        f"""SELECT g.game_id || ' team ' || g.team_id || ': logs ' || COALESCE(g.wl, '-') || ' vs schedule ' || ts.wl, ts.game_date
            FROM team_schedule ts JOIN game_logs g ON g.game_id = ts.game_id AND g.team_id = ts.team_id
            WHERE {PLAYED} AND g.wl IS DISTINCT FROM ts.wl GROUP BY g.game_id, g.team_id, g.wl, ts.wl, ts.game_date""", False),
    "row points": (
        """SELECT g.game_id || ' player ' || g.player_id || ': pts ' || g.pts || ' vs ' || (2*(g.fgm-g.fg3m) + 3*g.fg3m + g.ftm), g.game_date
           FROM game_logs g WHERE g.season_id = %(s)s AND g.pts <> 2*(g.fgm-g.fg3m) + 3*g.fg3m + g.ftm""", False),
    "minutes": (
        f"""SELECT g.game_id || ' team ' || g.team_id || ': ' || SUM(g.minutes) || ' min', ts.game_date
            FROM team_schedule ts JOIN game_logs g ON g.game_id = ts.game_id AND g.team_id = ts.team_id
            WHERE {PLAYED} GROUP BY g.game_id, g.team_id, ts.game_date HAVING SUM(g.minutes) + COUNT(*) < 240 OR SUM(g.minutes) > 300""", True),
    "roster size": (
        f"""SELECT g.game_id || ' team ' || g.team_id || ': ' || COUNT(*) || ' players', ts.game_date
            FROM team_schedule ts JOIN game_logs g ON g.game_id = ts.game_id AND g.team_id = ts.team_id
            WHERE {PLAYED} GROUP BY g.game_id, g.team_id, ts.game_date HAVING COUNT(*) < 8""", False),
    "foul scan": (
        f"""SELECT ts.game_id, MIN(ts.game_date) FROM team_schedule ts
            WHERE {PLAYED} AND NOT EXISTS (SELECT 1 FROM technical_flagrant_scan_log l WHERE l.game_id = ts.game_id)
            GROUP BY ts.game_id""", True),
    "scores table": (
        """SELECT g.game_id || ' player ' || g.player_id, g.game_date FROM game_logs g
           WHERE g.season_id = %(s)s AND NOT EXISTS (SELECT 1 FROM game_fantasy_scores_weekly_effective e
                                                      WHERE e.game_id = g.game_id AND e.player_id = g.player_id)""", True),
}


def run_checks(cur, season_id, today):
    """-> [(check_name, issues, pending, sample)]. Rows dated today (or later) count as pending where the check allows it."""
    out = []
    for name, (sql, pend_ok) in CHECKS.items():
        cur.execute(sql, {"s": season_id})
        rows = cur.fetchall()
        pending = [r for r in rows if pend_ok and r[1] >= today]
        real = [r for r in rows if r not in pending]
        out.append((name, len(real), len(pending), "; ".join(str(r[0]) for r in real[:5])))
    return out


def cmd_audit(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(AUDIT_DDL)
    today = datetime.now(ZoneInfo("America/Chicago")).date()
    results = run_checks(cur, args.season_id, today)
    bad = 0
    for name, issues, pending, sample in results:
        flag = "OK " if not issues else "NOTE" if name in SOFT_CHECKS else "ISSUES"
        extra = f"  ({pending} pending today)" if pending else ""
        print(f"  {flag:<6} {name:<14} {issues}{extra}" + (f"   e.g. {sample}" if sample else ""))
        cur.execute("INSERT INTO nba_game_log_audit (season_id, check_name, issues, pending, sample) VALUES (%s,%s,%s,%s,%s)",
                    (args.season_id, name, issues, pending, sample or None))
        bad += bool(issues) and name not in SOFT_CHECKS
    conn.commit()
    cur.execute("SELECT COUNT(DISTINCT game_id), COUNT(*) FROM game_logs WHERE season_id = %s", (args.season_id,))
    games, rows = cur.fetchone()
    print(f"Audited {games} games / {rows} box-score rows for season {args.season_id}: " + ("ALL CLEAR" if not bad else f"{bad} check(s) with issues"))
    cur.close(); conn.close()
    sys.exit(1 if bad else 0)



# --- schedule growth ---

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS nba_schedule_count_log (
    checked_at    timestamptz NOT NULL DEFAULT now(),
    season_id     varchar     NOT NULL,
    total_games   integer     NOT NULL,
    min_per_team  integer     NOT NULL,
    max_per_team  integer     NOT NULL
)
"""


COUNTS_SQL = """
SELECT (SELECT COUNT(DISTINCT game_id) FROM team_schedule WHERE season_id = %(s)s),
       COALESCE(MIN(n), 0), COALESCE(MAX(n), 0), COUNT(*)
FROM (SELECT team_id, COUNT(*) AS n FROM team_schedule WHERE season_id = %(s)s GROUP BY team_id) t
"""


LAST_SQL = """
SELECT total_games, checked_at FROM nba_schedule_count_log
WHERE season_id = %s ORDER BY checked_at DESC LIMIT 1
"""


REBUILD = (
    "    psql -d postgres -c \"DELETE FROM game_fantasy_scores_weekly_effective WHERE game_date >= '2026-11-30'\"\n"
    "    python scripts/sync_game_fantasy_scores_weekly_effective.py\n"
    "  (adjust the date to the earliest week that contains a newly added game)"
)


def cmd_schedule(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(CREATE_SQL)
    cur.execute(COUNTS_SQL, {"s": args.season_id})
    total, lo, hi, teams = cur.fetchone()
    cur.execute(LAST_SQL, (args.season_id,))
    last = cur.fetchone()

    print(f"Schedule {args.season_id}: {total} games, {lo}-{hi} per team of 82 ({teams} teams).")
    changed = last is None or last[0] != total
    if last is None:
        print("  First check: recorded as the baseline.")
    elif total > last[0]:
        print(f"  WARN: schedule grew by {total - last[0]} games since {last[1]:%Y-%m-%d} ({last[0]} -> {total}).")
        print("  The daily weekly-effective sync now repairs rows from the last 21 days by itself (look for 'Corrected N').")
        print("  Only if an OLDER week gained games, rebuild it by hand:")
        print(REBUILD)
    elif total < last[0]:
        print(f"  WARN: schedule SHRANK by {last[0] - total} games since {last[1]:%Y-%m-%d} ({last[0]} -> {total}). "
              "Check the schedule loader output.")
    else:
        print("  Unchanged since the last change.")

    if changed and not args.no_write:
        cur.execute("INSERT INTO nba_schedule_count_log (season_id, total_games, min_per_team, max_per_team) "
                    "VALUES (%s, %s, %s, %s)", (args.season_id, total, lo, hi))
    conn.commit()
    cur.close()
    conn.close()



# --- week: each slot's Sleeper points vs the player's real games ---

SLOTS = ["PG", "SG", "G", "SF", "PF", "F", "C", "UTIL1", "UTIL2"]


OWNERS = {1: "Hendo64", 2: "Folger11", 3: "TommyTableSalsa", 4: "SeanKelly13", 5: "cocohebbles",
          6: "Pete1771", 7: "Crash374", 8: "sweetdiddlydee", 9: "CountyShirriff", 10: "Yaak0v"}


TOL = 0.011


def classify(points, games):
    """games: [(date, score)] for the week. Returns a label and the matching date (or None)."""
    if not games:
        return "no games", None
    if points is None:
        return "none", None
    hits = [(d, s) for d, s in games if abs(float(s) - float(points)) <= TOL]
    if not hits:
        return "none", None
    ordered = sorted(games)
    last, first = ordered[-1], ordered[0]
    d = hits[-1][0]
    if abs(float(last[1]) - float(points)) <= TOL:
        return "last", last[0]
    if abs(float(first[1]) - float(points)) <= TOL:
        return "first", first[0]
    return ("best" if abs(max(float(s) for _d, s in games) - float(points)) <= TOL else "other"), d


def cmd_week(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT league_id FROM sleeper_current_league")
    league = cur.fetchone()[0]
    try:
        cur.execute("SELECT sleeper_player_id, nba_player_id FROM sleeper_player_crosswalk WHERE nba_player_id IS NOT NULL")
    except Exception:
        conn.rollback()
        cur.execute("SELECT DISTINCT sleeper_player_id, nba_player_id FROM roster_ownership WHERE nba_player_id IS NOT NULL")
    xw = dict(cur.fetchall())
    cur.execute("SELECT player_id, game_date, fantasy_score FROM game_fantasy_scores_weekly_effective WHERE season_id = %s AND week_number = %s",
                (args.season_id, args.week))
    games = {}
    for pid, d, sc in cur.fetchall():
        games.setdefault(pid, []).append((d, sc))
    cur.execute("SELECT DISTINCT sleeper_player_id, player_name FROM roster_ownership WHERE player_name IS NOT NULL")
    names = dict(cur.fetchall())
    conn.close()

    data = json.load(urllib.request.urlopen(f"https://api.sleeper.app/v1/league/{league}/matchups/{args.week}"))
    by_matchup = {}
    for m in data:
        by_matchup.setdefault(m.get("matchup_id"), []).append(m)
    totals = {"last": 0, "first": 0, "best": 0, "other": 0, "none": 0, "no games": 0}
    for m in sorted(data, key=lambda x: x["roster_id"]):
        rid = m["roster_id"]
        if args.roster_id and rid != args.roster_id:
            continue
        starters, spts = m.get("starters") or [], m.get("starters_points") or []
        opp = [o for o in by_matchup.get(m.get("matchup_id"), []) if o["roster_id"] != rid]
        res = ""
        if opp and m.get("points") is not None:
            res = " WIN" if m["points"] > opp[0]["points"] else (" LOSS" if m["points"] < opp[0]["points"] else " TIE")
            res += f" vs {OWNERS.get(opp[0]['roster_id'], opp[0]['roster_id'])} {opp[0]['points']}"
        add_up = round(sum(p or 0 for p in spts), 2)
        flag = "" if m.get("points") is None or abs(add_up - float(m["points"])) < 0.02 else f"  !! slots add to {add_up}"
        print(f"\nRoster {rid} {OWNERS.get(rid, '')}: {m.get('points')}{res}{flag}")
        for i, (sid, pts) in enumerate(zip(starters, spts)):
            if sid in ("0", None, 0):
                print(f"  {SLOTS[i]:<6} (empty slot)  {pts}")
                continue
            label, when = classify(pts, games.get(xw.get(sid), []))
            totals[label] = totals.get(label, 0) + 1
            gl = ", ".join(f"{d:%m/%d} {float(s):.2f}" for d, s in sorted(games.get(xw.get(sid), [])))
            print(f"  {SLOTS[i]:<6} {names.get(sid, sid):<24} {pts if pts is not None else '-':>7}  {label:<8} {when or '':<11} [{gl}]")
    print("\nSlot summary: " + ", ".join(f"{k} {v}" for k, v in totals.items() if v))
    print("last = auto-locked final game (or locked on it); none = points match no single game (look at these first).")



# --- live: stored Sleeper data vs a fresh pull ---

BASE = "https://api.sleeper.app/v1"


def fetch(path):
    req = urllib.request.Request(BASE + path, headers={"User-Agent": "two_words-verify/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def norm_list(x):
    return [str(i) for i in (x or [])]


def live_rosters(conn, league_id):
    print("\n=== Rosters ===")
    rows, err = q(conn, "SELECT roster_id, players, starters FROM sleeper_rosters WHERE league_id = %s", (league_id,))
    if err:
        return report("SKIP", "stored rosters", err)
    stored = {r[0]: (set(norm_list(r[1])), norm_list(r[2])) for r in rows}
    fresh = {r["roster_id"]: (set(norm_list(r.get("players"))), norm_list(r.get("starters")))
             for r in fetch(f"/league/{league_id}/rosters")}
    bad = []
    for rid in sorted(set(stored) | set(fresh)):
        if rid not in stored or rid not in fresh:
            bad.append((rid, "present in only one side"))
        else:
            if stored[rid][0] != fresh[rid][0]:
                d = stored[rid][0] ^ fresh[rid][0]
                bad.append((rid, f"players differ: {sorted(d)[:6]}"))
            if stored[rid][1] != fresh[rid][1]:
                bad.append((rid, "starters differ"))
    report("OK" if not bad else "FAIL", f"{len(fresh)} rosters vs stored", "identical" if not bad else str(bad[:6]))


def live_matchups(conn, league_id, week):
    print(f"\n=== Matchups (week {week}) ===")
    rows, err = q(conn, "SELECT roster_id, matchup_id, players, starters FROM sleeper_matchups WHERE league_id = %s AND week = %s", (league_id, week))
    if err:
        return report("SKIP", "stored matchups", err)
    stored = {r[0]: (r[1], set(norm_list(r[2])), norm_list(r[3])) for r in rows}
    fresh = {m["roster_id"]: (m.get("matchup_id"), set(norm_list(m.get("players"))), norm_list(m.get("starters")))
             for m in fetch(f"/league/{league_id}/matchups/{week}")}
    bad = []
    for rid in sorted(set(stored) | set(fresh)):
        if rid not in stored or rid not in fresh:
            bad.append((rid, "present in only one side"))
            continue
        if stored[rid][0] != fresh[rid][0]:
            bad.append((rid, f"matchup_id {stored[rid][0]} vs {fresh[rid][0]}"))
        if stored[rid][1] != fresh[rid][1]:
            bad.append((rid, "players differ"))
        if stored[rid][2] != fresh[rid][2]:
            bad.append((rid, "starters differ (order matters)"))
    report("OK" if not bad else "FAIL", f"{len(fresh)} matchup rows vs stored", "identical" if not bad else str(bad[:6]))


def norm_map(m):
    return {str(k): int(v) for k, v in (m or {}).items()}


def live_transactions(conn, league_id, week):
    print(f"\n=== Transactions (round {week}) ===")
    rows, err = q(conn, "SELECT transaction_id, type, status, roster_ids, adds, drops FROM sleeper_transactions WHERE league_id = %s AND week = %s", (league_id, week))
    if err:
        return report("SKIP", "stored transactions", err)
    stored = {str(r[0]): (r[1], r[2], set(int(i) for i in (r[3] or [])), norm_map(r[4]), norm_map(r[5])) for r in rows}
    fresh = {}
    for t in fetch(f"/league/{league_id}/transactions/{week}"):
        fresh[str(t["transaction_id"])] = (t.get("type"), t.get("status"), set(int(i) for i in (t.get("roster_ids") or [])),
                                           norm_map(t.get("adds")), norm_map(t.get("drops")))
    only_stored = sorted(set(stored) - set(fresh))
    only_fresh = sorted(set(fresh) - set(stored))
    report("OK" if not only_stored else "FAIL", "stored-only transaction_ids", str(only_stored[:6]) if only_stored else "none")
    report("OK" if not only_fresh else "FAIL", "fresh-only transaction_ids (missed by sync)", str(only_fresh[:6]) if only_fresh else "none")
    names = ["type", "status", "roster_ids", "adds", "drops"]
    mism = []
    for tid in sorted(set(stored) & set(fresh)):
        for i, n in enumerate(names):
            if stored[tid][i] != fresh[tid][i]:
                mism.append((tid, n))
    report("OK" if not mism else "FAIL", f"{len(set(stored) & set(fresh))} shared ids, field comparison", "identical" if not mism else str(mism[:6]))


def cmd_live(args):
    conn = get_connection()
    conn.set_session(readonly=True)
    rows, err = q(conn, "SELECT league_id FROM sleeper_current_league")
    if err or not rows:
        sys.exit(f"cannot resolve current league: {err or 'no rows'}")
    league_id = rows[0][0]
    print(f"Verifying league {league_id}, week {args.week} against the live Sleeper API...")
    for fn, a in ((live_rosters, ()), (live_matchups, (args.week,)), (live_transactions, (args.week,))):
        try:
            fn(conn, league_id, *a)
        except Exception as e:  # noqa: BLE001
            report("FAIL", fn.__name__, f"{type(e).__name__}: {e}")
    conn.close()
    print("\n--- Summary ---\n" + "  ".join(f"{k}={TALLY[k]}" for k in ("OK", "FAIL", "SKIP")))
    sys.exit(1 if TALLY["FAIL"] else 0)



# --- season: every data layer, week 1 through today ---

season_failures = 0


def season_line(level, name, msg):
    global season_failures
    if level == "FAIL":
        season_failures += 1
    print(f"{level:<5} {name:<14} {msg}")


def cmd_season(args):
    sid = str(args.season_id)

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SET TRANSACTION READ ONLY")
    cur.execute("SELECT league_id FROM sleeper_current_league")
    league = cur.fetchone()[0]
    print(f"season {sid}, checked {date.today()}\n")

    # 1 audit
    cur.execute("""SELECT DISTINCT ON (check_name) check_name, issues, pending, run_at FROM nba_game_log_audit
                   WHERE season_id = %s ORDER BY check_name, run_at DESC""", (sid,))
    rows = cur.fetchall()
    if not rows:
        season_line("FAIL", "audit", "verify.py audit has never run for this season")
    else:
        soft = SOFT_CHECKS
        bad = [(c, i) for c, i, _p, _t in rows if i and c not in soft]
        notes = [(c, i) for c, i, _p, _t in rows if i and c in soft]
        pend = sum(p for _c, _i, p, _t in rows)
        season_line("FAIL" if bad else "PASS", "audit", ("issues in " + ", ".join(f"{c} ({i})" for c, i in bad)) if bad
             else f"{len(rows)} checks clean (last run {max(t for *_x, t in rows):%m/%d %H:%M})" + (f"; {pend} pending (today's games)" if pend else ""))
        for c, i in notes:
            season_line("NOTE", "audit", f"{c}: {i} game(s); the NBA's own box score (short minutes or a short bench), points and results still match")

    # 2 games loaded
    cur.execute("""SELECT count(DISTINCT s.game_id) FROM team_schedule s
                   WHERE s.season_id = %s AND s.wl IS NOT NULL
                     AND NOT EXISTS (SELECT 1 FROM game_logs g WHERE g.game_id = s.game_id AND g.team_id = s.team_id)""", (sid,))
    missing = cur.fetchone()[0]
    cur.execute("SELECT count(DISTINCT game_id), max(game_date) FROM team_schedule WHERE season_id = %s AND wl IS NOT NULL", (sid,))
    played, last_day = cur.fetchone()
    season_line("FAIL" if missing else "PASS", "games loaded", f"{missing} played game(s) without box scores" if missing else f"all {played} played games have box scores (latest {last_day})")

    # 3 scores table
    cur.execute("""SELECT count(*) FROM game_logs g WHERE g.season_id = %s AND NOT EXISTS
                   (SELECT 1 FROM game_fantasy_scores_weekly_effective e WHERE e.game_id = g.game_id AND e.player_id = g.player_id)""", (sid,))
    n = cur.fetchone()[0]
    season_line("FAIL" if n else "PASS", "scores table", f"{n} box-score row(s) without a fantasy score" if n else "every box-score row has its fantasy score")

    # 4 lock scores
    cur.execute("""SELECT count(*) FROM nba_lock_decisions d JOIN game_fantasy_scores_weekly_effective e
                   ON e.game_id = d.game_id AND e.player_id = d.nba_player_id
                   WHERE d.season_id = %s AND d.league_id = %s AND d.fantasy_score IS DISTINCT FROM e.fantasy_score""", (sid, league))
    n = cur.fetchone()[0]
    cur.execute("SELECT count(*) FROM nba_lock_decisions WHERE season_id = %s AND league_id = %s", (sid, league))
    total = cur.fetchone()[0]
    season_line("FAIL" if n else "PASS", "lock scores", f"{n} of {total} stored lock score(s) differ from the official score" if n else f"all {total} stored lock scores equal the official score")

    # 5 lock flags
    cur.execute("""SELECT f.week_number, f.roster_id, f.slot, d.player_name, d.game_id, m.nba_game_id
                   FROM sleeper_lock_flags f JOIN sleeper_game_map m ON m.sleeper_game_id = f.sleeper_game_id AND m.nba_game_id IS NOT NULL
                   LEFT JOIN nba_lock_decisions d ON d.league_id = f.league_id AND d.week_number = f.week_number
                        AND d.roster_id = f.roster_id AND d.sleeper_player_id = f.sleeper_player_id
                   WHERE f.league_id = %s AND d.game_id IS DISTINCT FROM m.nba_game_id
                   ORDER BY 1, 2""", (league,))
    bad = cur.fetchall()
    cur.execute("SELECT count(*) FROM sleeper_lock_flags WHERE league_id = %s", (league,))
    nflags = cur.fetchone()[0]
    if bad:
        season_line("FAIL", "lock flags", f"{len(bad)} of {nflags} flag(s) disagree with the stored lock: " + "; ".join(f"wk {w} roster {r} {s}" for w, r, s, *_ in bad[:6]))
    else:
        season_line("PASS", "lock flags", f"all {nflags} flags match the stored locks")

    # 6 closed weeks
    cur.execute("""SELECT week_number, count(*), count(*) FILTER (WHERE reconciled),
                          count(*) FILTER (WHERE checksum_status IN ('unique','offset','ruling')),
                          count(*) FILTER (WHERE checksum_status = 'ruling'),
                          count(*) FILTER (WHERE reconciled AND explained_diff <> 0)
                   FROM nba_week_reconciliation WHERE season_id = %s AND league_id = %s GROUP BY 1 ORDER BY 1""", (sid, league))
    weeks = cur.fetchall()
    for w, teams, ok, proven, ruled, explained in weeks:
        extra = []
        if explained:
            extra.append(f"{explained} explained by a stat correction or ruling")
        if ruled:
            extra.append(f"{ruled} league ruling(s)")
        season_line("PASS" if ok == teams else "FAIL", f"week {w}", f"{ok}/{teams} teams add up to Sleeper's total; lock choice proven for {proven}/{teams}"
             + (f" ({'; '.join(extra)})" if extra else ""))
    if not weeks:
        season_line("NOTE", "closed weeks", "no closed week stored yet")

    # 7 lock rows
    cur.execute("""SELECT week_number, roster_id, count(*), count(*) FILTER (WHERE source IN ('unverified','checksum_ambiguous'))
                   FROM nba_lock_decisions WHERE season_id = %s AND league_id = %s AND week_number IN
                        (SELECT week_number FROM nba_week_reconciliation WHERE season_id = %s AND league_id = %s)
                   GROUP BY 1, 2 ORDER BY 1, 2""", (sid, league, sid, league))
    short = [(w, r, n) for w, r, n, _u in cur.fetchall() if n != 9]
    cur.execute("""SELECT week_number, roster_id, slot, player_name, source FROM nba_lock_decisions
                   WHERE season_id = %s AND league_id = %s AND source IN ('unverified','checksum_ambiguous') ORDER BY 1, 2, 3""", (sid, league))
    unproven = cur.fetchall()
    season_line("FAIL" if short else "PASS", "lock rows", ("team-weeks without 9 lock rows: " + "; ".join(f"wk {w} roster {r} has {n}" for w, r, n in short)) if short else "every closed team-week has 9 lock rows")
    if unproven:
        season_line("NOTE", "unproven", f"{len(unproven)} lock(s) not proven by a total, scores still match: " + "; ".join(f"wk {w} roster {r} {s} {p}" for w, r, s, p, _src in unproven[:8]))

    # 8 current week
    cur.execute("""SELECT week_number, week_start_date, week_end_date FROM fantasy_weeks WHERE season_id = %s AND %s BETWEEN week_start_date AND week_end_date""",
                (sid, date.today()))
    cw = cur.fetchone()
    if cw:
        cur.execute("SELECT count(DISTINCT game_id) FROM game_logs WHERE season_id = %s AND game_date BETWEEN %s AND %s", (sid, cw[1], cw[2]))
        g = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM nba_lock_decisions WHERE season_id = %s AND league_id = %s AND week_number = %s", (sid, league, cw[0]))
        l = cur.fetchone()[0]
        season_line("NOTE", f"week {cw[0]}", f"in progress ({cw[1]} to {cw[2]}): {g} game(s) loaded, {l} lock(s) recorded so far; totals are checked when the week closes")
    cur.close(); conn.close()
    print(f"\n{'ALL CLEAR' if not season_failures else str(season_failures) + ' CHECK(S) FAILED'}")
    sys.exit(1 if season_failures else 0)



# --- preflight: league config, rosters, matchups, transactions, nba_api tables ---

EXPECTED_SLOTS = ["PG", "SG", "G", "SF", "PF", "F", "C", "UTIL", "UTIL",
                  "BN", "BN", "BN", "BN", "BN", "BN"]


EXPECTED_ROSTERS = 10


EXPECTED_STARTERS = 9


EXPECTED_WEEKS = 24


PROBE_TABLES = ["current_season_config", "sleeper_transactions", "fantasy_weeks",
                "gap_reasons", "team_schedule", "game_logs", "roster_ownership"]


def pre_league(conn, season_id):
    section("1. League / season config")
    rows, _, err = run_query(conn, "SELECT league_id FROM sleeper_current_league")
    if err:
        report("SKIP", "sleeper_current_league", err)
        return None
    if not rows:
        report("FAIL", "sleeper_current_league", "no rows -- previous_league_id chain broken")
        return None
    league_id = rows[0][0]
    report("OK", "current league resolved", league_id)

    rows, cols, err = run_query(conn, """
        SELECT season, status, total_rosters, roster_positions, scoring_settings,
               previous_league_id, EXTRACT(EPOCH FROM (now() - synced_at))/60.0
        FROM sleeper_leagues WHERE league_id = %s
    """, (league_id,))
    if err:
        report("SKIP", "sleeper_leagues row", err)
        return league_id
    if not rows:
        report("FAIL", "sleeper_leagues row", "current league has no row")
        return league_id
    season, status, total, positions, scoring, prev_id, age_min = rows[0]

    expected_season = str(season_id)[1:]
    report("OK" if str(season) == expected_season else "FAIL",
           "season matches --season-id", f"league season={season}, expected {expected_season}")
    report("OK" if status == "in_season" else "WARN", "league status", str(status))
    report("OK" if total == EXPECTED_ROSTERS else "FAIL", "total_rosters", str(total))
    pos = list(positions) if positions is not None else []
    report("OK" if pos == EXPECTED_SLOTS else "FAIL", "roster_positions",
           "matches 15-slot layout" if pos == EXPECTED_SLOTS else f"got {pos}")
    if age_min is not None:
        age = float(age_min)
        report("OK" if age < 24 * 60 else "WARN", "league synced_at age", f"{age:.0f} min")

    # scoring settings drift vs previous season
    if prev_id:
        prev, err = scalar(conn, "SELECT scoring_settings FROM sleeper_leagues WHERE league_id = %s", (prev_id,))
        if err:
            report("SKIP", "scoring_settings vs previous season", err)
        elif prev is None:
            report("INFO", "scoring_settings vs previous season", "previous league row missing")
        else:
            a = scoring if isinstance(scoring, dict) else json.loads(scoring)
            b = prev if isinstance(prev, dict) else json.loads(prev)
            diff = {k: (b.get(k), a.get(k)) for k in set(a) | set(b) if a.get(k) != b.get(k)}
            if diff:
                report("WARN", "scoring_settings changed vs last season",
                       "; ".join(f"{k}: {v[0]} -> {v[1]}" for k, v in sorted(diff.items())[:10]))
            else:
                report("OK", "scoring_settings identical to last season")

    rows, cols, err = run_query(conn, "SELECT * FROM current_season_config")
    if err:
        report("SKIP", "current_season_config", err)
    else:
        report("INFO", "current_season_config", f"{cols} -> {rows[:2]}")
    return league_id


def pre_rosters(conn, league_id):
    section("2. Rosters (roster_ownership)")
    rows, _, err = run_query(conn, """
        SELECT roster_id, COUNT(*) FROM roster_ownership
        WHERE league_id = %s GROUP BY roster_id ORDER BY roster_id
    """, (league_id,))
    if err:
        report("SKIP", "roster_ownership", err)
        return
    report("OK" if len(rows) == EXPECTED_ROSTERS else "FAIL",
           "rosters present", f"{len(rows)} of {EXPECTED_ROSTERS}")
    small = [(r, n) for r, n in rows if n < 9]
    report("OK" if not small else "FAIL", "each roster >= 9 players",
           "all fine" if not small else f"short: {small}")
    report("INFO", "roster sizes", ", ".join(f"{r}:{n}" for r, n in rows))

    n, err = scalar(conn, "SELECT COUNT(*) FROM roster_ownership WHERE league_id = %s AND owner_name IS NULL", (league_id,))
    if err:
        report("SKIP", "null owner_name", err)
    else:
        report("OK" if n == 0 else "FAIL", "null owner_name", str(n))

    rows, _, err = run_query(conn, """
        SELECT sleeper_player_id, player_name FROM roster_ownership
        WHERE league_id = %s AND nba_player_id IS NULL ORDER BY player_name
    """, (league_id,))
    if err:
        report("SKIP", "unmatched crosswalk players", err)
    elif rows:
        names = ", ".join(f"{r[1] or r[0]}" for r in rows[:15])
        report("WARN", "rostered players with no nba_player_id", f"{len(rows)}: {names}")
    else:
        report("OK", "all rostered players matched to nba_player_id")

    rows, _, err = run_query(conn, """
        SELECT ro.player_name FROM roster_ownership ro
        LEFT JOIN sleeper_player_fantasy_positions fp ON fp.sleeper_player_id = ro.sleeper_player_id
        WHERE ro.league_id = %s AND ro.nba_player_id IS NOT NULL AND fp.sleeper_player_id IS NULL
    """, (league_id,))
    if err:
        report("SKIP", "players missing fantasy positions", err)
    elif rows:
        report("WARN", "matched players with no fantasy_positions rows",
               f"{len(rows)}: {', '.join(str(r[0]) for r in rows[:15])}")
    else:
        report("OK", "all matched players have fantasy_positions")


def pre_matchups(conn, league_id, week, since_minutes):
    section(f"3. Matchups (week {week})")
    rows, _, err = run_query(conn, """
        SELECT roster_id, matchup_id, cardinality(starters),
               starters, EXTRACT(EPOCH FROM (now() - synced_at))/60.0
        FROM sleeper_matchups WHERE league_id = %s AND week = %s ORDER BY roster_id
    """, (league_id, week))
    if err:
        report("SKIP", "sleeper_matchups", err)
        return
    report("OK" if len(rows) == EXPECTED_ROSTERS else "FAIL",
           "matchup rows", f"{len(rows)} of {EXPECTED_ROSTERS}")
    if not rows:
        return

    counts = {}
    for _, mid, *_ in rows:
        counts[mid] = counts.get(mid, 0) + 1
    bad = {m: c for m, c in counts.items() if c != 2}
    report("OK" if not bad else "FAIL", "matchups paired 2-to-2",
           "all pairs" if not bad else f"bad matchup_id counts: {bad}")

    short = [(r, n) for r, _, n, *_ in rows if n != EXPECTED_STARTERS]
    report("OK" if not short else "FAIL", f"starters length == {EXPECTED_STARTERS}",
           "all fine" if not short else f"off: {short}")

    empty = [(r, sum(1 for s in (st or []) if s in ("0", "", None))) for r, _, _, st, _ in rows]
    empty = [(r, n) for r, n in empty if n]
    report("OK" if not empty else "WARN", "empty starter slots",
           "none" if not empty else f"roster:count {empty}")

    stale = [r for r, *_, age in rows if age is not None and since_minutes and float(age) > since_minutes]
    if since_minutes:
        report("OK" if not stale else "WARN", f"synced within {since_minutes} min",
               "all fresh" if not stale else f"stale rosters: {stale}")
    ages = [float(r[-1]) for r in rows if r[-1] is not None]
    if ages:
        report("INFO", "matchup sync age (min)", f"min {min(ages):.0f}, max {max(ages):.0f}")

    rows2, _, err = run_query(conn, """
        SELECT m.roster_id, s.sid
        FROM sleeper_matchups m
        CROSS JOIN LATERAL unnest(m.starters) AS s(sid)
        LEFT JOIN roster_ownership ro
            ON ro.league_id = m.league_id AND ro.roster_id = m.roster_id AND ro.sleeper_player_id = s.sid
        WHERE m.league_id = %s AND m.week = %s AND s.sid NOT IN ('0', '') AND ro.sleeper_player_id IS NULL
    """, (league_id, week))
    if err:
        report("SKIP", "starters on roster", err)
    elif rows2:
        report("FAIL", "starters not on that roster per roster_ownership",
               f"{len(rows2)}: {rows2[:8]}")
    else:
        report("OK", "every starter is on that roster per roster_ownership")

    rows3, _, err = run_query(conn, """
        SELECT COUNT(*), COUNT(DISTINCT roster_id), MAX(synced_at)
        FROM sleeper_matchup_points_snapshots WHERE league_id = %s AND week = %s
    """, (league_id, week))
    if err:
        report("SKIP", "points snapshots", err)
    else:
        n, r, mx = rows3[0]
        report("INFO", "sleeper_matchup_points_snapshots",
               f"{n} rows, {r} rosters, latest {mx} (0 expected before games finish)")


def pre_transactions(conn, league_id):
    section("4. Transactions")
    rows, _, err = run_query(conn, """
        SELECT type, status, COUNT(*) FROM sleeper_transactions
        WHERE league_id = %s GROUP BY type, status ORDER BY 3 DESC
    """, (league_id,))
    if err:
        report("SKIP", "transaction counts (column guess?)", err)
    elif not rows:
        report("INFO", "transactions this league", "none yet")
    else:
        report("INFO", "type/status counts", "; ".join(f"{t}/{s}={n}" for t, s, n in rows))

    mx, err = scalar(conn, "SELECT MAX(created) FROM sleeper_transactions WHERE league_id = %s", (league_id,))
    if err:
        report("SKIP", "latest transaction", err)
    elif mx is None:
        report("INFO", "latest transaction", "none")
    else:
        shown = mx
        if isinstance(mx, (int, float)) and mx > 1e11:  # ms epoch
            from datetime import datetime, timezone
            shown = datetime.fromtimestamp(mx / 1000, tz=timezone.utc).isoformat()
        report("INFO", "latest transaction created", str(shown))


def pre_nba_side(conn, season_id):
    section("5. nba_api-side tables (expected empty/low tonight)")
    checks = [
        ("game_logs rows this season", "SELECT COUNT(DISTINCT game_id) FROM game_logs WHERE season_id = %s", (season_id,)),
        ("team_schedule", "SELECT COUNT(*) FROM team_schedule", ()),
        ("game_fantasy_scores_weekly_effective rows",
         "SELECT COUNT(*) FROM game_fantasy_scores_weekly_effective WHERE season_id = %s", (season_id,)),
        ("gap_reasons", "SELECT COUNT(*) FROM gap_reasons", ()),
    ]
    for label, sql, params in checks:
        n, err = scalar(conn, sql, params)
        if err:
            report("SKIP", label, err)
        else:
            report("INFO", label, str(n))

    n, err = scalar(conn, "SELECT COUNT(*) FROM fantasy_weeks WHERE season_id = %s", (season_id,))
    if err:
        report("SKIP", "fantasy_weeks (column guess?)", err)
    else:
        report("OK" if n == EXPECTED_WEEKS else "FAIL", "fantasy_weeks rows",
               f"{n} (expected {EXPECTED_WEEKS}; regen schema/tables/fantasy_weeks.sql if wrong)")


def probe(conn):
    section("Probe: real column names")
    for t in PROBE_TABLES:
        rows, _, err = run_query(conn, """
            SELECT column_name FROM information_schema.columns
            WHERE table_name = %s ORDER BY ordinal_position
        """, (t,))
        if err:
            report("SKIP", t, err)
        elif not rows:
            report("WARN", t, "not found in information_schema")
        else:
            report("INFO", t, ", ".join(r[0] for r in rows))


def cmd_preflight(args):
    conn = get_connection()
    conn.set_session(readonly=True)

    if args.probe:
        probe(conn)
    league_id = pre_league(conn, args.season_id)
    if league_id:
        pre_rosters(conn, league_id)
        pre_matchups(conn, league_id, args.week, args.since_minutes)
        pre_transactions(conn, league_id)
    pre_nba_side(conn, args.season_id)
    conn.close()

    print("\n--- Summary ---")
    print("  ".join(f"{k}={v}" for k, v in TALLY.items()))
    sys.exit(1 if TALLY["FAIL"] else 0)



# --- fouls: our technical/flagrant counts vs Sleeper's ---

URL = "https://api.sleeper.com/stats/nba/player/{pid}?season_type=regular&season={season}&grouping=week"


OVERRIDES_DDL = """CREATE TABLE IF NOT EXISTS sleeper_foul_overrides (
    player_id integer NOT NULL, game_id text NOT NULL,
    nba_technical integer NOT NULL, nba_flagrant integer NOT NULL,
    sleeper_technical integer NOT NULL, sleeper_flagrant integer NOT NULL,
    first_seen timestamptz NOT NULL DEFAULT now(), last_checked timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (player_id, game_id))"""


def sleeper_games(pid, season):
    """-> {game date (text): (technicals, flagrants)} for the games Sleeper has a stat line for."""
    req = Request(URL.format(pid=pid, season=season), headers={"User-Agent": "two_words-foul-check"})
    with urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    out = {}
    for games in (data or {}).values():
        for g in games if isinstance(games, list) else [games]:
            stats = (g or {}).get("stats") or {}
            if not stats or stats.get("pts") is None and stats.get("min") is None:
                continue   # a line with no stats is a game he did not play
            out[g["date"]] = (int(stats.get("tf") or 0), int(stats.get("ff") or 0))
    return out


def decide(current, override, theirs):
    """One game. current = counts in our table now; override = (nba counts, sleeper counts) stored earlier, or None;
    theirs = Sleeper's counts now. -> (nba counts, action) with action 'none', 'apply' (Sleeper's count should score) or
    'restore' (Sleeper agrees with the NBA again: put the NBA count back and drop the override)."""
    nba = override[0] if override and current == override[1] else current   # an override in effect hides the NBA count
    if nba != theirs:
        return nba, "apply"
    return nba, ("restore" if override else "none")


def cmd_fouls(args):
    season = args.season_id[1:]
    today = date.today().isoformat()

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT league_id FROM sleeper_current_league")
    league = cur.fetchone()[0]
    cur.execute("SELECT to_regclass('sleeper_foul_overrides')")
    has_table = cur.fetchone()[0] is not None
    if args.apply and not has_table:
        cur.execute(OVERRIDES_DDL)
        has_table = True
    overrides = {}
    if has_table:
        cur.execute("SELECT player_id, game_id, nba_technical, nba_flagrant, sleeper_technical, sleeper_flagrant FROM sleeper_foul_overrides")
        overrides = {(p, g): ((nt, nf), (st, sf)) for p, g, nt, nf, st, sf in cur.fetchall()}

    # our counts per (player, game date); a game with no row in the fouls table counts as 0 / 0
    cur.execute("""SELECT g.player_id, g.game_date, g.game_id, COALESCE(t.technical_fouls, 0), COALESCE(t.flagrant_fouls, 0), t.player_id IS NOT NULL
                   FROM game_logs g LEFT JOIN player_technical_flagrant_fouls t ON t.player_id = g.player_id AND t.game_id = g.game_id
                   WHERE g.season_id = %s""", (args.season_id,))
    ours = {}
    for pid, gd, gid, tf, ff, has_row in cur.fetchall():
        ours.setdefault(pid, {})[gd.isoformat()] = (gid, (int(tf), int(ff)), has_row)

    cur.execute("""SELECT DISTINCT t.player_id FROM player_technical_flagrant_fouls t JOIN game_logs g ON g.player_id = t.player_id AND g.game_id = t.game_id
                   WHERE g.season_id = %s""", (args.season_id,))
    wanted = {r[0] for r in cur.fetchall()} | {p for p, _g in overrides}
    cur.execute("SELECT DISTINCT nba_player_id FROM roster_ownership WHERE league_id = %s AND nba_player_id IS NOT NULL", (league,))
    wanted |= {r[0] for r in cur.fetchall()}
    if args.all_players:
        wanted |= set(ours)

    cur.execute("SELECT nba_player_id, sleeper_player_id FROM sleeper_player_crosswalk WHERE nba_player_id IS NOT NULL")
    sleeper_id = {n: s for n, s in cur.fetchall()}
    cur.execute("SELECT player_id, full_name FROM nba_players")
    name = dict(cur.fetchall())
    cur.execute("SELECT nba_player_id, game_id, week_number, roster_id, slot FROM nba_lock_decisions WHERE league_id = %s AND season_id = %s", (league, args.season_id))
    locks = {(n, g): (w, r, s) for n, g, w, r, s in cur.fetchall()}

    todo = sorted(p for p in wanted if p in ours)
    no_id = [name.get(p, p) for p in todo if sleeper_id.get(p) is None]
    fetch = [p for p in todo if sleeper_id.get(p) is not None]

    def get(pid):
        try:
            return pid, sleeper_games(sleeper_id[pid], season), None
        except Exception as e:
            return pid, None, str(e)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(get, fetch))

    diffs, restores, failed, games_compared = [], [], [], 0
    for pid, theirs, err in results:
        if err:
            failed.append(f"{name.get(pid, pid)} ({err})")
            continue
        for gd, (gid, current, has_row) in ours[pid].items():
            if gd not in theirs or gd >= today:
                continue
            games_compared += 1
            nba, action = decide(current, overrides.get((pid, gid)), theirs[gd])
            if action == "apply":
                diffs.append((gd, pid, gid, nba, theirs[gd], current, has_row))
            elif action == "restore":
                restores.append((gd, pid, gid, nba, current))

    print(f"season {args.season_id}: {len(fetch)} players, {games_compared} games compared with Sleeper's stat lines\n")
    if diffs:
        print(f"{'date':<11}{'player':<26}{'game':<12}{'NBA T/F':<10}{'Sleeper T/F':<13}{'score change':<14}{'state':<12}locked?")
        for gd, pid, gid, nba, theirs, current, has_row in sorted(diffs):
            lk = locks.get((pid, gid))
            state = "in effect" if current == theirs else "to apply"
            print(f"{gd:<11}{str(name.get(pid, pid))[:25]:<26}{gid:<12}{f'{nba[0]}/{nba[1]}':<10}{f'{theirs[0]}/{theirs[1]}':<13}"
                  f"{f'{2.0 * (sum(nba) - sum(theirs)):+.2f}':<14}{state:<12}{f'wk {lk[0]} roster {lk[1]} {lk[2]}' if lk else ''}")
    for gd, pid, gid, nba, current in sorted(restores):
        print(f"{gd:<11}{str(name.get(pid, pid))[:25]:<26}{gid:<12}Sleeper now agrees with the NBA ({nba[0]}/{nba[1]}); override no longer needed")
    pending = [d for d in diffs if d[5] != d[4]]
    print(f"\n{len(diffs)} game(s) where Sleeper's foul count differs from the NBA's: {len(diffs) - len(pending)} already scored Sleeper's way, {len(pending)} to apply"
          + (f"; {len(restores)} to restore" if restores else ""))
    if no_id:
        print(f"no Sleeper id for {len(no_id)} player(s), not checked: {', '.join(map(str, no_id[:12]))}{' ...' if len(no_id) > 12 else ''}")
    if failed:
        print(f"request failed for {len(failed)} player(s): {'; '.join(failed[:5])}{' ...' if len(failed) > 5 else ''}")

    if not args.apply:
        if pending or restores:
            print("nothing written (run with --apply to make Sleeper's count the one that scores)")
        cur.close(); conn.close()
        return

    for gd, pid, gid, nba, theirs, current, has_row in diffs:
        if current != theirs:
            if has_row:
                cur.execute("UPDATE player_technical_flagrant_fouls SET technical_fouls = %s, flagrant_fouls = %s WHERE player_id = %s AND game_id = %s",
                            (theirs[0], theirs[1], pid, gid))
            else:   # Sleeper has a foul the NBA play-by-play scan did not find
                cur.execute("INSERT INTO player_technical_flagrant_fouls (player_id, game_id, technical_fouls, flagrant_fouls) VALUES (%s, %s, %s, %s)",
                            (pid, gid, theirs[0], theirs[1]))
        cur.execute("""INSERT INTO sleeper_foul_overrides (player_id, game_id, nba_technical, nba_flagrant, sleeper_technical, sleeper_flagrant)
                       VALUES (%s, %s, %s, %s, %s, %s)
                       ON CONFLICT (player_id, game_id) DO UPDATE SET nba_technical = EXCLUDED.nba_technical, nba_flagrant = EXCLUDED.nba_flagrant,
                           sleeper_technical = EXCLUDED.sleeper_technical, sleeper_flagrant = EXCLUDED.sleeper_flagrant, last_checked = now()""",
                    (pid, gid, nba[0], nba[1], theirs[0], theirs[1]))
    for gd, pid, gid, nba, current in restores:
        if current != nba:
            cur.execute("UPDATE player_technical_flagrant_fouls SET technical_fouls = %s, flagrant_fouls = %s WHERE player_id = %s AND game_id = %s",
                        (nba[0], nba[1], pid, gid))
        cur.execute("DELETE FROM sleeper_foul_overrides WHERE player_id = %s AND game_id = %s", (pid, gid))
    conn.commit()
    print(f"applied: {len(pending)} foul count(s) set to Sleeper's, {len(restores)} restored; {len(diffs)} override(s) on record in sleeper_foul_overrides")
    cur.close(); conn.close()



# --- golden: frozen results for completed data ---

EXPECTED = ROOT / "tests" / "golden" / "expected.json"


FULL_ROWS_UP_TO = 400   # results this small are stored row by row so a diff can show what moved


LEAGUE = "(SELECT league_id FROM sleeper_current_league)"


QUERIES = {
    "season_game_scores": """SELECT season_id, count(*), round(sum(fantasy_score)::numeric, 2) FROM game_fantasy_scores_weekly_effective
                             WHERE season_id < '22026' GROUP BY 1 ORDER BY 1""",
    "current_season_weeks_1_2_scores": """SELECT week_number, count(*), round(sum(fantasy_score)::numeric, 2) FROM game_fantasy_scores_weekly_effective
                             WHERE season_id = '22026' AND week_number IN (1, 2) GROUP BY 1 ORDER BY 1""",
    "season_stats": """SELECT season_id, count(*), sum(games_played), round(avg(avg_fantasy_score)::numeric, 4), round(avg(stddev_fantasy_score)::numeric, 4)
                       FROM player_season_fantasy_stats WHERE season_id < '22026' GROUP BY 1 ORDER BY 1""",
    "lock_signal_counts": """SELECT season_id, player_stats_source, lock_signal, count(*) FROM game_lock_signal
                             WHERE season_id < '22026' GROUP BY 1, 2, 3 ORDER BY 1, 2, 3""",
    "lock_bar_sums": """SELECT season_id, count(*), round(sum(lock_bar)::numeric, 2), round(sum(percentage_to_lock)::numeric, 2) FROM game_lock_signal
                        WHERE season_id < '22026' GROUP BY 1 ORDER BY 1""",
    "weeks_1_2_locks": f"""SELECT week_number, roster_id, slot, player_name, game_id, round(fantasy_score::numeric, 2) FROM nba_lock_decisions
                           WHERE league_id = {LEAGUE} AND week_number IN (1, 2) ORDER BY 1, 2, 3""",
    "weeks_1_2_totals": f"""SELECT week_number, roster_id, round(final_points::numeric, 2), status, round(explained_diff::numeric, 2) FROM sleeper_roster_week_totals
                            WHERE league_id = {LEAGUE} AND week_number IN (1, 2) ORDER BY 1, 2""",
    "weeks_1_2_reconciliation": f"""SELECT week_number, roster_id, reconciled, checksum_status FROM nba_week_reconciliation
                                    WHERE league_id = {LEAGUE} AND week_number IN (1, 2) ORDER BY 1, 2""",
}


def canon(v):
    if isinstance(v, Decimal):
        return round(float(v), 4)
    if isinstance(v, float):
        return round(v, 4)
    if isinstance(v, (date, datetime)):
        return str(v)
    return v


def run_queries(cur):
    out = {}
    for name, sql in QUERIES.items():
        try:
            cur.execute(sql)
            rows = [[canon(c) for c in r] for r in cur.fetchall()]
        except Exception as e:
            cur.connection.rollback()
            cur.execute("SET TRANSACTION READ ONLY")
            out[name] = {"error": f"{type(e).__name__}: {str(e).splitlines()[0]}"}
            continue
        entry = {"rows": len(rows), "digest": hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()[:16]}
        if len(rows) <= FULL_ROWS_UP_TO:
            entry["data"] = rows
        out[name] = entry
    return out


def invariants(cur):
    """[(name, ok, message)] against fixed answers."""
    res = []
    cur.execute("SELECT lock_bar(40, 10, 35, 0.5), lock_bar(20, 5, 35, 0.5)")
    a, b = (float(x) for x in cur.fetchone())
    res.append(("lock_bar function", abs(a - 45) < 1e-6 and abs(b - 35) < 1e-6, f"lock_bar(40,10)={a}, lock_bar(20,5)={b} (expected 45 and 35)"))
    cur.execute(f"""SELECT week_number, count(*), count(*) FILTER (WHERE reconciled) FROM nba_week_reconciliation
                    WHERE league_id = {LEAGUE} AND week_number IN (1, 2) GROUP BY 1 ORDER BY 1""")
    got = cur.fetchall()
    res.append(("weeks 1-2 reconcile", got == [(1, 10, 10), (2, 10, 10)], f"{got} (expected [(1, 10, 10), (2, 10, 10)])"))
    path = ROOT / "data" / "app_screenshots" / "week2_slots.csv"
    if path.exists():
        cur.execute(f"SELECT roster_id, slot, round(fantasy_score::numeric, 2) FROM nba_lock_decisions WHERE league_id = {LEAGUE} AND week_number = 2")
        db = {(r, s): float(f) for r, s, f in cur.fetchall()}
        bad = [f"roster {r['roster_id']} {r['slot']}: app {r['score']} vs db {db.get((int(r['roster_id']), r['slot']))}"
               for r in csv.DictReader(open(path))
               if r["player"] != "EMPTY" and abs(db.get((int(r["roster_id"]), r["slot"]), -999) - float(r["score"])) > 0.011]
        res.append(("week 2 vs app screenshots", not bad, "all slots match" if not bad else "; ".join(bad[:5])))
    else:
        res.append(("week 2 vs app screenshots", False, f"{path} is missing"))
    return res


def cmd_golden(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SET TRANSACTION READ ONLY")
    got = run_queries(cur)
    errors = {k: v["error"] for k, v in got.items() if "error" in v}
    inv = invariants(cur)
    cur.close(); conn.close()

    if args.record:
        if errors:
            raise SystemExit("cannot record; these queries failed: " + "; ".join(f"{k}: {v}" for k, v in errors.items()))
        if EXPECTED.exists() and not args.force:
            raise SystemExit(f"{EXPECTED} exists; use --record --force only after a change you meant to make")
        EXPECTED.parent.mkdir(parents=True, exist_ok=True)
        EXPECTED.write_text(json.dumps({"recorded": datetime.now().isoformat(timespec="seconds"), "queries": got}, indent=1, sort_keys=True))
        print(f"recorded {len(got)} frozen results to {EXPECTED}")
        for name, entry in got.items():
            print(f"  {name:<34} {entry['rows']:>5} rows")
        bad_inv = [n for n, ok, _m in inv if not ok]
        if bad_inv:
            print("WARNING: recorded, but these invariants are not true right now: " + ", ".join(bad_inv))
        return

    if not EXPECTED.exists():
        raise SystemExit(f"{EXPECTED} not found; run --record first (on a database you trust)")
    exp = json.loads(EXPECTED.read_text())["queries"]
    failures = 0
    print(f"golden checks against the results recorded {json.loads(EXPECTED.read_text())['recorded']}\n")
    for name in QUERIES:
        e, g = exp.get(name), got[name]
        if "error" in g:
            print(f"FAIL  {name}: query failed ({g['error']})")
            failures += 1
        elif e is None:
            print(f"FAIL  {name}: not in the recorded file; re-record on purpose")
            failures += 1
        elif e["digest"] == g["digest"]:
            print(f"PASS  {name:<34} {g['rows']} rows identical")
        else:
            failures += 1
            print(f"FAIL  {name}: {e['rows']} rows recorded, {g['rows']} now")
            if "data" in e and "data" in g:
                old, new = {json.dumps(r) for r in e["data"]}, {json.dumps(r) for r in g["data"]}
                for r in sorted(old - new)[:5]:
                    print(f"        was: {r}")
                for r in sorted(new - old)[:5]:
                    print(f"        now: {r}")
    for name, ok, msg in inv:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<34} {msg if not ok else ''}")
        failures += 0 if ok else 1
    try:
        r = subprocess.run([sys.executable, str(ROOT / "tests" / "test_lineup_fit.py")], capture_output=True, text=True, timeout=120)
        ok = r.returncode == 0
        print(f"{'PASS' if ok else 'FAIL'}  unit tests (lineup_fit)            {'' if ok else (r.stdout + r.stderr).strip().splitlines()[-3:]}")
        failures += 0 if ok else 1
    except Exception as e:
        print(f"FAIL  unit tests (lineup_fit): {e}")
        failures += 1
    print(f"\n{'ALL GOLDEN CHECKS PASS' if not failures else str(failures) + ' GOLDEN CHECK(S) FAILED'}")
    sys.exit(1 if failures else 0)


# --- cascade: what every DROP ... CASCADE in the repo would take down ---

DROP_RE = re.compile(r"DROP\s+(MATERIALIZED\s+VIEW|VIEW|TABLE|FUNCTION)\s+(?:IF\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_.]*)", re.I)

REL_DEPENDENTS = """
WITH RECURSIVE dep(oid, name, kind, depth) AS (
    SELECT c.oid, c.relname::text, c.relkind::text, 0 FROM pg_class c WHERE c.relname = %(n)s AND c.relnamespace = 'public'::regnamespace
    UNION
    SELECT dc.oid, dc.relname::text, dc.relkind::text, dep.depth + 1 FROM dep
      JOIN pg_depend d ON d.refobjid = dep.oid AND d.classid = 'pg_rewrite'::regclass
      JOIN pg_rewrite r ON r.oid = d.objid
      JOIN pg_class dc ON dc.oid = r.ev_class
     WHERE dc.oid <> dep.oid)
SELECT name, kind, depth FROM dep WHERE depth > 0 ORDER BY depth, name"""
FK_REFERENCERS = """
SELECT DISTINCT fc.relname::text FROM pg_constraint k JOIN pg_class fc ON fc.oid = k.conrelid
WHERE k.contype = 'f' AND k.confrelid = (SELECT oid FROM pg_class WHERE relname = %(n)s AND relnamespace = 'public'::regnamespace)"""
FUNC_DEPENDENTS = """
SELECT DISTINCT dc.relname::text, dc.relkind::text FROM pg_proc p
  JOIN pg_depend d ON d.refobjid = p.oid AND d.classid = 'pg_rewrite'::regclass
  JOIN pg_rewrite r ON r.oid = d.objid JOIN pg_class dc ON dc.oid = r.ev_class
WHERE p.proname = %(n)s AND p.pronamespace = 'public'::regnamespace"""
KIND = {"v": "view", "m": "matview", "r": "table", "p": "table"}


def find_drops(only):
    hits = []
    for base in ("models", "schema", "scripts"):
        for path in sorted((ROOT / base).rglob("*.sql")):
            rel = str(path.relative_to(ROOT))
            if only and only not in rel:
                continue
            for i, line in enumerate(path.read_text().splitlines(), 1):
                if line.lstrip().startswith("--") or "CASCADE" not in line.upper():
                    continue
                m = DROP_RE.search(line)
                if m:
                    hits.append((rel, i, m.group(1).upper().split()[0] if "MATERIALIZED" not in m.group(1).upper() else "MATVIEW", m.group(2)))
    return hits


def cmd_cascade(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SET TRANSACTION READ ONLY")
    results = []
    for rel, line, kind, name in find_drops(args.only):
        name = name.split(".")[-1]
        deps, fks, exists = [], [], True
        if kind == "FUNCTION":
            cur.execute("SELECT 1 FROM pg_proc WHERE proname = %(n)s AND pronamespace = 'public'::regnamespace", {"n": name})
            exists = cur.fetchone() is not None
            if exists:
                cur.execute(FUNC_DEPENDENTS, {"n": name})
                deps = [(n, KIND.get(k, k), 1) for n, k in cur.fetchall()]
        else:
            cur.execute("SELECT 1 FROM pg_class WHERE relname = %(n)s AND relnamespace = 'public'::regnamespace", {"n": name})
            exists = cur.fetchone() is not None
            if exists:
                cur.execute(REL_DEPENDENTS, {"n": name})
                deps = [(n, KIND.get(k, k), d) for n, k, d in cur.fetchall()]
                if kind == "TABLE":
                    cur.execute(FK_REFERENCERS, {"n": name})
                    fks = [r[0] for r in cur.fetchall()]
        label = "absent" if not exists else "DATA" if kind == "TABLE" else "SILENT" if deps else "clean"
        results.append((label, rel, line, kind, name, deps, fks))
    cur.close(); conn.close()

    order = {"DATA": 0, "SILENT": 1, "clean": 2, "absent": 3}
    for label, rel, line, kind, name, deps, fks in sorted(results, key=lambda r: (order[r[0]], r[1], r[2])):
        print(f"{label:<7} {rel}:{line}  DROP {kind} {name}")
        for n, k, d in deps:
            print(f"          takes down ({'directly' if d == 1 else 'via depth ' + str(d)}): {k} {n}")
        for f in fks:
            print(f"          foreign key from table {f} (constraint only)")
    counts = {k: sum(1 for r in results if r[0] == k) for k in order}
    print(f"\n{len(results)} CASCADE drops: " + ", ".join(f"{v} {k}" for k, v in counts.items()))


# --- main ---

def main():
    ap = argparse.ArgumentParser(description="Read-only accuracy checks.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("audit", help="box scores vs official team results, stored in nba_game_log_audit")
    p.add_argument("--season-id", default="22026")
    p.set_defaults(fn=cmd_audit)

    p = sub.add_parser("schedule", help="warn when the NBA schedule has grown since the last check")
    p.add_argument("--season-id", required=True)
    p.add_argument("--no-write", action="store_true", help="do not record this check")
    p.set_defaults(fn=cmd_schedule)

    p = sub.add_parser("week", help="each slot's Sleeper points vs the player's real games, for one week")
    p.add_argument("--week", type=int, default=1)
    p.add_argument("--season-id", default="22026")
    p.add_argument("--roster-id", type=int, help="only this roster")
    p.set_defaults(fn=cmd_week)

    p = sub.add_parser("live", help="stored rosters, matchups and transactions vs a fresh Sleeper pull")
    p.add_argument("--week", type=int, default=1)
    p.set_defaults(fn=cmd_live)

    p = sub.add_parser("season", help="season-to-date check of every data layer")
    p.add_argument("--season-id", default="22026")
    p.set_defaults(fn=cmd_season)

    p = sub.add_parser("preflight", help="season-opener / any-week preflight validator")
    p.add_argument("--season-id", default="22026")
    p.add_argument("--week", type=int, default=1)
    p.add_argument("--since-minutes", type=int, default=None, help="WARN if matchup rows were synced longer ago than this")
    p.add_argument("--probe", action="store_true", help="print real column names for guessed tables")
    p.set_defaults(fn=cmd_preflight)

    p = sub.add_parser("fouls", help="compare our foul counts with Sleeper's; --apply makes Sleeper's count win")
    p.add_argument("--season-id", default="22026")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--all-players", action="store_true", help="also check every player with a box score this season (slower)")
    p.set_defaults(fn=cmd_fouls)

    p = sub.add_parser("golden", help="frozen results for completed data")
    p.add_argument("--record", action="store_true", help="write tests/golden/expected.json from the database as it is now")
    p.add_argument("--force", action="store_true", help="allow --record to overwrite an existing file")
    p.set_defaults(fn=cmd_golden)

    p = sub.add_parser("cascade", help="what every DROP ... CASCADE in the repo would take down")
    p.add_argument("--only", help="only .sql files whose path contains this text")
    p.set_defaults(fn=cmd_cascade)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
