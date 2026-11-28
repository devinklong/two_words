"""Calibrate the lock model. Run from the project root:

    python scripts/calibrate.py grid                       try every (floor, ceiling multiplier) on the TRAIN seasons
    python scripts/calibrate.py validate FLOOR MULT        one chosen pair on the held-out VALIDATE seasons (e.g. 35 0.5)
    python scripts/calibrate.py fit                        fit the hold-value curve per tier and save it to hold_value_curve_params_by_tier
    python scripts/calibrate.py rebuild                    rebuild the WHOLE lock/hold pipeline (views, hold curve, lock signal) in dependency order

The lock bar is lock_bar(avg, stddev, floor, mult) = GREATEST(floor, avg + mult * stddev), the SQL function that game_lock_signal uses. `grid` and
`validate` replay every player-week of a fixed pool (K_POOL, T_POOL) and compare three ways of banking a score: the POLICY (lock the first game at or above
his bar), a NAIVE flat bar of 30.3, and the ORACLE (best game of the week, never below the replacement level). The edge over naive is the number to
judge a (floor, mult) pair by. The pool stays fixed across the search on purpose: letting the pool change with the threshold made "edge" partly reflect
a smaller, more elite population. `validate` is manual on purpose: letting the search validate itself would defeat the held-out split.
`fit` fits hold_wins_pct(k) = a * (1 - (1 - b)^k) per tier on the games below the player's own bar with 1 to 4 games left (fitting on all games
under-predicted real hold value by 10 to 16 points). percentage_to_lock.sql reads the saved parameters.
`rebuild` is one connected tree rooted at game_fantasy_scores (Postgres's own CASCADE notice proved it is not two chains): it stops BEFORE any drop
if a view outside the expected set hangs off the root, runs each SQL file with its output saved to scripts/logs/, confirms each step by checking the
object it builds exists, runs `fit` in the middle, then checks the result against known-good numbers (loose; `verify.py golden` is the exact check).
"""
import argparse
import itertools
import os
import subprocess
import sys
from pathlib import Path

from common import REPLACEMENT_LEVEL, TRAIN_SEASONS, VALIDATE_SEASONS, get_connection

K_POOL = 1.25                  # pool = player-seasons with 20+ games and avg + K_POOL * stddev >= T_POOL
T_POOL = 35
FLOORS = [30, 32, 35, 38, 40]
MULTIPLIERS = [0.0, 0.25, 0.5, 0.75, 1.0, 1.25]    # 0.0 is the old flat-bar behavior, kept as a sanity anchor
FIT_FLOOR, FIT_MULT = 35, 0.5                      # the canonical values; must equal lock_bar()'s own defaults

SIMULATION_QUERY = """
WITH pool AS (
    SELECT player_id, season_id, avg_fantasy_score, stddev_fantasy_score
    FROM player_season_fantasy_stats
    WHERE games_played >= 20
      AND avg_fantasy_score + %(k_pool)s * stddev_fantasy_score >= %(t_pool)s
),
pool_games AS (
    SELECT
        gfswe.*,
        lock_bar(p.avg_fantasy_score, p.stddev_fantasy_score, %(floor)s, %(mult)s) AS lock_bar
    FROM game_fantasy_scores_weekly_effective gfswe
    JOIN pool p ON p.player_id = gfswe.player_id AND p.season_id = gfswe.season_id
    WHERE gfswe.season_id IN %(seasons)s
),
first_lock AS (
    SELECT DISTINCT ON (player_id, season_id, week_number)
        player_id, season_id, week_number, fantasy_score AS locked_score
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
    SELECT player_id, season_id, week_number,
        GREATEST(MAX(fantasy_score), %(replacement)s) AS oracle_score
    FROM pool_games
    GROUP BY player_id, season_id, week_number
),
naive_first_lock AS (
    SELECT DISTINCT ON (player_id, season_id, week_number)
        player_id, season_id, week_number, fantasy_score AS naive_locked_score
    FROM pool_games
    WHERE fantasy_score >= 30.3
    ORDER BY player_id, season_id, week_number, game_date ASC
),
player_weeks AS (
    SELECT DISTINCT player_id, season_id, week_number FROM pool_games
),
banked AS (
    SELECT
        pw.player_id, pw.season_id, pw.week_number,
        COALESCE(fl.locked_score, GREATEST(lg.final_score, %(replacement)s)) AS policy_banked_score,
        COALESCE(nfl.naive_locked_score, GREATEST(lg.final_score, %(replacement)s)) AS naive_banked_score,
        o.oracle_score
    FROM player_weeks pw
    JOIN oracle o USING (player_id, season_id, week_number)
    JOIN last_game lg USING (player_id, season_id, week_number)
    LEFT JOIN first_lock fl USING (player_id, season_id, week_number)
    LEFT JOIN naive_first_lock nfl USING (player_id, season_id, week_number)
)
SELECT
    COUNT(DISTINCT player_id || '-' || season_id) AS pool_player_seasons,
    COUNT(*) AS player_weeks_simulated,
    ROUND(AVG(policy_banked_score)::NUMERIC, 3) AS avg_policy_banked,
    ROUND(AVG(naive_banked_score)::NUMERIC, 3) AS avg_naive_banked,
    ROUND(AVG(oracle_score)::NUMERIC, 3) AS avg_oracle,
    ROUND((AVG(policy_banked_score) - AVG(naive_banked_score))::NUMERIC, 3) AS policy_edge_over_naive
FROM banked;
"""

