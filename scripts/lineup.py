"""scripts/lineup.py - lineup math for the league's starting slots. Pure functions, no database access.

Two halves, both used by the lock report and the waiver / trade tools:

  1. Lineup fit (added 10/21/26). League slots (sleeper_leagues.roster_positions): PG, SG, G, SF, PF, F, C, UTIL, UTIL
     (+ 6 bench, which do not score). Eligibility:
       PG/SG/SF/PF/C  the player's fantasy positions include it
       G              includes PG, SG or G
       F              includes SF, PF or F
       UTIL           anyone
     A player with no known position can only fill UTIL. best_lineup_value() picks the assignment of players to the 9 slots
     that maximizes total value (assignment problem, solved exactly with scipy). lineup_gain() = best lineup WITH a candidate
     minus WITHOUT him. A slot with nobody eligible contributes 0. recommend_lock_slots() says which slot to lock a score into.

  2. Roster lens (added 10/25/26): is a score worth locking given what YOUR OTHER players can still do? For an open slot, look at
     every unlocked, eligible player and the games each has left, simulate scores from each player's own average and standard
     deviation, and work backward day by day: what is the slot worth if you wait, always locking the best score you see (forced
     to lock on the last day)? That number is the slot's bar: lock at or above it, hold below it.
     Simplifications: players are independent across slots (scarcest slot filled first, so nobody counts twice); scores are
     normal draws cut off at 0; no injuries, minutes or back-to-back effects.

Self-test:  python scripts/lineup.py
"""
from collections import defaultdict

import numpy as np

# --- lineup fit: slots and eligibility ---
SLOTS = ["PG", "SG", "G", "SF", "PF", "F", "C", "UTIL", "UTIL"]
G_SET = {"PG", "SG", "G"}
F_SET = {"SF", "PF", "F"}
KNOWN_POSITIONS = {"PG", "SG", "G", "SF", "PF", "F", "C"}
_INELIGIBLE = 1e6


def eligible(positions, slot):
    pos = set(positions or [])
    if slot == "UTIL":
        return True
    if slot == "G":
        return bool(pos & G_SET)
    if slot == "F":
        return bool(pos & F_SET)
    return slot in pos


# --- lineup fit: best lineup and gain ---

def best_lineup_value(players, slots=SLOTS):
    """players: list of (value, positions). Returns the best total value over the slots."""
    from scipy.optimize import linear_sum_assignment

    if not players:
        return 0.0
    cost = np.empty((len(slots), len(players)))
    for i, slot in enumerate(slots):
        for j, (value, positions) in enumerate(players):
            cost[i, j] = -value if eligible(positions, slot) else _INELIGIBLE
    rows, cols = linear_sum_assignment(cost)
    return float(sum(players[j][0] for i, j in zip(rows, cols) if cost[i, j] < _INELIGIBLE / 2))


def lineup_gain(roster, candidate, base_value=None):
    """Points per game the candidate adds to this roster's best lineup (never negative)."""
    base = best_lineup_value(roster) if base_value is None else base_value
    return best_lineup_value(roster + [candidate]) - base


# --- lineup fit: which slot to lock into ---

SPECIFIC_SLOTS = ["PG", "SG", "SF", "PF", "C"]   # tier 1: always preferred
FLEX_SLOTS = ["G", "F"]                          # tier 2
# tier 3: UTIL


def slot_supply(candidates):
    """candidates: list of (positions, games_left). Returns {slot: total remaining games among
    players eligible for that slot} for every distinct slot."""
    supply = {}
    for slot in dict.fromkeys(SLOTS):
        supply[slot] = sum(g for positions, g in candidates if eligible(positions, slot))
    return supply


