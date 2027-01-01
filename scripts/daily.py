"""scripts/daily.py - the automated morning routine, its health check, and the launchd schedule. Run from the project root:

    python scripts/daily.py run [--date YYYY-MM-DD] [--lite] [--keep-going] [--backup] [--lookback N] [--dry-run]
    python scripts/daily.py health [--season-id 22026] [--notify] [--alert TEXT]
    python scripts/daily.py schedule --print | --install | --uninstall | --status

run: one-command routine for the live season. Each step is its own subprocess, in order (the ORDER MATTERS, docs/runbook.md); the
run stops at the first failure so a broken load cannot feed the next step, logs everything to scripts/logs/daily_<date>.log, and ends
with the independent verifier, the preflight and the health summary. <date> defaults to YESTERDAY in America/Chicago (run it in the
morning and it loads last night's games). The week comes from fantasy_weeks. A game-log run that fails on an unknown rookie is healed
(ingest_nba.py players IDS) and re-run; a failed step marked retry runs once more after a pause. --lite is the hourly game-night run
(game logs, fouls, sleeper sync, lock inference). --lookback re-pulls that many days before the game date (default 2; 10 on Monday
mornings, which re-checks the week that just closed; 0 for --lite). Overlapping runs skip themselves (lock file).
The database comes from the DB_NAME environment variable (default two_words); every step, including the psql ones, uses it, so the
whole routine can be tried on a copy of the database.

health: GREEN / YELLOW / RED per area and overall; exit 1 only on RED.
  game logs   the last `verify.py audit` run (nba_game_log_audit): any check with issues is RED
  foul scan   played games not yet scanned for technical/flagrant fouls: RED if any (excluding today's)
  sleeper     age of the newest matchup snapshot: YELLOW over 6 hours, RED over 24
  lock flags  Sleeper's own lock flags for the current week: YELLOW if not refreshed for 6 hours (RED 24), or if a flagged game
              cannot be matched to an NBA game (RED)
  injuries    Sleeper injury feed (sleeper_injury_runs): YELLOW if not read for 30 h, RED after 72 h
  players     rostered players without an NBA id: RED if any
  weeks       closed weeks (nba_week_reconciliation): RED if a team's locked games do not add up to Sleeper's final score;
              YELLOW if scores add up but the lock choice is not proven (several combinations fit)
  --notify  also shows a Mac notification when something needs you (any RED, or YELLOW on sleeper / lock flags); it speaks only when
            that set CHANGES (and once when it clears), so an hourly run never repeats itself. --alert TEXT notifies right away.

schedule: launchd jobs on this Mac: morning = `run` once a day at 08:30; lite = `run --lite` every hour. Runs only while the Mac is
awake; launchd runs a missed morning run when it wakes. Logs: scripts/logs/launchd_*.log
"""
import argparse
import os
import plistlib
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from common import get_connection

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
LOG_DIR = SCRIPTS / "logs"
PY = sys.executable
DB_NAME = os.environ.get("DB_NAME", "two_words")
PSQL = ["psql", "-d", DB_NAME]    # the same database as common.get_connection(), so a test run never touches another one
MY_ROSTER_ID = 8  # sweetdiddlydee -- used by the lock report and scout smoke tests
TZ = ZoneInfo("America/Chicago")
# Steps that call stats.nba.com get one retry after a pause (it times out under load).
RETRY_PAUSE_SECONDS = 60



# --- run: look up the week, build the step list ---