HOLD_VALUE_BY_TIER_QUERY = """
WITH ranked_pool AS (
    SELECT
        player_id, season_id, avg_fantasy_score, stddev_fantasy_score,
        ROW_NUMBER() OVER (PARTITION BY season_id ORDER BY avg_fantasy_score DESC, player_id) AS rank_in_season
    FROM player_season_fantasy_stats
    WHERE games_played >= 20
      AND avg_fantasy_score + 1.25 * stddev_fantasy_score >= 35
),
tiered_pool AS (
    SELECT
        *,
        CASE
            WHEN rank_in_season <= 25 THEN '1_elite'
            WHEN rank_in_season <= 75 THEN '2_mid'
            ELSE '3_lower'
        END AS tier,
        lock_bar(avg_fantasy_score, stddev_fantasy_score, %(floor)s, %(mult)s) AS lock_bar
    FROM ranked_pool
),
full_week_games AS (
    -- no WHERE filter here: the window below needs every game in the
    -- player's week, including ones that cleared their lock_bar, or
    -- "best_remaining_score" can never see their actual spike games
    SELECT
        gfswe.player_id, gfswe.season_id, gfswe.week_number, gfswe.game_date,
        gfswe.games_remaining_in_week, gfswe.fantasy_score, tp.tier, tp.lock_bar
    FROM game_fantasy_scores_weekly_effective gfswe
    JOIN tiered_pool tp ON tp.player_id = gfswe.player_id AND tp.season_id = gfswe.season_id
),
with_future AS (
    SELECT
        *,
        MAX(fantasy_score) OVER (
            PARTITION BY player_id, season_id, week_number
            ORDER BY game_date DESC
            ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
        ) AS best_remaining_score
    FROM full_week_games
)
SELECT
    tier,
    games_remaining_in_week,
    COUNT(*) AS decision_points,
    100.0 * SUM((best_remaining_score > fantasy_score)::INT) / COUNT(*) AS hold_wins_pct
FROM with_future
WHERE fantasy_score < lock_bar  -- filter to real decision points ONLY after the window ran
  AND games_remaining_in_week BETWEEN 1 AND 4
GROUP BY tier, games_remaining_in_week
ORDER BY tier, games_remaining_in_week;
"""


# --- simulation: one (floor, mult) over a set of seasons ---
def simulate(cur, seasons, floor, mult):
    """-> dict: pool_player_seasons, player_weeks_simulated, avg_policy_banked, avg_naive_banked, avg_oracle, policy_edge_over_naive."""
    cur.execute(SIMULATION_QUERY, {"k_pool": K_POOL, "t_pool": T_POOL, "floor": floor, "mult": mult,
                                   "seasons": tuple(seasons), "replacement": REPLACEMENT_LEVEL})
    cols = [c[0] for c in cur.description]
    return dict(zip(cols, cur.fetchone()))


