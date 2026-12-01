"""Sleeper ingestion: everything the project reads from Sleeper, in one file. Run from the project root:

    python scripts/ingest_sleeper.py league [--league-id ID]       every season of the dynasty chain: league, rosters, users, matchups, transactions
    python scripts/ingest_sleeper.py daily [--as-of DATE]          the current week: rosters, matchups, points snapshot, transactions
    python scripts/ingest_sleeper.py crosswalk                     match Sleeper players to NBA ids (and their eligible positions)
    python scripts/ingest_sleeper.py status [--dry-run]            injury status of every player, kept as spells
    python scripts/ingest_sleeper.py flags [--season-id S] [--week N] [--dry-run]   Sleeper's own lock flags, matched to NBA games
    python scripts/ingest_sleeper.py drafts [--league-id ID] [--dry-run]            completed drafts, pick by pick

Sleeper's REST API is public and read-only. Rules kept here (docs/rules.md): Sleeper is the source for who is on which
roster and which slots are locked, never for how many points anyone scored, so matchup points are dropped at ingestion
(the one exception is the change-log table sleeper_matchup_points_snapshots, used only to infer locks). `league` is one
all-or-nothing transaction. Every request retries. Failed reads are reported loudly but never stop the daily run.
"""
import argparse
import json
import re
import time
import unicodedata
from datetime import date, datetime, timedelta
from urllib.request import Request, urlopen

from common import MAX_WEEK, get_connection, with_retries
from ingest_nba import team_lookup

REST = "https://api.sleeper.app/v1"
GRAPHQL = "https://sleeper.com/graphql"
PAUSE = 0.3                  # seconds between requests; Sleeper is free and public, so be a polite guest


# --- requests: one function per kind of endpoint, each retried ---
def get(path):
    """GET a Sleeper REST path -> parsed JSON."""
    def call():
        with urlopen(Request(REST + path, headers={"User-Agent": "two_words/1.0"}), timeout=30) as resp:
            return json.load(resp)
    out = with_retries(call, f"sleeper {path}")
    time.sleep(PAUSE)
    return out


def gql(query):
    """POST a query to the GraphQL endpoint the Sleeper website uses (no login needed for the lock read) -> its 'data'."""
    def call():
        body = json.dumps({"query": query}).encode()
        headers = {"Content-Type": "application/json", "Origin": "https://sleeper.com", "User-Agent": "Mozilla/5.0 (Macintosh) two_words/1.0"}
        with urlopen(Request(GRAPHQL, data=body, headers=headers), timeout=40) as resp:
            out = json.load(resp)
        if out.get("errors") or not out.get("data"):
            raise RuntimeError(json.dumps(out.get("errors"))[:300])
        return out["data"]
    return with_retries(call, "sleeper graphql")


def current_league(cur):
    cur.execute("SELECT league_id FROM sleeper_current_league")
    row = cur.fetchone()
    if row is None:
        raise SystemExit("sleeper_current_league returned no rows: check the previous_league_id chain")
    return row[0]


# --- league data: the writers shared by `league` and `daily` ---
def upsert_league(cur, lg):
    cur.execute("""INSERT INTO sleeper_leagues (league_id, previous_league_id, season, name, status, total_rosters, roster_positions, scoring_settings, settings)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (league_id) DO UPDATE SET previous_league_id = EXCLUDED.previous_league_id, season = EXCLUDED.season,
                       name = EXCLUDED.name, status = EXCLUDED.status, total_rosters = EXCLUDED.total_rosters,
                       roster_positions = EXCLUDED.roster_positions, scoring_settings = EXCLUDED.scoring_settings,
                       settings = EXCLUDED.settings, synced_at = now()""",
                (lg["league_id"], lg.get("previous_league_id"), lg.get("season"), lg.get("name"), lg.get("status"), lg.get("total_rosters"),
                 lg.get("roster_positions"), json.dumps(lg.get("scoring_settings")), json.dumps(lg.get("settings"))))


