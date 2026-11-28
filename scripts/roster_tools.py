"""scripts/roster_tools.py - your-roster decisions: free agents, waiver bids, trades. Read-only.

  python scripts/roster_tools.py free-agents --season-id 22026 [--limit 10]
      Ranks every unrostered free agent by spike threat (avg + 1.25*stddev, from player_tiers; one season of fallback;
      durability % flags a recent games-missed pattern). Excludes nba_player_exclusions. Season-long capability, not a forecast.
  python scripts/roster_tools.py bids --season-id 22026 [--limit 10] [--player drummond] [--plays-on tomorrow] [--sort games]
      Adds a price and competition read to that list (heuristic, not a model):
        PRICE        winning bids of past completed claims in the player's tier (median, p75, p90, max, n).
        COMPETITION  a "big bidder" won >= --min-big-share of claims at --big-bid dollars or more (>= --min-big-wins wins) and
                     still has that much FAAB; the player is "contested" only if he adds >= --min-upgrade points to that team.
        RANGE        uncontested = median..p75, contested = p75..p90; capped at your budget and richest rival + 1.
        FIT          best 9-man lineup (lineup.py) with and without him, for every team ("You +" is yours).
        SCHEDULE     games left tomorrow..week end from team_schedule; the strip shows Mon..Sun
                     (o played, - past no game, x upcoming, . none). Today's games count as played.
      Limits: three seasons of bids; roster limits (who a rival would drop) and ties on priority are not modeled.
  python scripts/roster_tools.py trade --partner 2 --list
  python scripts/roster_tools.py trade --partner 2 --get Jokic --give "Zubac,Bane"
  python scripts/roster_tools.py trade --block Giannis
      Prices a trade by its effect on each team's best lineup (spike values, movers discounted x0.90, taxi excluded). Picks and
      FAAB are not modeled. --block shops one of your players to every team.

Also exports the roster helpers used by lock_report.py: fetch_schedule_context, fetch_player_teams, fetch_taxi, POSITIONS_SQL, VALUES_SQL.
"""
import argparse
import sys
import unicodedata
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from common import get_connection
from lineup import KNOWN_POSITIONS, best_lineup_value, lineup_gain



# --- constants and queries ---

MY_ROSTER_ID = 8  # sweetdiddlydee (same as run_daily.py)


SPIKE_SD = 1.25  # same spike definition as the finder: average + 1.25 * standard deviation

DURABILITY_FLAG_THRESHOLD = 0.65  # flag, not a hard cutoff -- not a validated number, see docstring


# Tier of every past completed waiver claim, in the tiers of the season the claim was made.
CLASS_STATS_SQL = """
WITH claims AS (
    SELECT t.waiver_bid,
           k.sleeper_player_id,
           '2' || l.season AS season_id
    FROM sleeper_transactions t
    JOIN sleeper_leagues l ON l.league_id = t.league_id
    CROSS JOIN LATERAL jsonb_object_keys(
        CASE WHEN jsonb_typeof(t.adds) = 'object' THEN t.adds ELSE '{}'::jsonb END
    ) AS k(sleeper_player_id)
    WHERE t.type = 'waiver' AND t.status = 'complete' AND t.waiver_bid IS NOT NULL
),
classified AS (
    SELECT c.waiver_bid,
           COALESCE(pt.tier, 'untiered') AS tier
    FROM claims c
    LEFT JOIN sleeper_player_crosswalk x ON x.sleeper_player_id::text = c.sleeper_player_id
    LEFT JOIN nba_player_tiers_in_use pt
           ON pt.player_id = x.nba_player_id AND pt.season_id::text = c.season_id
)
SELECT tier,
       COUNT(*) AS n,
       percentile_cont(0.5)  WITHIN GROUP (ORDER BY waiver_bid) AS median,
       percentile_cont(0.75) WITHIN GROUP (ORDER BY waiver_bid) AS p75,
       percentile_cont(0.9)  WITHIN GROUP (ORDER BY waiver_bid) AS p90,
       MAX(waiver_bid) AS max_bid
FROM classified
GROUP BY tier
"""


# Each roster in the current league: remaining FAAB now, and its history of big winning bids.
RIVALS_SQL = """
WITH hist AS (
    SELECT u.display_name AS owner_name,
           COUNT(*) AS wins,
           COUNT(*) FILTER (WHERE t.waiver_bid >= %(big)s) AS big_wins,
           COALESCE(MAX(t.waiver_bid), 0) AS max_win
    FROM sleeper_transactions t
    JOIN sleeper_rosters r ON r.league_id = t.league_id AND r.roster_id = t.roster_ids[1]
    JOIN sleeper_users u ON u.league_id = r.league_id AND u.user_id = r.owner_id
    WHERE t.type = 'waiver' AND t.status = 'complete' AND t.waiver_bid IS NOT NULL
    GROUP BY u.display_name
)
SELECT f.roster_id, f.owner_name, f.remaining,
       COALESCE(h.wins, 0), COALESCE(h.big_wins, 0), COALESCE(h.max_win, 0)
FROM sleeper_faab_balance f
LEFT JOIN hist h ON h.owner_name = f.owner_name
WHERE f.league_id = %(league)s
ORDER BY f.roster_id
"""


