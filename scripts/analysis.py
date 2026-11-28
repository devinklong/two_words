"""scripts/analysis.py - the research reports behind the findings in docs/findings.md. All read-only. Run from the project root:

    python scripts/analysis.py age-curve [--min-games 20] [--min-pairs 15] [--csv out.csv]
    python scripts/analysis.py minutes-by-age [--min-games 1] [--min-players 5] [--csv out.csv]
    python scripts/analysis.py picks [--line-start 91] [--line-end 110] [--min-games 20] [--picks]
    python scripts/analysis.py picks-proxy [--line-start 91] [--line-end 110] [--min-games 20] [--slots]
    python scripts/analysis.py ceiling-penalty
    python scripts/analysis.py distribution [--min-n 100]

age-curve: the NBA age curve from the SAME players in back-to-back seasons (each player is compared with himself, so it is not skewed
  by who is in the league at each age). pairs = players seen at an age and again the next season; min/g and fp/g = average change in
  minutes and estimated fantasy points per game from that age to the next; early/late split the seasons; gone = share who did not play
  the next season (read a high one as extra decline); vs peak = running total of min/g with the best age at 0. The season in progress
  is left out. Needs nba_player_season_minutes (backfill_nba.py season-minutes).
minutes-by-age: average minutes per game at each age and season. This is who is ON THE FLOOR at each age, not how one player's minutes
  change as he ages: old players still in the league are the good ones, so the late-30s rows are no forecast. Needs
  nba_player_season_bio (backfill_nba.py bio).
picks: what each rookie-draft slot of OUR league turned into, measured against the REPLACEMENT LINE of that season (the average of the
  players ranked just below the starting pool, default ranks 91-110: 10 teams x 9 starters = 90, then the next 20, roughly the waiver
  wire). Like the lock bar, a pick is worth only what it adds ABOVE that line; a pick that never plays adds 0. vor = points per game
  above the line; clear = share of a band's picks above the line (never played counts as a miss). The line comes from ranks, not the real
  unrostered pool (rosters are only kept for the current week): a yardstick for comparing slots, not a price; move it with
  --line-start/--line-end and see whether the conclusion changes. Needs ingest_sleeper.py drafts and backfill_nba.py bio.
picks-proxy: the same question over many classes, using the NBA draft as a stand-in for the league's rookie draft (3 rounds of 10 = the
  size of an NBA first round, so league pick N is NBA pick N). It first checks the stand-in (rank correlation of league vs NBA pick
  order for the 2025 and 2026 drafts; beyond +-1.96/sqrt(n-1) is distinguishable from chance), then prices every NBA class from 2014 on
  for up to five seasons. Everything comes from nba_player_season_minutes (estimated fantasy points, no game bonuses or technicals), so
  it is internally consistent but not comparable to the exact scores in `picks`. Managers move players with immediate minutes up the
  board, so the stand-in tends to flatter LATE slots: if late slots still look empty here, that is a stronger result.
  Needs backfill_nba.py draft-history and season-minutes.
ceiling-penalty: does the ceiling multiplier (0.5 sd) cost elite players more than the rest? Compares oracle capture at mult 0.0 vs 0.5
  by tier on the TRAIN seasons (floor 35). If 1_elite drops more than the others, one global multiplier over-penalizes stars.
distribution: tests the normal-scores assumption the hold curve is built on. (1) shape: skew, kurtosis and tail shares vs a normal curve,
  overall and by tier; (2) outcome: at or above the lock bar with 1-3 games left, how often a later game really beat the score vs what the
  normal model predicts. OVER = the model says HOLD too often; UNDER = it says lock too early. Season mean/sd are in sample.
"""
import argparse
import csv
import math
from collections import defaultdict

from common import get_connection



# --- age curve ---