def upsert_rosters(cur, league_id):
    rosters = get(f"/league/{league_id}/rosters")
    for r in rosters:
        cur.execute("""INSERT INTO sleeper_rosters (league_id, roster_id, owner_id, players, starters, settings, taxi)
                       VALUES (%s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (league_id, roster_id) DO UPDATE SET owner_id = EXCLUDED.owner_id, players = EXCLUDED.players,
                           starters = EXCLUDED.starters, settings = EXCLUDED.settings, taxi = EXCLUDED.taxi, synced_at = now()""",
                    (league_id, r["roster_id"], r.get("owner_id"), r.get("players") or [], r.get("starters") or [],
                     json.dumps(r.get("settings")), r.get("taxi") or []))
    return len(rosters)


def upsert_users(cur, league_id):
    users = get(f"/league/{league_id}/users")
    for u in users:
        cur.execute("""INSERT INTO sleeper_users (league_id, user_id, display_name, is_owner, metadata) VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (league_id, user_id) DO UPDATE SET display_name = EXCLUDED.display_name,
                           is_owner = EXCLUDED.is_owner, metadata = EXCLUDED.metadata, synced_at = now()""",
                    (league_id, u["user_id"], u.get("display_name"), u.get("is_owner", False), json.dumps(u.get("metadata"))))
    return len(users)


def upsert_matchups(cur, league_id, weeks):
    """Lineup structure only: who was on each roster and who started. Sleeper's points are deliberately never stored here."""
    total = 0
    for week in weeks:
        for m in get(f"/league/{league_id}/matchups/{week}") or []:
            cur.execute("""INSERT INTO sleeper_matchups (league_id, week, roster_id, matchup_id, players, starters) VALUES (%s, %s, %s, %s, %s, %s)
                           ON CONFLICT (league_id, week, roster_id) DO UPDATE SET matchup_id = EXCLUDED.matchup_id,
                               players = EXCLUDED.players, starters = EXCLUDED.starters, synced_at = now()""",
                        (league_id, week, m["roster_id"], m.get("matchup_id"), m.get("players") or [], m.get("starters") or []))
            total += 1
    return total


def upsert_transactions(cur, league_id, rounds):
    """A transaction's round is its week. The FAAB bid sits in settings.waiver_bid."""
    total = 0
    for rnd in rounds:
        for t in get(f"/league/{league_id}/transactions/{rnd}") or []:
            cur.execute("""INSERT INTO sleeper_transactions (transaction_id, league_id, type, status, week, roster_ids, adds, drops, created, waiver_bid)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, to_timestamp(%s / 1000.0), %s)
                           ON CONFLICT (transaction_id) DO UPDATE SET type = EXCLUDED.type, status = EXCLUDED.status, week = EXCLUDED.week,
                               roster_ids = EXCLUDED.roster_ids, adds = EXCLUDED.adds, drops = EXCLUDED.drops, created = EXCLUDED.created,
                               waiver_bid = EXCLUDED.waiver_bid, synced_at = now()""",
                        (t["transaction_id"], league_id, t.get("type"), t.get("status"), rnd, t.get("roster_ids") or [],
                         json.dumps(t.get("adds")), json.dumps(t.get("drops")), t.get("created"), (t.get("settings") or {}).get("waiver_bid")))
            total += 1
    return total


def snapshot_points(cur, league_id, weeks):
    """Keep a change-log of Sleeper's own points per roster and week: a row only when the value (or the lineup) differs from the last
    row. Nothing scores from this table; locks.py infer reads it to work out which games a manager locked. -> (checked, inserted)."""
    checked = inserted = 0
    for week in weeks:
        for m in get(f"/league/{league_id}/matchups/{week}") or []:
            points, sp, pp, starters = m.get("points"), m.get("starters_points") or [], m.get("players_points") or {}, m.get("starters") or []
            cur.execute("""SELECT points, starters_points, players_points, starters FROM sleeper_matchup_points_snapshots
                           WHERE league_id = %s AND week = %s AND roster_id = %s ORDER BY synced_at DESC LIMIT 1""", (league_id, week, m["roster_id"]))
            last = cur.fetchone()
            checked += 1
            if last and last[0] == points and list(last[1] or []) == list(sp) and (last[2] or {}) == pp and list(last[3] or []) == list(starters):
                continue
            cur.execute("""INSERT INTO sleeper_matchup_points_snapshots (league_id, week, roster_id, points, starters_points, players_points, starters)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)""", (league_id, week, m["roster_id"], points, sp, json.dumps(pp), starters))
            inserted += 1
    return checked, inserted