WEEK_SQL = """
SELECT week_number, week_start_date, week_end_date FROM fantasy_weeks
WHERE season_id = %(season)s AND %(day)s BETWEEN week_start_date AND week_end_date
"""


TEAM_GAMES_SQL = """
SELECT team_id, game_date FROM team_schedule
WHERE season_id = %(season)s AND game_date BETWEEN %(lo)s AND %(hi)s
"""


CURRENT_TEAM_SQL = """
SELECT player_id, team_id FROM nba_player_current_team WHERE player_id = ANY(%(ids)s)
"""


LAST_TEAM_SQL = """
SELECT DISTINCT ON (player_id) player_id, team_id FROM game_logs
WHERE player_id = ANY(%(ids)s) ORDER BY player_id, game_date DESC
"""


ROSTERS_SQL = """
SELECT roster_id, owner_name, sleeper_player_id, nba_player_id, player_name
FROM roster_ownership
WHERE league_id = %(league)s
"""


POSITIONS_SQL = """
SELECT sleeper_player_id, array_agg(position) FROM sleeper_player_fantasy_positions GROUP BY 1
"""


# Current-season stats once the player has 20 games; before that the previous season if it has 20+ games
# (a 1-game current season is noise and has no stddev); otherwise whatever row exists (rookies).
VALUES_SQL = """
SELECT DISTINCT ON (player_id) player_id, avg_fantasy_score, stddev_fantasy_score, season_id
FROM player_season_fantasy_stats
WHERE season_id IN (%(cur)s, %(prev)s)
ORDER BY player_id, (season_id = %(cur)s AND games_played >= 20) DESC, (games_played >= 20) DESC, season_id DESC
"""


# Players whose team now differs from the team of their last game before this season: their old
# stats came from another role/team, so they are discounted until the current season has 20 games.
MOVERS_SQL = """
WITH last_prev AS (
  SELECT DISTINCT ON (player_id) player_id, team_id AS old_team
  FROM game_logs WHERE game_date < %(cutoff)s
  ORDER BY player_id, game_date DESC)
SELECT l.player_id
FROM last_prev l
JOIN nba_player_current_team c ON c.player_id = l.player_id AND c.team_id <> l.old_team
"""


# --- roster data: league, taxi, movers, positions and values, schedule, teams ---

def get_current_league_id(conn) -> str:
    cur = conn.cursor()
    cur.execute("SELECT league_id FROM sleeper_current_league")
    row = cur.fetchone()
    cur.close()
    if row is None:
        raise ValueError("sleeper_current_league returned no rows -- check the previous_league_id chain.")
    return row[0]


def fetch_taxi(conn, league_id):
    """{roster_id: set(sleeper_player_id)} of players on each roster's taxi squad.
    Taxi players cannot be started, so they do not count toward games left or lineup fit.
    Returns {} (and rolls back) if sleeper_rosters.taxi does not exist yet or has not been synced."""
    cur = conn.cursor()
    try:
        cur.execute("SELECT roster_id, taxi FROM sleeper_rosters WHERE league_id = %s", (league_id,))
        return {rid: set(t or []) for rid, t in cur.fetchall()}
    except Exception:
        conn.rollback()
        return {}
    finally:
        cur.close()


def fetch_movers(conn, season_id):
    """Set of nba player ids who changed teams since last season. Empty if the tables are not ready."""
    cutoff = f"{int(str(season_id)[1:])}-09-01"
    cur = conn.cursor()
    try:
        cur.execute(MOVERS_SQL, {"cutoff": cutoff})
        return {r[0] for r in cur.fetchall()}
    except Exception:
        conn.rollback()
        return set()
    finally:
        cur.close()


def fetch_fit_inputs(conn, league_id, season_id, value="avg", movers=frozenset(), mover_factor=1.0):
    """Returns (rosters, positions): rosters = {roster_id: [(value, positions), ...]}."""
    cur = conn.cursor()
    cur.execute(POSITIONS_SQL)
    positions = {r[0]: list(r[1]) for r in cur.fetchall()}
    unknown = {p for ps in positions.values() for p in ps} - KNOWN_POSITIONS
    if unknown:
        print(f"WARNING: unrecognized fantasy positions {sorted(unknown)}; those can only fill UTIL.")
    cur.execute(VALUES_SQL, {"cur": season_id, "prev": str(int(season_id) - 1)})
    values = {}
    for pid, avg, sd, row_season in cur.fetchall():
        if avg is None:
            continue
        v = float(avg) + (SPIKE_SD * float(sd or 0) if value == "spike" else 0.0)
        if pid in movers and str(row_season) != str(season_id):
            v *= mover_factor  # old team's numbers; discounted until he has 20 games this season
        values[pid] = v
    cur.execute(ROSTERS_SQL, {"league": league_id})
    taxi = fetch_taxi(conn, league_id)
    rosters = {}
    no_stats = 0
    for roster_id, _owner, sid, nba_id, _name in cur.fetchall():
        if sid in taxi.get(roster_id, ()):
            continue
        rosters.setdefault(roster_id, []).append((values.get(nba_id, 0.0), positions.get(sid, [])))
        if nba_id not in values:
            no_stats += 1
    cur.close()
    if no_stats:
        print(f"Note: {no_stats} rostered players have no season stats and count as 0 (rookies, unmatched ids).")
    return rosters, positions, values


