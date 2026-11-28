"""tests/test_pipeline.py - the project's unit and spot tests in one file. Plain asserts, no pytest. Run from the project root:

    python tests/test_pipeline.py            everything (database tests are skipped, not failed, when the database cannot be reached)
    python tests/test_pipeline.py --no-db    only the tests that need no database (what `verify.py golden` runs)
    python tests/test_pipeline.py minutes    only tests whose name contains the text

Pure tests: lineup eligibility and slot logic (worked out by hand), crosswalk name matching, minutes rounding, the overtime 'Final/OT'
filter, and the Double Technical second-player match. Database tests (use whatever DB_NAME points at): the lock_bar function, a real Sleeper
score (Jokic 3/7/25 = 113.10), the spike-profile one-season fallback, name collisions in the crosswalk pool, every crosswalked starter has a
fantasy score for his games, and team ratings against Basketball-Reference.
Exit 1 if anything fails. Add a regression test here whenever a real bug is fixed, so it cannot come back.
"""
import sys
import types
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))


class Skip(Exception):
    pass


def db():
    """A connection to the database named by DB_NAME, or Skip when it cannot be reached (or --no-db was given)."""
    if "--no-db" in sys.argv:
        raise Skip("--no-db")
    try:
        from common import get_connection
        return get_connection()
    except Exception as e:
        raise Skip(f"no database ({type(e).__name__})")


# --- lineup: eligibility and the best-lineup assignment ---
FULL = [(50, ["PG"]), (48, ["SG"]), (47, ["PG", "SG"]), (46, ["SF"]), (45, ["PF"]), (44, ["SF", "PF"]),
        (60, ["C"]), (40, ["C"]), (39, ["C"])]


def test_lineup_eligibility():
    from lineup import eligible
    assert eligible(["PG"], "G") and eligible(["SG"], "G") and not eligible(["SF"], "G")
    assert eligible(["PF"], "F") and eligible(["SF"], "F") and not eligible(["C"], "F")
    assert eligible([], "UTIL") and not eligible([], "PG")


def test_lineup_best_value():
    from lineup import best_lineup_value
    assert best_lineup_value(FULL) == 419        # C 60, PG 50, SG 48, G 47, SF 46, PF 45, F 44, UTIL 40 and 39
    assert best_lineup_value([]) == 0
    assert best_lineup_value([(50, ["PG"]), (48, ["SG"])]) == 98


def test_lineup_gain():
    from lineup import lineup_gain
    assert lineup_gain(FULL, (38, ["PG"])) == 0       # cannot beat the weakest starter (39 in UTIL)
    assert lineup_gain(FULL, (52, ["C"])) == 13       # replaces the 39 in UTIL
    assert lineup_gain([(50, ["PG"]), (48, ["SG"])], (45, ["C"])) == 45   # a thin roster gets the full value in an empty slot


def test_lineup_lock_slots():
    from lineup import recommend_lock_slots, slot_supply
    sup = slot_supply([(["PG"], 3), (["PG"], 2), (["PG", "SG"], 2), (["SG"], 1)])
    assert sup["PG"] == 7 and sup["SG"] == 3 and sup["C"] == 0
    lockers = [{"name": "Q", "positions": ["PG", "SG"], "gap": 8}]
    assert recommend_lock_slots(lockers, sup)["Q"][0] == "SG"                      # SG games are scarcer, so lock into SG
    assert recommend_lock_slots(lockers, sup, filled=["SG"])["Q"][0] == "PG"       # SG already used


# --- crosswalk: name matching (a wrong match silently puts one player's stats on another) ---
def test_crosswalk_strip_accents():
    from ingest_sleeper import strip_accents
    assert strip_accents("Mićić") == "Micic" and strip_accents("Şengün") == "Sengun"


def test_crosswalk_normalize_name():
    from ingest_sleeper import normalize_name
    assert normalize_name("Tim Hardaway Jr.") == "tim hardaway jr"
    assert normalize_name("Tim Hardaway Jr.", strip_suffix=True) == "tim hardaway"
    assert normalize_name("  De'Aaron   Fox  ") == "deaaron fox"
    assert normalize_name("") == "" and normalize_name(None) == ""


def test_crosswalk_suffix_fallback_never_guesses():
    from ingest_sleeper import match_stripped
    assert match_stripped("Orlando Robinson", []) == (None, "no_candidate")
    assert match_stripped("Orlando Robinson", [(1, "Orlando Robinson", False)]) == (1, "exact_name_suffix_stripped")
    assert match_stripped("Gary Payton", [(1, "Gary Payton II", True), (2, "Gary Payton", False)])[0] is None      # two candidates
    assert match_stripped("Gary Payton Jr.", [(1, "Gary Payton II", True)])[0] is None                              # Jr. is not II