# --- league: the whole dynasty chain, all-or-nothing ---
def cmd_league(args):
    conn = get_connection()
    cur = conn.cursor()
    try:
        league_id = args.league_id or current_league(cur)
        chain = []
        while league_id:                        # previous_league_id leads back one season at a time
            chain.append(get(f"/league/{league_id}"))
            league_id = chain[-1].get("previous_league_id")
        print(f"{len(chain)} season(s): {[(lg['season'], lg['league_id']) for lg in chain]}")
        for lg in chain:
            upsert_league(cur, lg)
            counts = (upsert_rosters(cur, lg["league_id"]), upsert_users(cur, lg["league_id"]),
                      upsert_matchups(cur, lg["league_id"], range(1, MAX_WEEK + 1)),
                      upsert_transactions(cur, lg["league_id"], range(1, MAX_WEEK + 1)))
            print(f"  {lg['season']}: {counts[0]} rosters, {counts[1]} users, {counts[2]} matchup rows, {counts[3]} transactions")
        conn.commit()                           # one commit for every season: an interrupted run leaves the database exactly as it was
        print("Done. All seasons committed together.")
    except Exception:
        conn.rollback()
        print("FAILED partway: everything rolled back, nothing to clean up. Fix the cause and rerun.")
        raise
    finally:
        cur.close()
        conn.close()


# --- daily: the current week only ---
def cmd_daily(args):
    conn = get_connection()
    cur = conn.cursor()
    league_id = current_league(cur)
    cur.execute("SELECT season_id FROM current_season_config ORDER BY updated_at DESC LIMIT 1")
    season_id = cur.fetchone()[0]
    day = date.fromisoformat(args.as_of) if args.as_of else date.today()
    cur.execute("SELECT week_number FROM fantasy_weeks WHERE season_id = %s AND %s BETWEEN week_start_date AND week_end_date LIMIT 1", (season_id, day))
    row = cur.fetchone()
    if row is None:
        print(f"no fantasy week for {day} in season {season_id} (offseason, or weeks not loaded); nothing to sync")
        return
    weeks = [w for w in (row[0] - 1, row[0]) if w >= 1]       # last week too: waivers and corrections settle late
    print(f"{day}: week {row[0]}, syncing weeks {weeks}")
    print(f"  {upsert_rosters(cur, league_id)} rosters (always a full refresh)")
    print(f"  {upsert_matchups(cur, league_id, weeks)} matchup rows")
    checked, new = snapshot_points(cur, league_id, weeks)
    print(f"  {checked} roster/week points checked, {new} new snapshot(s)")
    print(f"  {upsert_transactions(cur, league_id, weeks)} transactions")
    conn.commit()
    cur.close()
    conn.close()


# --- crosswalk: Sleeper ids to NBA ids by name ---
def strip_accents(name):
    """'Mićić' -> 'Micic': nba_api's names are plain ASCII, Sleeper's are not."""
    return "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))


def normalize_name(name, strip_suffix=False):
    if not name:
        return ""
    name = strip_accents(name).lower().strip()
    if strip_suffix:
        name = re.sub(r"\b(jr|sr|ii|iii|iv)\.?\b", "", name)
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", name)).strip()


def has_suffix(name):
    return normalize_name(name) != normalize_name(name, strip_suffix=True)


def match_stripped(sleeper_name, candidates):
    """The suffix-stripped fallback, accepted only when it is safe. candidates = [(nba_id, nba_name, nba_has_suffix)] sharing the
    stripped name. Several candidates, or a suffix on both sides that did not match exactly, means two different people (a Sr. and a Jr.):
    never guess. -> (nba_id, method) or (None, reason)."""
    if not candidates:
        return None, "no_candidate"
    if len(candidates) > 1:
        return None, "suffix_conflict_multiple_candidates"
    nba_id, _name, nba_suffix = candidates[0]
    if has_suffix(sleeper_name) and nba_suffix:
        return None, "suffix_conflict_mismatched_generation"
    return nba_id, "exact_name_suffix_stripped"      # one candidate and one side never recorded a suffix, e.g. 'Orlando Robinson'