def compute_gains(rosters, positions, target, values, value="avg"):
    """{roster_id: points per game the target adds to that team's best lineup}."""
    # Score the candidate from the SAME table as the rosters (values), so both sides use one definition.
    # Fall back to the finder's own numbers only if he has no season stats row.
    cand_value = values.get(target.get("nba_player_id"))
    if cand_value is None:
        cand_value = float(target["spike_bar"]) if value == "spike" else float(target["avg_fantasy_score"])
    cand = (cand_value, positions.get(target["sleeper_player_id"], []))
    return {rid: lineup_gain(players, cand, base_value=best_lineup_value(players))
            for rid, players in rosters.items()}


def fetch_schedule_context(conn, season_id, today, plays_on):
    """Returns None when today is not inside a fantasy week; else
    {week, start, end, tomorrow, games: {team_id: set(dates)}} covering tomorrow..max(week end, plays_on)."""
    cur = conn.cursor()
    cur.execute(WEEK_SQL, {"season": season_id, "day": today})
    row = cur.fetchone()
    if row is None:
        cur.close()
        return None
    week, start, end = row
    tomorrow = today + timedelta(days=1)
    hi = max(end, plays_on) if plays_on else end
    cur.execute(TEAM_GAMES_SQL, {"season": season_id, "lo": start, "hi": hi})
    games = {}
    for team_id, d in cur.fetchall():
        games.setdefault(team_id, set()).add(d)
    cur.close()
    return {"week": week, "start": start, "end": end, "tomorrow": tomorrow, "games": games}


def fetch_player_teams(conn, nba_ids):
    """{nba_player_id: (team_id or None, source)}.
    nba_player_current_team lists only players on an NBA roster right now, so once it is populated
    (400+ rows) a player missing from it is NOT on a team: ('no team'). That also flags retirees.
    Only if the table is empty or missing do we fall back to the team of his latest game_logs row
    ('last game'), which can be stale after a trade or signing."""
    ids = [i for i in nba_ids if i is not None]
    out = {}
    cur = conn.cursor()
    populated = False
    try:
        cur.execute("SELECT COUNT(*) FROM nba_player_current_team")
        populated = cur.fetchone()[0] >= 400
        cur.execute(CURRENT_TEAM_SQL, {"ids": ids})
        for pid, tid in cur.fetchall():
            out[pid] = (tid, "current") if tid else (None, "no team")
    except Exception:
        conn.rollback()  # table not created yet
    missing = [i for i in ids if i not in out]
    if populated:
        for pid in missing:
            out[pid] = (None, "no team")
    elif missing:
        cur.execute(LAST_TEAM_SQL, {"ids": missing})
        for pid, tid in cur.fetchall():
            out[pid] = (tid, "last game")
    cur.close()
    return out


def schedule_view(ctx, team_id, plays_on):
    """What the output needs for one team: games left (tomorrow..week end), the Mon..Sun strip,
    whether it plays tomorrow, and whether it plays on the --plays-on date."""
    dates = ctx["games"].get(team_id, set()) if team_id else set()
    strip = ""
    d = ctx["start"]
    while d <= ctx["end"]:
        if d >= ctx["tomorrow"]:
            strip += "x" if d in dates else "."
        else:
            strip += "o" if d in dates else "-"
        d += timedelta(days=1)
    left = sum(1 for d in dates if ctx["tomorrow"] <= d <= ctx["end"])
    return {"left": left, "strip": strip, "tomorrow": ctx["tomorrow"] in dates,
            "plays_on": (plays_on in dates) if plays_on else None}


def parse_plays_on(text, today):
    if text is None:
        return None
    if text.lower() == "tomorrow":
        return today + timedelta(days=1)
    return date.fromisoformat(text)


# --- free agents: ranked by spike threat ---

def get_free_agents(conn, league_id: str) -> list[dict]:
    """
    Crosswalk players (this league's tracked Sleeper universe) minus
    anyone currently on any roster. LEFT JOIN + IS NULL rather than
    NOT IN, so a NULL nba_player_id somewhere in roster_ownership can't
    silently poison the exclusion (a known NOT IN / NULL footgun).
    """
    cur = conn.cursor()
    cur.execute("""
        SELECT c.sleeper_player_id, c.nba_player_id, c.sleeper_full_name
        FROM sleeper_player_crosswalk c
        LEFT JOIN roster_ownership ro
            ON ro.sleeper_player_id = c.sleeper_player_id AND ro.league_id = %s
        LEFT JOIN nba_player_exclusions ex
            ON ex.nba_player_id = c.nba_player_id
        WHERE ro.sleeper_player_id IS NULL
          AND ex.nba_player_id IS NULL
        ORDER BY c.sleeper_full_name
    """, (league_id,))
    rows = cur.fetchall()
    cur.close()
    return [
        {"sleeper_player_id": r[0], "nba_player_id": r[1], "player_name": r[2]}
        for r in rows
    ]