def cmd_grid(args):
    conn = get_connection()
    cur = conn.cursor()
    results = []
    for floor, mult in itertools.product(FLOORS, MULTIPLIERS):
        row = simulate(cur, TRAIN_SEASONS, floor, mult)
        row.update(floor=floor, mult=mult)
        results.append(row)
        print(f"floor={floor:>3} mult={mult:.2f} | pool={int(row['pool_player_seasons']):>4} "
              f"| policy={row['avg_policy_banked']:>6} naive={row['avg_naive_banked']:>6} "
              f"oracle={row['avg_oracle']:>6} | edge={row['policy_edge_over_naive']:>+6}")
    cur.close()
    conn.close()

    sizes = {r["pool_player_seasons"] for r in results}      # the pool is fixed, so every row must have the same size
    print(f"\nSanity check passed: pool size constant at {int(next(iter(sizes)))} player-seasons across every combo." if len(sizes) == 1
          else f"\nWARNING: pool size varied across combos ({sorted(sizes)}); investigate before trusting results.")
    results.sort(key=lambda r: r["policy_edge_over_naive"], reverse=True)
    print(f"\n=== Top 5 (floor, ceiling_multiplier) pairs by edge over naive, TRAIN seasons {', '.join(TRAIN_SEASONS)} ===")
    print(f"{'floor':>6} {'mult':>6} {'pool':>6} {'policy':>8} {'naive':>8} {'oracle':>8} {'edge':>8}")
    for r in results[:5]:
        print(f"{r['floor']:>6} {r['mult']:>6} {int(r['pool_player_seasons']):>6} {r['avg_policy_banked']:>8} {r['avg_naive_banked']:>8} "
              f"{r['avg_oracle']:>8} {r['policy_edge_over_naive']:>+8}")
    best = results[0]
    print(f"\nBest: floor={best['floor']}, ceiling_multiplier={best['mult']} (edge over naive: {best['policy_edge_over_naive']:+.3f})")
    flat = [r for r in results if r["mult"] == 0.0]
    if flat:
        print(f"For comparison, best FLAT bar only (mult=0.0): floor={flat[0]['floor']}, edge={flat[0]['policy_edge_over_naive']:+.3f}. "
              "If the best above clearly beats this, the self-relative ceiling adds real value over a flat bar.")
    print("\nNEXT (manual): python scripts/calibrate.py validate FLOOR MULT with the pair you choose.")


def cmd_validate(args):
    conn = get_connection()
    cur = conn.cursor()
    row = simulate(cur, VALIDATE_SEASONS, args.floor, args.mult)
    cur.close()
    conn.close()
    print(f"VALIDATE seasons {', '.join(VALIDATE_SEASONS)}, floor={args.floor}, ceiling_multiplier={args.mult}:")
    print(f"  pool size:             {int(row['pool_player_seasons'])} player-seasons")
    print(f"  player-weeks:          {int(row['player_weeks_simulated'])}")
    print(f"  avg policy banked:     {row['avg_policy_banked']}")
    print(f"  avg naive banked:      {row['avg_naive_banked']}")
    print(f"  avg oracle:            {row['avg_oracle']}")
    print(f"  edge over naive:       {row['policy_edge_over_naive']:+.3f}")
    print("\nCompare this edge with what the same pair showed on the TRAIN seasons.")