# --- NBA data: minutes rounding, overtime games, Double Technicals ---
def test_minutes_round_to_nearest():
    from ingest_nba import parse_minutes
    assert parse_minutes("31:39") == 32 and parse_minutes("31:29") == 31 and parse_minutes("31:30") == 32
    assert parse_minutes("0:00") == 0 and parse_minutes("12") == 12
    assert parse_minutes("") is None and parse_minutes(None) is None and parse_minutes(float("nan")) is None


def test_overtime_games_count_as_final():
    """REGRESSION: an exact match on 'Final' silently dropped every overtime game ('Final/OT')."""
    import ingest_nba
    header = pd.DataFrame({"gameId": ["A", "B", "C"], "gameStatusText": ["Final", "Final/OT", "7:30 pm ET"]})
    leaders = pd.DataFrame({"gameId": ["A", "A", "B", "B", "C", "C"], "leaderType": ["home", "away"] * 3, "teamId": [1, 2, 3, 4, 5, 6]})
    fake = types.SimpleNamespace(ScoreboardV3=lambda game_date: types.SimpleNamespace(get_data_frames=lambda: [None, header, None, leaders]))
    real = sys.modules.get("nba_api.stats.endpoints")
    stub = types.ModuleType("nba_api.stats.endpoints")
    stub.scoreboardv3 = fake
    for name in ("nba_api", "nba_api.stats"):
        sys.modules.setdefault(name, types.ModuleType(name))
    sys.modules["nba_api.stats.endpoints"] = stub
    try:
        games = ingest_nba.scoreboard_games("2025-03-07")
    finally:
        if real is not None:
            sys.modules["nba_api.stats.endpoints"] = real
        else:
            del sys.modules["nba_api.stats.endpoints"]
    assert [g["game_id"] for g in games] == ["A", "B"], games      # the unplayed game C is left out


def test_double_technical_second_player():
    """REGRESSION: the play text says 'Portis Jr.' but nba_players says 'Bobby Portis', so the second player was never resolved."""
    from backfill_nba import fold, second_player
    valid = {1: "Bobby Portis", 2: "Kevin Durant", 3: "Keldon Johnson", 4: "Kevin Johnson"}
    assert second_player(valid, "Portis Jr.") == 1
    assert second_player(valid, "Durant") == 2
    assert second_player(valid, "Johnson") is None                  # two Johnsons: never guess
    assert second_player(valid, "K. Johnson") is None               # same initial, still two
    assert second_player({3: "Keldon Johnson", 4: "Marcus Johnson"}, "K. Johnson") == 3
    assert fold("Schröder") == "Schroder" and fold("Jokić") == "Jokic"


# --- database: the formula and the views, against real data ---
def test_db_lock_bar_function():
    conn = db()
    cur = conn.cursor()
    cur.execute("SELECT lock_bar(40, 10, 35, 0.5), lock_bar(20, 5, 35, 0.5)")
    a, b = (float(x) for x in cur.fetchone())
    conn.close()
    assert abs(a - 45) < 1e-6 and abs(b - 35) < 1e-6, (a, b)         # GREATEST(floor, avg + mult * sd)


def test_db_real_sleeper_score():
    """Jokic vs PHX 3/7/25 (an overtime game): Sleeper itself scored it 113.10, double-double AND triple-double stacking."""
    conn = db()
    cur = conn.cursor()
    cur.execute("SELECT fantasy_score FROM game_fantasy_scores_weekly_effective WHERE player_id = 203999 AND game_id = '0022400909'")
    row = cur.fetchone()
    conn.close()
    if row is None:
        raise Skip("game not loaded")
    assert abs(float(row[0]) - 113.10) < 0.01, row[0]


def test_db_spike_profile_fallback():
    from roster_tools import get_season_max_games, get_spike_profile
    conn = db()
    mx = {s: get_season_max_games(conn, s) for s in ("22024", "22025")}
    jokic = get_spike_profile(conn, 203999, "22024", mx)
    assert jokic and jokic["is_fallback_season"] is False and jokic["profile_season_id"] == "22024"        # real season used directly
    assert get_spike_profile(conn, 1642389, "22024", mx) is None                                          # never clears the spike bar
    edey = get_spike_profile(conn, 1641744, "22025", mx)                                                  # rookie year too short: exactly one year back
    assert edey and edey["is_fallback_season"] is True and edey["profile_season_id"] == "22024", edey
    assert get_spike_profile(conn, 1642863, "22025", mx) is None                                          # below the bar even with the fallback
    conn.close()