def get_season_max_games(conn, season_id: str) -> int:
    """Max real games played by any single player that season, from
    game_logs -- the denominator for each player's durability %.
    Same pattern already validated in the v3.2 player-side games-played
    check."""
    cur = conn.cursor()
    cur.execute("""
        SELECT MAX(games_played) FROM (
            SELECT player_id, COUNT(DISTINCT game_id) AS games_played
            FROM game_logs
            WHERE season_id = %s
            GROUP BY player_id
        ) per_player
    """, (season_id,))
    row = cur.fetchone()
    cur.close()
    return row[0] if row and row[0] else None


def get_spike_profile(conn, nba_player_id: int, season_id: str, season_max_games: dict) -> dict | None:
    """Spike profile from the player_tiers view (a row exists only if he clears games >= 20 and avg + 1.25*sd >= 35).
    Tries season_id, then EXACTLY ONE season back ('22026' -> '22025'); older seasons surfaced stale players (Lonzo Ball, last
    qualifying 22021). Also returns durability % = his games / that season's max games by any player.
    season_max_games is {season_id: max_games}. Returns None if he clears the bar in neither season."""
    fallback_season_id = str(int(season_id) - 1)

    cur = conn.cursor()
    cur.execute("""
        SELECT pt.avg_fantasy_score, pt.stddev_fantasy_score, pt.tier, pt.rank_in_season, gl.games_played
        FROM player_tiers pt
        JOIN (
            SELECT player_id, season_id, COUNT(DISTINCT game_id) AS games_played
            FROM game_logs
            GROUP BY player_id, season_id
        ) gl ON gl.player_id = pt.player_id AND gl.season_id = pt.season_id
        WHERE pt.player_id = %s AND pt.season_id = %s
    """, (nba_player_id, season_id))
    row = cur.fetchone()
    used_season_id = season_id

    if row is None:
        cur.execute("""
            SELECT pt.avg_fantasy_score, pt.stddev_fantasy_score, pt.tier, pt.rank_in_season, gl.games_played
            FROM player_tiers pt
            JOIN (
                SELECT player_id, season_id, COUNT(DISTINCT game_id) AS games_played
                FROM game_logs
                GROUP BY player_id, season_id
            ) gl ON gl.player_id = pt.player_id AND gl.season_id = pt.season_id
            WHERE pt.player_id = %s AND pt.season_id = %s
        """, (nba_player_id, fallback_season_id))
        row = cur.fetchone()
        used_season_id = fallback_season_id

    cur.close()
    if row is None:
        return None

    avg, stddev, tier, rank_in_season, games_played = row
    avg, stddev = float(avg), float(stddev)
    spike_bar = round(avg + 1.25 * stddev, 2)

    max_games = season_max_games.get(used_season_id)
    durability_pct = round(games_played / max_games, 3) if max_games else None
    low_durability = durability_pct is not None and durability_pct < DURABILITY_FLAG_THRESHOLD

    return {
        "avg_fantasy_score": avg,
        "stddev_fantasy_score": stddev,
        "tier": tier,
        "rank_in_season": rank_in_season,
        "spike_bar": spike_bar,
        "profile_season_id": used_season_id,
        "is_fallback_season": used_season_id != season_id,
        "games_played": games_played,
        "durability_pct": durability_pct,
        "low_durability": low_durability,
    }


def build_report(conn, league_id: str, season_id: str) -> list[dict]:
    free_agents = get_free_agents(conn, league_id)
    fallback_season_id = str(int(season_id) - 1)
    season_max_games = {
        season_id: get_season_max_games(conn, season_id),
        fallback_season_id: get_season_max_games(conn, fallback_season_id),
    }

    ranked = []
    for p in free_agents:
        if p["nba_player_id"] is None:
            continue  # unmatched crosswalk rows (e.g. 2026-27 rookies) -- no stats to rank by
        profile = get_spike_profile(conn, p["nba_player_id"], season_id, season_max_games)
        if profile is None:
            continue  # never clears the spike bar in season_id or the year before
        ranked.append({**p, **profile})

    ranked.sort(key=lambda r: -r["spike_bar"])
    return ranked