# --- fit: the hold-value curve per tier ---
def cmd_fit(args):
    import numpy as np
    from scipy.optimize import curve_fit

    def curve(k, a, b):
        return a * (1 - (1 - b) ** k)

    conn = get_connection()
    cur = conn.cursor()
    cur.execute(HOLD_VALUE_BY_TIER_QUERY, {"floor": FIT_FLOOR, "mult": FIT_MULT})
    by_tier = {}
    for tier, k, n, pct in cur.fetchall():
        by_tier.setdefault(tier, []).append((k, n, pct))
    if not by_tier:
        print("No data found: check player_tiers and game_fantasy_scores_weekly_effective are populated.")
        return
    for tier in sorted(by_tier):
        rows = by_tier[tier]
        if len(rows) < 3:
            print(f"Tier {tier}: only {len(rows)} games_remaining levels, need at least 3 to fit; skipping.")
            continue
        k = np.array([r[0] for r in rows], dtype=float)
        n = np.array([r[1] for r in rows], dtype=int)
        y = np.array([r[2] for r in rows], dtype=float) / 100.0
        sigma = np.sqrt(np.maximum(y * (1 - y), 0.01) / n)        # binomial standard error: trust the big samples more
        (a, b), _ = curve_fit(curve, k, y, p0=[0.9, 0.5], bounds=([0.5, 0.01], [1.0, 0.99]), sigma=sigma, absolute_sigma=False)
        pred = curve(k, a, b)
        weights = 1 / sigma ** 2                                  # weighted R^2, so one tiny sample cannot dominate it
        mean = np.sum(weights * y) / np.sum(weights)
        ss_tot = np.sum(weights * (y - mean) ** 2)
        r2 = 1 - np.sum(weights * (y - pred) ** 2) / ss_tot if ss_tot > 0 else float("nan")
        print(f"\n=== Tier: {tier} ===")
        print(f"Fitted curve: hold_wins_pct(k) = {a:.4f} * (1 - (1 - {b:.4f})^k)")
        print(f"R^2 = {r2:.4f}")
        print(f"{'games_remaining':>15} {'n':>8} {'actual':>10} {'predicted':>10} {'residual':>10}")
        for ki, ni, yi, pi in zip(k, n, y, pred):
            print(f"{int(ki):>15} {ni:>8} {yi * 100:>9.1f}% {pi * 100:>9.1f}% {(yi - pi) * 100:>+9.2f}pp{'  <-- small sample' if ni < 100 else ''}")
        cur.execute("""INSERT INTO hold_value_curve_params_by_tier (tier, a, b, fitted_at) VALUES (%s, %s, %s, now())
                       ON CONFLICT (tier) DO UPDATE SET a = EXCLUDED.a, b = EXCLUDED.b, fitted_at = EXCLUDED.fitted_at""", (tier, float(a), float(b)))
        conn.commit()
        print(f"Saved to hold_value_curve_params_by_tier (tier {tier}).")
    cur.close()
    conn.close()
    print("\nDone. Rerun percentage_to_lock.sql's verification queries to confirm the corrected curves are live.")


# --- rebuild: the whole lock/hold pipeline, in dependency order ---

REBUILD_STEPS = [          # (file, object it must create, kind): the one true dependency order, a single tree rooted at game_fantasy_scores
    ("schema/views/sleeper_scoring_constants_view.sql", "sleeper_scoring_constants", "view"),
    ("schema/views/game_fantasy_scores_view.sql", "game_fantasy_scores", "view"),
    ("schema/views/player_season_fantasy_stats_view.sql", "player_season_fantasy_stats", "view"),
    ("models/player_tiers.sql", "player_tiers", "view"),
    ("schema/views/game_fantasy_scores_weekly_view.sql", "game_fantasy_scores_weekly", "view"),
    ("schema/views/game_fantasy_scores_weekly_context_view.sql", "game_fantasy_scores_weekly_full", "view"),
    ("schema/views/nba_player_tiers_in_use.sql", "nba_player_tiers_in_use", "view"),
]
SYNC_FILE = "schema/tables/sync_game_fantasy_scores_weekly_effective.sql"      # run after the views above, then checked for catch-up
PCT_FILE = ("models/percentage_to_lock.sql", "hold_value_curve_params_by_tier", "table")
LOCK_STEPS = [             # after the hold-value curve is fitted
    ("models/ownable_player_pool.sql", "ownable_player_pool", "view"),
    ("models/lock_bar_function.sql", "lock_bar", "function"),
    ("models/game_lock_signal.sql", "game_lock_signal", "view"),
    ("models/nba_lock_win_rate.sql", "nba_lock_win_rate", "view"),
    ("models/nba_lock_decision_outcomes.sql", "nba_lock_decision_outcomes", "view"),
]
# Known-good numbers (moved 8/23/26 after two confirmed formula fixes: technical/flagrant -2.0 and the ownable_player_pool historical-season bug).
# Loose on purpose: the split includes the live season, which grows daily. `verify.py golden` is the exact comparison.
EXPECTED_SPLIT = {"HOLD": 52.7, "LOCK": 24.3, "PASS": 23.0}
EXPECTED_JOKIC_LOCK_BAR = 79.465
JOKIC_PLAYER_ID = 203999
# Views that legitimately sit below sleeper_scoring_constants (the root). The root files drop them with CASCADE on purpose; every one is recreated
# by a step above. If a NEW view gets built on this tree, add it to the rebuild and to this set.
# Views that legitimately sit below sleeper_scoring_constants (the root of the tree). The root files drop them with CASCADE on purpose;
# every one of them is recreated by a step in main(). If a NEW view gets built on this tree, add it to the rebuild and to this list.
EXPECTED_ROOT_DEPENDENTS = {
    "game_fantasy_scores", "game_fantasy_scores_weekly", "game_fantasy_scores_weekly_context",
    "game_fantasy_scores_weekly_full", "game_fantasy_scores_weekly_percentage_to_lock", "game_lock_signal",
    "nba_lock_win_rate", "nba_player_tiers_in_use", "ownable_player_pool", "player_season_fantasy_stats", "player_tiers",
}


