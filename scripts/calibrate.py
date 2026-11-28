"""Calibrate the lock model. Run from the project root:

    python scripts/calibrate.py grid                       try every (floor, ceiling multiplier) on the TRAIN seasons
    python scripts/calibrate.py validate FLOOR MULT        one chosen pair on the held-out VALIDATE seasons (e.g. 35 0.5)
    python scripts/calibrate.py fit                        fit the hold-value curve per tier and save it to hold_value_curve_params_by_tier

The lock bar is lock_bar(avg, stddev, floor, mult) = GREATEST(floor, avg + mult * stddev), the SQL function that game_lock_signal uses. `grid` and
`validate` replay every player-week of a fixed pool (K_POOL, T_POOL) and compare three ways of banking a score: the POLICY (lock the first game at or above
his bar), a NAIVE flat bar of 30.3, and the ORACLE (best game of the week, never below the replacement level). The edge over naive is the number to
judge a (floor, mult) pair by. The pool stays fixed across the search on purpose: letting the pool change with the threshold made "edge" partly reflect
a smaller, more elite population. `validate` is manual on purpose: letting the search validate itself would defeat the held-out split.
`fit` fits hold_wins_pct(k) = a * (1 - (1 - b)^k) per tier on the games below the player's own bar with 1 to 4 games left (fitting on all games
under-predicted real hold value by 10 to 16 points). percentage_to_lock.sql reads the saved parameters.
"""
import argparse
import itertools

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
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