def print_report(report: list[dict], season_id: str, limit: int | None):
    shown = report[:limit] if limit else report
    print(f"\nWaiver-wire spike threats ({len(report)} free agents clear the bar, showing {len(shown)})")
    print(f"{'Player':<24} {'Tier':<8} {'Rank':>5} {'Avg':>7} {'StdDev':>8} {'SpikeBar':>9} {'Durability':>11}  Profile")
    print("-" * 96)
    for r in shown:
        profile_note = f"season {r['profile_season_id']}"
        if r["is_fallback_season"]:
            profile_note += " (fallback)"
        durability_str = f"{r['durability_pct']*100:.0f}%" if r["durability_pct"] is not None else "n/a"
        if r["low_durability"]:
            durability_str += " \u26a0"
        print(f"{r['player_name']:<24} {r['tier']:<8} {r['rank_in_season']:>5} {r['avg_fantasy_score']:>7.2f} "
              f"{r['stddev_fantasy_score']:>8.2f} {r['spike_bar']:>9.2f} {durability_str:>11}  {profile_note}")
    print("\nSpikeBar = avg + 1.25*stddev (players shown already clear the ownable-pool bar of 35).")
    print("This ranks season-long capability, not a prediction for any specific upcoming week.")
    print("'(fallback)' = current season has no games yet; using the player's most recent prior season.")
    print(f"Durability = games_played / that season's real max games by any player. "
          f"'\u26a0' = below {DURABILITY_FLAG_THRESHOLD*100:.0f}% -- a real recent games-missed pattern this "
          f"player's avg_fantasy_score doesn't reflect on its own (see v3.2 Embiid/AD finding).")


# --- bids: price, competition, suggested range ---

def fetch_class_stats(conn):
    cur = conn.cursor()
    cur.execute(CLASS_STATS_SQL)
    stats = {r[0]: {"n": r[1], "median": float(r[2]), "p75": float(r[3]), "p90": float(r[4]), "max": r[5]}
             for r in cur.fetchall()}
    cur.close()
    return stats


def fetch_rivals(conn, league_id, big_bid):
    cur = conn.cursor()
    cur.execute(RIVALS_SQL, {"big": big_bid, "league": league_id})
    rows = [{"roster_id": r[0], "owner": r[1], "remaining": r[2], "wins": r[3], "big_wins": r[4], "max_win": r[5]}
            for r in cur.fetchall()]
    cur.close()
    return rows


def is_big_bidder(r, min_big_wins, min_big_share):
    """True when enough of a rival's winning claims were big bids (a rate, not 'ever')."""
    return r["wins"] > 0 and r["big_wins"] >= min_big_wins and r["big_wins"] / r["wins"] >= min_big_share


def suggest(stats, rivals, my_roster_id, big_bid, min_big_wins, min_big_share, min_sample,
            gains=None, min_upgrade=0.0):
    """Pure function: returns a dict describing the read for one tier's stats (or None) given rivals."""
    me = next((r for r in rivals if r["roster_id"] == my_roster_id), None)
    others = [r for r in rivals if r["roster_id"] != my_roster_id]
    my_remaining = me["remaining"] if me else None
    known = [r["remaining"] for r in others if r["remaining"] is not None]
    richest = max(known) if known else None

    # with gains: a big bidder contests only if the player would actually upgrade that team
    big_bidders = [r["owner"] for r in others
                   if is_big_bidder(r, min_big_wins, min_big_share)
                   and r["remaining"] is not None and r["remaining"] >= big_bid
                   and (gains is None or gains.get(r["roster_id"], 0.0) >= min_upgrade)]
    contested = bool(big_bidders)

    if stats is None:
        return {"low": None, "high": None, "contested": contested, "big_bidders": big_bidders,
                "thin": True, "capped_by": None, "richest": richest, "my_remaining": my_remaining}

    if contested:
        low, high = stats["p75"], stats["p90"]
    else:
        low, high = stats["median"], stats["p75"]
    low = max(1, round(low))
    high = max(low, round(high))

    capped_by = None
    if richest is not None and high > richest + 1:
        high, capped_by = richest + 1, "richest rival"
    if my_remaining is not None and high > my_remaining:
        high, capped_by = my_remaining, "your budget"
    low = min(low, high)

    return {"low": low, "high": high, "contested": contested, "big_bidders": big_bidders,
            "thin": stats["n"] < min_sample, "capped_by": capped_by, "richest": richest,
            "my_remaining": my_remaining}