ROOT = Path(__file__).resolve().parents[1]
DB_NAME = os.environ.get("DB_NAME", "postgres")
LOG_DIR = ROOT / "scripts" / "logs"


def run_psql_quiet(sql_file):
    """Runs a .sql file via psql and saves ALL its output to scripts/logs/<file>.log instead of the terminal: several files end with
    verification queries that print thousands of rows (expected, not a bug). The exit code is not trusted either: those trailing queries
    are for a human, so each step is judged by whether the object it builds exists."""
    LOG_DIR.mkdir(exist_ok=True)
    log_path = LOG_DIR / f"{Path(sql_file).name}.log"
    # -v rebuild_lock_pipeline=1 lifts the guard at the top of the files that drop views with dependents (they refuse to run alone)
    result = subprocess.run(["psql", "-d", DB_NAME, "-v", "rebuild_lock_pipeline=1", "-f", str(ROOT / sql_file)], capture_output=True, text=True)
    log_path.write_text(result.stdout + result.stderr)
    return log_path


def object_exists(cur, name, kind):
    if kind == "table":
        cur.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name=%s",
            (name,),
        )
    elif kind == "view":
        cur.execute(
            "SELECT 1 FROM information_schema.views WHERE table_schema='public' AND table_name=%s",
            (name,),
        )
    else:  # function
        cur.execute(
            "SELECT 1 FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname=%s",
            (name,),
        )
    return cur.fetchone() is not None


def run_step(sql_file, expect_name, expect_kind):
    print(f"Running {sql_file}...")
    log_path = run_psql_quiet(sql_file)

    conn = get_connection()
    cur = conn.cursor()
    ok = object_exists(cur, expect_name, expect_kind)
    cur.close()
    conn.close()

    if not ok:
        print(f"STOP: {expect_name} ({expect_kind}) does not exist after running {sql_file}.")
        print(f"  full output: {log_path}")
        sys.exit(1)
    print(f"  confirmed: {expect_name} exists. (full output: {log_path})")


def verify_params_populated():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM hold_value_curve_params_by_tier")
    populated = cur.fetchone()[0] > 0
    cur.close()
    conn.close()

    if not populated:
        print("FAIL: hold_value_curve_params_by_tier exists but is EMPTY -- "
              "calibrate.py fit did not populate it.")
        return False
    print("PASS: hold_value_curve_params_by_tier is populated.")
    return True


def verify_effective_table_caught_up():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM game_fantasy_scores_weekly_full")
    full_count = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM game_fantasy_scores_weekly_effective")
    effective_count = cur.fetchone()[0]
    cur.close()
    conn.close()

    gap = full_count - effective_count
    print(f"full view count: {full_count} | effective table count: {effective_count} | gap: {gap}")
    if gap != 0:
        print("FAIL: game_fantasy_scores_weekly_effective has not caught up.")
        return False
    print("PASS: effective table fully caught up.")
    return True