def cmd_age(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SET TRANSACTION READ ONLY")
    cur.execute("SELECT to_regclass('nba_player_season_minutes')")
    if cur.fetchone()[0] is None:
        raise SystemExit("nba_player_season_minutes is missing: run  python scripts/backfill_nba.py season-minutes  first")
    cur.execute("SELECT season_id FROM current_season_config WHERE id = 1")
    current = cur.fetchone()[0]
    cur.execute("""SELECT player_id, season_id, floor(age)::int, games, minutes, est_fantasy_points
                   FROM nba_player_season_minutes WHERE age IS NOT NULL AND season_id < %s""", (current,))
    rows = {}
    for pid, sid, age, games, minutes, fp in cur.fetchall():
        rows[(pid, int(sid[1:]))] = (age, int(games), float(minutes) / games, float(fp or 0) / games)
    cur.close(); conn.close()
    years = sorted({y for _p, y in rows})
    if len(years) < 2:
        raise SystemExit("need at least two finished seasons in nba_player_season_minutes")
    last = years[-1]
    start_years = years[:-1]
    split = start_years[len(start_years) // 2]   # pairs starting before this season are 'early'

    d_min, d_fp, early, late = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    seen, gone = defaultdict(int), defaultdict(int)
    for (pid, y), (age, games, mpg, fpg) in rows.items():
        if y == last or games < args.min_games:
            continue
        seen[age] += 1
        nxt = rows.get((pid, y + 1))
        if nxt is None:
            gone[age] += 1
            continue
        if nxt[1] < args.min_games:
            continue
        d_min[age].append(nxt[2] - mpg)
        d_fp[age].append(nxt[3] - fpg)
        (early if y < split else late)[age].append(nxt[2] - mpg)

    ages = sorted(a for a in d_min if d_min[a])
    avg = lambda xs: sum(xs) / len(xs) if xs else None
    running, level = 0.0, {}
    for a in ages:   # level[a] = minutes relative to the first age, at age a (before applying a's own change)
        level[a] = running
        running += avg(d_min[a])
    peak = max(level.values())

    lab = lambda y: f"{y}-{str(y + 1)[-2:]}"
    f = lambda v, w=7: f"{'':>{w}}" if v is None else f"{v:>+{w}.2f}"
    print(f"Age curve from back-to-back seasons, {lab(years[0])} to {lab(last)} ({args.min_games}+ games in both seasons)")
    print(f"early = pairs starting {lab(start_years[0])} to {lab(split - 1)}; late = pairs starting {lab(split)} to {lab(start_years[-1])}\n")
    print(f"{'age':>4}{'pairs':>7}{'min/g':>8}{'early':>8}{'late':>8}{'fp/g':>8}{'gone':>7}{'vs peak':>9}")
    out = []
    for a in ages:
        k = len(d_min[a])
        g = 100.0 * gone[a] / seen[a] if seen[a] else 0.0
        print(f"{a:>4}{k:>6}{'*' if k < args.min_pairs else ' '}{f(avg(d_min[a]), 8)}{f(avg(early[a]), 8)}{f(avg(late[a]), 8)}{f(avg(d_fp[a]), 8)}"
              f"{g:>6.0f}%{level[a] - peak:>9.1f}")
        out.append([a, k, round(avg(d_min[a]), 3), None if not early[a] else round(avg(early[a]), 3), None if not late[a] else round(avg(late[a]), 3),
                    round(avg(d_fp[a]), 3), round(g, 1), round(level[a] - peak, 2)])
    best = max(level, key=level.get)
    print(f"\n* fewer than {args.min_pairs} pairs. Each row is the change from that age to the next age.")
    print(f"Minutes peak at age {best} on this curve. 'gone' = no games at all the following season.")
    if args.csv:
        with open(args.csv, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["age", "pairs", "d_min_per_game", "d_min_early", "d_min_late", "d_est_fp_per_game", "gone_pct", "minutes_vs_peak"])
            w.writerows(out)
        print(f"wrote {args.csv}")



# --- minutes by age ---

def cmd_minutes(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SET TRANSACTION READ ONLY")
    cur.execute("SELECT to_regclass('nba_player_season_bio')")
    if cur.fetchone()[0] is None:
        raise SystemExit("nba_player_season_bio is missing: run  python scripts/backfill_nba.py bio  first")
    cur.execute("""
        WITH ps AS (
            SELECT g.season_id, g.player_id, count(*) AS games, sum(g.minutes) AS minutes
            FROM game_logs g WHERE g.season_id LIKE '2%%' AND g.minutes IS NOT NULL
            GROUP BY 1, 2 HAVING count(*) >= %s)
        SELECT ps.season_id, floor(b.age)::int AS age, count(*) AS players, sum(ps.games) AS games, sum(ps.minutes) AS minutes
        FROM ps JOIN nba_player_season_bio b ON b.player_id = ps.player_id AND b.season_id = ps.season_id
        WHERE b.age IS NOT NULL GROUP BY 1, 2 ORDER BY 2, 1""", (args.min_games,))
    cell = {}
    for sid, age, players, games, minutes in cur.fetchall():
        cell[(age, sid)] = (int(players), int(games), float(minutes))
    cur.execute("""SELECT count(*) FROM (SELECT g.season_id, g.player_id FROM game_logs g
                       LEFT JOIN nba_player_season_bio b ON b.player_id = g.player_id AND b.season_id = g.season_id
                       WHERE g.season_id LIKE '2%%' AND b.age IS NULL GROUP BY 1, 2) x""")
    no_age = cur.fetchone()[0]
    cur.close(); conn.close()
    if not cell:
        raise SystemExit("no rows: is nba_player_season_bio loaded for the seasons in game_logs?")

    seasons = sorted({s for _a, s in cell})
    ages = sorted({a for a, _s in cell})
    label = lambda s: f"{s[1:]}-{str(int(s[1:]) + 1)[-2:]}"
    total = defaultdict(lambda: [0, 0, 0.0])
    for (age, _sid), (p, g, m) in cell.items():
        t = total[age]; t[0] += p; t[1] += g; t[2] += m

    def fmt(v):
        if v is None:
            return f"{'':>9}"
        p, g, m = v
        return f"{m / g:>8.1f}{'*' if p < args.min_players else ' '}"

    print(f"Average minutes per game by age" + (f" (player-seasons with {args.min_games}+ games)" if args.min_games > 1 else ""))
    print(f"{'age':>4} " + "".join(f"{label(s):>9}" for s in seasons) + f"{'all':>9}{'players':>9}")
    for age in ages:
        print(f"{age:>4} " + "".join(fmt(cell.get((age, s))) for s in seasons) + fmt(tuple(total[age])) + f"{total[age][0]:>8}")
    print(f"\n* fewer than {args.min_players} players. 'players' counts player-seasons across all seasons shown."
          + (f" The current season ({label(seasons[-1])}) is in progress." if seasons else ""))
    if no_age:
        print(f"{no_age} player-season(s) in game_logs have no age and are left out.")

    print(f"\nPlayers at each age")
    print(f"{'age':>4} " + "".join(f"{label(s):>9}" for s in seasons))
    for age in ages:
        print(f"{age:>4} " + "".join(f"{(cell.get((age, s)) or ('',))[0]:>9}" for s in seasons))

    if args.csv:
        with open(args.csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["age", "season_id", "players", "games", "avg_minutes_per_game"])
            for (age, sid), (p, g, m) in sorted(cell.items()):
                w.writerow([age, sid, p, g, round(m / g, 2)])
        print(f"\nwrote {args.csv}")



# --- pick value: the replacement line and the league's own drafts ---

PICK_YEARS = (1, 2, 3)


def replacement_line(fpg_by_player, start, end):
    """fpg_by_player = {player_id: points per game} for the players with enough games. -> (line, ranks {player_id: rank})."""
    ordered = sorted(fpg_by_player.items(), key=lambda kv: -kv[1])
    ranks = {pid: i + 1 for i, (pid, _v) in enumerate(ordered)}
    window = [v for pid, v in ordered if start <= ranks[pid] <= end]
    return (sum(window) / len(window) if window else None), ranks


def band(pick_in_round, teams, rnd):
    """'R1 early/mid/late' by thirds of the round; later rounds are one band each."""
    if rnd >= 3:
        return "R3+"
    third = (pick_in_round - 1) * 3 // max(teams, 1)
    return f"R{rnd} {('early', 'mid', 'late')[min(third, 2)]}"


def vor(fpg, line):
    return max(0.0, fpg - line) if fpg is not None and line is not None else 0.0


def cmd_picks(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SET TRANSACTION READ ONLY")
    for t in ("sleeper_draft_picks", "nba_player_season_bio"):
        cur.execute("SELECT to_regclass(%s)", (t,))
        if cur.fetchone()[0] is None:
            raise SystemExit(f"{t} is missing: run python scripts/ingest_sleeper.py drafts and python scripts/backfill_nba.py bio first")
    cur.execute("SELECT season_id FROM current_season_config WHERE id = 1")
    current = cur.fetchone()[0]

    cur.execute("""SELECT d.draft_id, d.season, d.teams, p.round, p.pick_no, p.nba_player_id, p.player_name,
                          (SELECT max(b.draft_year) FROM nba_player_season_bio b WHERE b.player_id = p.nba_player_id)
                   FROM sleeper_draft_picks p JOIN sleeper_drafts d USING (draft_id) ORDER BY d.season, p.pick_no""")
    picks = cur.fetchall()
    if not picks:
        raise SystemExit("no drafts loaded: run python scripts/ingest_sleeper.py drafts")

    # a draft is a ROOKIE draft when most of its identified players were drafted by the NBA that same year
    by_draft = defaultdict(list)
    for r in picks:
        by_draft[(r[0], r[1])].append(r)
    rookie_drafts = set()
    for (did, season), rows in by_draft.items():
        known = [x for x in rows if x[7] is not None]
        same = sum(1 for x in known if x[7] == int(season))
        kind = "rookie" if known and same / len(known) >= 0.5 else "startup/other"
        print(f"{season} draft {did}: {len(rows)} picks, {same} of {len(known)} identified players were that year's NBA draftees -> {kind} draft")
        if kind == "rookie":
            rookie_drafts.add(did)
    if not rookie_drafts:
        raise SystemExit("no rookie drafts found")

    cur.execute("""SELECT season_id, player_id, count(*), avg(fantasy_score)
                   FROM game_fantasy_scores WHERE season_id >= '22021' GROUP BY 1, 2""")
    stats = defaultdict(dict)   # season_id -> {player: (games, fpg)}
    for sid, pid, g, fpg in cur.fetchall():
        stats[sid][pid] = (int(g), float(fpg))
    cur.close(); conn.close()

    lines, ranks, in_progress = {}, {}, {}
    for sid, players in stats.items():
        floor_games = args.min_games if sid != current else max(3, args.min_games // 3)
        lines[sid], ranks[sid] = replacement_line({p: v[1] for p, v in players.items() if v[0] >= floor_games}, args.line_start, args.line_end)
        in_progress[sid] = sid == current

    rows = []   # (draft_season, band, pick_no, name, [(sid, games, fpg, rank, vor) per year])
    for did, season, teams, rnd, pick_no, pid, name, _dy in picks:
        if did not in rookie_drafts:
            continue
        teams = teams or 10
        years = []
        for k in PICK_YEARS:
            sid = f"2{int(season) + k - 1}"
            if sid not in stats:
                years.append(None)
                continue
            g, fpg = stats[sid].get(pid, (0, None)) if pid else (0, None)
            qualifies = fpg is not None and sid in ranks and pid in ranks[sid]
            years.append((sid, g, fpg, ranks[sid].get(pid) if qualifies else None, vor(fpg, lines.get(sid)) if g else 0.0))
        rows.append((season, band((pick_no - 1) % teams + 1, teams, rnd), pick_no, name or "?", years))

    if args.picks:
        print(f"\n{'draft':<6}{'pick':>5}  {'player':<24}" + "".join(f"{'year ' + str(k):>22}" for k in PICK_YEARS))
        for season, b, pick_no, name, years in rows:
            cells = []
            for y in years:
                cells.append(f"{'':>22}" if y is None else (f"{'no games':>22}" if not y[1] else
                             f"{y[2]:>8.1f} #{(y[3] or 0):<4} +{y[4]:<5.1f}{'~' if in_progress[y[0]] else ' '}"[:22].rjust(22)))
            print(f"{season:<6}{pick_no:>5}  {name:<24}" + "".join(cells))
        print("   points/g, rank among players with enough games, +points/g above the line; ~ = season in progress")

    print(f"\nReplacement line (average fantasy points/g of ranks {args.line_start}-{args.line_end}): "
          + ", ".join(f"{sid[1:]}: {lines[sid]:.1f}" for sid in sorted(lines) if lines[sid] is not None))
    order = ["R1 early", "R1 mid", "R1 late", "R2 early", "R2 mid", "R2 late", "R3+"]
    print(f"\n{'band':<10}{'picks':>6}" + "".join(f"{'yr' + str(k) + ' clear':>10}{'yr' + str(k) + ' vor':>9}" for k in PICK_YEARS))
    for b in order:
        grp = [r for r in rows if r[1] == b]
        if not grp:
            continue
        cells = ""
        for i in range(len(PICK_YEARS)):
            ys = [r[4][i] for r in grp if r[4][i] is not None]
            if not ys:
                cells += f"{'':>10}{'':>9}"
                continue
            cells += f"{100.0 * sum(1 for y in ys if y[4] > 0) / len(ys):>9.0f}%{sum(y[4] for y in ys) / len(ys):>9.2f}"
        print(f"{b:<10}{len(grp):>6}{cells}")
    print("\nclear = share above the line (never played = miss). vor = average points/g above the line, 0 when below. A year with no "
          "seasons yet (or still in progress) is thinner than the rest; with two or three drafts, read these as rough bands, not prices.")



# --- pick value proxy: the NBA draft as a stand-in ---

PROXY_YEARS = (1, 2, 3, 4, 5)


def ranks_avg(xs):
    """Ranks 1..n with ties sharing their average rank."""
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    out = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            out[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return out


def spearman(xs, ys):
    """Rank correlation, or None with fewer than 3 pairs or no spread."""
    if len(xs) < 3:
        return None
    rx, ry = ranks_avg(xs), ranks_avg(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    sxx = sum((a - mx) ** 2 for a in rx)
    syy = sum((b - my) ** 2 for b in ry)
    if sxx == 0 or syy == 0:
        return None
    return sum((a - mx) * (b - my) for a, b in zip(rx, ry)) / math.sqrt(sxx * syy)


def season_value(stat, line, min_games):
    """(fpg, vor) for one season row (games, fpg) against that season's line; below min games or no row -> (fpg, 0)."""
    if stat is None:
        return None, 0.0
    games, fpg = stat
    if games < min_games or line is None:
        return fpg, 0.0
    return fpg, max(0.0, fpg - line)


def cmd_picks_proxy(args):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SET TRANSACTION READ ONLY")
    for t in ("nba_draft_history", "nba_player_season_minutes"):
        cur.execute("SELECT to_regclass(%s)", (t,))
        if cur.fetchone()[0] is None:
            raise SystemExit(f"{t} is missing: run python scripts/backfill_nba.py draft-history and season-minutes first")
    cur.execute("SELECT season_id FROM current_season_config WHERE id = 1")
    current = cur.fetchone()[0]
    cur.execute("""SELECT season_id, player_id, games, est_fantasy_points FROM nba_player_season_minutes
                   WHERE season_id < %s AND games > 0""", (current,))
    stats = defaultdict(dict)   # season_id -> {player: (games, est fp per game)}
    for sid, pid, g, fp in cur.fetchall():
        stats[sid][pid] = (int(g), float(fp or 0) / int(g))
    cur.execute("SELECT draft_year, overall_pick, player_id, player_name FROM nba_draft_history WHERE overall_pick <= 30 ORDER BY 1, 2")
    draft = cur.fetchall()
    cur.execute("""SELECT d.season, p.pick_no, p.nba_player_id FROM sleeper_draft_picks p JOIN sleeper_drafts d USING (draft_id)
                   WHERE d.season IN ('2025', '2026') AND d.rounds = 3 AND p.nba_player_id IS NOT NULL""")
    league = cur.fetchall()
    cur.close(); conn.close()
    if not draft:
        raise SystemExit("nba_draft_history is empty")
    last_done = max(int(s[1:]) for s in stats)   # start year of the latest finished season

    lines = {sid: replacement_line({p: v[1] for p, v in pl.items() if v[0] >= args.min_games}, args.line_start, args.line_end)[0]
             for sid, pl in stats.items()}

    # --- how closely does league order follow NBA order?
    nba_pick = {(y, pid): pk for y, pk, pid, _n in draft}
    print("Does the NBA draft order stand in for the league's draft order?")
    first_season = {}
    for season in ("2025", "2026"):
        pairs = [(pk, nba_pick[(int(season), pid)], pid) for s, pk, pid in league if s == season and (int(season), pid) in nba_pick]
        r = spearman([a for a, _b, _p in pairs], [b for _a, b, _p in pairs])
        if r is None:
            print(f"  {season}: not enough matched picks")
            continue
        print(f"  {season}: {len(pairs)} of the league's 30 picks were NBA first-rounders; league pick vs NBA pick rank correlation {r:+.2f} "
              f"(chance-level band +-{1.96 / math.sqrt(len(pairs) - 1):.2f})")
        first_season[season] = pairs
    pairs = first_season.get("2025")
    sid1 = "22025"
    if pairs and sid1 in stats:
        fpg = [stats[sid1].get(pid, (0, 0.0))[1] for _a, _b, pid in pairs]
        r_league = spearman([a for a, _b, _p in pairs], [-x for x in fpg])
        r_nba = spearman([b for _a, b, _p in pairs], [-x for x in fpg])
        if r_league is not None and r_nba is not None:
            print(f"  2025 class, first-season fantasy points/g (never played = 0): league pick order {r_league:+.2f}, NBA pick order {r_nba:+.2f}"
                  f" ({'league' if r_league > r_nba else 'NBA'} order predicted it better)")

    # --- the proxy over every finished class
    picks = []   # (slot, class, [(fpg, vor) or None per year])
    for y, pk, pid, _name in draft:
        yrs = []
        for k in PROXY_YEARS:
            sid = f"2{y + k - 1}"
            yrs.append(None if y + k - 1 > last_done or sid not in stats else season_value(stats[sid].get(pid), lines.get(sid), args.min_games))
        if yrs[0] is not None:
            picks.append((pk, y, yrs))
    classes = sorted({y for _s, y, _v in picks})
    print(f"\nNBA classes {classes[0]}-{classes[-1]} as the stand-in for the league draft; replacement line (ranks {args.line_start}-{args.line_end}, "
          f"est. fantasy points/g): " + ", ".join(f"{s[1:]}: {lines[s]:.1f}" for s in sorted(lines) if lines[s]))

    order = ["R1 early", "R1 mid", "R1 late", "R2 early", "R2 mid", "R2 late", "R3+"]
    def key(slot):
        return band((slot - 1) % 10 + 1, 10, (slot - 1) // 10 + 1)

    def table(label, groups):
        print(f"\n{label:<10}{'picks':>6}" + "".join(f"{'yr' + str(k) + ' clear':>10}{'yr' + str(k) + ' vor':>9}" for k in PROXY_YEARS)
              + f"{'3-yr total':>12}{'5-yr total':>12}")
        for name, grp in groups:
            if not grp:
                continue
            cells = ""
            for i in range(len(PROXY_YEARS)):
                ys = [v[i] for _s, _y, v in grp if v[i] is not None]
                cells += f"{'':>10}{'':>9}" if not ys else f"{100.0 * sum(1 for _f, vv in ys if vv > 0) / len(ys):>9.0f}%{sum(vv for _f, vv in ys) / len(ys):>9.2f}"
            def total(n):
                full = [v for _s, _y, v in grp if all(x is not None for x in v[:n])]
                return f"{sum(sum(vv for _f, vv in v[:n]) for v in full) / len(full):>12.1f}" if full else f"{'':>12}"
            print(f"{name:<10}{len(grp):>6}{cells}{total(3)}{total(5)}")

    table("band", [(b, [p for p in picks if key(p[0]) == b]) for b in order])
    if args.slots:
        table("slot", [(f"pick {s}", [p for p in picks if p[0] == s]) for s in range(1, 31)])
    full3 = sum(1 for p in picks if all(x is not None for x in p[2][:3]))
    full5 = sum(1 for p in picks if all(x is not None for x in p[2][:5]))
    print(f"\nclear = share above the line (never played, or under {args.min_games} games = miss). vor = average points/g above the line, 0 when below.")
    print(f"3-yr total = points/g above the line summed over seasons 1-3, averaged over picks with all three seasons finished ({full3} picks); "
          f"5-yr total the same over five seasons ({full5} picks). Read the totals as 'points per game of lineup edge over the waiver line, "
          f"added up across years'.")



# --- ceiling penalty by tier ---

CP_K_POOL = 1.25
CP_T_POOL = 35
CP_FLOOR = 35
CP_TRAIN_SEASONS = ('22021', '22022', '22023')
CP_REPLACEMENT = 30

TIER_QUERY = """
WITH pool_games AS (
    SELECT
        gfswe.*,
        pt.tier,
        GREATEST(%(floor)s, pt.avg_fantasy_score + %(mult)s * pt.stddev_fantasy_score) AS lock_bar
    FROM game_fantasy_scores_weekly_effective gfswe
    JOIN player_tiers pt ON pt.player_id = gfswe.player_id AND pt.season_id = gfswe.season_id
    WHERE gfswe.season_id IN %(train_seasons)s
),
first_lock AS (
    SELECT DISTINCT ON (player_id, season_id, week_number)
        player_id, season_id, week_number, tier, fantasy_score AS locked_score
    FROM pool_games
    WHERE fantasy_score >= lock_bar
    ORDER BY player_id, season_id, week_number, game_date ASC
),
last_game AS (
    SELECT DISTINCT ON (player_id, season_id, week_number)
        player_id, season_id, week_number, fantasy_score AS final_score
    FROM pool_games
    WHERE games_remaining_in_week = 0
    ORDER BY player_id, season_id, week_number, game_date DESC
),
oracle AS (
    SELECT player_id, season_id, week_number, tier,
        GREATEST(MAX(fantasy_score), %(replacement)s) AS oracle_score
    FROM pool_games
    GROUP BY player_id, season_id, week_number, tier
),
player_weeks AS (
    SELECT DISTINCT player_id, season_id, week_number, tier FROM pool_games
),
banked AS (
    SELECT
        pw.tier,
        COALESCE(fl.locked_score, GREATEST(lg.final_score, %(replacement)s)) AS policy_banked_score,
        o.oracle_score
    FROM player_weeks pw
    JOIN oracle o USING (player_id, season_id, week_number, tier)
    JOIN last_game lg USING (player_id, season_id, week_number)
    LEFT JOIN first_lock fl USING (player_id, season_id, week_number, tier)
)
SELECT
    tier,
    COUNT(*) AS player_weeks,
    ROUND(AVG(policy_banked_score)::NUMERIC, 3) AS avg_policy_banked,
    ROUND(AVG(oracle_score)::NUMERIC, 3) AS avg_oracle,
    ROUND((100.0 * AVG(policy_banked_score) / AVG(oracle_score))::NUMERIC, 2) AS pct_of_oracle
FROM banked
GROUP BY tier
ORDER BY tier;
"""


def cmd_ceiling(args):
    import pandas as pd
    conn = get_connection()

    print("=== mult=0.0 (no ceiling requirement, bar = GREATEST(35, own avg)) ===")
    df0 = pd.read_sql(TIER_QUERY, conn, params={
        "floor": CP_FLOOR, "mult": 0.0,
        "train_seasons": CP_TRAIN_SEASONS, "replacement": CP_REPLACEMENT,
    })
    print(df0.to_string(index=False))

    print("\n=== mult=0.5 (validated config) ===")
    df05 = pd.read_sql(TIER_QUERY, conn, params={
        "floor": CP_FLOOR, "mult": 0.5,
        "train_seasons": CP_TRAIN_SEASONS, "replacement": CP_REPLACEMENT,
    })
    print(df05.to_string(index=False))

    conn.close()

    merged = df0.merge(df05, on="tier", suffixes=("_mult0", "_mult05"))
    merged["oracle_pct_drop"] = merged["pct_of_oracle_mult0"] - merged["pct_of_oracle_mult05"]

    print("\n=== Cost of adding the ceiling requirement, by tier ===")
    print(merged[["tier", "pct_of_oracle_mult0", "pct_of_oracle_mult05", "oracle_pct_drop"]].to_string(index=False))
    print("\nIf '1_elite' shows a bigger oracle_pct_drop than the other tiers, that's real evidence")
    print("a single global ceiling_multiplier over-penalizes top players specifically.")


# --- score distribution ---

POOL_SQL = """
WITH ranked AS (
    SELECT player_id, season_id, avg_fantasy_score AS mu, stddev_fantasy_score AS sd,
           ROW_NUMBER() OVER (PARTITION BY season_id ORDER BY avg_fantasy_score DESC, player_id) AS rk
    FROM player_season_fantasy_stats
    WHERE games_played >= 20 AND stddev_fantasy_score > 0 AND avg_fantasy_score + 1.25 * stddev_fantasy_score >= 35),
pool AS (SELECT *, CASE WHEN rk <= 25 THEN '1_elite' WHEN rk <= 75 THEN '2_mid' ELSE '3_lower' END AS tier,
                 lock_bar(mu, sd, 35, 0.5) AS bar FROM ranked),
g AS (
    SELECT p.tier, p.mu, p.sd, p.bar, e.fantasy_score AS score, e.games_remaining_in_week AS left_in_week,
           MAX(e.fantasy_score) OVER (PARTITION BY e.player_id, e.season_id, e.week_number ORDER BY e.game_date DESC
                                      ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS best_after
    FROM game_fantasy_scores_weekly_effective e JOIN pool p ON p.player_id = e.player_id AND p.season_id = e.season_id)
SELECT tier, mu, sd, bar, score, left_in_week, best_after FROM g
"""


def gap_bucket(gap):
    return "0-5" if gap < 5 else "5-10" if gap < 10 else "10-15" if gap < 15 else "15+"


def cmd_distribution(args):
    import numpy as np
    from scipy import stats

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SET TRANSACTION READ ONLY")
    cur.execute(POOL_SQL)
    rows = cur.fetchall()
    cur.close(); conn.close()
    tier = np.array([r[0] for r in rows])
    mu, sd, bar, score = (np.array([float(r[i]) for r in rows]) for i in (1, 2, 3, 4))
    left = np.array([int(r[5]) if r[5] is not None else 0 for r in rows])
    best_after = np.array([float(r[6]) if r[6] is not None else -1.0 for r in rows])
    z = (score - mu) / sd
    print(f"{len(rows)} player-games in the model's pool\n")

    print("1 SHAPE: share of real games above +k sd (normal curve in brackets)")
    print(f"  {'group':<9} {'games':>7} {'skew':>6} {'ex.kurt':>8}  {'>+0.5sd':>14} {'>+1sd':>14} {'>+1.5sd':>14} {'>+2sd':>14}")
    verdict_fat = False
    for name, mask in [("all", np.ones(len(z), bool))] + [(t, tier == t) for t in sorted(set(tier))]:
        zz = z[mask]
        cells = []
        for k in (0.5, 1.0, 1.5, 2.0):
            cells.append(f"{(zz > k).mean() * 100:5.1f}% [{(1 - stats.norm.cdf(k)) * 100:4.1f}%]")
        print(f"  {name:<9} {len(zz):>7} {stats.skew(zz):>6.2f} {stats.kurtosis(zz):>8.2f}  " + " ".join(f"{c:>14}" for c in cells))
        if name == "all" and (zz > 2.0).mean() > 1.3 * (1 - stats.norm.cdf(2.0)):
            verdict_fat = True
    print("  skew > 0 = right tail longer than normal; positive excess kurtosis = fatter tails than normal.")
    print(f"  Verdict: {'upper tail is FATTER than the normal model assumes (more big games than predicted)' if verdict_fat else 'upper tail is close to normal'}\n")

    print("2 OUTCOME: at or above the lock bar, how often a later game beat the score")
    print(f"  {'left':>4} {'above bar':>9} {'n':>7} {'real':>7} {'normal':>7} {'real-normal':>12}")
    over = under = 0
    for k in (1, 2, 3):
        for b in ("0-5", "5-10", "10-15", "15+"):
            m = (score >= bar) & (left == k) & np.array([gap_bucket(s - r) == b for s, r in zip(score, bar)])
            n = int(m.sum())
            if n == 0:
                continue
            real = float((best_after[m] > score[m]).mean())
            pred = float((1 - stats.norm.cdf(z[m]) ** k).mean())
            flag = ""
            if n >= args.min_n and abs(real - pred) > 0.05:
                flag = "  <-- model " + ("OVER" if pred > real else "UNDER") + "-states a later beat"
                over += pred > real
                under += pred < real
            print(f"  {k:>4} {b:>9} {n:>7} {real * 100:>6.1f}% {pred * 100:>6.1f}% {(real - pred) * 100:>+11.1f}{flag}")
    print("  OVER = the normal model says a later game is more likely to beat your lock than really happened (it tells you to HOLD too often);")
    print("  UNDER = it says a later game is less likely than really happened (it tells you to lock too early).")
    print(f"\nGroups with a gap over 5 points and {args.min_n}+ cases: {int(over)} OVER, {int(under)} UNDER")


# --- main ---

def main():
    ap = argparse.ArgumentParser(description="Research reports.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("age-curve", help="age curve from the same players in back-to-back seasons")
    p.add_argument("--min-games", type=int, default=20, help="games needed in BOTH seasons for a pair to count (default 20)")
    p.add_argument("--min-pairs", type=int, default=15, help="ages with fewer pairs are marked * (default 15)")
    p.add_argument("--csv")
    p.set_defaults(fn=cmd_age)

    p = sub.add_parser("minutes-by-age", help="average minutes per game by age and season")
    p.add_argument("--min-games", type=int, default=1)
    p.add_argument("--min-players", type=int, default=5)
    p.add_argument("--csv")
    p.set_defaults(fn=cmd_minutes)

    p = sub.add_parser("picks", help="what each rookie-draft slot of the league turned into")
    p.add_argument("--line-start", type=int, default=91)
    p.add_argument("--line-end", type=int, default=110)
    p.add_argument("--min-games", type=int, default=20, help="games for a player to be ranked in a finished season (default 20)")
    p.add_argument("--picks", action="store_true", help="also list every pick")
    p.set_defaults(fn=cmd_picks)

    p = sub.add_parser("picks-proxy", help="the same question over NBA classes since 2014")
    p.add_argument("--line-start", type=int, default=91)
    p.add_argument("--line-end", type=int, default=110)
    p.add_argument("--min-games", type=int, default=20)
    p.add_argument("--slots", action="store_true", help="also list each of the 30 slots")
    p.set_defaults(fn=cmd_picks_proxy)

    p = sub.add_parser("ceiling-penalty", help="does the ceiling multiplier hit elite players harder (train seasons)")
    p.set_defaults(fn=cmd_ceiling)

    p = sub.add_parser("distribution", help="test the normal-scores assumption against real games")
    p.add_argument("--min-n", type=int, default=100, help="smallest group that gets a verdict")
    p.set_defaults(fn=cmd_distribution)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