def print_advice(rows, rivals, args, fit, sched=None):
    first = rows[0][2]
    print(f"\nWaiver bid advisor ({len(rows)} free agents shown). Your budget left: "
          f"{first['my_remaining'] if first['my_remaining'] is not None else 'unknown'}"
          f"; richest rival: {first['richest'] if first['richest'] is not None else 'unknown'}")
    head = f"{'Player':<22} {'Tier':<8} {'SpikeBar':>8} {'Past n':>6} {'Med':>4} {'P90':>4} {'Max':>4}  {'Suggest':>10}"
    if fit:
        head += f" {'You +':>6}  {'Rivals who gain most':<34}"
    if sched:
        head += f" {'Left':>4} {'MTWTFSS':<8} {'Tmrw':<4}"
    print(head + "  Competition")
    print("-" * ((150 if fit else 112) + (18 if sched else 0)))
    names = {r["roster_id"]: r["owner"] for r in rivals}
    for r, st, s, gains in rows:
        if st is None:
            price = f"{'-':>6} {'-':>4} {'-':>4} {'-':>4}"
            sug = "no history"
        else:
            price = f"{st['n']:>6} {st['median']:>4.0f} {st['p90']:>4.0f} {st['max']:>4}"
            sug = f"${s['low']}-${s['high']}" + (" (thin)" if s["thin"] else "")
        line = f"{r['player_name'] + ('*' if r.get('nba_player_id') in getattr(args, 'movers', ()) else ''):<22} {r['tier']:<8} {r['spike_bar']:>8.2f} {price}  {sug:>10}"
        if fit:
            mine = gains.get(args.my_roster_id, 0.0)
            top = sorted(((g, rid) for rid, g in gains.items() if rid != args.my_roster_id and g >= args.min_upgrade),
                         reverse=True)[:3]
            wants = ", ".join(f"{names.get(rid, rid)} +{g:.1f}" for g, rid in top) or "-"
            line += f" {mine:>+6.1f}  {wants:<34}"
        if sched:
            sv = r["_sched"]
            note = "" if sv["source"] == "current" else (" (no NBA team)" if sv["source"] == "no team" else " (last team)")
            line += f" {sv['left']:>4} {sv['strip']:<8} {'Y' if sv['tomorrow'] else '-':<4}"
        comp = ("contested: " + ", ".join(s["big_bidders"])) if s["contested"] else "uncontested"
        if sched and note:
            comp += note
        if s["capped_by"]:
            comp += f"  [capped by {s['capped_by']}]"
        print(line + "  " + comp)
    print(f"\nContested = a big bidder (>= {args.min_big_share*100:.0f}% of their wins at ${args.big_bid}+, at least "
          f"{args.min_big_wins} such wins) who still has ${args.big_bid}+ left"
          + (f" and whom the player would add {args.min_upgrade:g}+ points per game to." if fit else "."))
    print("Suggest: uncontested = median..75th pct of past winning bids for that tier; contested = 75th..90th pct;")
    print("capped at your budget and at (richest rival's remaining + 1). 'thin' = fewer than "
          f"{args.min_sample} past claims in that tier. Heuristic, not a forecast.")
    if sched:
        print("* = changed teams since last season. His old stats are discounted in 'You +' / 'Rivals' (x mover-factor) and in SpikeBar (ownable_player_pool view, x0.90); Tier is not adjusted.")
        print(f"Schedule: week {sched['week']} ({sched['start']} to {sched['end']}); Left = games from tomorrow to the week's end; "
              "strip: 'o' played, '-' past no game, 'x' upcoming, '.' none. Today's games count as played. "
              "'(last team)' = team of his last game, not confirmed current; '(no NBA team)' = not on a roster.")
    if fit:
        print("You + / Rivals: fantasy points per game the player adds to that team's best 9-man lineup "
              "(season averages, or average + 1.25 * stddev with --value spike; a rookie with no stats counts as 0).")


def print_rivals(rivals, args):
    print("\nRivals (FAAB left, history of winning bids):")
    print(f"{'Owner':<18} {'Left':>5} {'Wins':>5} {'Big':>4} {'Big %':>6}  Big bidder?")
    for r in sorted(rivals, key=lambda x: -(x["big_wins"] / x["wins"] if x["wins"] else 0)):
        if r["roster_id"] == args.my_roster_id:
            continue
        pct = 100.0 * r["big_wins"] / r["wins"] if r["wins"] else 0.0
        left = "?" if r["remaining"] is None else r["remaining"]
        flag = "yes" if is_big_bidder(r, args.min_big_wins, args.min_big_share) else ""
        print(f"{r['owner']:<18} {left!s:>5} {r['wins']:>5} {r['big_wins']:>4} {pct:>5.1f}%  {flag}")


# --- trades: lineup value before and after ---

def fold(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c)).lower()


def pick(players, text):
    """Players on a roster whose folded name contains each comma-separated fragment (exactly one each, else error)."""
    out = []
    for frag in [f.strip() for f in text.split(",") if f.strip()]:
        hits = [p for p in players if fold(frag) in fold(p["name"])]
        if len(hits) != 1:
            raise SystemExit(f"'{frag}' matched {len(hits)} players ({', '.join(p['name'] for p in hits) or 'none'}).")
        out.append(hits[0])
    return out


def evaluate(mine, theirs, get, give):
    """Lineup value before/after for both sides. mine/theirs: lists of {name, v, pos}; get from theirs, give from mine."""
    L = lambda ps: best_lineup_value([(p["v"], p["pos"]) for p in ps])
    my_after = [p for p in mine if p not in give] + get
    th_after = [p for p in theirs if p not in get] + give
    return L(mine), L(my_after), L(theirs), L(th_after)