def verify_against_known_good():
    conn = get_connection()
    cur = conn.cursor()

    cur.execute("""
        SELECT lock_signal, ROUND(100.0 * COUNT(*) / SUM(COUNT(*)) OVER (), 1) AS pct
        FROM game_lock_signal
        GROUP BY lock_signal
    """)
    actual_split = {row[0]: float(row[1]) for row in cur.fetchall()}

    cur.execute("""
        SELECT lock_bar FROM game_lock_signal
        WHERE player_id = %s AND game_date = '2024-11-22'
        LIMIT 1
    """, (JOKIC_PLAYER_ID,))
    row = cur.fetchone()
    actual_jokic_lock_bar = float(row[0]) if row else None

    cur.close()
    conn.close()

    print(f"\nLOCK/HOLD/PASS split -- expected {EXPECTED_SPLIT}, got {actual_split}")
    print(f"Jokić lock_bar -- expected {EXPECTED_JOKIC_LOCK_BAR}, got {actual_jokic_lock_bar}")

    split_ok = all(
        key in actual_split and abs(actual_split[key] - expected) < 0.5
        for key, expected in EXPECTED_SPLIT.items()
    )
    jokic_ok = actual_jokic_lock_bar is not None and abs(actual_jokic_lock_bar - EXPECTED_JOKIC_LOCK_BAR) < 0.001

    if not split_ok:
        print("FAIL: LOCK/HOLD/PASS split does not match the known-good values.")
    if not jokic_ok:
        print("FAIL: Jokić lock_bar does not match the known-good value.")

    return split_ok and jokic_ok


def check_no_unexpected_dependents():
    """Stops BEFORE any drop if a view outside EXPECTED_ROOT_DEPENDENTS is built on the root, since CASCADE would delete it silently."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        WITH RECURSIVE dep(oid, name) AS (
            SELECT c.oid, c.relname::text FROM pg_class c
             WHERE c.relname = 'sleeper_scoring_constants' AND c.relnamespace = 'public'::regnamespace
            UNION
            SELECT dc.oid, dc.relname::text FROM dep
              JOIN pg_depend d ON d.refobjid = dep.oid AND d.classid = 'pg_rewrite'::regclass
              JOIN pg_rewrite r ON r.oid = d.objid
              JOIN pg_class dc ON dc.oid = r.ev_class
             WHERE dc.oid <> dep.oid)
        SELECT name FROM dep""")
    found = {row[0] for row in cur.fetchall()} - {"sleeper_scoring_constants"}
    cur.close()
    conn.close()
    extras = sorted(found - EXPECTED_ROOT_DEPENDENTS)
    if extras:
        print("STOP: these views are built on the lock pipeline tree but are not in the rebuild, and the root drop would delete them:")
        for name in extras:
            print(f"  {name}")
        print("Add each to the rebuild order and to EXPECTED_ROOT_DEPENDENTS, then rerun. Nothing was dropped.")
        sys.exit(1)
    print(f"  checked: {len(found)} dependent views, all expected.")


def cmd_rebuild(args):
    check_no_unexpected_dependents()
    for sql_file, name, kind in REBUILD_STEPS:
        run_step(sql_file, name, kind)
    print(f"Running {SYNC_FILE}...")
    log_path = run_psql_quiet(SYNC_FILE)
    print(f"  done. (full output: {log_path})")
    if not verify_effective_table_caught_up():
        sys.exit(1)

    run_step(*PCT_FILE)
    print("Running calibrate.py fit...")
    subprocess.run([sys.executable, str(ROOT / "scripts" / "calibrate.py"), "fit"], check=True)
    if not verify_params_populated():
        sys.exit(1)
    for sql_file, name, kind in LOCK_STEPS:
        run_step(sql_file, name, kind)

    print("\nRunning final regression check against known-good values...")
    if not verify_against_known_good():
        print("\nRebuild ran without errors, but the RESULTING NUMBERS don't match the known-good baseline. Do not trust this output until investigated.")
        sys.exit(1)
    print("\nFull pipeline rebuild complete and verified against known-good baseline.")


# --- command line ---
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("grid").set_defaults(fn=cmd_grid)
    p = sub.add_parser("validate")
    p.add_argument("floor", type=float)
    p.add_argument("mult", type=float)
    p.set_defaults(fn=cmd_validate)
    sub.add_parser("fit").set_defaults(fn=cmd_fit)
    sub.add_parser("rebuild").set_defaults(fn=cmd_rebuild)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