def cmd_crosswalk(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT league_id FROM sleeper_leagues")
    league_ids = [r[0] for r in cur.fetchall()]       # every season of the chain, so a new season needs no edit here

    # --- which Sleeper players matter: anyone on a roster, in a matchup or in a transaction of this league ---
    ids = set()
    cur.execute("SELECT players, starters FROM sleeper_rosters WHERE league_id = ANY(%s)", (league_ids,))
    for players, starters in cur.fetchall():
        ids.update(players or [])
        ids.update(starters or [])
    cur.execute("SELECT players FROM sleeper_matchups WHERE league_id = ANY(%s)", (league_ids,))
    for (players,) in cur.fetchall():
        ids.update(players or [])
    cur.execute("SELECT adds, drops FROM sleeper_transactions WHERE league_id = ANY(%s)", (league_ids,))
    for adds, drops in cur.fetchall():
        ids.update((adds or {}).keys())
        ids.update((drops or {}).keys())
    print("Fetching Sleeper's player directory (once per run, as Sleeper asks)...")
    directory = get("/players/nba")
    relevant = {pid: directory[pid] for pid in ids if pid in directory}
    print(f"{len(ids)} Sleeper ids in the league's data, {len(relevant)} found in the directory")

    # --- our names, two ways: suffix kept (tried first, keeps real Sr./Jr. pairs apart) and suffix stripped (fallback) ---
    cur.execute("SELECT player_id, full_name FROM nba_players")
    exact, stripped = {}, {}
    for nba_id, full in cur.fetchall():
        exact.setdefault(normalize_name(full), []).append(nba_id)
        stripped.setdefault(normalize_name(full, strip_suffix=True), []).append((nba_id, full, has_suffix(full)))

    matched, ambiguous, conflicts, unmatched, duplicates = 0, [], [], [], []
    positions = 0
    for sid, p in relevant.items():
        name = p.get("full_name") or f"{p.get('first_name', '')} {p.get('last_name', '')}".strip()
        if "duplicate" in name.lower():              # Sleeper keeps stale placeholder records for some rookies
            duplicates.append(name)
            continue
        candidates, method = exact.get(normalize_name(name), []), "exact_name"
        if not candidates:
            nba_id, result = match_stripped(name, stripped.get(normalize_name(name, strip_suffix=True), []))
            if nba_id is not None:
                candidates, method = [nba_id], result
            elif result.startswith("suffix_conflict"):
                conflicts.append((sid, name, result))
                continue
        if len(candidates) > 1:
            ambiguous.append((sid, name, candidates))
        elif not candidates:
            unmatched.append((sid, name))
        else:
            meta = {k: p.get(k) for k in ("espn_id", "sportradar_id", "yahoo_id", "stats_id", "rotowire_id")}
            cur.execute("""INSERT INTO sleeper_player_crosswalk (sleeper_player_id, nba_player_id, sleeper_full_name, sleeper_team, sleeper_position, match_method, sleeper_metadata)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)
                           ON CONFLICT (sleeper_player_id) DO UPDATE SET nba_player_id = EXCLUDED.nba_player_id,
                               sleeper_full_name = EXCLUDED.sleeper_full_name, sleeper_team = EXCLUDED.sleeper_team,
                               sleeper_position = EXCLUDED.sleeper_position, match_method = EXCLUDED.match_method,
                               sleeper_metadata = EXCLUDED.sleeper_metadata, matched_at = now()""",
                        (sid, candidates[0], name, p.get("team"), p.get("position"), method, json.dumps(meta)))
            matched += 1
            # every position the player is eligible at (Sleeper's fantasy_positions list, not the single 'position' field); DEF never applies to a player
            cur.execute("DELETE FROM sleeper_player_fantasy_positions WHERE sleeper_player_id = %s", (sid,))
            for pos in {x for x in (p.get("fantasy_positions") or []) if x and x != "DEF"}:
                cur.execute("INSERT INTO sleeper_player_fantasy_positions (sleeper_player_id, position) VALUES (%s, %s) ON CONFLICT DO NOTHING", (sid, pos))
                positions += 1
    conn.commit()
    cur.close()
    conn.close()

    # --- report: everything not matched is listed, never guessed ---
    print(f"\nMatched {matched} ({positions} eligible-position rows). Skipped {len(duplicates)} Sleeper DUPLICATE placeholder(s).")
    for label, rows in (("Ambiguous (several NBA candidates)", ambiguous), ("Suffix conflicts (Jr./Sr.: review by hand)", conflicts), ("Unmatched (probably a name-format difference)", unmatched)):
        print(f"{label}: {len(rows)}")
        for row in rows:
            print("  ", *row)
    if ambiguous or conflicts or unmatched:
        print("These are NOT in the crosswalk. Resolve each by hand and insert it with match_method = 'manual'.")


# --- status: injury spells ---
def cmd_status(args):
    """Sleeper's player file lists injury_status (Out, Questionable...), the body part and a note. Keeping one row per continuous
    spell, not a snapshot, shows how long 'Out' really lasts and how often 'Questionable' misses a game. Sleeper asks for one read of
    that file per day, so this runs in the morning run only. Fewer than 300 players is a bad read: nothing is written."""
    players = get("/players/nba")
    if len(players) < 300:
        raise SystemExit(f"only {len(players)} players in Sleeper's reply; treating it as a bad read, nothing written")
    hurt = {}      # sleeper id -> (name, injury_status, body_part, notes, status, team)
    for pid, p in players.items():
        inj = (p.get("injury_status") or "").strip()
        if inj:    # the 'status' field (ACT, FA, RET...) says nothing about health, so only injury_status counts
            name = p.get("full_name") or " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x)
            hurt[str(pid)] = (name, inj, p.get("injury_body_part") or None, p.get("injury_notes") or None, (p.get("status") or "").strip() or None, p.get("team"))
    print(f"{len(players)} players read, {len(hurt)} with an injury status")
    if args.dry_run:
        for pid, (name, inj, part, _n, status, team) in sorted(hurt.items(), key=lambda x: x[1][0] or "")[:40]:
            print(f"  {name} ({team}): {inj} {part or ''} [{status}]")
        print("(dry run, nothing written)")
        return

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS sleeper_injury_spells (
                       spell_id bigserial PRIMARY KEY, sleeper_player_id text NOT NULL, player_name text, injury_status text, body_part text,
                       notes text, status text, team text, first_seen_at timestamptz NOT NULL DEFAULT now(),
                       last_seen_at timestamptz NOT NULL DEFAULT now(), ended_at timestamptz)""")
    cur.execute("CREATE INDEX IF NOT EXISTS sleeper_injury_spells_open ON sleeper_injury_spells (sleeper_player_id) WHERE ended_at IS NULL")
    cur.execute("CREATE TABLE IF NOT EXISTS sleeper_injury_runs (fetched_at timestamptz PRIMARY KEY DEFAULT now(), players integer, flagged integer)")
    cur.execute("SELECT spell_id, sleeper_player_id, injury_status, body_part, status FROM sleeper_injury_spells WHERE ended_at IS NULL")
    open_spells = cur.fetchall()
    opened = closed = 0
    still_open = set()
    for spell_id, pid, inj, part, status in open_spells:       # an open spell continues while status, body part and code are unchanged
        now = hurt.get(pid)
        if now and (now[1], now[2], now[4]) == (inj, part, status):
            cur.execute("UPDATE sleeper_injury_spells SET last_seen_at = now(), notes = %s, team = %s WHERE spell_id = %s", (now[3], now[5], spell_id))
            still_open.add(pid)
        else:
            cur.execute("UPDATE sleeper_injury_spells SET ended_at = now() WHERE spell_id = %s", (spell_id,))
            closed += 1
    for pid, (name, inj, part, notes, status, team) in hurt.items():
        if pid in still_open:
            continue
        cur.execute("""INSERT INTO sleeper_injury_spells (sleeper_player_id, player_name, injury_status, body_part, notes, status, team)
                       VALUES (%s, %s, %s, %s, %s, %s, %s)""", (pid, name, inj, part, notes, status, team))
        opened += 1
    cur.execute("INSERT INTO sleeper_injury_runs (players, flagged) VALUES (%s, %s)", (len(players), len(hurt)))
    conn.commit()
    print(f"{opened} spell(s) opened, {closed} closed, {len(hurt)} listed now")
    cur.close()
    conn.close()


# --- flags: Sleeper's own lock flags ---
SLOT_ORDER = ["PG", "SG", "G", "SF", "PF", "F", "C", "UTIL1", "UTIL2"]
ALIASES = {"GS": "GSW", "NY": "NYK", "NO": "NOP", "SA": "SAS", "PHO": "PHX", "UTAH": "UTA", "WSH": "WAS", "BRK": "BKN", "CHO": "CHA"}
LOOKBACK_DAYS = 7      # a finished week is still read for a week, in case a flag appears late


def match_nba_game(cur, season_id, teams, home, away, day):
    """Sleeper's game (date plus two teams) -> the NBA game_id in team_schedule, within a day either side."""
    h, a = (teams.get(ALIASES.get((x or "").upper(), (x or "").upper())) for x in (home, away))
    if h is None or a is None:
        return None
    cur.execute("""SELECT game_id FROM team_schedule WHERE season_id = %s AND team_id = %s AND opponent_team_id = %s
                   AND game_date BETWEEN %s AND %s ORDER BY abs(game_date - %s::date) LIMIT 1""",
                (str(season_id), h, a, day - timedelta(days=1), day + timedelta(days=1), day))
    row = cur.fetchone()
    return row[0] if row else None


def cmd_flags(args):
    """The query matchup_legs_raw returns, per roster, the nine starters and starters_games: {sleeper player: sleeper game} for each
    starter the manager explicitly locked. A starter not listed is not locked (at week end Sleeper banks his last game for him).
    Sleeper's game ids are not NBA ids, so each is matched to team_schedule. locks.py infer turns the flags into nba_lock_decisions."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS sleeper_game_map (
                       sleeper_game_id text PRIMARY KEY, game_date date NOT NULL, away_team text, home_team text, nba_game_id text,
                       scheduled timestamptz, status text, updated_at timestamptz NOT NULL DEFAULT now())""")
    cur.execute("""CREATE TABLE IF NOT EXISTS sleeper_lock_flags (
                       league_id text NOT NULL, season_id text NOT NULL, week_number integer NOT NULL, roster_id integer NOT NULL, slot text NOT NULL,
                       sleeper_player_id text NOT NULL, sleeper_game_id text NOT NULL, first_seen_at timestamptz NOT NULL DEFAULT now(),
                       last_seen_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (league_id, week_number, roster_id, sleeper_player_id, sleeper_game_id))""")
    league, today = current_league(cur), date.today()
    cur.execute("""SELECT week_number, week_start_date, week_end_date FROM fantasy_weeks
                   WHERE season_id = %s AND week_start_date <= %s AND week_end_date >= %s ORDER BY week_number""",
                (args.season_id, today, today - timedelta(days=LOOKBACK_DAYS)))
    weeks = [w for w in cur.fetchall() if not args.week or w[0] == args.week]
    if not weeks:
        print("no fantasy week to read today")
        return
    teams, sleeper_season, failed = team_lookup(), str(args.season_id)[1:], False

    for week, start, end in weeks:
        # --- read the flags ---
        try:
            legs = gql(f'{{ matchup_legs_raw(round: {week}, league_id: "{league}") {{ roster_id starters starters_games }} }}')["matchup_legs_raw"]
        except Exception as e:
            print(f"week {week}: FAILED to read Sleeper's lock flags: {e}")
            failed = True
            continue
        if not legs or any(len(r.get("starters") or []) != len(SLOT_ORDER) for r in legs):
            print(f"week {week}: unexpected reply shape ({len(legs or [])} rosters); nothing stored")
            failed = True
            continue
        flags = [(r["roster_id"], SLOT_ORDER[i], str(sid), str(gid)) for r in legs for i, sid in enumerate(r["starters"])
                 if (gid := (r.get("starters_games") or {}).get(str(sid)))]      # (roster, slot, sleeper player, sleeper game)
        new = 0
        if not args.dry_run:
            for roster, slot, sid, gid in flags:
                cur.execute("""INSERT INTO sleeper_lock_flags (league_id, season_id, week_number, roster_id, slot, sleeper_player_id, sleeper_game_id)
                               VALUES (%s, %s, %s, %s, %s, %s, %s)
                               ON CONFLICT (league_id, week_number, roster_id, sleeper_player_id, sleeper_game_id)
                               DO UPDATE SET last_seen_at = now(), slot = EXCLUDED.slot RETURNING (xmax = 0)""",
                            (league, str(args.season_id), week, roster, slot, sid, gid))
                new += cur.fetchone()[0]

        # --- match any Sleeper game we have not seen to an NBA game, scanning the week's days ---
        cur.execute("SELECT sleeper_game_id FROM sleeper_game_map WHERE nba_game_id IS NOT NULL")
        missing = {g for _, _, _, g in flags} - {r[0] for r in cur.fetchall()}
        day = start
        while missing and not args.dry_run and day <= min(end, today + timedelta(days=1)):
            try:
                scores = gql(f'{{ scores(sport: "nba", season_type: "regular", season: "{sleeper_season}", date: "{day}") '
                             f'{{ game_id date start_time status metadata }} }}')["scores"] or []
            except Exception as e:
                print(f"week {week}: FAILED to read Sleeper's games for {day}: {e}")
                failed = True
                break
            for s in scores:
                m = s.get("metadata") or {}
                away, home = (m.get("away_team") or {}).get("team"), (m.get("home_team") or {}).get("team")
                gdate = date.fromisoformat(s["date"])
                nba = match_nba_game(cur, args.season_id, teams, home, away, gdate)
                cur.execute("""INSERT INTO sleeper_game_map (sleeper_game_id, game_date, away_team, home_team, nba_game_id, scheduled, status)
                               VALUES (%s, %s, %s, %s, %s, %s, %s)
                               ON CONFLICT (sleeper_game_id) DO UPDATE SET nba_game_id = COALESCE(EXCLUDED.nba_game_id, sleeper_game_map.nba_game_id),
                                   status = EXCLUDED.status, updated_at = now()""",
                            (str(s["game_id"]), gdate, away, home, nba, m.get("scheduled"), s.get("status")))
                if nba:
                    missing.discard(str(s["game_id"]))
            day += timedelta(days=1)
        unmapped = [] if args.dry_run else sorted(missing)
        print(f"week {week}: {len(flags)} locked starter(s) on {len(legs)} rosters, {new} new"
              + (f"; {len(unmapped)} Sleeper game(s) not matched to an NBA game: {', '.join(unmapped)}" if unmapped else ""))
        failed = failed or bool(unmapped)
        if not args.dry_run:        # a starter locked to two different games in one week would be a data error
            cur.execute("SELECT roster_id, sleeper_player_id, count(*) FROM sleeper_lock_flags WHERE league_id = %s AND week_number = %s GROUP BY 1, 2 HAVING count(*) > 1", (league, week))
            for roster, sid, n in cur.fetchall():
                print(f"  WARNING roster {roster} player {sid} has {n} different locked games this week")

    if args.dry_run:
        print("(dry run, nothing written)")
    else:
        conn.commit()
    cur.close()
    conn.close()
    if failed:
        print("lock flags: some reads failed or could not be matched (see above); the run continues")