def block(teams, mine, args):
    """Shop one of your players to every team: what each team's best lineup gains from him, and the best 1-for-1 return for you."""
    L = lambda ps: best_lineup_value([(p["v"], p["pos"]) for p in ps])
    star = pick(mine, args.block)[0]
    m0 = L(mine)
    m_without = L([p for p in mine if p is not star])
    print(f"\n{star['name']}: value {star['v']:.1f}; your best lineup {m0:.1f} -> {m_without:.1f} without him ({m_without - m0:+.1f}). Reserve: a return must lift you back above {m_without:.1f} by at least {m0 - m_without:.1f}.")
    print(f"\n{'team':<4} {'owner':<16} {'their gain':>10}   best 1-for-1 return (they must not lose lineup value)")
    rows = []
    for rid, t in teams.items():
        if rid == args.roster_id:
            continue
        theirs = t["players"]
        t0 = L(theirs)
        gain = L(theirs + [star]) - t0
        best = None
        for q in theirs:
            my1 = L([p for p in mine if p is not star] + [q])
            th1 = L([p for p in theirs if p is not q] + [star])
            if th1 - t0 >= 0 and (best is None or my1 > best[0]):
                best = (my1, q, th1 - t0)
        rows.append((gain, rid, t["owner"], best))
    for gain, rid, owner, best in sorted(rows, key=lambda r: -r[0]):
        ret = f"{best[1]['name']} ({best[1]['v']:.1f}): you {best[0] - m0:+.1f} vs now, they {best[2]:+.1f}" if best else "none that leaves them at least even"
        print(f"{rid:<4} {str(owner)[:16]:<16} {gain:>+10.1f}   {ret}")
    print("\nOpen at the top team's best return, then add a second player or pick. Picks and FAAB are not modeled.")


# --- commands ---

def cmd_free_agents(args):
    conn = get_connection()
    league_id = get_current_league_id(conn)
    report = build_report(conn, league_id, args.season_id)
    conn.close()
    print_report(report, args.season_id, args.limit)


def cmd_bids(args):
    conn = get_connection()
    try:
        league_id = get_current_league_id(conn)
        report = build_report(conn, league_id, args.season_id)
        if args.player:
            report = [r for r in report if args.player.lower() in r["player_name"].lower()]
        today = date.fromisoformat(args.today) if args.today else datetime.now(ZoneInfo("America/Chicago")).date()
        plays_on = parse_plays_on(args.plays_on, today)
        sched = None
        if not args.no_schedule or plays_on:
            sched = fetch_schedule_context(conn, args.season_id, today, plays_on)
            if sched is None:
                print(f"NOTE: {today} is not inside a fantasy week in fantasy_weeks; schedule columns skipped.")
                if plays_on:
                    sys.exit("--plays-on needs a fantasy week for today; nothing to filter.")
            else:
                teams = fetch_player_teams(conn, [r["nba_player_id"] for r in report])
                for r in report:
                    tid, src = teams.get(r["nba_player_id"], (None, "no team"))
                    r["_sched"] = {**schedule_view(sched, tid, plays_on), "source": src}
                if plays_on:
                    report = [r for r in report if r["_sched"]["plays_on"]]
                if args.sort == "games":
                    report.sort(key=lambda r: (-r["_sched"]["left"], -r["spike_bar"]))
        report = report[: args.limit]
        if not report:
            print("No matching free agents in the finder's report.")
            return
        class_stats = fetch_class_stats(conn)
        rivals = fetch_rivals(conn, league_id, args.big_bid)
        fit = not args.no_fit
        rosters = positions = values = None
        movers = fetch_movers(conn, args.season_id)
        args.movers = movers
        if fit:
            rosters, positions, values = fetch_fit_inputs(conn, league_id, args.season_id, args.value, movers, args.mover_factor)
    finally:
        conn.close()

    rows = []
    for r in report:
        gains = compute_gains(rosters, positions, r, values, args.value) if fit else {}
        st = class_stats.get(r["tier"])
        s = suggest(st, rivals, args.my_roster_id, args.big_bid, args.min_big_wins, args.min_big_share, args.min_sample,
                    gains=gains if fit else None, min_upgrade=args.min_upgrade)
        rows.append((r, st, s, gains))
    print_advice(rows, rivals, args, fit, sched)
    print_rivals(rivals, args)


