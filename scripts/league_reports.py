"""scripts/league_reports.py - read-only league-wide reports from the database (plus Sleeper's official standings for the check).

  python scripts/league_reports.py standings [--league-id ID] [--no-official] [--check]
      Standings, W-L-T and PF/PA built from OUR verified weekly totals (sleeper_roster_week_totals, from locks.py infer), set against
      Sleeper's official standings. Why: Sleeper's matchup points for a finished week drift (an unlocked slot follows the player's
      latest game, a slot can flicker to 0, closed weeks have changed days later), so records built on one read of them are not
      reliable. The verified totals are solved to add up to Sleeper's season total (fpts), which does not drift.
        PF diff / PA diff  ours minus Sleeper's; near 0 = our weekly totals add up to what Sleeper recorded.
        record             flagged when our W-L differs from Sleeper's; that team's weeks are then listed with the margin.
      A league with no verified totals (a past season) falls back to Sleeper's final matchup points and says so. Only ended weeks count.
      --check is the quiet daily mode: print only a problem and exit 1 if a record, PF or PA differs (0 when all match, or while a
      closed week's total is not stored yet).
  python scripts/league_reports.py luck [--owner sweetdiddlydee] [--all]
      Was a record luck or strength? Every week each team is also scored against EVERY other team (all-play): beating 6 of the 9
      others is a 0.67 win. Summed over the season that is the record the scoring deserved.
        exp W      all-play wins            luck  W minus exp W (about +-1.5 wins is ordinary over a full season)
        PF/wk, PA/wk, PF rank               PA vs lg  points allowed per week minus the league average per week
      The current season is short, so its luck is noisy; the projection assumes your all-play rate holds and compares it with the
      wins the 6th-best team needed in past seasons. Uses historical_matchup_results (Sleeper's recorded points), closed regular weeks.
  python scripts/league_reports.py scout MY_ROSTER_ID --week 5 --season-id 22026
      Finds your opponent for that week (sleeper_matchups) and ranks their ENTIRE roster by spike threat (avg + 1.25*stddev from
      player_tiers, NOT the 0.5*stddev lock bar: this asks "how capable of a big score?", not "lock this score?"). One season of
      fallback; durability % flags a recent games-missed pattern; players sharing an NBA team (mode team of the season) are listed
      because stacking raises week-to-week VARIANCE but has no confirmed effect on win rate. Season-long capability, not a forecast.
"""
import argparse
import json
import urllib.request
from collections import defaultdict

from common import get_connection
from roster_tools import DURABILITY_FLAG_THRESHOLD, get_current_league_id, get_season_max_games, get_spike_profile

REGULAR_WEEKS = 21
PLAYOFF_SPOTS = 6



# --- standings: our verified totals vs Sleeper's official table ---

def compute_standings(totals, pairings, closed_weeks):
    """totals {(week, roster): points}, pairings [(week, roster, opponent)], closed_weeks set -> ({roster: stats}, games).
    stats = w, l, t, pf, pa, n. games = [(week, roster, points, opponent, opp_points, result)]; byes and weeks missing a side are skipped."""
    out = defaultdict(lambda: {"w": 0, "l": 0, "t": 0, "pf": 0.0, "pa": 0.0, "n": 0})
    games = []
    for week, rid, opp in pairings:
        if week not in closed_weeks or opp is None:
            continue
        mine, theirs = totals.get((week, rid)), totals.get((week, opp))
        if mine is None or theirs is None:
            continue
        mine, theirs = float(mine), float(theirs)
        s = out[rid]
        s["pf"] += mine
        s["pa"] += theirs
        s["n"] += 1
        res = "W" if mine > theirs else ("L" if mine < theirs else "T")
        s[res.lower()] += 1
        games.append((week, rid, mine, opp, theirs, res))
    return out, games