def current_week(today):
    """(season_id, week_number or None) for the live season."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT season_id FROM current_season_config ORDER BY updated_at DESC LIMIT 1")
    season_id = cur.fetchone()[0]
    cur.execute("SELECT week_number FROM fantasy_weeks WHERE season_id = %s AND %s BETWEEN week_start_date AND week_end_date",
                (season_id, today))
    row = cur.fetchone()
    cur.close()
    conn.close()
    return season_id, (row[0] if row else None)


def unmatched_rostered_count():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM roster_ownership WHERE nba_player_id IS NULL")
    n = cur.fetchone()[0]
    cur.close()
    conn.close()
    return n


def build_steps(game_date, season_id, week, run_crosswalk, lookback=2):
    """lookback: days before game_date that the game-log and team-schedule loaders re-pull, so a stat the NBA
    corrects a day or two later overwrites the saved number. 0 = game_date only (the hourly lite run)."""
    start = (date.fromisoformat(game_date) - timedelta(days=lookback)).isoformat() if lookback else game_date
    window = [start, game_date] if lookback else [game_date]
    wk = ["--week", str(week)] if week else ["--week", "1"]
    sid = str(season_id)
    return [
        # --- NBA: schedule, players, box scores, fouls (steps marked True retry once: stats.nba.com times out under load)
        ("season schedule (full, incl. upcoming)", [PY, "scripts/ingest_nba.py", "season", "--write"], True),
        ("team schedule (played games)", [PY, "scripts/ingest_nba.py", "schedule", *window], True),
        ("schedule growth check (in log)", [PY, "scripts/verify.py", "schedule", "--season-id", sid], False),
        ("tables (additive)", [*PSQL, "-f", "schema/tables.sql"], False),
        ("league views (additive)", [*PSQL, "-f", "schema/league_views.sql"], False),
        ("refresh b2b flags", [*PSQL, "-c", "REFRESH MATERIALIZED VIEW team_schedule_b2b_flags"], False),
        ("fantasy_weeks (additive)", [*PSQL, "-f", "schema/fantasy_weeks.sql"], False),
        ("load players (static list)", [PY, "scripts/ingest_nba.py", "players"], False),
        ("game logs", [PY, "scripts/ingest_nba.py", "games", *window], True),
        # a closed week that does not reconcile may hold an NBA correction made after the lookback above: re-load that week once
        ("re-pull weeks that do not reconcile", [PY, "scripts/locks.py", "repull", "--season-id", sid], False),
        ("technical/flagrant foul scan", [PY, "scripts/backfill_nba.py", "fouls", "--season-id", sid], True),
        # Sleeper scores from its own foul counts; where they differ from the NBA play-by-play, Sleeper's count is the one that scores
        ("align foul counts with Sleeper", [PY, "scripts/verify.py", "fouls", "--season-id", sid, "--apply"], True),
        ("apply foul penalties to stored scores", [*PSQL, "-c",
            "UPDATE game_fantasy_scores_weekly_effective t SET fantasy_score = f.fantasy_score "
            "FROM game_fantasy_scores_weekly_full f WHERE t.game_id = f.game_id AND t.player_id = f.player_id "
            f"AND t.season_id = '{sid}' AND t.fantasy_score IS DISTINCT FROM f.fantasy_score"], True),
        ("log score corrections", [PY, "scripts/locks.py", "corrections"], False),
        ("audit game logs", [PY, "scripts/verify.py", "audit", "--season-id", sid], False),
        # --- Sleeper: rosters, matchups, locks
        *([("sleeper crosswalk", [PY, "scripts/ingest_sleeper.py", "crosswalk"], False)] if run_crosswalk else []),
        ("sleeper sync", [PY, "scripts/ingest_sleeper.py", "daily"], False),
        ("refresh scores saved in nba_lock_decisions", [*PSQL, "-c",
            "UPDATE nba_lock_decisions d SET fantasy_score = e.fantasy_score FROM game_fantasy_scores_weekly_effective e "
            "WHERE e.game_id = d.game_id AND e.player_id = d.nba_player_id AND d.fantasy_score IS DISTINCT FROM e.fantasy_score"], False),
        ("sleeper injury status", [PY, "scripts/ingest_sleeper.py", "status"], False),
        ("sleeper lock flags", [PY, "scripts/ingest_sleeper.py", "flags", "--season-id", sid], False),
        ("infer locks from sleeper snapshots", [PY, "scripts/locks.py", "infer", "--season-id", sid], False),
        ("fill player_scores from proven locks", [PY, "scripts/locks.py", "player-scores", "--season-id", sid], False),
        ("standings vs Sleeper", [PY, "scripts/league_reports.py", "standings", "--check"], False),
        ("independent verify", [PY, "scripts/verify.py", "live", *wk], False),
        # --- current teams, then the report smoke tests (output goes to the log)
        ("current teams (nba_api snapshot)", [PY, "scripts/ingest_nba.py", "teams", "--write"], True),
        ("lock signal check (in log)", [*PSQL, "-c", "SELECT player_stats_source, lock_signal, COUNT(*) FROM game_lock_signal "
                                        f"WHERE season_id = '{sid}' GROUP BY 1,2 ORDER BY 1,2"], False),
        ("faab balances (in log)", [*PSQL, "-c", "SELECT roster_id, owner_name, budget, budget_used, remaining, other_budget_movement "
                                    f"FROM sleeper_faab_balance WHERE season = '{sid[1:]}' ORDER BY roster_id"], False),
        ("waiver finder smoke (in log)", [PY, "scripts/roster_tools.py", "free-agents", "--season-id", sid, "--limit", "5"], False),
        ("bid advisor smoke (in log)", [PY, "scripts/roster_tools.py", "bids", "--season-id", sid, "--limit", "5"], False),
        ("my lock report smoke (in log)", [PY, "scripts/lock_report.py", "--roster-id", str(MY_ROSTER_ID), "--season-id", sid], False),
        ("opponent scout smoke (in log)", [PY, "scripts/league_reports.py", "scout", str(MY_ROSTER_ID), *wk, "--season-id", sid], False),
        ("preflight", [PY, "scripts/verify.py", "preflight", *wk], False),
        ("health summary", [PY, "scripts/daily.py", "health", "--season-id", sid, "--notify"], False),
    ]


FK_MISSING_PLAYER = re.compile(r"Key \(player_id\)=\((\d+)\) is not present in table \"nba_players\"")
MAX_HEAL_ROUNDS = 5
LITE_STEPS = {"game logs", "audit game logs", "view nba_week_reconciliation (additive)", "health summary", "technical/flagrant foul scan",
              "align foul counts with Sleeper", "apply foul penalties to stored scores", "log score corrections", "sleeper crosswalk",
              "sleeper sync", "table nba_lock_decisions (additive)", "refresh scores saved in nba_lock_decisions", "sleeper lock flags",
              "infer locks from sleeper snapshots", "fill player_scores from proven locks", "standings vs Sleeper"}


# --- run: execute a step, heal unknown rookies, retry ---

def run_once(cmd, log):
    """Run a command, tee its output into the log, return (returncode, output)."""
    env = {**os.environ, "PYTHONPATH": str(SCRIPTS)}
    p = subprocess.run(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    log.write(p.stdout)
    log.flush()
    return p.returncode, p.stdout


def run_step(name, cmd, retry, log, heal_players=False):
    """heal_players: for the game-log loader. That script exits 0 even when a game fails, so
    scan its output; if a game failed on an unknown player_id (a rookie missing from
    nba_players), add the player via ingest_nba.py players IDS and re-run, up to MAX_HEAL_ROUNDS.
    Any 'game(s) failed' left over counts as a FAIL."""
    attempts = 2 if retry else 1
    start = time.time()
    for attempt in range(1, attempts + 1):
        log.write(f"\n===== {name} (attempt {attempt}) =====\n$ {' '.join(cmd)}\n")
        log.flush()
        code, out = run_once(cmd, log)
        if heal_players and code == 0:
            for round_no in range(1, MAX_HEAL_ROUNDS + 1):
                if "game(s) failed" not in out:
                    break
                ids = sorted(set(FK_MISSING_PLAYER.findall(out)))
                if not ids:
                    code = 1  # games failed for some other reason
                    break
                log.write(f"\n--- healing round {round_no}: adding unknown players {ids} ---\n")
                add_code, _ = run_once([PY, "scripts/ingest_nba.py", "players", *ids], log)
                if add_code != 0:
                    code = 1
                    break
                print(f"  added unknown player id(s) {', '.join(ids)}; reloading game logs...")
                code, out = run_once(cmd, log)
            if code == 0 and "game(s) failed" in out:
                code = 1
        if code == 0:
            return "OK", time.time() - start
        if attempt < attempts:
            print(f"  {name} failed (exit {code}); retrying in {RETRY_PAUSE_SECONDS}s...")
            time.sleep(RETRY_PAUSE_SECONDS)
    return f"FAIL (exit {code})", time.time() - start


def cmd_run(args):
    now = datetime.now(TZ)
    game_date = args.date or (now.date() - timedelta(days=1)).isoformat()

    if args.dry_run:
        week, run_xw = "<looked up at run time>", "<only if rostered players lack nba_player_id>"
        steps = build_steps(game_date, "<season_id>", None, True)
    else:
        season_id, week = current_week(now.date())
        run_xw = unmatched_rostered_count() > 0
        lookback = args.lookback if args.lookback is not None else (0 if args.lite else 10 if now.weekday() == 0 else 2)
        steps = build_steps(game_date, season_id, week, run_xw, lookback)

    if args.lite:
        steps = [x for x in steps if x[0] in LITE_STEPS]
        at = next((k for k, x in enumerate(steps) if x[0] == "game logs"), 0) + 1
        steps.insert(at, ("game logs (today)", [PY, "scripts/ingest_nba.py", "games", now.date().isoformat()], True))
    print(f"Daily run: game date {game_date}, fantasy week {week}, crosswalk: {run_xw}{', lite' if args.lite else ''}")
    if args.backup:
        steps.insert(0, ("backup", ["bash", "-c", f"mkdir -p ~/backups && pg_dump {DB_NAME} > ~/backups/{DB_NAME}_{now.date()}.sql"], False))

    if args.dry_run:
        for i, (name, cmd, retry) in enumerate(steps, 1):
            print(f"  {i}. {name}: {' '.join(cmd)}{'  [retry once]' if retry else ''}")
        return

    LOG_DIR.mkdir(exist_ok=True)
    import fcntl
    lock = open(LOG_DIR / ".run_daily.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Another daily run is already running; skipping this one.")
        return
    log_path = LOG_DIR / f"daily_{now.date()}.log"
    results = []
    with open(log_path, "a") as log:
        log.write(f"\n######## run started {now.isoformat()} (game date {game_date}) ########\n")
        for name, cmd, retry in steps:
            print(f"-> {name} ...", flush=True)
            status, secs = run_step(name, cmd, retry, log, heal_players=name.startswith("game logs"))
            if name == "game logs (today)" and status.startswith("FAIL"):
                status = "PENDING (retry next run)"   # box score not published yet; the next run and the morning run reload it
            results.append((name, status, secs))
            print(f"   {status} ({secs:.0f}s)")
            if not status.startswith(("OK", "PENDING")) and not args.keep_going:
                print(f"\nStopped at '{name}'. See {log_path}")
                subprocess.run([PY, "scripts/daily.py", "health", "--alert", f"daily run stopped at '{name}'"], cwd=ROOT, check=False)
                break

    print("\n--- Summary ---")
    for name, status, secs in results:
        print(f"  {status:<14} {name} ({secs:.0f}s)")
    print(f"Full log: {log_path}")
    sys.exit(0 if all(s.startswith(("OK", "PENDING")) for _, s, _ in results) and len(results) == len(steps) else 1)



# --- health: one glance at every area ---

ORDER = {"GREEN": 0, "YELLOW": 1, "RED": 2}


def gather(cur, season_id, today, now):
    """-> list of (area, level, message)."""
    out = []
    cur.execute("""SELECT check_name, issues, pending FROM nba_game_log_audit
                   WHERE season_id = %s AND run_at = (SELECT MAX(run_at) FROM nba_game_log_audit WHERE season_id = %s)""",
                (season_id, season_id))
    audit = cur.fetchall()
    if not audit:
        out.append(("game logs", "RED", "audit has never run"))
    else:
        from verify import SOFT_CHECKS as soft   # one definition of which audit checks are notes
        bad = [f"{n} ({i})" for n, i, _ in audit if i and n not in soft]
        notes = [f"{n} ({i})" for n, i, _ in audit if i and n in soft]
        pend = sum(p for _, _, p in audit)
        out.append(("game logs", "RED" if bad else "YELLOW" if notes else "GREEN",
                    ("issues: " + ", ".join(bad)) if bad else (f"{len(audit)} checks run" + (f", note: {', '.join(notes)} (minute total off, or a short bench, in the NBA's own box score)" if notes else " clear")
                                                                 + (f", {pend} pending today" if pend else ""))))
    cur.execute("""SELECT COUNT(DISTINCT ts.game_id), COUNT(DISTINCT l.game_id) FROM team_schedule ts
                   LEFT JOIN technical_flagrant_scan_log l ON l.game_id = ts.game_id
                   WHERE ts.season_id = %s AND ts.wl IS NOT NULL AND ts.game_date < %s""", (season_id, today))
    played, scanned = cur.fetchone()
    out.append(("foul scan", "GREEN" if played == scanned else "RED", f"{scanned} of {played} played games scanned"))
    cur.execute("SELECT to_regclass('game_log_changes')")
    if cur.fetchone()[0]:
        cur.execute("""SELECT COUNT(DISTINCT game_id || '/' || player_id), COUNT(DISTINCT game_id) FROM game_log_changes
                       WHERE changed_at > now() - interval '24 hours'""")
        lines, games = cur.fetchone()
        out.append(("corrections", "GREEN", f"{lines} player line(s) in {games} game(s) corrected by the NBA in the last 24 h"))
    cur.execute("SELECT MAX(synced_at) FROM sleeper_matchup_points_snapshots")
    last = cur.fetchone()[0]
    if last is None:
        out.append(("sleeper", "RED", "no snapshots"))
    else:
        hours = (now - last).total_seconds() / 3600
        out.append(("sleeper", "GREEN" if hours <= 6 else "YELLOW" if hours <= 24 else "RED", f"newest snapshot {hours:.1f} h old"))
    cur.execute("SELECT to_regclass('sleeper_lock_flags'), to_regclass('sleeper_game_map')")
    if all(cur.fetchone()):
        cur.execute("""SELECT w.week_number, COUNT(f.*), MAX(f.last_seen_at), COUNT(*) FILTER (WHERE m.nba_game_id IS NULL AND f.slot IS NOT NULL)
                       FROM fantasy_weeks w
                       LEFT JOIN sleeper_lock_flags f ON f.week_number = w.week_number AND f.season_id = w.season_id
                       LEFT JOIN sleeper_game_map m ON m.sleeper_game_id = f.sleeper_game_id
                       WHERE w.season_id = %s AND %s BETWEEN w.week_start_date AND w.week_end_date GROUP BY w.week_number""", (season_id, today))
        row = cur.fetchone()
        if row:
            wk, n, seen, unmatched = row
            hours = (now - seen).total_seconds() / 3600 if seen else None
            level = "RED" if unmatched or (hours is not None and hours > 24) else "YELLOW" if hours is not None and hours > 6 else "GREEN"
            msg = f"week {wk}: {n} locked starter(s) read from Sleeper" + (f", newest {hours:.1f} h old" if hours is not None else "")
            msg += f", {unmatched} on a game not matched to an NBA game" if unmatched else ""
            out.append(("lock flags", level, msg))
    cur.execute("SELECT to_regclass('sleeper_injury_runs')")
    if cur.fetchone()[0]:
        cur.execute("SELECT MAX(fetched_at), (SELECT flagged FROM sleeper_injury_runs ORDER BY fetched_at DESC LIMIT 1) FROM sleeper_injury_runs")
        got, flagged = cur.fetchone()
        if got is None:
            out.append(("injuries", "YELLOW", "injury feed has never run"))
        else:
            hrs = (now - got).total_seconds() / 3600
            out.append(("injuries", "GREEN" if hrs <= 30 else "YELLOW" if hrs <= 72 else "RED", f"{flagged} player(s) listed, feed read {hrs:.0f} h ago"))
    cur.execute("SELECT COUNT(*) FROM roster_ownership WHERE nba_player_id IS NULL")
    n = cur.fetchone()[0]
    out.append(("players", "GREEN" if n == 0 else "RED", f"{n} rostered player(s) without an NBA id"))
    cur.execute("""SELECT week_number, COUNT(*), COUNT(*) FILTER (WHERE reconciled),
                          COUNT(*) FILTER (WHERE checksum_status IN ('unique', 'offset', 'ruling')),
                          COUNT(*) FILTER (WHERE reconciled AND explained_diff <> 0)
                   FROM nba_week_reconciliation WHERE season_id = %s GROUP BY week_number ORDER BY week_number""", (season_id,))
    for week, teams, ok, proven, explained in cur.fetchall():
        level = "RED" if ok < teams else "GREEN" if proven == teams else "YELLOW"
        msg = f"{ok}/{teams} teams add up to Sleeper's total; lock choice proven for {proven}/{teams}" + (f"; {explained} differ only by a later NBA stat correction or a commissioner ruling" if explained else "")
        out.append((f"week {week}", level, msg))
    return out


ALERT_YELLOW = ("sleeper", "lock flags", "injuries")   # yellow in these areas needs you; the minutes note and the like do not
STATE = Path(__file__).resolve().parent / "logs" / ".health_notified"


def push(title, text):
    """Mac notification; silently does nothing off a Mac or outside a login session."""
    try:
        subprocess.run(["osascript", "-e", "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run",
                        title, text], timeout=20, check=False)
    except Exception:
        pass


def notify(rows):
    alerts = [(a, lvl, m) for a, lvl, m in rows if lvl == "RED" or (lvl == "YELLOW" and a in ALERT_YELLOW)]
    key = "|".join(f"{a}:{lvl}" for a, lvl, _ in alerts)
    try:
        last = STATE.read_text() if STATE.exists() else ""
        if key == last:
            return
        STATE.parent.mkdir(exist_ok=True)
        STATE.write_text(key)
    except OSError:
        last = ""
    if alerts:
        push("two_words needs attention", "; ".join(f"{a}: {m}" for a, _, m in alerts)[:240])
    elif last:
        push("two_words is back to normal", "Nothing needs attention.")


def cmd_health(args):
    if args.alert:
        push("two_words needs attention", args.alert)
        return
    conn = get_connection()
    cur = conn.cursor()
    now = datetime.now(ZoneInfo("America/Chicago"))
    rows = gather(cur, args.season_id, now.date(), now)
    overall = max((lvl for _, lvl, _ in rows), key=ORDER.get, default="GREEN")
    print(f"=== Pipeline health {now:%Y-%m-%d %H:%M}: {overall} ===")
    for area, level, msg in rows:
        print(f"  {level:<6} {area:<10} {msg}")
    cur.close(); conn.close()
    if args.notify:
        notify(rows)
    sys.exit(1 if overall == "RED" else 0)



# --- schedule: launchd jobs ---

AGENTS = Path.home() / "Library" / "LaunchAgents"
JOBS = {
    "com.two_words.morning": {"args": ["run", "--keep-going"], "schedule": {"StartCalendarInterval": {"Hour": 8, "Minute": 30}}},
    "com.two_words.lite": {"args": ["run", "--lite", "--keep-going"], "schedule": {"StartInterval": 3600}},
}


def plist_for(label, job):
    return {
        "Label": label,
        "ProgramArguments": [sys.executable, str(ROOT / "scripts" / "daily.py"), *job["args"]],
        "WorkingDirectory": str(ROOT),
        "EnvironmentVariables": {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(Path.home())},
        "StandardOutPath": str(LOG_DIR / f"launchd_{label.split('.')[-1]}.log"),
        "StandardErrorPath": str(LOG_DIR / f"launchd_{label.split('.')[-1]}.log"),
        **job["schedule"],
    }


def launchctl(*args):
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def cmd_schedule(args):
    for label, job in JOBS.items():
        path = AGENTS / f"{label}.plist"
        if args.print:
            print(f"--- {path}\n{plistlib.dumps(plist_for(label, job)).decode()}")
        elif args.install:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            AGENTS.mkdir(parents=True, exist_ok=True)
            path.write_bytes(plistlib.dumps(plist_for(label, job)))
            launchctl("unload", str(path))
            r = launchctl("load", "-w", str(path))
            print(f"{label}: {'loaded' if r.returncode == 0 else 'FAILED ' + r.stderr.strip()}")
        elif args.uninstall:
            launchctl("unload", str(path))
            path.unlink(missing_ok=True)
            print(f"{label}: removed")
        else:
            r = launchctl("list", label)
            print(f"{label}: {'loaded' if r.returncode == 0 else 'not loaded'}")


# --- main ---

def main():
    ap = argparse.ArgumentParser(description="Daily routine, health check and schedule.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="the daily routine")
    p.add_argument("--date", help="game day to load, YYYY-MM-DD (default: yesterday, America/Chicago)")
    p.add_argument("--dry-run", action="store_true", help="print the plan and run nothing")
    p.add_argument("--keep-going", action="store_true", help="continue after a failed step")
    p.add_argument("--backup", action="store_true", help="pg_dump to ~/backups before anything else")
    p.add_argument("--lookback", type=int, help="days before the game date that game logs and team results are re-pulled (default 2; 10 on Monday "
                                                "mornings, which re-checks the whole week that just closed; 0 for --lite)")
    p.add_argument("--lite", action="store_true", help="game-night run: game logs (yesterday + today), fouls, sleeper sync, lock inference only")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("health", help="GREEN / YELLOW / RED per area")
    p.add_argument("--season-id", default="22026")
    p.add_argument("--notify", action="store_true")
    p.add_argument("--alert", help="show a notification with this text and exit")
    p.set_defaults(fn=cmd_health)

    p = sub.add_parser("schedule", help="launchd jobs for the morning and hourly runs")
    g = p.add_mutually_exclusive_group(required=True)
    for flag in ("print", "install", "uninstall", "status"):
        g.add_argument(f"--{flag}", action="store_true")
    p.set_defaults(fn=cmd_schedule)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