# --- drafts: who each pick became, for pricing draft picks ---
def cmd_drafts(args):
    """Every completed draft (startup and rookie) of every league in sleeper_leagues, pick by pick. Players are matched through the
    crosswalk; a pick with no match is kept with a NULL NBA id so the gap shows. Traded picks are not loaded: this records who WAS
    drafted at each slot, not who owned the pick. A draft that is not complete yet is skipped."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT league_id, season FROM sleeper_leagues ORDER BY season")
    leagues = [(l, s) for l, s in cur.fetchall() if not args.league_id or l == args.league_id]
    cur.execute("SELECT sleeper_player_id::text, nba_player_id FROM sleeper_player_crosswalk WHERE nba_player_id IS NOT NULL")
    xwalk = dict(cur.fetchall())
    if not args.dry_run:
        cur.execute("""CREATE TABLE IF NOT EXISTS sleeper_drafts (draft_id text PRIMARY KEY, league_id text NOT NULL, season text, draft_type text, status text,
                           rounds integer, teams integer, start_time timestamptz, loaded_at timestamptz NOT NULL DEFAULT now())""")
        cur.execute("""CREATE TABLE IF NOT EXISTS sleeper_draft_picks (draft_id text NOT NULL, league_id text NOT NULL, season text, round integer, pick_no integer NOT NULL,
                           draft_slot integer, roster_id integer, sleeper_player_id text, nba_player_id integer, player_name text, position text,
                           loaded_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (draft_id, pick_no))""")
    for league_id, season in leagues:
        for d in get(f"/league/{league_id}/drafts") or []:
            did, st = d["draft_id"], d.get("settings") or {}
            if d.get("status") != "complete":
                print(f"{season} draft {did}: status '{d.get('status')}', skipped")
                continue
            rows = []
            for p in get(f"/draft/{did}/picks") or []:
                meta, pid = p.get("metadata") or {}, p.get("player_id")
                rows.append((did, league_id, season, p.get("round"), p["pick_no"], p.get("draft_slot"), p.get("roster_id"), str(pid) if pid else None,
                             xwalk.get(str(pid)) if pid else None, " ".join(x for x in (meta.get("first_name"), meta.get("last_name")) if x) or None, meta.get("position")))
            lost = [r[9] or r[7] for r in rows if r[8] is None]
            print(f"{season} draft {did} ({d.get('type')}, {st.get('rounds')} rounds, {st.get('teams')} teams): {len(rows)} picks, {len(lost)} without an NBA id"
                  + (f" ({', '.join(map(str, lost[:5]))}{' ...' if len(lost) > 5 else ''})" if lost else ""))
            if args.dry_run:
                continue
            cur.execute("""INSERT INTO sleeper_drafts (draft_id, league_id, season, draft_type, status, rounds, teams, start_time)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, to_timestamp(%s / 1000.0))
                           ON CONFLICT (draft_id) DO UPDATE SET status = EXCLUDED.status, rounds = EXCLUDED.rounds, teams = EXCLUDED.teams, loaded_at = now()""",
                        (did, league_id, season, d.get("type"), d.get("status"), st.get("rounds"), st.get("teams"), d.get("start_time")))
            cur.executemany("""INSERT INTO sleeper_draft_picks (draft_id, league_id, season, round, pick_no, draft_slot, roster_id, sleeper_player_id, nba_player_id, player_name, position)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                               ON CONFLICT (draft_id, pick_no) DO UPDATE SET nba_player_id = EXCLUDED.nba_player_id, sleeper_player_id = EXCLUDED.sleeper_player_id,
                                   player_name = EXCLUDED.player_name, position = EXCLUDED.position, roster_id = EXCLUDED.roster_id, loaded_at = now()""", rows)
            conn.commit()
    cur.close()
    conn.close()


# --- command line ---
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("league")
    p.add_argument("--league-id", help="start the chain here (default: the current league)")
    p.set_defaults(fn=cmd_league)
    p = sub.add_parser("daily")
    p.add_argument("--as-of", help="YYYY-MM-DD, default today")
    p.set_defaults(fn=cmd_daily)
    sub.add_parser("crosswalk").set_defaults(fn=cmd_crosswalk)
    p = sub.add_parser("status")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_status)
    p = sub.add_parser("flags")
    p.add_argument("--season-id", default="22026")
    p.add_argument("--week", type=int)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_flags)
    p = sub.add_parser("drafts")
    p.add_argument("--league-id", help="one league (default: every league in sleeper_leagues)")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_drafts)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