def official_standings(league_id):
    """{roster: (wins, losses, ties, fpts, fpts_against)} from Sleeper's rosters endpoint."""
    data = json.load(urllib.request.urlopen(f"https://api.sleeper.app/v1/league/{league_id}/rosters", timeout=30))
    out = {}
    for r in data:
        s = r.get("settings") or {}
        out[r["roster_id"]] = (s.get("wins", 0), s.get("losses", 0), s.get("ties", 0),
                               s.get("fpts", 0) + s.get("fpts_decimal", 0) / 100, s.get("fpts_against", 0) + s.get("fpts_against_decimal", 0) / 100)
    return out


def cmd_standings(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SET TRANSACTION READ ONLY")
    if args.league_id:
        cur.execute("SELECT league_id, season FROM sleeper_leagues WHERE league_id = %s", (args.league_id,))
    else:
        cur.execute("SELECT league_id, season FROM sleeper_current_league")
    league, season = cur.fetchone()
    season_id = f"2{season}"
    cur.execute("""SELECT week_number FROM fantasy_weeks WHERE season_id = %s AND week_number <= %s AND week_end_date < current_date""",
                (season_id, REGULAR_WEEKS))
    closed = {w for (w,) in cur.fetchall()}
    cur.execute("""SELECT week_number, roster_id, final_points, status FROM sleeper_roster_week_totals
                   WHERE league_id = %s AND season_id = %s""", (league, season_id))
    rows = cur.fetchall()
    source = "verified weekly totals (sleeper_roster_week_totals)"
    if rows:
        totals = {(w, r): p for w, r, p, _s in rows}
        weak = [(w, r, s) for w, r, _p, s in rows if w in closed and s not in ("unique", "ok")]
    else:
        cur.execute("SELECT week, roster_id, points FROM sleeper_matchup_points_latest WHERE league_id = %s", (league,))
        totals = {(w, r): p for w, r, p in cur.fetchall() if p is not None}
        weak = []
        source = "Sleeper's final matchup points (no verified totals stored for this league)"
    cur.execute("SELECT week, roster_id, opponent_roster_id FROM fantasy_matchups WHERE league_id = %s", (league,))
    pairings = cur.fetchall()
    cur.execute("SELECT roster_id, current_owner_name FROM sleeper_roster_labels_current WHERE league_id = %s", (league,))
    names = dict(cur.fetchall())
    cur.close(); conn.close()

    stats, games = compute_standings(totals, pairings, closed)
    rosters = {r for _w, r, _o in pairings}
    waiting = sorted(w for w in closed if any((w, r) not in totals for r in rosters))
    if args.check:
        # A closed week whose totals are not stored yet is not a mismatch: Sleeper's official numbers already include it and ours
        # will after the next infer run, so the comparison would only be noise. Say so and stop.
        if waiting or not stats:
            print(f"standings check: waiting on week(s) {', '.join(map(str, waiting)) or '-'} (verified totals not stored yet); not compared")
            return
        bad = []
        for rid, (ow, ol, ot, opf, opa) in official_standings(league).items():
            s = stats.get(rid)
            if s is None:
                continue
            if (ow, ol, ot) != (s["w"], s["l"], s["t"]) or abs(s["pf"] - opf) > 0.011 or abs(s["pa"] - opa) > 0.011:
                bad.append(f"{names.get(rid, rid)}: ours {s['w']}-{s['l']}-{s['t']} PF {s['pf']:.2f} PA {s['pa']:.2f}, "
                           f"Sleeper {ow}-{ol}-{ot} PF {opf:.2f} PA {opa:.2f}")
        if bad:
            print("standings check: our standings differ from Sleeper's official ones (run league_reports.py standings for the games):")
            print("\n".join("  " + b for b in bad))
            raise SystemExit(1)
        print(f"standings check: all {len(stats)} records, PF and PA match Sleeper (weeks {min(closed)}-{max(closed)})")
        return
    if not stats:
        raise SystemExit("no closed weeks with totals for both teams")
    official = {} if args.no_official else official_standings(league)
    weeks = sorted({g[0] for g in games})
    print(f"{season}-{str(int(season) + 1)[-2:]} standings after week{'s' if len(weeks) > 1 else ''} {weeks[0]}-{weeks[-1]}, from {source}\n")
    print(f"{'rk':>3} {'team':<17}{'W-L':>7}{'PF':>10}{'PA':>10}" + (f"{'| official':>12}{'PF diff':>10}{'PA diff':>10}  " if official else ""))
    order = sorted(stats, key=lambda r: (-(stats[r]["w"] + 0.5 * stats[r]["t"]), -stats[r]["pf"]))
    differ = []
    for i, rid in enumerate(order, 1):
        s = stats[rid]
        rec = f"{s['w']}-{s['l']}" + (f"-{s['t']}" if s["t"] else "")
        line = f"{i:>3} {names.get(rid, rid):<17}{rec:>7}{s['pf']:>10.2f}{s['pa']:>10.2f}"
        if official and rid in official:
            ow, ol, ot, opf, opa = official[rid]
            orec = f"{ow}-{ol}" + (f"-{ot}" if ot else "")
            flag = "" if (ow, ol, ot) == (s["w"], s["l"], s["t"]) else "  <- record differs"
            if flag:
                differ.append(rid)
            line += f"{'| ' + orec:>12}{s['pf'] - opf:>+10.2f}{s['pa'] - opa:>+10.2f}{flag}"
        print(line)
    if weak:
        print("\nWeeks whose total is not a clean match to Sleeper's season total: "
              + ", ".join(f"week {w} roster {r} ({s})" for w, r, s in sorted(weak)))
    for rid in differ:
        print(f"\n{names.get(rid, rid)}: ours {stats[rid]['w']}-{stats[rid]['l']}, Sleeper {official[rid][0]}-{official[rid][1]}")
        for week, r, mine, opp, theirs, res in sorted(g for g in games if g[1] == rid):
            print(f"  week {week}: {mine:.2f} vs {names.get(opp, opp)} {theirs:.2f}  {res}  (margin {abs(mine - theirs):.2f})")
    if official and not differ:
        print("\nEvery record matches Sleeper's official standings.")



# --- luck: all-play expected wins ---

def compute_luck(rows):
    """rows = [(season, week, owner, points, opp_points)] -> {(season, owner): stats} from every closed regular-season week."""
    weeks = defaultdict(dict)   # (season, week) -> {owner: points}
    for season, week, owner, pts, _opp in rows:
        weeks[(season, week)][owner] = float(pts)
    out = defaultdict(lambda: {"w": 0, "l": 0, "t": 0, "exp": 0.0, "pf": 0.0, "pa": 0.0, "n": 0, "lg_pf": 0.0})
    for season, week, owner, pts, opp in rows:
        scores = weeks[(season, week)]
        others = [v for o, v in scores.items() if o != owner]
        if not others:
            continue
        s = out[(season, owner)]
        pts, opp = float(pts), float(opp)
        s["w"] += pts > opp
        s["l"] += pts < opp
        s["t"] += pts == opp
        s["exp"] += (sum(1 for v in others if pts > v) + 0.5 * sum(1 for v in others if pts == v)) / len(others)
        s["pf"] += pts
        s["pa"] += opp
        s["n"] += 1
        s["lg_pf"] += sum(scores.values()) / len(scores)   # the league's average team score that week
    return out


def cutoff_wins(stats, season):
    """Wins of the PLAYOFF_SPOTS-th best team in a finished season (the number needed to get in)."""
    wins = sorted((s["w"] + 0.5 * s["t"] for (se, _o), s in stats.items() if se == season), reverse=True)
    return wins[PLAYOFF_SPOTS - 1] if len(wins) >= PLAYOFF_SPOTS else None


def cmd_luck(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SET TRANSACTION READ ONLY")
    cur.execute("SELECT season FROM sleeper_current_league")
    current = cur.fetchone()[0]
    cur.execute("""SELECT sl.season, h.week, h.owner_name, h.team_points, h.opponent_points
                   FROM historical_matchup_results h
                   JOIN sleeper_leagues sl ON sl.league_id = h.league_id
                   JOIN fantasy_weeks fw ON fw.season_id = '2' || sl.season AND fw.week_number = h.week
                   WHERE h.week <= %s AND h.result IS NOT NULL AND fw.week_end_date < current_date""", (REGULAR_WEEKS,))
    rows = cur.fetchall()
    cur.close(); conn.close()
    if not rows:
        raise SystemExit("no closed matchup weeks found")

    stats = compute_luck(rows)
    seasons = sorted({s for s, _o in stats})
    label = lambda s: f"{s}-{str(int(s) + 1)[-2:]}"

    def table(season, only=None):
        teams = [(o, s) for (se, o), s in stats.items() if se == season and (only is None or o == only)]
        teams.sort(key=lambda t: -t[1]["pf"])
        rank = {o: i + 1 for i, (o, _s) in enumerate(sorted(((o, s) for (se, o), s in stats.items() if se == season), key=lambda t: -t[1]["pf"]))}
        for o, s in teams:
            n = s["n"]
            rec = f"{int(s['w'])}-{int(s['l'])}" + (f"-{int(s['t'])}" if s["t"] else "")
            lg = s["lg_pf"] / n
            print(f"{('* ' if o == args.owner else '  ')}{o:<17}{rec:>8}{s['exp']:>8.1f}{s['w'] + 0.5 * s['t'] - s['exp']:>+8.1f}"
                  f"{s['pf'] / n:>9.1f}{rank[o]:>6}{s['pa'] / n - lg:>+10.1f}")

    head = f"  {'team':<17}{'W-L':>8}{'exp W':>8}{'luck':>8}{'PF/wk':>9}{'PF rk':>6}{'PA vs lg':>10}"
    for season in seasons:
        n = max(s["n"] for (se, _o), s in stats.items() if se == season)
        print(f"\n{label(season)}: {n} closed regular-season weeks" + (" (in progress)" if season == current else ""))
        print(head)
        table(season, None if (args.all or season == current) else args.owner)
        cut = cutoff_wins(stats, season)
        if season != current and cut is not None:
            print(f"  6th place finished with {cut:g} wins")

    mine = stats.get((current, args.owner))
    cuts = [cutoff_wins(stats, s) for s in seasons if s != current and max(x["n"] for (se, _o), x in stats.items() if se == s) >= REGULAR_WEEKS]
    if mine and cuts:
        n = mine["n"]
        rate = mine["exp"] / n
        proj = mine["w"] + 0.5 * mine["t"] + rate * (REGULAR_WEEKS - n)
        print(f"\nProjection: {args.owner} all-play rate {rate:.2f} over {n} weeks; if it holds, about {proj:.1f} wins in {REGULAR_WEEKS} "
              f"(6th place needed {', '.join(f'{c:g}' for c in cuts)} in past seasons).")
        print("Treat it as a rough marker: a few weeks of scoring is a noisy guide, and trades and injuries move it.")



# --- scout: rank an opponent's roster by spike threat ---

def get_opponent_roster_id(conn, league_id: str, week: int, roster_id: int) -> int:
    """
    Finds the roster sharing my matchup_id for this week. Playoff-
    eliminated teams have matchup_id = NULL and have no opponent --
    raises a clear error rather than silently returning nothing.
    """
    cur = conn.cursor()
    cur.execute("""
        SELECT matchup_id FROM sleeper_matchups
        WHERE league_id = %s AND week = %s AND roster_id = %s
    """, (league_id, week, roster_id))
    row = cur.fetchone()
    if row is None:
        cur.close()
        raise ValueError(f"roster_id={roster_id} has no sleeper_matchups row for week={week}.")
    matchup_id = row[0]
    if matchup_id is None:
        cur.close()
        raise ValueError(f"roster_id={roster_id} has no opponent in week={week} (bracket-eliminated / bye).")

    cur.execute("""
        SELECT roster_id FROM sleeper_matchups
        WHERE league_id = %s AND week = %s AND matchup_id = %s AND roster_id != %s
    """, (league_id, week, matchup_id, roster_id))
    opp_row = cur.fetchone()
    cur.close()
    if opp_row is None:
        raise ValueError(f"No opponent roster found for matchup_id={matchup_id}, week={week}.")
    return opp_row[0]


def get_opponent_players(conn, league_id: str, roster_id: int) -> list[dict]:
    cur = conn.cursor()
    cur.execute("""
        SELECT sleeper_player_id, nba_player_id, player_name, owner_name
        FROM roster_ownership
        WHERE league_id = %s AND roster_id = %s
        ORDER BY player_name
    """, (league_id, roster_id))
    rows = cur.fetchall()
    cur.close()
    return [
        {"sleeper_player_id": r[0], "nba_player_id": r[1], "player_name": r[2], "owner_name": r[3]}
        for r in rows
    ]


def get_player_mode_team(conn, nba_player_id: int, season_id: str) -> int | None:
    """Each player's most-played real NBA team that season -- same
    simplification used in analyze_stacking_roster_construction.py, not
    the exact team for a specific week (no game-level team context
    available without a separate score-matching step)."""
    cur = conn.cursor()
    cur.execute("""
        SELECT team_id, COUNT(*) AS n_games
        FROM game_logs
        WHERE player_id = %s AND season_id = %s
        GROUP BY team_id
        ORDER BY n_games DESC
        LIMIT 1
    """, (nba_player_id, season_id))
    row = cur.fetchone()
    cur.close()
    return row[0] if row else None


def get_player_team_with_fallback(conn, nba_player_id: int, season_id: str) -> int | None:
    """Same one-year-back fallback as get_spike_profile -- REAL BUG
    FIXED 8/26/26: an earlier version passed the raw --season-id
    straight through with no fallback, so for a season with no games
    logged yet (e.g. 22026 before it starts), every team lookup
    silently returned None and the stacking check found nothing even
    when a real stack existed (confirmed case: two players both really
    on Golden State, season's real stats coming from the 22025
    fallback, team lookup querying 22026 and finding zero rows)."""
    team = get_player_mode_team(conn, nba_player_id, season_id)
    if team is not None:
        return team
    fallback_season_id = str(int(season_id) - 1)
    return get_player_mode_team(conn, nba_player_id, fallback_season_id)


def find_stacked_groups(report: list[dict], conn, season_id: str) -> dict:
    """Groups report players (those with a real nba_player_id) by real
    NBA team, using the same one-year fallback as spike profiles --
    both ranked and unranked players are checked, since a player who
    never clears the spike bar can still contribute to a real stack."""
    by_team = defaultdict(list)
    for r in report:
        if r.get("nba_player_id") is None:
            continue
        team_id = get_player_team_with_fallback(conn, r["nba_player_id"], season_id)
        if team_id is not None:
            by_team[team_id].append(r["player_name"])
    return {team_id: names for team_id, names in by_team.items() if len(names) >= 2}


def build_report(conn, league_id: str, roster_id: int, season_id: str) -> list[dict]:
    players = get_opponent_players(conn, league_id, roster_id)
    fallback_season_id = str(int(season_id) - 1)
    season_max_games = {
        season_id: get_season_max_games(conn, season_id),
        fallback_season_id: get_season_max_games(conn, fallback_season_id),
    }

    report = []
    for p in players:
        if p["nba_player_id"] is None:
            report.append({**p, "spike_bar": None, "note": "no crosswalk match -- unmatched Sleeper player"})
            continue
        profile = get_spike_profile(conn, p["nba_player_id"], season_id, season_max_games)
        if profile is None:
            report.append({**p, "spike_bar": None, "note": "never clears the spike bar in season_id or the year before"})
            continue
        report.append({**p, **profile, "note": None})

    # Rank threats (spike_bar known) first, descending; unranked players after.
    ranked = sorted([r for r in report if r["spike_bar"] is not None], key=lambda r: -r["spike_bar"])
    unranked = [r for r in report if r["spike_bar"] is None]
    return ranked + unranked


def print_report(report: list[dict], my_roster_id: int, opp_roster_id: int, week: int, stacked_groups: dict):
    opp_owner = next((r["owner_name"] for r in report if r["owner_name"]), "Unknown")
    print(f"\nWeek {week}: roster_id {my_roster_id} vs roster_id {opp_roster_id} ({opp_owner})")
    print(f"{'Player':<24} {'Tier':<8} {'Rank':>5} {'Avg':>7} {'StdDev':>8} {'SpikeBar':>9} {'Durability':>11}  Profile")
    print("-" * 100)
    for r in report:
        if r["spike_bar"] is None:
            print(f"{r['player_name'] or r['sleeper_player_id']:<24} -- {r['note']}")
            continue
        profile_note = f"season {r['profile_season_id']}"
        if r["is_fallback_season"]:
            profile_note += " (fallback)"
        durability_str = f"{r['durability_pct']*100:.0f}%" if r["durability_pct"] is not None else "n/a"
        if r["low_durability"]:
            durability_str += " \u26a0"
        print(f"{r['player_name']:<24} {r['tier']:<8} {r['rank_in_season']:>5} {r['avg_fantasy_score']:>7.2f} "
              f"{r['stddev_fantasy_score']:>8.2f} {r['spike_bar']:>9.2f} {durability_str:>11}  {profile_note}")
    print("\nSpikeBar = avg + 1.25*stddev (players shown already clear the ownable-pool bar of 35).")
    print("This ranks season-long capability, not a prediction for this specific week.")
    print("'(fallback)' = current season has no games yet; using the player's most recent prior season.")
    print("A player missing from this list either never clears the spike bar, or has <20 games that season.")
    print(f"Durability = games_played / that season's real max games by any player. "
          f"'\u26a0' = below {DURABILITY_FLAG_THRESHOLD*100:.0f}% -- a real recent games-missed pattern this "
          f"player's avg_fantasy_score doesn't reflect on its own (see v3.2 Embiid/AD finding).")

    if stacked_groups:
        print("\nNBA-team stacking on this roster:")
        for team_id, names in stacked_groups.items():
            print(f"  {', '.join(names)} (real NBA team_id {team_id})")
        print("Confirmed real effect: increases this roster's week-to-week VARIANCE (bigger swings both ways),")
        print("but no confirmed effect on their actual win rate once team quality is controlled for --")
        print("informational, not a strength or weakness signal on its own.")


def cmd_scout(args):
    conn = get_connection()
    league_id = get_current_league_id(conn)
    opp_roster_id = get_opponent_roster_id(conn, league_id, args.week, args.roster_id)
    report = build_report(conn, league_id, opp_roster_id, args.season_id)
    stacked_groups = find_stacked_groups(report, conn, args.season_id)
    conn.close()

    print_report(report, args.roster_id, opp_roster_id, args.week, stacked_groups)


# --- main ---

def main():
    ap = argparse.ArgumentParser(description="League-wide reports.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("standings", help="our standings vs Sleeper's official ones")
    p.add_argument("--league-id", help="default: the current league")
    p.add_argument("--no-official", action="store_true", help="skip the Sleeper comparison")
    p.add_argument("--check", action="store_true", help="quiet daily mode: print only a problem and exit 1 if anything differs")
    p.set_defaults(fn=cmd_standings)

    p = sub.add_parser("luck", help="all-play expected wins and luck per team and season")
    p.add_argument("--owner", default="sweetdiddlydee")
    p.add_argument("--all", action="store_true", help="every team in every season (default: your row, plus the current season in full)")
    p.set_defaults(fn=cmd_luck)

    p = sub.add_parser("scout", help="rank an opponent's roster by spike threat for a week")
    p.add_argument("roster_id", type=int, help="your own roster_id")
    p.add_argument("--week", type=int, required=True)
    p.add_argument("--season-id", required=True, help="e.g. 22026")
    p.set_defaults(fn=cmd_scout)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