def recommend_lock_slots(lockers, supply, filled=()):
    """Which lineup slot should each LOCK player be locked into?
    lockers: list of dicts {"name", "positions", "gap"}; processed biggest gap first.
    supply:  {slot: remaining games among the OTHER players eligible for it} (see slot_supply).
    filled:  slots already used this week (a slot can appear twice, e.g. UTIL).
    Rule: use the most specific tier that has an open eligible slot (PG/SG/SF/PF/C, then G/F,
    then UTIL). Within a tier take the slot with the LEAST remaining supply, because it is the
    hardest to fill later; ties go in SLOTS order. Returns {name: (slot, reason)}.
    A player with nothing open and eligible gets (None, reason)."""
    open_slots = list(SLOTS)
    for f in filled:
        if f in open_slots:
            open_slots.remove(f)
    out = {}
    for pl in sorted(lockers, key=lambda x: -x.get("gap", 0)):
        chosen, reason = None, "no open slot he is eligible for"
        for tier in (SPECIFIC_SLOTS, FLEX_SLOTS, ["UTIL"]):
            options = [sl for sl in dict.fromkeys(open_slots) if sl in tier and eligible(pl["positions"], sl)]
            if not options:
                continue
            chosen = min(options, key=lambda sl: (supply.get(sl, 0), SLOTS.index(sl)))
            if len(options) > 1:
                reason = ", ".join(f"{sl} {supply.get(sl, 0):g}" for sl in options) + " games left -> scarcest"
            elif tier == SPECIFIC_SLOTS:
                reason = f"only open position slot he fits ({chosen} {supply.get(chosen, 0):g} games left)"
            else:
                reason = f"no open position slot; {chosen}"
            break
        if chosen:
            open_slots.remove(chosen)
        out[pl["name"]] = (chosen, reason)
    return out


# --- roster lens: what is an open slot worth if you wait? ---

N_SIMS = 4000


def slot_threshold(alts, day, n=N_SIMS, seed=11):
    """alts: [(avg, sd, [game dates])]. Expected value of waiting, from the games after `day`."""
    rng = np.random.default_rng(seed)
    by_date = defaultdict(list)
    for avg, sd, dates in alts:
        for d in dates:
            if d > day:
                by_date[d].append((avg, sd if sd and sd > 0 else 0.3 * avg))
    if not by_date:
        return 0.0
    value = None
    for d in sorted(by_date, reverse=True):          # last game day first
        best = None
        for avg, sd in by_date[d]:
            draw = np.clip(rng.normal(avg, sd, n), 0, None)
            best = draw if best is None else np.maximum(best, draw)
        value = best.mean() if value is None else np.maximum(best, value).mean()
    return float(value)


def open_slot_list(all_slots, filled):
    """The slots still open: all_slots minus one occurrence per filled label."""
    left = list(all_slots)
    for f in filled:
        if f in left:
            left.remove(f)
    return left


def expected_best(avg, sd, dates, day, n=2000, seed=5):
    """Average of a player's best score over his remaining games (how much he is worth to a slot)."""
    k = sum(1 for d in dates if d > day)
    if k == 0:
        return 0.0
    rng = np.random.default_rng(seed)
    return float(np.clip(rng.normal(avg, sd if sd and sd > 0 else 0.3 * avg, (n, k)), 0, None).max(axis=1).mean())


def apply_lens(rows, alts, open_slots, day):
    """rows: dicts with score, positions, slot. alts: dicts with positions, avg, sd, dates (unlocked roster players).
    Sets r['lens'] = {'call','slot','bar','margin'} or None for rows already locked / with no open slot he fits."""
    cache = {}
    for a in alts:
        a["worth"] = expected_best(a["avg"], a["sd"], a["dates"], day)

    def bar_for(slot):
        # If this slot stays open, what is left for it? Fill the OTHER open slots first (scarcest slot first, each taking the
        # best-worth eligible player still available); this slot's pool is whoever remains and fits it.
        if slot not in cache:
            others = list(open_slots)
            others.remove(slot)
            avail = sorted(alts, key=lambda a: -a["worth"])
            for o in sorted(others, key=lambda o: sum(1 for a in avail if eligible(a["positions"], o))):
                for a in avail:
                    if eligible(a["positions"], o):
                        avail.remove(a)
                        break
            pool = [a for a in avail if eligible(a["positions"], slot)]
            cache[slot] = slot_threshold([(a["avg"], a["sd"], a["dates"]) for a in pool], day)
        return cache[slot]

    for r in rows:
        r["lens"] = None
        if str(r.get("slot") or "").startswith("locked"):
            continue
        fits = sorted({s for s in open_slots if eligible(r["positions"], s)})
        if not fits:
            continue
        slot = min(fits, key=bar_for)                # the open slot where this score has the best chance
        bar = bar_for(slot)
        r["lens"] = {"call": "LOCK" if r["score"] >= bar else "HOLD", "slot": slot, "bar": bar, "margin": r["score"] - bar}
    return rows