def test_db_no_name_collisions():
    """Two different players with the same normalized name would let the crosswalk attach Sleeper's player to the wrong one."""
    from ingest_sleeper import normalize_name
    conn = db()
    cur = conn.cursor()
    cur.execute("SELECT DISTINCT p.player_id, p.full_name FROM nba_players p JOIN game_logs gl USING (player_id) WHERE gl.season_id < '22026'")
    players = cur.fetchall()
    conn.close()
    bad = []
    for strip in (False, True):
        groups = {}
        for pid, name in players:
            groups.setdefault(normalize_name(name, strip_suffix=strip), []).append((pid, name))
        bad += [v for v in groups.values() if len(v) > 1]
    assert not bad, f"{len(bad)} collision(s), first: {bad[0]}"


LEAGUES = {"22024": "1113487058661744640", "22025": "1214984705477185536"}


def test_db_crosswalked_starters_have_scores():
    """One crosswalked player per roster (the first alphabetically on the week 1 roster), every week he is on a real matchup: each of his
    games must have a fantasy score. Proves the Sleeper-to-NBA join loses nobody."""
    conn = db()
    cur = conn.cursor()
    checked = missing = 0
    for season_id, league_id in LEAGUES.items():
        cur.execute("""SELECT DISTINCT ON (sm.roster_id) sm.roster_id, swc.sleeper_player_id, swc.nba_player_id
                       FROM sleeper_matchups sm JOIN sleeper_player_crosswalk swc ON swc.sleeper_player_id = ANY(sm.players)
                       WHERE sm.league_id = %s AND sm.week = 1 ORDER BY sm.roster_id, swc.sleeper_full_name""", (league_id,))
        picks = cur.fetchall()
        if not picks:
            raise Skip(f"league {league_id} not loaded")
        for roster_id, sleeper_id, nba_id in picks:
            cur.execute("""WITH wb AS (SELECT DISTINCT week_number, week_start_date, week_end_date FROM game_fantasy_scores_weekly_effective WHERE season_id = %s)
                           SELECT sm.week, gl.game_date, (g.player_id IS NOT NULL)
                           FROM sleeper_matchups sm JOIN wb ON wb.week_number = sm.week
                           JOIN game_logs gl ON gl.player_id = %s AND gl.season_id = %s AND gl.game_date BETWEEN wb.week_start_date AND wb.week_end_date
                           LEFT JOIN game_fantasy_scores_weekly_effective g ON g.player_id = %s AND g.game_date = gl.game_date AND g.season_id = %s
                           WHERE sm.league_id = %s AND sm.roster_id = %s AND %s = ANY(sm.players)""",
                        (season_id, nba_id, season_id, nba_id, season_id, league_id, roster_id, sleeper_id))
            rows = cur.fetchall()
            checked += len(rows)
            missing += sum(1 for r in rows if not r[2])
    conn.close()
    assert checked and not missing, f"{missing} of {checked} game(s) have no fantasy score"


KNOWN_GAMES = [   # values from Basketball-Reference's team totals (advanced); DEN 149, PHX 141 in overtime
    ("0022400909", {141: ("PHX", 132.9, 140.5), 149: ("DEN", 140.5, 132.9)}),
]


def test_db_team_ratings_vs_basketball_reference():
    conn = db()
    cur = conn.cursor()
    try:
        for game_id, by_pts in KNOWN_GAMES:
            cur.execute("SELECT pts, off_rating, def_rating, net_rating FROM team_game_advanced_stats WHERE game_id = %s", (game_id,))
            rows = cur.fetchall()
            if not rows:
                raise Skip(f"{game_id} not in team_game_advanced_stats")
            for pts, off, dfn, net in rows:
                abbrev, e_off, e_def = by_pts[pts]
                assert abs(float(off) - e_off) <= 2.0, f"{abbrev} off_rating {off} vs {e_off}"
                assert abs(float(dfn) - e_def) <= 2.0, f"{abbrev} def_rating {dfn} vs {e_def}"
                assert abs(float(net) - (e_off - e_def)) <= 3.0, f"{abbrev} net_rating {net} vs {e_off - e_def}"
    except Skip:
        raise
    except Exception as e:
        if "does not exist" in str(e):
            raise Skip("team_game_advanced_stats missing")
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    pick = [a for a in sys.argv[1:] if not a.startswith("--")]
    tests = [(n, f) for n, f in sorted(globals().items(), key=lambda kv: kv[1].__code__.co_firstlineno if callable(kv[1]) and hasattr(kv[1], "__code__") else 0)
             if n.startswith("test_") and callable(f) and (not pick or any(p in n for p in pick))]
    passed = failed = skipped = 0
    for name, fn in tests:
        try:
            fn()
            passed += 1
            print(f"PASS  {name}")
        except Skip as e:
            skipped += 1
            print(f"SKIP  {name}  ({e})")
        except AssertionError as e:
            failed += 1
            print(f"FAIL  {name}  {e}")
        except Exception as e:
            failed += 1
            print(f"ERROR {name}  {type(e).__name__}: {e}")
    print(f"\n{passed} passed, {failed} failed, {skipped} skipped")
    sys.exit(1 if failed else 0)