def cmd_trade(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT league_id FROM sleeper_current_league")
    league = cur.fetchone()[0]
    movers = fetch_movers(conn, args.season_id)
    _rosters, positions, values = fetch_fit_inputs(conn, league, args.season_id, args.value, movers, args.mover_factor)
    taxi = fetch_taxi(conn, league)
    cur.execute(ROSTERS_SQL, {"league": league})
    teams = {}
    for rid, owner, sid, nba, name in cur.fetchall():
        if sid in taxi.get(rid, ()):
            continue
        teams.setdefault(rid, {"owner": owner, "players": []})["players"].append(
            {"name": name or f"(unmatched, sleeper id {sid})", "v": values.get(nba, 0.0), "pos": positions.get(sid, [])})
    conn.close()
    mine = teams[args.roster_id]["players"]
    if args.block:
        block(teams, mine, args)
        return
    if not args.partner:
        if not args.get:
            raise SystemExit("give --partner, or --get with player names so the owner can be found")
        frags = [f.strip() for f in args.get.split(",") if f.strip()]
        owners = {rid: [f for f in frags if any(fold(f) in fold(p["name"]) for p in t["players"])]
                  for rid, t in teams.items() if rid != args.roster_id}
        full = [rid for rid, hit in owners.items() if len(hit) == len(frags)]
        if len(full) != 1:
            for rid, hit in sorted(owners.items()):
                if hit:
                    print(f"roster {rid} ({teams[rid]['owner']}) has: {', '.join(hit)}")
            raise SystemExit("no single team holds all of those players; pass --partner and ask for one team's players at a time")
        args.partner = full[0]
        print(f"found them on roster {args.partner} ({teams[args.partner]['owner']})")
    theirs = teams[args.partner]["players"]

    if args.list or not (args.get and args.give):
        for rid in (args.roster_id, args.partner):
            ps = sorted(teams[rid]["players"], key=lambda p: -p["v"])
            tot = best_lineup_value([(p["v"], p["pos"]) for p in ps])
            print(f"\nRoster {rid} ({teams[rid]['owner']}): best lineup {tot:.1f} per game ({args.value} basis)")
            for p in ps:
                print(f"  {p['v']:>6.1f}  {p['name']:<24} {'/'.join(p['pos']) or '-'}")
        return

    get, give = pick(theirs, args.get), pick(mine, args.give)
    m0, m1, t0, t1 = evaluate(mine, theirs, get, give)
    print(f"\nYou get : {', '.join(p['name'] for p in get)}")
    print(f"You give: {', '.join(p['name'] for p in give)}")
    print(f"Your best lineup   : {m0:.1f} -> {m1:.1f}  ({m1 - m0:+.1f} per game, {args.value} basis)")
    print(f"Their best lineup  : {t0:.1f} -> {t1:.1f}  ({t1 - t0:+.1f} per game)")
    print(f"Net swing for you vs them: {(m1 - m0) - (t1 - t0):+.1f}")
    if t1 - t0 < -2:
        print("They lose lineup value in this trade, so expect to add picks/FAAB or give a better fit.")
    if m1 - m0 <= 0:
        print("This does not improve your best lineup; only worth it if the extra bench depth or injuries matter to you.")
    print("Picks and FAAB are not modeled here.")


# --- main ---

def main():
    ap = argparse.ArgumentParser(description="Free agents, waiver bids and trades for your roster.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("free-agents", help="rank unrostered free agents by spike threat")
    p.add_argument("--season-id", required=True, help="e.g. 22026")
    p.add_argument("--limit", type=int, default=None, help="show only the top N (default: all)")
    p.set_defaults(fn=cmd_free_agents)

    p = sub.add_parser("bids", help="FAAB bid and competition read for the free-agent targets")
    p.add_argument("--season-id", required=True, help="e.g. 22026")
    p.add_argument("--limit", type=int, default=10, help="top N free agents (default 10)")
    p.add_argument("--player", help="only free agents whose name contains this text (case-insensitive)")
    p.add_argument("--my-roster-id", type=int, default=MY_ROSTER_ID)
    p.add_argument("--big-bid", type=int, default=10, help="what counts as a big winning bid, dollars (default 10)")
    p.add_argument("--min-big-wins", type=int, default=3, help="big wins needed to call a rival a big bidder (default 3)")
    p.add_argument("--min-big-share", type=float, default=0.20, help="share of a rival's wins that must be big bids (default 0.20)")
    p.add_argument("--min-sample", type=int, default=5, help="past claims in a tier before it is not 'thin' (default 5)")
    p.add_argument("--min-upgrade", type=float, default=2.0, help="lineup points per game a player must add to a big bidder to count as contested (default 2.0)")
    p.add_argument("--value", choices=["avg", "spike"], default="spike", help="lineup gain basis: spike = average + 1.25 * stddev (default); avg = season average")
    p.add_argument("--mover-factor", type=float, default=0.90, help="multiplier on last season's numbers for players who changed teams (default 0.90; 1.0 turns it off)")
    p.add_argument("--no-fit", action="store_true", help="skip the lineup-fit calculation")
    p.add_argument("--no-schedule", action="store_true", help="skip the weekly schedule columns")
    p.add_argument("--plays-on", help="only players whose team plays on this day: 'tomorrow' or YYYY-MM-DD")
    p.add_argument("--sort", choices=["finder", "games"], default="finder", help="finder = spike bar (default); games = most games left first")
    p.add_argument("--today", help="pretend today is YYYY-MM-DD (testing; default: today in America/Chicago)")
    p.set_defaults(fn=cmd_bids)

    p = sub.add_parser("trade", help="price a trade by each team's best-lineup change")
    p.add_argument("--partner", type=int, help="roster_id you are trading with (found from --get names if omitted)")
    p.add_argument("--block", help="name fragment of one of your players to shop to every team")
    p.add_argument("--roster-id", type=int, default=MY_ROSTER_ID)
    p.add_argument("--get", help="comma-separated name fragments from the partner's roster")
    p.add_argument("--give", help="comma-separated name fragments from your roster")
    p.add_argument("--list", action="store_true")
    p.add_argument("--value", choices=["avg", "spike"], default="spike")
    p.add_argument("--mover-factor", type=float, default=0.90)
    p.add_argument("--season-id", default="22026")
    p.set_defaults(fn=cmd_trade)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