# --- self-test ---

def self_test():
    assert eligible(["PG"], "G") and eligible(["SG"], "G") and not eligible(["SF"], "G")
    assert eligible(["PF"], "F") and eligible(["SF"], "F") and not eligible(["C"], "F")
    assert eligible([], "UTIL") and not eligible([], "PG")
    full = [(50, ["PG"]), (48, ["SG"]), (47, ["PG", "SG"]), (46, ["SF"]), (45, ["PF"]), (44, ["SF", "PF"]),
            (60, ["C"]), (40, ["C"]), (39, ["C"])]
    base = best_lineup_value(full)
    print("base lineup value:", base)
    # a 38-point guard cannot beat the weakest starter anywhere: gain 0
    print("weak guard gain:", lineup_gain(full, (38, ["PG"])))
    # a 52-point center replaces a UTIL (39) -> +13
    print("strong C gain:  ", lineup_gain(full, (52, ["C"])))
    # a thin roster (no C at all) gets the full value in an empty slot
    thin = [(50, ["PG"]), (48, ["SG"])]
    print("thin roster, 45 C gain:", lineup_gain(thin, (45, ["C"])))
    print("empty roster:", best_lineup_value([]))
    # slot recommendation: PG-eligible games abound, SG games are scarce -> a PG/SG player goes to SG
    cands = [(["PG"], 3), (["PG"], 2), (["PG", "SG"], 2), (["SG"], 1)]
    sup = slot_supply(cands)
    print("supply:", sup)
    print(recommend_lock_slots([{"name": "Q", "positions": ["PG", "SG"], "gap": 8}], sup))
    print("SG filled:", recommend_lock_slots([{"name": "Q", "positions": ["PG", "SG"], "gap": 8}], sup, filled=["SG"]))
    print()
    from datetime import date, timedelta
    d0 = date(2026, 10, 24)
    days = [d0 + timedelta(days=i) for i in range(1, 4)]
    strong = [(52.0, 12.0, days)] * 3                      # three strong players, 3 games left each
    weak = [(35.0, 9.0, days[:1])]                         # one mid player, 1 game left
    hi, lo = slot_threshold(strong, d0), slot_threshold(weak, d0)
    assert hi > 55 and lo < 45 and hi > lo, (hi, lo)
    assert slot_threshold(strong, days[-1]) == 0.0         # nothing left after the last day: any score locks
    rows = [{"score": 39.4, "positions": ["SG"], "slot": ""}, {"score": 34.3, "positions": ["SG"], "slot": ""},
            {"score": 70.0, "positions": ["SG"], "slot": "locked SG"}]
    alts = [{"positions": ["SG"], "avg": a, "sd": s, "dates": dd} for a, s, dd in strong]
    apply_lens(rows, alts, ["SG"], d0)                       # one open slot, three strong players left: wait
    assert rows[0]["lens"]["call"] == "HOLD" and rows[2]["lens"] is None
    bar_one = rows[0]["lens"]["bar"]
    apply_lens(rows, alts, ["SG", "UTIL", "UTIL"], d0)       # three open slots share the same three players: lower bar
    assert rows[0]["lens"]["bar"] < bar_one - 5, (rows[0]["lens"]["bar"], bar_one)
    alts_weak = [{"positions": ["SG"], "avg": a, "sd": s, "dates": dd} for a, s, dd in weak]
    apply_lens(rows, alts_weak, ["SG"], d0)
    # thin bench: 39.4 clears the slot's bar (~35), 34.3 just misses it -> same player-level quality, different roster call
    assert rows[0]["lens"]["call"] == "LOCK" and rows[1]["lens"]["call"] == "HOLD", [r["lens"] for r in rows]
    print(f"lineup self-test passed (strong bench bar {hi:.1f}, thin bench bar {lo:.1f})")


if __name__ == "__main__":
    self_test()
