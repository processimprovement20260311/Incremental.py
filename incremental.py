import hashlib
import json
import os
from dataclasses import dataclass, asdict
from datetime import date, timedelta
import random
import io
import zipfile

import streamlit as st
import pandas as pd

# ============================================================
# ENGINE CORE
# ============================================================
Q_HALF = 12
MARQUEE_OPENER_DATE = "Mar 03"
MASTER_SCHEDULE_PATH = "master_schedule.json"
MODE10_KEY = "mode10_season"
LIVE_KEY = "live_season_state"
MASK64 = (1 << 64) - 1
SAVE_FORMAT_VERSION = 1

# ---- Evolution tuning knobs (Option B + Option 1: pure rating evolution) ----
CYCLE_CFG = {
    "target_mean": 82.0,        # league center
    "target_stdev": 12.0,       # locks the 10–14 spread target
    "drift_rate": 0.18,         # how fast core moves toward era target
    "era_shift_chance": 0.14,   # ~7-season dynasty/rebuild cycle
    "form_decay": 0.50,         # momentum fade per offseason
    "form_cap": 3.0,            # max |form|
    "hard_floor": 40.0,
    "hard_ceiling": 99.99,      # A7: raised from 99 to allow top-end differentiation
}

# ---- Career Rating tuning knobs (computed at display time) ----
CAREER_CFG = {
    # Trophies (base points)
    "sb_trophy": 100,
    "league_trophy": 45,
    "cup_trophy": 35,
    "soe_trophy": 25,

    # Repeat-title multiplier: min(1 + 0.25*(c-1), 2.0)
    "repeat_step": 0.25,
    "repeat_cap": 2.0,

    # Additional title bonuses
    "multi_trophy_bonus": 30,       # 2+ trophies in same season
    "defending_opener_bonus": 5,    # prev SB champ wins Mar 3 opener

    # Deep runs
    "playoff_qualify_pts": 8,       # 0 if wild-card lottery and no playoff win
    "playoff_win_pts": 10,          # per playoff win; bye counts as win
    "cup_qf": 4, "cup_sf": 6, "cup_final": 10,
    "soe_qf": 3, "soe_sf": 5, "soe_final": 8,

    # Consistency
    "league_eff_max": 30,           # (League Points / 186) * 30
    "appear_streak_threshold": 3,
    "appear_streak_rate": 1.5,
    "appear_streak_cap": 15,

    # Droughts (A1–A6)
    "appear_drought_threshold": 6,   # A5: 4 -> 6
    "appear_drought_rate": 1.0,      # A3: 2.0 -> 1.0
    "appear_drought_cap": 8,         # A1: 25 -> 8
    "win_drought_threshold": 7,      # A6: 5 -> 7
    "win_drought_rate": 0.75,        # A4: 1.5 -> 0.75
    "win_drought_cap": 6,            # A2: 20 -> 6

    # Final normalization
    "final_mean": 50.0,
    "final_stdev": 12.0,
    "final_clamp_lo": 0.0,
    "final_clamp_hi": 100.0,
}


@dataclass
class Ratings:
    OFF: float
    DEF: float
    SPT: float
    Overall: float


RAW_RATINGS = {
    "STF": {"OFF": 91, "DEF": 99, "SPT": 91}, "BRK": {"OFF": 91, "DEF": 99, "SPT": 94},
    "JRD": {"OFF": 97, "DEF": 92, "SPT": 95}, "TAY": {"OFF": 97, "DEF": 92, "SPT": 95},
    "BRE": {"OFF": 94, "DEF": 95, "SPT": 95}, "ASH": {"OFF": 96, "DEF": 94, "SPT": 91},
    "TRN": {"OFF": 93, "DEF": 94, "SPT": 94}, "RSN": {"OFF": 92, "DEF": 95, "SPT": 90},
    "SZE": {"OFF": 89, "DEF": 91, "SPT": 90}, "BRN": {"OFF": 87, "DEF": 89, "SPT": 90},
    "AND": {"OFF": 86, "DEF": 89, "SPT": 81}, "ANG": {"OFF": 88, "DEF": 85, "SPT": 84},
    "HIL": {"OFF": 86, "DEF": 89, "SPT": 75}, "TOR": {"OFF": 87, "DEF": 80, "SPT": 90},
    "CAS": {"OFF": 86, "DEF": 83, "SPT": 79}, "ADR": {"OFF": 83, "DEF": 86, "SPT": 73},
    "KRS": {"OFF": 78, "DEF": 83, "SPT": 80}, "OLV": {"OFF": 84, "DEF": 82, "SPT": 80},
    "GNN": {"OFF": 77, "DEF": 86, "SPT": 81}, "LXI": {"OFF": 81, "DEF": 76, "SPT": 79},
    "SPH": {"OFF": 79, "DEF": 79, "SPT": 75}, "NTL": {"OFF": 74, "DEF": 81, "SPT": 75},
    "JLN": {"OFF": 82, "DEF": 69, "SPT": 82}, "RCH": {"OFF": 74, "DEF": 80, "SPT": 75},
    "HAL": {"OFF": 81, "DEF": 84, "SPT": 87}, "SRA": {"OFF": 79, "DEF": 66, "SPT": 77},
    "AMB": {"OFF": 69, "DEF": 72, "SPT": 74}, "CRT": {"OFF": 69, "DEF": 69, "SPT": 75},
    "KEL": {"OFF": 72, "DEF": 66, "SPT": 76}, "KAT": {"OFF": 67, "DEF": 73, "SPT": 79},
    "RLY": {"OFF": 69, "DEF": 61, "SPT": 75}, "GRG": {"OFF": 69, "DEF": 72, "SPT": 77},
}

BASE_RATINGS = {
    t: Ratings(
        float(v["OFF"]),
        float(v["DEF"]),
        float(v["SPT"]),
        round((v["OFF"] * 3 + v["DEF"] * 3 + v["SPT"]) / 7, 2),
    )
    for t, v in RAW_RATINGS.items()
}

TEAMS = list(BASE_RATINGS)
BASELINE_LEAGUE_MEAN = round(sum(r.Overall for r in BASE_RATINGS.values()) / len(BASE_RATINGS), 2)


def clone_ratings_map(ratings_map):
    return {
        t: Ratings(r.OFF, r.DEF, r.SPT, r.Overall)
        for t, r in ratings_map.items()
    }


def get_season_ratings(state):
    if state.get("season_ratings"):
        return state["season_ratings"]
    return st.session_state.get("GLOBAL_RATINGS", BASE_RATINGS)


# ============================================================
# RANDOM NUMBER GENERATOR
# ============================================================
def rotl(x, k):
    return ((x << k) | (x >> (64 - k))) & MASK64


class Xoshiro:
    def __init__(self, seed):
        s, z = [], seed & MASK64
        for _ in range(4):
            z = (z + 0x9E3779B97F4A7C15) & MASK64
            x = z
            x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & MASK64
            x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & MASK64
            x ^= x >> 31
            s.append(x & MASK64)
        self.s = s

    def next64(self):
        s = self.s
        r = (rotl((s[1] * 5) & MASK64, 7) * 9) & MASK64
        t = (s[1] << 17) & MASK64
        s[2] ^= s[0]
        s[3] ^= s[1]
        s[1] ^= s[2]
        s[0] ^= s[3]
        s[2] ^= t
        s[3] = rotl(s[3], 45)
        return r

    def next_float(self):
        return (self.next64() >> 11) / float(1 << 53)

    def next_int(self, lo, hi):
        return lo + int(self.next_float() * (hi - lo + 1))


def subseed(master, label):
    h = hashlib.sha256(f"{master}:{label}".encode()).digest()
    return int.from_bytes(h[:8], "big") & MASK64


class SubStreams:
    def __init__(self, seed):
        self.streams = {
            l: Xoshiro(subseed(seed, l))
            for l in [
                "league_schedule", "league_games", "cup_draw", "cup_games",
                "soe_draw", "soe_games", "playoff_games", "tiebreaks",
                "wildcard", "overtime", "hac_games", "hac_draw", "evolve",
            ]
        }

    def get(self, label):
        return self.streams[label]


def substream_shuffle(seq, rng):
    for i in range(len(seq) - 1, 0, -1):
        j = rng.next_int(0, i)
        seq[i], seq[j] = seq[j], seq[i]
    return seq


# ============================================================
# GAME ENGINE
# ============================================================
COMP_STREAM_MAP = {
    "league": "league_games", "cup_group": "cup_games",
    "cup_knockout": "cup_games", "cup_final": "cup_games", "soe_r32": "soe_games",
    "soe_final": "soe_games", "playoff_wc": "playoff_games",
    "playoff_div": "playoff_games", "playoff_bracket": "playoff_games",
    "super_bowl": "playoff_games",
}


def clamp(x, lo, hi):
    return min(max(x, lo), hi)


def rhu(x):
    return int(x + 0.5) if x >= 0 else -int(-x + 0.5)


def weather_o_modifier(weather):
    return {
        "Clear": 0, "Extreme Rain": -15, "Heavy Snow": -25,
        "Heavy Winds": -15, "Extreme Cold": -20,
    }[weather]


def apply_weather_to_ratings(weather, hr, ar):
    mod = weather_o_modifier(weather)
    h = Ratings(
        max(1.0, hr.OFF + mod), max(1.0, hr.DEF + mod),
        hr.SPT, max(1.0, hr.Overall + mod),
    )
    a = Ratings(
        max(1.0, ar.OFF + mod), max(1.0, ar.DEF + mod),
        ar.SPT, max(1.0, ar.Overall + mod),
    )
    return h, a


def is_marquee_game(comp, rnd, game_date):
    return (
        comp in {"cup_final", "soe_final", "super_bowl"}
        or (comp == "league" and game_date == MARQUEE_OPENER_DATE)
    )


def sim_game(home, away, venue, must_win, subs, comp, rnd, game_date, ratings, season, forced_weather=None, forced_winner=None):
    rng = subs.get(COMP_STREAM_MAP.get(comp, "league_games"))

    if is_marquee_game(comp, rnd, game_date):
        weather = "Clear"
    elif forced_weather and forced_weather != "Random":
        weather = forced_weather
    else:
        r = rng.next_float()
        weather = (
            "Clear" if r < 0.77 else
            "Extreme Rain" if r < 0.82 else
            "Heavy Snow" if r < 0.87 else
            "Heavy Winds" if r < 0.92 else
            "Extreme Cold"
        )

    hr, ar = apply_weather_to_ratings(weather, ratings[home], ratings[away])

    hV = rng.next_int(25, 75)
    hX = rng.next_int(30, 70)
    hG = rng.next_int(20, 80)
    hC = rng.next_int(30, 70)

    aV = rng.next_int(25, 75)
    aX = rng.next_int(30, 70)
    aG = rng.next_int(20, 80)
    aC = rng.next_int(30, 70)

    hQ = rng.next_int(-Q_HALF, Q_HALF) + rng.next_int(-Q_HALF, Q_HALF)
    aQ = rng.next_int(-Q_HALF, Q_HALF) + rng.next_int(-Q_HALF, Q_HALF)

    hMb = clamp(50 + (hr.OFF - ar.DEF) / 3, 30, 70)
    aMb = clamp(50 + (ar.OFF - hr.DEF) / 3, 30, 70)

    hM = (hMb + hX) / 2
    aM = (aMb + aX) / 2

    hP = 0.70 * hr.Overall + 0.12 * hV + 0.08 * hM + 0.05 * hG + 0.05 * hC
    aP = 0.70 * ar.Overall + 0.12 * aV + 0.08 * aM + 0.05 * aG + 0.05 * aC

    hBoost = 2 if venue == "home" else 0

    hAdj = hP + hBoost
    aAdj = aP

    hs = rhu(max(24 + 0.4 * (hAdj - 73) + hQ, 0))
    ass = rhu(max(24 + 0.4 * (aAdj - 73) + aQ, 0))

    winner = None
    ot = False

    if forced_winner:
        if forced_winner == home:
            if hs <= ass:
                hs = ass + rng.next_int(1, 7)
        elif forced_winner == away:
            if ass <= hs:
                ass = hs + rng.next_int(1, 7)
        winner = forced_winner
    else:
        if hs > ass:
            winner = home
        elif ass > hs:
            winner = away
        elif must_win:
            ot = True
            orng = subs.get("overtime")
            possessor_home = (orng.next_int(0, 1) == 0)

            while True:
                adj = hAdj if possessor_home else aAdj
                eot = 24 + 0.4 * ((adj - 5) - 73)
                pr = clamp(eot / 48, 0, 1)

                if orng.next_float() < pr:
                    t = orng.next_float()
                    pts = 6 if t < 0.60 else (3 if t < 0.98 else 2)

                    if possessor_home:
                        hs += pts
                        winner = home
                    else:
                        ass += pts
                        winner = away
                    break

                possessor_home = not possessor_home

    return {
        "home_team": home,
        "away_team": away,
        "home_score": hs,
        "away_score": ass,
        "winner": winner,
        "went_to_overtime": ot,
        "weather": weather,
        "competition": comp,
        "round": rnd,
        "date": game_date,
    }


# ============================================================
# LEAGUE SCHEDULE
# ============================================================
def circle_method_rounds(teams):
    arr = teams[:]
    rounds = []

    for _ in range(len(teams) - 1):
        pairs = [
            (arr[i], arr[len(teams) - 1 - i])
            for i in range(len(teams) // 2)
        ]
        rounds.append(pairs)
        arr = [arr[0]] + [arr[-1]] + arr[1:-1]

    return rounds


def build_master_schedule(teams):
    base = circle_method_rounds(teams)
    oriented = []

    for ri, pairs in enumerate(base):
        games = []
        for a, b in pairs:
            games.append(
                (a, b) if (ri + teams.index(a)) % 2 == 0 else (b, a)
            )
        oriented.append(games)

    return {"teams": teams, "base_rounds": oriented}


def load_or_build_master_schedule(teams):
    if os.path.exists(MASTER_SCHEDULE_PATH):
        try:
            with open(MASTER_SCHEDULE_PATH) as f:
                data = json.load(f)
            if data.get("teams") == teams:
                return data
        except Exception:
            pass

    data = build_master_schedule(teams)

    with open(MASTER_SCHEDULE_PATH, "w") as f:
        json.dump(data, f, indent=2)

    return data


def build_league_season_schedule(master, season_num, defending_champ=None):
    teams = master["teams"]
    base = master["base_rounds"]

    nso_idx = (season_num - 1) % 31
    regular = [(nso_idx + k) % 31 for k in range(1, 31)]

    schedule = []

    for rn, bi in enumerate(regular, start=1):
        for h, a in base[bi]:
            schedule.append({
                "round": rn, "home": h, "away": a, "venue": "home",
            })

    for h, a in base[nso_idx]:
        schedule.append({
            "round": 31, "home": h, "away": a, "venue": "neutral",
        })
        schedule.append({
            "round": 32, "home": a, "away": h, "venue": "neutral",
        })

    for rn, bi in enumerate(regular, start=33):
        for h, a in base[bi]:
            schedule.append({
                "round": rn, "home": a, "away": h, "venue": "home",
            })

    if season_num >= 2 and defending_champ:
        for g in schedule:
            if g["round"] == 1 and defending_champ in (g["home"], g["away"]):
                if g["away"] == defending_champ:
                    opponent = g["home"]
                    g["home"], g["away"] = defending_champ, opponent

                    for x in schedule:
                        if x["round"] >= 33 and x["home"] == opponent and x["away"] == defending_champ:
                            x["home"], x["away"] = defending_champ, opponent
                            break
                break

    counts = {t: 0 for t in teams}

    for g in schedule:
        counts[g["home"]] += 1
        counts[g["away"]] += 1

    assert all(v == 62 for v in counts.values())
    assert len(schedule) == 992

    return schedule


def assign_league_dates(schedule, season_num):
    def daterange(start, end):
        out = []
        while start <= end:
            out.append(start)
            start += timedelta(days=1)
        return out

    Y = 2026

    r1 = [g for g in schedule if g["round"] == 1]
    r2 = [g for g in schedule if 2 <= g["round"] <= 30]
    r31 = [g for g in schedule if 31 <= g["round"] <= 32]
    r33 = [g for g in schedule if 33 <= g["round"] <= 61]
    r62 = [g for g in schedule if g["round"] == 62]

    if season_num == 1:
        opener = random.choice(r1)
    else:
        opener = next((g for g in r1 if g["home"] == getattr(assign_league_dates, "last_champ", None)), random.choice(r1))

    opener["date"] = "Mar 03"

    pool = [g for g in r1 if g is not opener] + r2

    window = daterange(date(Y, 3, 4), date(Y, 5, 22))
    used = {}
    idx = 0

    for g in pool:
        for attempt in range(len(window)):
            d = window[(idx + attempt) % len(window)]
            key = d.isoformat()
            used.setdefault(key, set())

            if g["home"] not in used[key] and g["away"] not in used[key]:
                g["date"] = d.strftime("%b %d")
                used[key].update([g["home"], g["away"]])
                idx = (idx + attempt + 1) % len(window)
                break

    nso_days = daterange(date(Y, 5, 23), date(Y, 5, 26))

    for i, g in enumerate(r31):
        g["date"] = nso_days[min(i // 8, len(nso_days) - 1)].strftime("%b %d")

    window = daterange(date(Y, 6, 1), date(Y, 8, 26))
    used = {}
    idx = 0

    for g in r33:
        for attempt in range(len(window)):
            d = window[(idx + attempt) % len(window)]
            key = d.isoformat()
            used.setdefault(key, set())

            if g["home"] not in used[key] and g["away"] not in used[key]:
                g["date"] = d.strftime("%b %d")
                used[key].update([g["home"], g["away"]])
                idx = (idx + attempt + 1) % len(window)
                break

    for g in r62:
        g["date"] = "Aug 27"

    return schedule


# ============================================================
# LEAGUE TABLE
# ============================================================
def compute_league_table(schedule, results, tiebreak_rng=None):
    table = {
        t: {
            "pts": 0, "gd": 0, "gf": 0, "w": 0, "d": 0, "l": 0,
            "away_pts": 0, "h2h": {},
        }
        for t in TEAMS
    }

    for r in results:
        h, a = r["home_team"], r["away_team"]
        hs, ass = r["home_score"], r["away_score"]

        if r["competition"] != "league":
            continue

        table[h]["gf"] += hs
        table[h]["gd"] += hs - ass
        table[a]["gf"] += ass
        table[a]["gd"] += ass - hs
        table[a]["away_pts"] += ass

        for team, opponent, score, other in [
            (h, a, hs, ass), (a, h, ass, hs),
        ]:
            item = table[team]["h2h"].setdefault(
                opponent, {"pts": 0, "gd": 0},
            )
            item["pts"] += 3 if score > other else (1 if score == other else 0)
            item["gd"] += score - other

        if hs > ass:
            table[h]["pts"] += 3
            table[h]["w"] += 1
            table[a]["l"] += 1
        elif ass > hs:
            table[a]["pts"] += 3
            table[a]["w"] += 1
            table[h]["l"] += 1
        else:
            table[h]["pts"] += 1
            table[a]["pts"] += 1
            table[h]["d"] += 1
            table[a]["d"] += 1

    groups = {}

    for t in TEAMS:
        groups.setdefault(table[t]["pts"], []).append(t)

    ranked = []

    for pts in sorted(groups, reverse=True):
        grp = groups[pts]

        def h2h_pts(t):
            return sum(
                table[t]["h2h"].get(o, {"pts": 0})["pts"]
                for o in grp if o != t
            )

        def h2h_gd(t):
            return sum(
                table[t]["h2h"].get(o, {"gd": 0})["gd"]
                for o in grp if o != t
            )

        grp.sort(key=lambda t: (
            -h2h_pts(t), -table[t]["gd"],
            -h2h_gd(t), -table[t]["away_pts"],
        ))

        ranked.extend(grp)

    return ranked, table


# ============================================================
# SOE TIE RESOLUTION
# ============================================================
def resolve_soe_tie(t1, t2, r1, r2, subs, leg2_date, ratings, forced_weather=None, forced_winner=None):
    a1 = r1["home_score"] + r2["away_score"]
    a2 = r1["away_score"] + r2["home_score"]

    if a1 > a2:
        if forced_winner and forced_winner != t1: pass
        else: return t1, False, None
    if a2 > a1:
        if forced_winner and forced_winner != t2: pass
        else: return t2, False, None

    if r2["away_score"] > r1["away_score"]:
        if forced_winner and forced_winner != t1: pass
        else: return t1, False, None
    if r1["away_score"] > r2["away_score"]:
        if forced_winner and forced_winner != t2: pass
        else: return t2, False, None

    game = sim_game(
        t2, t1, "home", True, subs, "soe_r32", "L2-OT",
        leg2_date, ratings, 0,
        forced_weather=forced_weather,
        forced_winner=forced_winner
    )

    return game["winner"], True, game


# ============================================================
# MODE 10 STATE MACHINE
# ============================================================
def game_subs(seed, season, tag, idx):
    return SubStreams(subseed(seed, f"S{season}:{tag}:{idx}"))


def m10_new_state(seed, season_num=1, defending_champ=None, forced_weather=None, starting_ratings=None):
    master = load_or_build_master_schedule(TEAMS)
    assign_league_dates.last_champ = defending_champ

    schedule = assign_league_dates(
        build_league_season_schedule(
            master, season_num, defending_champ,
        ),
        season_num,
    )

    locked_ratings = clone_ratings_map(
        starting_ratings if starting_ratings is not None else st.session_state.get("GLOBAL_RATINGS", BASE_RATINGS)
    )

    return {
        "run_seed": seed,
        "season": season_num,
        "phase": "league",
        "weather": forced_weather,
        "season_ratings": locked_ratings,
        "schedule": schedule,
        "league_results": [],
        "league_next_round": 1,
        "cup": None,
        "soe": None,
        "playoffs": None,
        "last_top8": [],
        "cup_overrides": {},
        "soe_overrides": {},
        "playoff_overrides": {},
    }


def m10_step_league(state, upto_round):
    start = state["league_next_round"]
    ratings = get_season_ratings(state)

    existing = {
        (r["round_num"], r["home_team"], r["away_team"])
        for r in state["league_results"]
    }

    for idx, g in enumerate(state["schedule"]):
        rn = g["round"]

        if rn < start or rn > upto_round:
            continue

        key = (rn, g["home"], g["away"])

        if key in existing:
            continue

        subs = game_subs(state["run_seed"], state["season"], "L", idx)

        r = sim_game(
            g["home"], g["away"], g["venue"], False, subs,
            "league", f"R{rn}", g["date"], ratings,
            state["season"], state["weather"],
        )

        r["round_num"] = rn
        state["league_results"].append(r)

    state["league_next_round"] = upto_round + 1

    return state


def m10_league_table(state):
    return compute_league_table(state["schedule"], state["league_results"])


# ---------------- CUP ----------------
def init_cup(state):
    teams = TEAMS[:]
    draw = SubStreams(
        subseed(state["run_seed"], f"S{state['season']}:cup_draw"),
    )

    substream_shuffle(teams, draw.get("cup_draw"))

    return {
        "groups": [teams[i * 4:(i + 1) * 4] for i in range(8)],
        "stage": "group",
        "group_results": [],
        "group_done": [False] * 8,
        "winners": None,
        "runners": None,
        "seeds": None,
        "r16": None,
        "r16_matchups": None,
        "qf": None,
        "qf_matchups": None,
        "sf": None,
        "sf_matchups": None,
        "final": None,
    }


def step_cup_group(state, gi):
    cup = state["cup"]
    ratings = get_season_ratings(state)

    if cup["group_done"][gi]:
        return state

    grp = cup["groups"][gi]

    for i in range(4):
        for j in range(4):
            if i == j:
                continue

            idx = gi * 1000 + i * 4 + j
            subs = game_subs(state["run_seed"], state["season"], "CG", idx)

            r = sim_game(
                grp[i], grp[j], "home", False, subs,
                "cup_group", "G", "TBD", ratings,
                state["season"], state["weather"],
            )

            r["group"] = chr(65 + gi)
            cup["group_results"].append(r)

    cup["group_done"][gi] = True

    return state


def cup_group_table(cup, gi):
    grp = cup["groups"][gi]
    pts = {t: 0 for t in grp}
    gd = {t: 0 for t in grp}
    gf = {t: 0 for t in grp}

    for r in cup["group_results"]:
        if r.get("group") != chr(65 + gi):
            continue

        h, a = r["home_team"], r["away_team"]
        hs, ass = r["home_score"], r["away_score"]

        gf[h] += hs
        gf[a] += ass
        gd[h] += hs - ass
        gd[a] += ass - hs

        if hs > ass:
            pts[h] += 3
        elif ass > hs:
            pts[a] += 3
        else:
            pts[h] += 1
            pts[a] += 1

    ordered = sorted(grp, key=lambda t: (-pts[t], -gd[t], -gf[t]))

    return ordered, pts, gd, gf


def finalize_cup_groups(state):
    cup = state["cup"]
    winners = []
    runners = []

    for gi in range(8):
        ordered, _, _, _ = cup_group_table(cup, gi)
        winners.append(ordered[0])
        runners.append(ordered[1])

    cup["winners"] = winners
    cup["runners"] = runners
    cup["seeds"] = winners + runners
    cup["stage"] = "r16"

    seeds = cup["seeds"]
    cup["r16_matchups"] = [
        (seeds[i], seeds[15 - i]) for i in range(8)
    ]

    return state


def play_bo7(state, hi, lo, tag, idx, forced_winner=None):
    wins = {hi: 0, lo: 0}
    games = []
    ratings = get_season_ratings(state)

    for g in range(7):
        subs = game_subs(
            state["run_seed"], state["season"], tag, idx * 10 + g,
        )

        f_win = forced_winner if forced_winner else None

        r = sim_game(
            hi, lo, "home", True, subs, "cup_knockout",
            "Bo7", "TBD", ratings, state["season"],
            state["weather"],
            forced_winner=f_win
        )

        wins[r["winner"]] += 1
        games.append(r)

        if wins[hi] == 4 or wins[lo] == 4:
            break

    winner = hi if wins[hi] > wins[lo] else lo

    return {
        "winner": winner,
        "matchup": f"{hi} vs {lo}",
        "series": f"{wins[hi]}-{wins[lo]}",
        "games": games,
    }


def step_cup_r16(state):
    cup = state["cup"]
    if cup["r16"] is not None:
        return state

    cup["r16"] = [
        play_bo7(state, hi, lo, "C16", i, state["cup_overrides"].get(("r16", i)))
        for i, (hi, lo) in enumerate(cup["r16_matchups"])
    ]

    w = [x["winner"] for x in cup["r16"]]
    pairs = [(0, 7), (3, 4), (1, 6), (2, 5)]
    cup["qf_matchups"] = [
        (w[a], w[b]) for a, b in pairs
    ]

    cup["stage"] = "qf"
    return state


def step_cup_qf(state):
    cup = state["cup"]
    if cup["qf"] is not None:
        return state

    cup["qf"] = [
        play_bo7(state, hi, lo, "CQF", k, state["cup_overrides"].get(("qf", k)))
        for k, (hi, lo) in enumerate(cup["qf_matchups"])
    ]

    w = [x["winner"] for x in cup["qf"]]
    cup["sf_matchups"] = [
        (w[0], w[1]),
        (w[2], w[3]),
    ]

    cup["stage"] = "sf"
    return state


def step_cup_sf(state):
    cup = state["cup"]
    if cup["sf"] is not None:
        return state

    cup["sf"] = [
        play_bo7(state, hi, lo, "CSF", k, state["cup_overrides"].get(("sf", k)))
        for k, (hi, lo) in enumerate(cup["sf_matchups"])
    ]

    cup["stage"] = "final"
    return state


def step_cup_final(state):
    cup = state["cup"]
    ratings = get_season_ratings(state)

    if cup["final"] is not None:
        return state

    hi = cup["sf"][0]["winner"]
    lo = cup["sf"][1]["winner"]

    subs = game_subs(state["run_seed"], state["season"], "CFIN", 0)

    cup["final"] = sim_game(
        hi, lo, "neutral", True, subs, "cup_final",
        "Final", "Oct 26", ratings, state["season"],
        state["weather"],
        forced_winner=state["cup_overrides"].get(("final", 0))
    )

    cup["stage"] = "done"

    return state


# ---------------- SOE ----------------
def init_soe(state):
    teams = TEAMS[:]

    draw = SubStreams(
        subseed(state["run_seed"], f"S{state['season']}:soe_draw"),
    )

    substream_shuffle(teams, draw.get("soe_draw"))

    r32_matchups = [
        (teams[i * 2], teams[i * 2 + 1]) for i in range(len(teams) // 2)
    ]

    return {
        "teams": teams,
        "stage": "r32",
        "r32": None,
        "r32_matchups": r32_matchups,
        "r16": None,
        "r16_matchups": None,
        "qf": None,
        "qf_matchups": None,
        "sf": None,
        "sf_matchups": None,
        "final": None,
    }


def soe_two_leg(state, t1, t2, tag, idx, forced_winner=None):
    ratings = get_season_ratings(state)
    s1 = game_subs(state["run_seed"], state["season"], tag + "A", idx)
    s2 = game_subs(state["run_seed"], state["season"], tag + "B", idx)

    r1 = sim_game(
        t1, t2, "home", False, s1, "soe_r32", "L1", "TBD",
        ratings, state["season"], state["weather"],
        forced_winner=t1 if forced_winner == t1 else (t2 if forced_winner == t2 else None)
    )

    r2 = sim_game(
        t2, t1, "home", False, s2, "soe_r32", "L2", "TBD",
        ratings, state["season"], state["weather"],
        forced_winner=t2 if forced_winner == t2 else (t1 if forced_winner == t1 else None)
    )

    tie_subs = game_subs(
        state["run_seed"], state["season"], tag + "OT", idx,
    )

    winner, ot, ot_game = resolve_soe_tie(
        t1, t2, r1, r2, tie_subs, "TBD", ratings,
        forced_weather=state["weather"],
        forced_winner=forced_winner
    )

    a1 = r1["home_score"] + r2["away_score"]
    a2 = r1["away_score"] + r2["home_score"]

    aggregate = f"{a1}-{a2}"

    if a1 == a2:
        aggregate += " (OT)" if ot else " (Away Pts)"

    return {
        "winner": winner,
        "matchup": f"{t1} vs {t2}",
        "aggregate": aggregate,
        "games": [r1, r2] + ([ot_game] if ot_game else []),
    }


def step_soe(state, stage):
    soe = state["soe"]

    if soe[stage] is not None:
        return state

    if stage == "r32":
        matchups = soe["r32_matchups"]
        tag = "S32"
    else:
        matchups = soe[f"{stage}_matchups"]
        tag = {"r16": "S16", "qf": "SQF", "sf": "SSF"}[stage]

    soe[stage] = [
        soe_two_leg(
            state, hi, lo, tag, i, state["soe_overrides"].get((stage, i))
        )
        for i, (hi, lo) in enumerate(matchups)
    ]

    winners = [x["winner"] for x in soe[stage]]
    next_stage = {
        "r32": "r16", "r16": "qf", "qf": "sf", "sf": "final",
    }[stage]

    if next_stage != "final":
        next_matchups = [
            (winners[i * 2], winners[i * 2 + 1])
            for i in range(len(winners) // 2)
        ]
        soe[f"{next_stage}_matchups"] = next_matchups

    soe["stage"] = next_stage

    return state


def step_soe_final(state):
    soe = state["soe"]
    ratings = get_season_ratings(state)

    if soe["final"] is not None:
        return state

    w = [x["winner"] for x in soe["sf"]]

    subs = game_subs(state["run_seed"], state["season"], "SFIN", 0)

    soe["final"] = sim_game(
        w[0], w[1], "neutral", True, subs, "soe_final",
        "Final", "Nov 24", ratings, state["season"],
        state["weather"],
        forced_winner=state["soe_overrides"].get(("final", 0))
    )

    soe["stage"] = "done"

    return state


# ---------------- PLAYOFFS ----------------
def init_playoffs(state):
    ranked, _ = m10_league_table(state)

    league_champ = ranked[0]
    cup_champ = state["cup"]["final"]["winner"]
    soe_champ = state["soe"]["final"]["winner"]

    fmt = "13-Team" if league_champ == cup_champ else "14-Team"

    champs = []
    for c in [league_champ, cup_champ, soe_champ]:
        if c not in champs:
            champs.append(c)

    total_slots = 13 if fmt == "13-Team" else 14
    at_large_count = total_slots - len(champs) - 1

    available = [t for t in ranked if t not in champs]
    at_large_teams = available[:at_large_count]

    wc_pool = available[at_large_count:]
    wc_rng = SubStreams(subseed(state["run_seed"], f"S{state['season']}:wc")).get("wildcard")
    wc_team = wc_pool[wc_rng.next_int(0, len(wc_pool) - 1)]

    seeds = {}
    qual_reasons = {}

    current_seed = 1

    if league_champ == cup_champ and league_champ == soe_champ:
        seeds[current_seed] = league_champ
        qual_reasons[league_champ] = "Triple Champion"
        current_seed += 1
    else:
        seeds[current_seed] = league_champ
        qual_reasons[league_champ] = "League Champion"
        current_seed += 1

        if cup_champ != league_champ:
            seeds[current_seed] = cup_champ
            qual_reasons[cup_champ] = "Cup Champion"
            current_seed += 1

        if soe_champ != league_champ and soe_champ != cup_champ:
            seeds[current_seed] = soe_champ
            qual_reasons[soe_champ] = "SOE Champion"
            current_seed += 1

    seeds[current_seed] = wc_team
    qual_reasons[wc_team] = "Wild Card"
    current_seed += 1

    for t in at_large_teams:
        seeds[current_seed] = t
        rank = ranked.index(t) + 1
        qual_reasons[t] = f"League {rank}th Place"
        current_seed += 1

    if fmt == "14-Team":
        wc_pairs = [(seeds[3 + i], seeds[14 - i]) for i in range(6)]
    else:
        wc_pairs = [(seeds[2 + i], seeds[13 - i]) for i in range(6)]

    return {
        "format": fmt,
        "ranked": ranked,
        "league_champ": league_champ,
        "cup_champ": cup_champ,
        "soe_champ": soe_champ,
        "seeds": seeds,
        "qual_reasons": qual_reasons,
        "stage": "wc",
        "wc": [],
        "wc_matchups": wc_pairs,
        "div": [],
        "div_matchups": [],
        "bc": [],
        "bc_matchups": [],
        "sb": [],
        "sb_matchups": [],
        "current_idx": 0,
    }


def sim_one_playoff_game(state, forced_winner=None):
    p = state["playoffs"]
    seeds = p["seeds"]
    stage = p["stage"]
    idx = p["current_idx"]
    ratings = get_season_ratings(state)

    if stage == "wc":
        matchups = p["wc_matchups"]
        comp = "playoff_wc"
        rnd = "WC"
        date_str = f"Dec {1 + idx}"
    elif stage == "div":
        matchups = p["div_matchups"]
        comp = "playoff_div"
        rnd = "Div"
        date_str = f"Dec {9 + idx}"
    elif stage == "bc":
        matchups = p["bc_matchups"]
        comp = "playoff_bracket"
        rnd = "BC"
        date_str = "Dec 15"
    elif stage == "sb":
        matchups = p["sb_matchups"]
        comp = "super_bowl"
        rnd = "SB"
        date_str = "Dec 23"

    if idx >= len(matchups):
        seed_lk = {v: k for k, v in seeds.items()}

        if stage == "wc":
            p["stage"] = "div"
            wc_w = [g["winner"] for g in p["wc"]]

            teams = [seeds[1], seeds[2]] + wc_w if p["format"] == "14-Team" else wc_w
            teams = sorted(teams, key=lambda t: seed_lk[t])
            count = 4 if p["format"] == "14-Team" else 3

            p["div_matchups"] = [(teams[i], teams[-1 - i]) for i in range(count)]

        elif stage == "div":
            p["stage"] = "bc"
            winners = [g["winner"] for g in p["div"]]
            if p["format"] == "13-Team":
                winners = [seeds[1]] + winners

            winners = sorted(winners, key=lambda t: seed_lk[t])
            p["bc_matchups"] = [(winners[0], winners[3]), (winners[1], winners[2])]

        elif stage == "bc":
            p["stage"] = "sb"
            winners = [g["winner"] for g in p["bc"]]
            winners = sorted(winners, key=lambda t: seed_lk[t])
            p["sb_matchups"] = [(winners[0], winners[1])]

        elif stage == "sb":
            p["stage"] = "done"

        p["current_idx"] = 0
        return state

    hi, lo = matchups[idx]
    subs = game_subs(state["run_seed"], state["season"], f"P{stage.upper()}", idx)

    g = sim_game(
        hi, lo, "home" if stage != "sb" else "neutral",
        True, subs, comp, rnd, date_str, ratings,
        state["season"], state["weather"],
        forced_winner=forced_winner
    )

    if stage == "wc":
        p["wc"].append(g)
    elif stage == "div":
        p["div"].append(g)
    elif stage == "bc":
        p["bc"].append(g)
    elif stage == "sb":
        p["sb"].append(g)

    p["current_idx"] += 1
    return state


def step_playoffs_rest_of_round(state):
    p = state["playoffs"]
    stage = p["stage"]

    while p["stage"] == stage and p["stage"] != "done":
        state = sim_one_playoff_game(state)

    return state


def step_playoffs_entire(state):
    p = state["playoffs"]

    while p["stage"] != "done":
        state = sim_one_playoff_game(state)

    return state


# ============================================================
# REWRITTEN: PURE RATING EVOLUTION (Option B + Option 1)
# ============================================================
def _init_team_cycles(seed):
    """Build a fresh TEAM_CYCLES dict: per-team core/target/form."""
    rng = random.Random(subseed(seed, "team_cycles_init"))
    cycles = {}
    for t in TEAMS:
        target = rng.gauss(CYCLE_CFG["target_mean"], CYCLE_CFG["target_stdev"])
        target = clamp(target, CYCLE_CFG["hard_floor"], CYCLE_CFG["hard_ceiling"])
        cycles[t] = {
            "core": round(BASE_RATINGS[t].Overall, 4),
            "target": round(target, 4),
            "form": 0.0,
        }
    return cycles


def _get_team_cycles(state):
    """Fetch persistent TEAM_CYCLES, initializing on first use."""
    if "TEAM_CYCLES" not in st.session_state or st.session_state["TEAM_CYCLES"] is None:
        seed = state.get("run_seed", 1)
        st.session_state["TEAM_CYCLES"] = _init_team_cycles(seed)
    return st.session_state["TEAM_CYCLES"]


def _compute_title_bonus(state):
    """Small form bump for silverware. Returns {team: bonus}."""
    bonus = {t: 0.0 for t in TEAMS}
    if state.get("league_champion"):
        bonus[state["league_champion"]] += 0.35
    if state.get("cup") and state["cup"].get("final"):
        bonus[state["cup"]["final"]["winner"]] += 0.30
    if state.get("soe") and state["soe"].get("final"):
        bonus[state["soe"]["final"]["winner"]] += 0.25
    if state.get("playoffs") and state["playoffs"].get("sb"):
        bonus[state["playoffs"]["sb"][0]["winner"]] += 0.80
    return bonus


def evolve_ratings(state):
    """
    Option B + Option 1 evolution.
      1. Era shifts + core drift toward target.
      2. Form decay + win% and title bonuses.
      3. Z-score normalization to mean 82.0 / stdev 12.0 (clamped 40–99.99).
      4. OFF/DEF/SPT deltas preserve original RAW_RATINGS offsets.
    """
    cfg = CYCLE_CFG
    current_ratings = get_season_ratings(state)
    ranked, table = m10_league_table(state)
    cycles = _get_team_cycles(state)

    rng = random.Random(subseed(state["run_seed"], f"S{state['season']}:evolve"))
    title_bonus = _compute_title_bonus(state)

    new_ratings = {}
    deltas = {}

    # ---- Pass 1: update each team's core / target / form ----
    raw_scores = {}
    for rank_idx, team in enumerate(ranked):
        c = cycles[team]
        rec = table[team]
        gp = max(1, rec["w"] + rec["d"] + rec["l"])
        win_pct = (rec["w"] + 0.5 * rec["d"]) / gp

        # Era shift
        if rng.random() < cfg["era_shift_chance"]:
            c["target"] = round(
                clamp(
                    rng.gauss(cfg["target_mean"], cfg["target_stdev"]),
                    cfg["hard_floor"], cfg["hard_ceiling"],
                ),
                4,
            )

        # Core drift toward target
        c["core"] = round(
            c["core"] + cfg["drift_rate"] * (c["target"] - c["core"]),
            4,
        )

        # Form decay then performance adjustment
        c["form"] = c["form"] * (1.0 - cfg["form_decay"])
        c["form"] += (win_pct - 0.50) * 2.0
        c["form"] += title_bonus[team]
        c["form"] = round(
            clamp(c["form"], -cfg["form_cap"], cfg["form_cap"]),
            4,
        )

        raw_scores[team] = c["core"] + c["form"]

    # ---- Pass 2: Z-score normalize raw_scores to mean 82 / stdev 12 ----
    vals = [raw_scores[t] for t in TEAMS]
    mean = sum(vals) / len(vals)
    var = sum((v - mean) ** 2 for v in vals) / max(1, len(vals) - 1)
    stdev = var ** 0.5 if var > 0 else 1.0

    normalized = {}
    for t in TEAMS:
        z = (raw_scores[t] - mean) / stdev
        normalized[t] = clamp(
            cfg["target_mean"] + z * cfg["target_stdev"],
            cfg["hard_floor"], cfg["hard_ceiling"],
        )

    # ---- Pass 3: apply delta, preserve RAW_RATINGS OFF/DEF/SPT offsets ----
    for t in TEAMS:
        prev_r = current_ratings[t]
        prev_ov = prev_r.Overall
        new_ov = round(normalized[t], 2)
        shift = new_ov - prev_ov

        base_off = BASE_RATINGS[t].OFF
        base_def = BASE_RATINGS[t].DEF
        base_spt = BASE_RATINGS[t].SPT
        base_ov = BASE_RATINGS[t].Overall

        off_off = base_off - base_ov
        def_off = base_def - base_ov
        spt_off = base_spt - base_ov

        new_ratings[t] = Ratings(
            OFF=round(clamp(new_ov + off_off, cfg["hard_floor"], cfg["hard_ceiling"]), 2),
            DEF=round(clamp(new_ov + def_off, cfg["hard_floor"], cfg["hard_ceiling"]), 2),
            SPT=round(clamp(new_ov + spt_off, cfg["hard_floor"], cfg["hard_ceiling"]), 2),
            Overall=new_ov,
        )
        deltas[t] = round(shift, 2)

    st.session_state["TEAM_CYCLES"] = cycles
    return new_ratings, deltas


# ============================================================
# CAREER RATING (computed at display time from full history)
# ============================================================
def _team_playoff_result(history_entry, team):
    """Return (qualified, wildcard_lottery, received_bye, playoff_wins, lost_first_game)
    for `team` in this history entry."""
    p = history_entry["Playoff Data"]
    seeds = p["seeds"]
    qualified = team in seeds.values()

    if not qualified:
        return {
            "qualified": False,
            "wildcard_lottery": False,
            "received_bye": False,
            "playoff_wins": 0,
            "lost_first_game": False,
        }

    seed_num = next(k for k, v in seeds.items() if v == team)
    qual_reason = p["qual_reasons"].get(team, "")
    wildcard_lottery = (qual_reason == "Wild Card")

    # Bye = seed 1 always (13 or 14 team), seed 2 in 14-team format
    received_bye = (seed_num == 1) or (p["format"] == "14-Team" and seed_num == 2)

    playoff_wins = 0
    lost_first_game = False

    # Count wins across wc/div/bc/sb
    for stage in ["wc", "div", "bc", "sb"]:
        for g in p.get(stage) or []:
            if g["winner"] == team:
                playoff_wins += 1
            elif team in (g["home_team"], g["away_team"]):
                # team played and lost
                if stage == "sb" or not lost_first_game:
                    # Check if this was their first game
                    pass

    # Determine if team lost their first playoff game (they played, never won before losing)
    # Walk stages in order; find the first game team appeared in
    first_game_result = None
    for stage in ["wc", "div", "bc", "sb"]:
        for g in p.get(stage) or []:
            if team in (g["home_team"], g["away_team"]):
                first_game_result = (g["winner"] == team)
                break
        if first_game_result is not None:
            break

    lost_first_game = (first_game_result is False)

    return {
        "qualified": True,
        "wildcard_lottery": wildcard_lottery,
        "received_bye": received_bye,
        "playoff_wins": playoff_wins,
        "lost_first_game": lost_first_game,
    }


def _team_cup_result(history_entry, team):
    """Return highest Cup round reached for `team`: 'qf', 'sf', 'final', or None."""
    cup = history_entry["Cup Data"]
    reached = None

    for stage, label in [("qf", "qf"), ("sf", "sf")]:
        for series in cup.get(stage) or []:
            if team in series["matchup"].split(" vs "):
                reached = label

    final = cup.get("final")
    if final and team in (final["home_team"], final["away_team"]):
        reached = "final"

    return reached


def _team_soe_result(history_entry, team):
    """Return highest SOE round reached for `team`: 'qf', 'sf', 'final', or None."""
    soe = history_entry["SOE Data"]
    reached = None

    for stage, label in [("qf", "qf"), ("sf", "sf")]:
        for series in soe.get(stage) or []:
            if team in series["matchup"].split(" vs "):
                reached = label

    final = soe.get("final")
    if final and team in (final["home_team"], final["away_team"]):
        reached = "final"

    return reached


def compute_career_ratings(history):
    """
    Compute Career Rating for all teams from full history.
    Returns dict: team -> {rating, avg_S, components...}
    """
    if not history:
        return {}

    cfg = CAREER_CFG

    # Per-team state
    state = {
        t: {
            "S_sum": 0.0,
            "seasons": 0,
            # Title streak counters (per competition)
            "title_streak_league": 0,
            "title_streak_cup": 0,
            "title_streak_soe": 0,
            "title_streak_sb": 0,
            # Appearance streak
            "appear_streak": 0,
            # Droughts
            "appear_drought": 0,
            "win_drought": 0,
            # Component totals (for display / debugging)
            "T_total": 0.0,
            "R_total": 0.0,
            "C_total": 0.0,
            "P_total": 0.0,
        }
        for t in TEAMS
    }

    prev_sb_champ = None

    for h in history:
        league_champ = h["League Champ"]
        cup_champ = h["Cup Champ"]
        soe_champ = h["SOE Champ"]
        sb_champ = h["SB Champ"]

        # Determine defending champ opener winner: find the March 3 game in league results
        # and see if prev_sb_champ won it.
        opener_winner = None
        for g in h.get("All Games") or []:
            if g.get("date") == MARQUEE_OPENER_DATE:
                opener_winner = g["winner"]
                break

        for t in TEAMS:
            st_t = state[t]
            st_t["seasons"] += 1

            # ----- T: Trophies -----
            T = 0.0
            trophies_won = 0

            if sb_champ == t:
                mult = min(1 + cfg["repeat_step"] * max(0, st_t["title_streak_sb"]), cfg["repeat_cap"])
                T += cfg["sb_trophy"] * mult
                st_t["title_streak_sb"] += 1
                trophies_won += 1
            else:
                st_t["title_streak_sb"] = 0

            if league_champ == t:
                mult = min(1 + cfg["repeat_step"] * max(0, st_t["title_streak_league"]), cfg["repeat_cap"])
                T += cfg["league_trophy"] * mult
                st_t["title_streak_league"] += 1
                trophies_won += 1
            else:
                st_t["title_streak_league"] = 0

            if cup_champ == t:
                mult = min(1 + cfg["repeat_step"] * max(0, st_t["title_streak_cup"]), cfg["repeat_cap"])
                T += cfg["cup_trophy"] * mult
                st_t["title_streak_cup"] += 1
                trophies_won += 1
            else:
                st_t["title_streak_cup"] = 0

            if soe_champ == t:
                mult = min(1 + cfg["repeat_step"] * max(0, st_t["title_streak_soe"]), cfg["repeat_cap"])
                T += cfg["soe_trophy"] * mult
                st_t["title_streak_soe"] += 1
                trophies_won += 1
            else:
                st_t["title_streak_soe"] = 0

            if trophies_won >= 2:
                T += cfg["multi_trophy_bonus"]

            if prev_sb_champ == t and opener_winner == t:
                T += cfg["defending_opener_bonus"]

            # ----- R: Deep runs -----
            R = 0.0
            pr = _team_playoff_result(h, t)
            cr = _team_cup_result(h, t)
            sr = _team_soe_result(h, t)

            # Playoff qualification (conditional)
            if pr["qualified"]:
                if pr["wildcard_lottery"] and pr["playoff_wins"] == 0 and not pr["received_bye"]:
                    pass  # 0 points
                else:
                    R += cfg["playoff_qualify_pts"]

            # Playoff wins (byes count as wins)
            playoff_win_units = pr["playoff_wins"]
            if pr["received_bye"]:
                playoff_win_units += 1
            R += cfg["playoff_win_pts"] * playoff_win_units

            # Cup deep runs
            if cr == "final":
                R += cfg["cup_qf"] + cfg["cup_sf"] + cfg["cup_final"]
            elif cr == "sf":
                R += cfg["cup_qf"] + cfg["cup_sf"]
            elif cr == "qf":
                R += cfg["cup_qf"]

            # SOE deep runs
            if sr == "final":
                R += cfg["soe_qf"] + cfg["soe_sf"] + cfg["soe_final"]
            elif sr == "sf":
                R += cfg["soe_qf"] + cfg["soe_sf"]
            elif sr == "qf":
                R += cfg["soe_qf"]

            # ----- C: Consistency -----
            C = 0.0
            league_pts = h["Table"][t]["pts"]
            C += (league_pts / 186.0) * cfg["league_eff_max"]

            if pr["qualified"]:
                st_t["appear_streak"] += 1
            else:
                st_t["appear_streak"] = 0

            if st_t["appear_streak"] >= cfg["appear_streak_threshold"]:
                C += min(
                    st_t["appear_streak"] * cfg["appear_streak_rate"],
                    cfg["appear_streak_cap"],
                )

            # ----- P: Droughts -----
            P = 0.0
            if not pr["qualified"]:
                st_t["appear_drought"] += 1
            else:
                st_t["appear_drought"] = 0

            if st_t["appear_drought"] >= cfg["appear_drought_threshold"]:
                P += min(
                    (st_t["appear_drought"] - (cfg["appear_drought_threshold"] - 1))
                    * cfg["appear_drought_rate"],
                    cfg["appear_drought_cap"],
                )

            # Win drought: increments only when qualified and didn't win a playoff game
            # (and didn't receive a bye)
            won_or_bye = pr["playoff_wins"] > 0 or pr["received_bye"]
            if pr["qualified"] and not won_or_bye:
                st_t["win_drought"] += 1
            elif won_or_bye:
                st_t["win_drought"] = 0
            # If not qualified: win_drought does not increment (per design)

            if st_t["win_drought"] >= cfg["win_drought_threshold"]:
                P += min(
                    (st_t["win_drought"] - (cfg["win_drought_threshold"] - 1))
                    * cfg["win_drought_rate"],
                    cfg["win_drought_cap"],
                )

            # ----- S_t -----
            S_t = T + R + C - P
            st_t["S_sum"] += S_t
            st_t["T_total"] += T
            st_t["R_total"] += R
            st_t["C_total"] += C
            st_t["P_total"] += P

        prev_sb_champ = sb_champ

    # Average S_t per team
    avg_S = {t: state[t]["S_sum"] / max(1, state[t]["seasons"]) for t in TEAMS}

    vals = [avg_S[t] for t in TEAMS]
    mean = sum(vals) / len(vals)
    var = sum((v - mean) ** 2 for v in vals) / max(1, len(vals) - 1)
    stdev = var ** 0.5 if var > 0 else 1.0

    result = {}
    for t in TEAMS:
        z = (avg_S[t] - mean) / stdev if stdev > 0 else 0.0
        rating = clamp(
            cfg["final_mean"] + z * cfg["final_stdev"],
            cfg["final_clamp_lo"], cfg["final_clamp_hi"],
        )
        n = max(1, state[t]["seasons"])
        result[t] = {
            "rating": round(rating, 2),
            "avg_S": round(avg_S[t], 2),
            "T_avg": round(state[t]["T_total"] / n, 2),
            "R_avg": round(state[t]["R_total"] / n, 2),
            "C_avg": round(state[t]["C_total"] / n, 2),
            "P_avg": round(state[t]["P_total"] / n, 2),
        }

    return result


# ============================================================
# ALL-TIME STATS TRACKER
# ============================================================
def update_all_time_stats(history_entry):
    if "All_Time_Stats" not in st.session_state:
        st.session_state["All_Time_Stats"] = {
            "H2H": {},
            "Titles": {t: {"League": 0, "Cup": 0, "SOE": 0, "SB": 0} for t in TEAMS},
            "Playoff_Apps": {t: 0 for t in TEAMS},
        }

    stats = st.session_state["All_Time_Stats"]

    stats["Titles"][history_entry["League Champ"]]["League"] += 1
    stats["Titles"][history_entry["Cup Champ"]]["Cup"] += 1
    stats["Titles"][history_entry["SOE Champ"]]["SOE"] += 1
    stats["Titles"][history_entry["SB Champ"]]["SB"] += 1

    for team in history_entry["Playoff Data"]["seeds"].values():
        stats["Playoff_Apps"][team] += 1

    season_games = []

    for r in history_entry["Cup Data"]["group_results"]:
        season_games.append((r["home_team"], r["away_team"], "Cup", r["home_score"], r["away_score"]))

    for stage in ["r16", "qf", "sf"]:
        if history_entry["Cup Data"][stage]:
            for series in history_entry["Cup Data"][stage]:
                for g in series["games"]:
                    season_games.append((g["home_team"], g["away_team"], "Cup", g["home_score"], g["away_score"]))
    if history_entry["Cup Data"]["final"]:
        g = history_entry["Cup Data"]["final"]
        season_games.append((g["home_team"], g["away_team"], "Cup", g["home_score"], g["away_score"]))

    for stage in ["r32", "r16", "qf", "sf"]:
        if history_entry["SOE Data"][stage]:
            for series in history_entry["SOE Data"][stage]:
                for g in series["games"]:
                    season_games.append((g["home_team"], g["away_team"], "SOE", g["home_score"], g["away_score"]))
    if history_entry["SOE Data"]["final"]:
        g = history_entry["SOE Data"]["final"]
        season_games.append((g["home_team"], g["away_team"], "SOE", g["home_score"], g["away_score"]))

    for stage in ["wc", "div", "bc"]:
        if history_entry["Playoff Data"][stage]:
            for g in history_entry["Playoff Data"][stage]:
                season_games.append((g["home_team"], g["away_team"], "Playoffs", g["home_score"], g["away_score"]))
    if history_entry["Playoff Data"]["sb"]:
        for g in history_entry["Playoff Data"]["sb"]:
            season_games.append((g["home_team"], g["away_team"], "Playoffs", g["home_score"], g["away_score"]))

    for h, a, comp, hs, ass in season_games:
        if (h, a) not in stats["H2H"]:
            stats["H2H"][(h, a)] = {}
        if (a, h) not in stats["H2H"]:
            stats["H2H"][(a, h)] = {}

        if comp not in stats["H2H"][(h, a)]:
            stats["H2H"][(h, a)][comp] = [0, 0, 0]
        if comp not in stats["H2H"][(a, h)]:
            stats["H2H"][(a, h)][comp] = [0, 0, 0]

        if hs > ass:
            stats["H2H"][(h, a)][comp][0] += 1
            stats["H2H"][(a, h)][comp][1] += 1
        elif ass > hs:
            stats["H2H"][(h, a)][comp][1] += 1
            stats["H2H"][(a, h)][comp][0] += 1
        else:
            stats["H2H"][(h, a)][comp][2] += 1
            stats["H2H"][(a, h)][comp][2] += 1


# ============================================================
# ANALYTICS TABLE BUILDER (shared by Analytics tab & CSV export)
# ============================================================
ANALYTICS_COLUMNS = [
    "Team", "Base", "Current", "Career",
    "LG", "Cup", "SOE", "SB", "Total", "Playoffs",
    "Avg LG", "Cup KO", "SOE SF",
    "S", "T", "R", "C", "P",
    # B1–B5 new columns
    "Longest Title Drought", "Longest Playoff Streak",
    "Playoff Win Rate", "Cup KO Win Rate",
    "Double+ Crowns",
]


def _longest_title_drought(history, team):
    """Longest gap (in seasons) between any two titles of any kind.
    If a team won only once, gap = total seasons before + after that title.
    If never won, gap = total seasons (or 0 if no history)."""
    n = len(history)
    if n == 0:
        return 0
    title_seasons = []
    for h in history:
        if team in (h["League Champ"], h["Cup Champ"], h["SOE Champ"], h["SB Champ"]):
            title_seasons.append(h["Season"])
    if not title_seasons:
        return n
    if len(title_seasons) == 1:
        # gap before first + after last
        return (title_seasons[0] - history[0]["Season"]) + (history[-1]["Season"] - title_seasons[0])
    gaps = [title_seasons[i + 1] - title_seasons[i] for i in range(len(title_seasons) - 1)]
    return max(gaps)


def _longest_playoff_streak(history, team):
    """Longest consecutive run of seasons qualifying for playoffs."""
    best = 0
    cur = 0
    for h in history:
        if team in h["Playoff Data"]["seeds"].values():
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 0
    return best


def _playoff_win_rate(history, team):
    wins = 0
    games = 0
    for h in history:
        p = h["Playoff Data"]
        for stage in ["wc", "div", "bc", "sb"]:
            for g in p.get(stage) or []:
                if team in (g["home_team"], g["away_team"]):
                    games += 1
                    if g["winner"] == team:
                        wins += 1
    return round(wins / games, 3) if games > 0 else 0.0


def _cup_ko_win_rate(history, team):
    wins = 0
    played = 0
    for h in history:
        cup = h["Cup Data"]
        for stage in ["r16", "qf", "sf"]:
            for series in cup.get(stage) or []:
                if team in series["matchup"].split(" vs "):
                    played += 1
                    if series["winner"] == team:
                        wins += 1
        # final is a single game
        final = cup.get("final")
        if final and team in (final["home_team"], final["away_team"]):
            played += 1
            if final["winner"] == team:
                wins += 1
    return round(wins / played, 3) if played > 0 else 0.0


def _double_plus_crowns(history, team):
    """Count of seasons where the team won 2+ of the four trophies."""
    count = 0
    for h in history:
        n = sum(1 for k in ["League Champ", "Cup Champ", "SOE Champ", "SB Champ"] if h[k] == team)
        if n >= 2:
            count += 1
    return count


def build_analytics_df(history, current_ratings, career=None):
    """Build the canonical Analytics DataFrame (same columns as Ratings.csv)."""
    if career is None:
        career = compute_career_ratings(history)

    rows = []
    for team in TEAMS:
        wins = [
            sum(1 for h in history if h[k] == team)
            for k in ["League Champ", "Cup Champ", "SOE Champ", "SB Champ"]
        ]
        total = sum(wins)

        playoff_apps = sum(
            1 for h in history if team in h["Playoff Data"]["seeds"].values()
        )

        # Avg LG: average league finishing position across all seasons
        if history:
            ranks = [
                h["Ranked"].index(team) + 1 for h in history
            ]
            avg_lg = round(sum(ranks) / len(ranks), 2)
        else:
            avg_lg = 0.0

        # Cup KO: seasons where team qualified for the R16 knockout (in cup seeds)
        cup_ko = sum(
            1 for h in history
            if h["Cup Data"].get("seeds") and team in h["Cup Data"]["seeds"]
        )

        # SOE SF: seasons where team reached the SOE semifinal (incl. finalists)
        soe_sf = 0
        for h in history:
            reached = False
            for series in h["SOE Data"].get("sf") or []:
                if team in series["matchup"].split(" vs "):
                    reached = True
                    break
            if reached:
                soe_sf += 1

        c = career.get(team, {})
        rows.append({
            "Team": team,
            "Base": round(BASE_RATINGS[team].Overall, 2),
            "Current": round(current_ratings[team].Overall, 2),
            "Career": c.get("rating", 0.0),
            "LG": wins[0],
            "Cup": wins[1],
            "SOE": wins[2],
            "SB": wins[3],
            "Total": total,
            "Playoffs": playoff_apps,
            "Avg LG": avg_lg,
            "Cup KO": cup_ko,
            "SOE SF": soe_sf,
            "S": c.get("avg_S", 0.0),
            "T": c.get("T_avg", 0.0),
            "R": c.get("R_avg", 0.0),
            "C": c.get("C_avg", 0.0),
            "P": c.get("P_avg", 0.0),
            "Longest Title Drought": _longest_title_drought(history, team),
            "Longest Playoff Streak": _longest_playoff_streak(history, team),
            "Playoff Win Rate": _playoff_win_rate(history, team),
            "Cup KO Win Rate": _cup_ko_win_rate(history, team),
            "Double+ Crowns": _double_plus_crowns(history, team),
        })

    df = pd.DataFrame(rows)[ANALYTICS_COLUMNS]
    df = df.sort_values("Career", ascending=False).reset_index(drop=True)
    return df


# ============================================================
# SAVE / LOAD (Option B) — JSON with tuple-key encoding
# ============================================================
def _encode_state_for_save():
    """Serialize the full career state to a JSON-safe dict."""
    ratings_map = st.session_state.get("GLOBAL_RATINGS", BASE_RATINGS)
    ratings_serial = {
        t: {
            "OFF": r.OFF, "DEF": r.DEF, "SPT": r.SPT, "Overall": r.Overall,
        }
        for t, r in ratings_map.items()
    }

    cycles = st.session_state.get("TEAM_CYCLES")
    if cycles is not None:
        cycles_serial = {t: dict(v) for t, v in cycles.items()}
    else:
        cycles_serial = None

    # All_Time_Stats has tuple keys in H2H -> encode as "A|B" strings
    ats = st.session_state.get("All_Time_Stats", {})
    h2h_serial = {}
    for (a, b), comps in ats.get("H2H", {}).items():
        h2h_serial[f"{a}|{b}"] = comps

    ats_serial = {
        "H2H": h2h_serial,
        "Titles": {t: dict(v) for t, v in ats.get("Titles", {}).items()},
        "Playoff_Apps": dict(ats.get("Playoff_Apps", {})),
    }

    payload = {
        "format_version": SAVE_FORMAT_VERSION,
        "history": st.session_state.get("history", []),
        "global_ratings": ratings_serial,
        "team_cycles": cycles_serial,
        "all_time_stats": ats_serial,
        "next_season": st.session_state.get("next_season", 1),
        "current_weather": st.session_state.get("CURRENT_WEATHER", "Random"),
        "live_state": st.session_state.get(LIVE_KEY),
    }
    return payload


def _decode_state_from_save(payload):
    """Restore full career state from a JSON dict. Returns (ok, error_msg)."""
    if not isinstance(payload, dict):
        return False, "Invalid save file: not a JSON object."
    if payload.get("format_version") != SAVE_FORMAT_VERSION:
        return False, f"Unsupported save format version: {payload.get('format_version')}"

    try:
        history = payload.get("history", [])
        st.session_state["history"] = history

        ratings_serial = payload.get("global_ratings", {})
        restored_ratings = {}
        for t, d in ratings_serial.items():
            restored_ratings[t] = Ratings(
                float(d["OFF"]), float(d["DEF"]), float(d["SPT"]), float(d["Overall"])
            )
        st.session_state["GLOBAL_RATINGS"] = restored_ratings if restored_ratings else clone_ratings_map(BASE_RATINGS)

        st.session_state["TEAM_CYCLES"] = payload.get("team_cycles")

        ats_serial = payload.get("all_time_stats", {})
        h2h = {}
        for key, comps in ats_serial.get("H2H", {}).items():
            a, b = key.split("|", 1)
            h2h[(a, b)] = comps
        st.session_state["All_Time_Stats"] = {
            "H2H": h2h,
            "Titles": ats_serial.get("Titles", {t: {"League": 0, "Cup": 0, "SOE": 0, "SB": 0} for t in TEAMS}),
            "Playoff_Apps": ats_serial.get("Playoff_Apps", {t: 0 for t in TEAMS}),
        }

        st.session_state["next_season"] = payload.get("next_season", 1)
        st.session_state["CURRENT_WEATHER"] = payload.get("current_weather", "Random")
        st.session_state[LIVE_KEY] = payload.get("live_state")
        st.session_state[_CAREER_CACHE_KEY] = None
    except Exception as e:
        return False, f"Failed to restore save: {e}"

    return True, ""


# ============================================================
# RESULTS DISPLAY HELPERS
# ============================================================
def show_games(games):
    if not games:
        st.info("No games completed yet.")
        return

    rows = []

    for g in games:
        rows.append({
            "Date": g.get("date", "TBD"),
            "Matchup": f"{g['away_team']} at {g['home_team']}",
            "Score": f"{g['away_score']} - {g['home_score']}",
            "Winner": g["winner"] or "Draw",
        })

    st.dataframe(
        pd.DataFrame(rows),
        hide_index=True,
        use_container_width=True,
    )


def show_series(series, cup_mode=False):
    if not series:
        st.info("No completed matchups yet.")
        return

    rows = []

    for x in series:
        if cup_mode:
            home_team = x["games"][0]["home_team"] if x["games"] else "?"
            away_team = x["games"][0]["away_team"] if x["games"] else "?"
            matchup_str = f"{away_team} at {home_team}"
        else:
            matchup_str = x["matchup"]

        rows.append({
            "Matchup": matchup_str,
            "Winner": x["winner"],
            "Series/Aggregate": x.get("series", x.get("aggregate", "")),
        })

    st.dataframe(
        pd.DataFrame(rows),
        hide_index=True,
        use_container_width=True,
    )


def show_group_tables(cup):
    for gi in range(8):
        st.markdown(f"**Group {chr(65 + gi)}**")

        if not cup["group_done"][gi]:
            st.dataframe(
                pd.DataFrame([
                    {
                        "Position": i + 1,
                        "Team": t,
                        "Points": 0,
                        "GD": 0,
                        "GF": 0,
                        "Status": "",
                    }
                    for i, t in enumerate(cup["groups"][gi])
                ]),
                hide_index=True,
                use_container_width=True,
            )
        else:
            ordered, pts, gd, gf = cup_group_table(cup, gi)

            st.dataframe(
                pd.DataFrame([
                    {
                        "Position": i + 1,
                        "Team": t,
                        "Points": pts[t],
                        "GD": gd[t],
                        "GF": gf[t],
                        "Status": (
                            "Group Champion" if i == 0 else
                            "Runner-up" if i == 1 else ""
                        ),
                    }
                    for i, t in enumerate(ordered)
                ]),
                hide_index=True,
                use_container_width=True,
            )


def get_h2h_string(team_a, team_b):
    if "All_Time_Stats" not in st.session_state:
        return "No H2H Data"
    h2h = st.session_state["All_Time_Stats"]["H2H"].get((team_a, team_b), {})
    if not h2h:
        return "First Meeting"

    parts = []
    for comp in ["League", "Playoffs", "Cup", "SOE"]:
        if comp in h2h and sum(h2h[comp]) > 0:
            w, l, d = h2h[comp]
            parts.append(f"{comp}: {w}-{l}")

    if not parts:
        return "First Meeting"
    return " | ".join(parts)


def get_playoff_path(team, p_data):
    path = []
    seeds = p_data["seeds"]
    my_seed = next((k for k, v in seeds.items() if v == team), "?")

    if my_seed == 1 or (p_data["format"] == "14-Team" and my_seed == 2):
        path.append(f"Bye (Seed {my_seed})")

    for stage, label in [("wc", "WC"), ("div", "Div"), ("bc", "BC")]:
        if p_data[stage]:
            for g in p_data[stage]:
                if team in (g["home_team"], g["away_team"]):
                    opp = g["away_team"] if team == g["home_team"] else g["home_team"]
                    res = "W" if g["winner"] == team else "L"
                    path.append(f"{label}: {res} vs {opp} ({g['home_score']}-{g['away_score']})")

    return path


def show_matchup_previews(matchups, label="Upcoming Matchups", seeds=None, is_playoff=False, p_data=None, current_table=None):
    if not matchups:
        return
    if label:
        st.markdown(f"### {label}")

    for m in matchups:
        t1, t2 = m
        if seeds:
            s1 = next((k for k, v in seeds.items() if v == t1), "")
            s2 = next((k for k, v in seeds.items() if v == t2), "")
            if s1 and s2:
                home_team, away_team = (t1, t2) if s1 < s2 else (t2, t1)
                home_seed, away_seed = (s1, s2) if s1 < s2 else (s2, s1)
            else:
                home_team, away_team, home_seed, away_seed = t1, t2, "", ""
        else:
            home_team, away_team = t1, t2
            home_seed, away_seed = "", ""

        title = f"({away_seed}) {away_team} at ({home_seed}) {home_team}" if home_seed else f"{away_team} at {home_team}"

        with st.expander(f"🔍 {title}"):
            c1, c2 = st.columns(2)
            with c1:
                st.markdown(f"**{home_team}**")
                if current_table:
                    rec = current_table[home_team]
                    st.write(f"Record: {rec['w']}-{rec['l']}-{rec['d']}")
                st.write(f"All-Time H2H: {get_h2h_string(home_team, away_team)}")

                if is_playoff and p_data:
                    st.write("**Playoff Path:**")
                    path = get_playoff_path(home_team, p_data)
                    if path:
                        for px in path:
                            st.write(f"- {px}")
                    else:
                        st.write("- TBD")

            with c2:
                st.markdown(f"**{away_team}**")
                if current_table:
                    rec = current_table[away_team]
                    st.write(f"Record: {rec['w']}-{rec['l']}-{rec['d']}")
                st.write(f"All-Time H2H: {get_h2h_string(away_team, home_team)}")

                if is_playoff and p_data:
                    st.write("**Playoff Path:**")
                    path = get_playoff_path(away_team, p_data)
                    if path:
                        for px in path:
                            st.write(f"- {px}")
                    else:
                        st.write("- TBD")


# ============================================================
# STREAMLIT APPLICATION
# ============================================================
st.set_page_config(page_title="LCT Mode 10 Simulator", page_icon="🏈", layout="wide")
st.title("🏈 LCT Incremental Season Simulator")
st.caption("Option B + Option 1 — Pure Rating Evolution (bell-curve equilibrium, preserved team identities)")

if "CURRENT_WEATHER" not in st.session_state:
    st.session_state["CURRENT_WEATHER"] = "Random"

if "GLOBAL_RATINGS" not in st.session_state:
    st.session_state["GLOBAL_RATINGS"] = clone_ratings_map(BASE_RATINGS)

if "TEAM_CYCLES" not in st.session_state:
    st.session_state["TEAM_CYCLES"] = None

if "history" not in st.session_state:
    st.session_state["history"] = []

if "next_season" not in st.session_state:
    st.session_state["next_season"] = 1

if "All_Time_Stats" not in st.session_state:
    st.session_state["All_Time_Stats"] = {
        "H2H": {},
        "Titles": {t: {"League": 0, "Cup": 0, "SOE": 0, "SB": 0} for t in TEAMS},
        "Playoff_Apps": {t: 0 for t in TEAMS},
    }

# Career ratings computed once per rerun (shared by sidebar + analytics + export)
_CAREER_CACHE_KEY = "_career_cache"
_hist_len = len(st.session_state["history"])
_cache = st.session_state.get(_CAREER_CACHE_KEY)
if _cache is None or _cache.get("len") != _hist_len:
    _career_data = compute_career_ratings(st.session_state["history"])
    st.session_state[_CAREER_CACHE_KEY] = {"len": _hist_len, "data": _career_data}
else:
    _career_data = _cache["data"]

with st.sidebar:
    st.header("Simulation Settings")

    st.session_state["CURRENT_WEATHER"] = st.selectbox(
        "Weather",
        [
            "Random", "Clear", "Extreme Rain",
            "Heavy Snow", "Heavy Winds", "Extreme Cold",
        ],
        index=["Random", "Clear", "Extreme Rain", "Heavy Snow", "Heavy Winds", "Extreme Cold"].index(
            st.session_state["CURRENT_WEATHER"]
        ),
    )

    seed_input = st.text_input("Master seed (blank = automatic)", value="")

    st.divider()
    sim_count = st.number_input("Seasons to Simulate at once", min_value=1, max_value=1000, value=1, step=1)

    st.divider()

    # ---------------- Save / Load (Option B) ----------------
    st.subheader("💾 Save / Load Career")

    save_payload = _encode_state_for_save()
    save_json = json.dumps(save_payload, separators=(",", ":"))
    st.download_button(
        label="⬇️ Download Save",
        data=save_json.encode("utf-8"),
        file_name=f"lct_save_S{save_payload.get('next_season', 1)}.json",
        mime="application/json",
        use_container_width=True,
        key="download_save_btn",
    )

    uploaded_save = st.file_uploader(
        "📂 Upload Save File",
        type=["json"],
        key="upload_save_file",
        label_visibility="collapsed",
    )
    if uploaded_save is not None:
        if st.button("Load Save", key="load_save_btn", use_container_width=True):
            try:
                raw = uploaded_save.read().decode("utf-8")
                payload = json.loads(raw)
                ok, err = _decode_state_from_save(payload)
                if ok:
                    st.success("Save loaded! Reloading...")
                    st.rerun()
                else:
                    st.error(err)
            except Exception as e:
                st.error(f"Could not read save file: {e}")

    st.divider()

    st.subheader("Team Ratings")

    ratings_list = []
    for t in TEAMS:
        base_val = BASE_RATINGS[t].Overall
        curr_val = st.session_state["GLOBAL_RATINGS"][t].Overall
        career_val = _career_data.get(t, {}).get("rating", 0.0) if _career_data else 0.0
        ratings_list.append({
            "Team": t,
            "Base": round(base_val, 2),
            "Current": round(curr_val, 2),
            "Career": round(career_val, 2),
        })

    df_ratings = pd.DataFrame(ratings_list).sort_values("Current", ascending=False)

    st.dataframe(
        df_ratings,
        hide_index=True,
        use_container_width=True,
    )

master_seed = None
if seed_input.strip():
    try:
        master_seed = int(seed_input.strip())
    except ValueError:
        st.sidebar.error("Seed must be an integer.")
        st.stop()

if MODE10_KEY not in st.session_state:
    st.session_state[MODE10_KEY] = None
if LIVE_KEY not in st.session_state:
    st.session_state[LIVE_KEY] = None

# ============================================================
# MAIN LOOP & BATCH SIMULATION
# ============================================================
tabs = st.tabs(["Recent Results", "Historical Archive", "Analytics Dashboard", "Download Data", "Live Competition"])

if st.sidebar.button(f"▶️ Simulate {sim_count} Seasons", type="primary", use_container_width=True):
    progress_bar = st.progress(0)
    status_text = st.empty()

    batch_weather = st.session_state["CURRENT_WEATHER"]
    if batch_weather == "Random":
        batch_weather = None

    if master_seed is not None:
        batch_seed = master_seed
    else:
        batch_seed = (
            st.session_state["history"][-1].get("Seed")
            if st.session_state["history"] else None
        )
        if batch_seed is None:
            batch_seed = random.randint(1, 999999)

    defending_champ = (
        st.session_state["history"][-1]["SB Champ"]
        if st.session_state["history"] else None
    )

    start_season = st.session_state["next_season"]

    for loop_idx in range(sim_count):
        season_num = start_season + loop_idx
        status_text.write(f"Simulating Season {season_num}...")

        s = m10_new_state(
            batch_seed,
            season_num=season_num,
            defending_champ=defending_champ,
            forced_weather=batch_weather,
            starting_ratings=st.session_state["GLOBAL_RATINGS"],
        )

        s = m10_step_league(s, 62)
        ranked, table = m10_league_table(s)
        s["league_champion"] = ranked[0]
        s["phase"] = "cup"

        s["cup"] = init_cup(s)
        for k in range(8):
            s = step_cup_group(s, k)
        s = finalize_cup_groups(s)
        s = step_cup_r16(s)
        s = step_cup_qf(s)
        s = step_cup_sf(s)
        s = step_cup_final(s)
        s["phase"] = "soe"

        s["soe"] = init_soe(s)
        s = step_soe(s, "r32")
        s = step_soe(s, "r16")
        s = step_soe(s, "qf")
        s = step_soe(s, "sf")
        s = step_soe_final(s)
        s["phase"] = "playoffs"

        s["playoffs"] = init_playoffs(s)
        s = step_playoffs_entire(s)
        s["phase"] = "done"

        new_ratings, deltas = evolve_ratings(s)
        st.session_state["GLOBAL_RATINGS"] = new_ratings

        hist_entry = {
            "Season": season_num,
            "Seed": batch_seed,
            "League Champ": s["league_champion"],
            "Cup Champ": s["cup"]["final"]["winner"],
            "SOE Champ": s["soe"]["final"]["winner"],
            "SB Champ": s["playoffs"]["sb"][0]["winner"],
            "Deltas": deltas,
            "Ranked": ranked,
            "Table": table,
            "Cup Final": s["cup"]["final"],
            "SOE Final": s["soe"]["final"],
            "SB Final": s["playoffs"]["sb"][0],
            "Cup Data": s["cup"],
            "SOE Data": s["soe"],
            "Playoff Data": s["playoffs"],
            "All Games": s["league_results"],
        }

        st.session_state["history"].append(hist_entry)
        update_all_time_stats(hist_entry)

        defending_champ = s["playoffs"]["sb"][0]["winner"]

        progress_bar.progress((loop_idx + 1) / sim_count)

    st.session_state["next_season"] = start_season + sim_count
    status_text.success(f"Simulated Seasons {start_season}–{start_season + sim_count - 1}!")
    st.rerun()

if st.sidebar.button("🔄 Reset Career (delete all)", use_container_width=True):
    st.session_state["history"] = []
    st.session_state["GLOBAL_RATINGS"] = clone_ratings_map(BASE_RATINGS)
    st.session_state["next_season"] = 1
    st.session_state[MODE10_KEY] = None
    st.session_state[LIVE_KEY] = None
    st.session_state["TEAM_CYCLES"] = None
    st.session_state[_CAREER_CACHE_KEY] = None
    st.session_state["All_Time_Stats"] = {
        "H2H": {},
        "Titles": {t: {"League": 0, "Cup": 0, "SOE": 0, "SB": 0} for t in TEAMS},
        "Playoff_Apps": {t: 0 for t in TEAMS},
    }
    st.rerun()

# ============================================================
# RENDER TABS
# ============================================================
with tabs[0]:
    if st.session_state["history"]:
        last = st.session_state["history"][-1]
        st.header(f"Season {last['Season']} Results")
        c1, c2 = st.columns(2)
        with c1:
            st.success(f"🏆 Super Bowl: **{last['SB Champ']}**")
            st.info(f"🥇 League: **{last['League Champ']}**")
        with c2:
            st.info(f"🥈 Cup: **{last['Cup Champ']}**")
            st.info(f"🥉 SOE: **{last['SOE Champ']}**")
        df_f = [{"Rank": i + 1, "Team": t, "Pts": last["Table"][t]["pts"], "Rating Change": round(last["Deltas"][t], 2)} for i, t in enumerate(last["Ranked"])]
        st.dataframe(pd.DataFrame(df_f), hide_index=True, use_container_width=True)
    else:
        st.info("No seasons simulated yet.")

with tabs[1]:
    if st.session_state["history"]:
        st.header("📚 Historical Archive")
        archive_view = st.radio("View Mode", ["Season by Season", "Team Profile"], horizontal=True)

        if archive_view == "Season by Season":
            format_filter = st.radio("Filter by Playoff Format", ["All", "14-Team", "13-Team"], horizontal=True)

            filtered_history = st.session_state["history"]
            if format_filter == "14-Team":
                filtered_history = [h for h in filtered_history if h["Playoff Data"]["format"] == "14-Team"]
            elif format_filter == "13-Team":
                filtered_history = [h for h in filtered_history if h["Playoff Data"]["format"] == "13-Team"]

            if not filtered_history:
                st.warning("No seasons found matching this filter.")
            else:
                sel_season = st.selectbox("Select Season", sorted([h["Season"] for h in filtered_history], reverse=True))
                h = next(x for x in filtered_history if x["Season"] == sel_season)

                t1, t2, t3, t4 = st.tabs(["League Standings", "Cup Bracket", "SOE Bracket", "Playoffs"])
                with t1:
                    st.dataframe(pd.DataFrame([{"Rank": i + 1, "Team": t, "Pts": h["Table"][t]["pts"]} for i, t in enumerate(h["Ranked"])]), hide_index=True, use_container_width=True)

                    with st.expander("📜 View League Game Log (All Simulated Games)"):
                        if "All Games" in h and h["All Games"]:
                            logs = []
                            for r in h["All Games"]:
                                logs.append({
                                    "Date": r.get("date", "TBD"),
                                    "Matchup": f"{r['away_team']} at {r['home_team']}",
                                    "Score": f"{r['away_score']} - {r['home_score']}",
                                    "Winner": r["winner"] or "Draw",
                                })
                            df_logs = pd.DataFrame(logs)
                            df_logs["temp_date"] = pd.to_datetime("2026 " + df_logs["Date"], format="%Y %b %d")
                            df_logs = df_logs.sort_values("temp_date").drop(columns=["temp_date"])
                            st.dataframe(df_logs, hide_index=True, use_container_width=True)
                        else:
                            st.info("No games simulated yet.")

                with t2:
                    show_group_tables(h["Cup Data"])
                    st.markdown("**Knockout Stage**")
                    for r in ["r16", "qf", "sf"]:
                        if h["Cup Data"][r]:
                            st.write(f"{r.upper()}")
                            show_series(h["Cup Data"][r], cup_mode=True)
                    st.write(f"Cup Final: **{h['Cup Final']['winner']}**")
                    show_games([h["Cup Final"]])
                with t3:
                    for r in ["r32", "r16", "qf", "sf"]:
                        st.markdown(f"**{r.upper()}**")
                        show_series(h["SOE Data"][r])
                    st.write(f"SOE Final: **{h['SOE Final']['winner']}**")
                    show_games([h["SOE Final"]])
                with t4:
                    st.markdown("**Playoff Seeds & Qualification**")
                    seed_rows = [{"Seed": k, "Team": v, "Qualification": h["Playoff Data"]["qual_reasons"][v]} for k, v in sorted(h["Playoff Data"]["seeds"].items())]
                    st.dataframe(pd.DataFrame(seed_rows), hide_index=True, use_container_width=True)

                    playoff_stages = [
                        ("Wild Card", "wc"),
                        ("Divisional", "div"),
                        ("Bracket Championship", "bc"),
                        ("Super Bowl", "sb"),
                    ]
                    for label, key in playoff_stages:
                        st.markdown(f"**{label}**")
                        data = h["Playoff Data"][key]
                        if key == "sb":
                            show_games(data) if data else st.info("Not played.")
                        else:
                            show_games(data)
        else:
            sel_team = st.selectbox("Select Team", sorted(TEAMS))
            profile_data = []

            # Precompute running career ratings via prefix slices (O(N^2), fine for typical use)
            career_by_prefix = {}
            for i in range(len(st.session_state["history"])):
                prefix_career = compute_career_ratings(st.session_state["history"][:i + 1])
                career_by_prefix[i] = prefix_career.get(sel_team, {}).get("rating", 0.0)

            running_current = BASE_RATINGS[sel_team].Overall

            for i, h in enumerate(st.session_state["history"]):
                rank = h["Ranked"].index(sel_team) + 1
                running_current = round(running_current + h["Deltas"][sel_team], 2)
                career_val = career_by_prefix.get(i, 0.0)
                cups = [c for c, t in [("League", h["League Champ"]), ("Cup", h["Cup Champ"]), ("SOE", h["SOE Champ"]), ("SB", h["SB Champ"])] if t == sel_team]

                made_playoffs = "No"
                if sel_team in h["Playoff Data"]["qual_reasons"]:
                    made_playoffs = h["Playoff Data"]["qual_reasons"][sel_team]
                elif sel_team == h["League Champ"]:
                    made_playoffs = "League Champion"
                elif sel_team == h["Cup Champ"]:
                    made_playoffs = "Cup Champion"
                elif sel_team == h["SOE Champ"]:
                    made_playoffs = "SOE Champion"

                profile_data.append({
                    "Season": h["Season"],
                    "Career Rating": round(career_val, 2),
                    "Current Rating": running_current,
                    "Championships": ", ".join(cups) if cups else "-",
                    "Playoff Qualification": made_playoffs,
                })
            st.dataframe(pd.DataFrame(profile_data), hide_index=True, use_container_width=True)
    else:
        st.info("No seasons simulated yet.")

with tabs[2]:
    if st.session_state["history"]:
        st.header("📊 Analytics Dashboard")

        df_analytics = build_analytics_df(
            st.session_state["history"],
            st.session_state["GLOBAL_RATINGS"],
            career=_career_data,
        )
        st.dataframe(df_analytics, hide_index=True, use_container_width=True)

        st.caption(
            "Career Rating is computed from the full season history at display time. "
            "It uses the per-season S_t formula (trophies + deep runs + consistency − drought penalties), "
            "averaged across all seasons and z-score normalized to mean 50 / stdev 12, clamped 0–100. "
            "Avg LG = average league finishing position. Cup KO = seasons qualified for Cup R16. "
            "SOE SF = seasons reached SOE semifinal. "
            "Longest Title Drought = longest gap between any two titles. "
            "Longest Playoff Streak = longest run of playoff qualifications. "
            "Playoff Win Rate = playoff wins / playoff games. "
            "Cup KO Win Rate = Cup KO series wins / series played. "
            "Double+ Crowns = seasons with 2+ trophies."
        )

        # League distribution stats (ratings)
        vals = [st.session_state["GLOBAL_RATINGS"][t].Overall for t in TEAMS]
        import statistics
        st.markdown("### League Rating Distribution")
        st.write({
            "Mean": round(statistics.mean(vals), 2),
            "Stdev": round(statistics.stdev(vals), 2),
            "Min": round(min(vals), 2),
            "Max": round(max(vals), 2),
        })
        st.caption("Target: mean 82.0, stdev 12.0 (10–14 spread). Ceiling 99.99.")
    else:
        st.info("No seasons simulated yet.")

with tabs[3]:
    st.header("📥 Download Data")
    if st.session_state["history"]:
        if st.button("Generate CSV ZIP File"):
            df_sum = pd.DataFrame([{"Season": h["Season"], "League": h["League Champ"], "Cup": h["Cup Champ"], "SOE": h["SOE Champ"], "SB": h["SB Champ"]} for h in st.session_state["history"]])
            df_std = pd.DataFrame([{"Season": h["Season"], "Rank": i + 1, "Team": t, "Pts": h["Table"][t]["pts"], "Change": h["Deltas"][t]} for h in st.session_state["history"] for i, t in enumerate(h["Ranked"])])
            df_gm = pd.DataFrame([{"Season": h["Season"], "Phase": p, "Away": h[p]["away_team"], "AwayScore": h[p]["away_score"], "Home": h[p]["home_team"], "HomeScore": h[p]["home_score"], "Winner": h[p]["winner"]} for h in st.session_state["history"] for p in ["Cup Final", "SOE Final", "SB Final"]])

            df_ratings_export = build_analytics_df(
                st.session_state["history"],
                st.session_state["GLOBAL_RATINGS"],
                career=_career_data,
            )

            zip_buffer = io.BytesIO()
            with zipfile.ZipFile(zip_buffer, "a", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("Summary.csv", df_sum.to_csv(index=False))
                zf.writestr("Standings.csv", df_std.to_csv(index=False))
                zf.writestr("Finals.csv", df_gm.to_csv(index=False))
                zf.writestr("Ratings.csv", df_ratings_export.to_csv(index=False))
            st.download_button(label="⬇️ Download ZIP", data=zip_buffer.getvalue(), file_name="lct_history.zip", mime="application/zip")
    else:
        st.info("No data to download.")

# ============================================================
# TAB 5: LIVE COMPETITION
# ============================================================
with tabs[4]:
    st.header("🎮 Live Competition")

    live = st.session_state.get(LIVE_KEY)

    if live is None:
        st.info("No season in progress. Start one to take manual control of the simulation.")

        if st.button("▶️ Start New Live Season", type="primary"):
            batch_weather = st.session_state["CURRENT_WEATHER"]
            if batch_weather == "Random":
                batch_weather = None

            if master_seed is not None:
                live_seed = master_seed
            else:
                live_seed = (
                    st.session_state["history"][-1].get("Seed")
                    if st.session_state["history"] else random.randint(1, 999999)
                )

            defending = (
                st.session_state["history"][-1]["SB Champ"]
                if st.session_state["history"] else None
            )

            season_num = st.session_state["next_season"]

            st.session_state[LIVE_KEY] = m10_new_state(
                live_seed,
                season_num=season_num,
                defending_champ=defending,
                forced_weather=batch_weather,
                starting_ratings=st.session_state["GLOBAL_RATINGS"],
            )
            st.rerun()

        st.stop()

    s = live
    st.subheader(f"Season {s['season']} — Live Control")
    st.caption(f"Master Seed: `{s['run_seed']}` | Weather: `{s['weather'] or 'Random'}`")

    with st.container():
        st.markdown("### 🏈 League Phase")

        if s["phase"] == "league":
            if s["league_next_round"] > 62:
                s["phase"] = "cup"
            else:
                rounds_remaining = 62 - s["league_next_round"] + 1
                col1, col2, col3 = st.columns([2, 1, 1])
                with col1:
                    st.write(f"Next Round: **{s['league_next_round']}** / 62")
                    rounds_to_sim = st.number_input(
                        "Rounds to simulate",
                        min_value=1, max_value=rounds_remaining,
                        value=min(5, rounds_remaining),
                        key="live_league_rounds",
                    )
                with col2:
                    st.write(" ")
                    st.write(" ")
                    if st.button("Sim Rounds", key="live_sim_league"):
                        target = s["league_next_round"] + rounds_to_sim - 1
                        target = min(target, 62)
                        s = m10_step_league(s, target)
                        if s["league_next_round"] > 62:
                            s["phase"] = "cup"
                            ranked, _ = m10_league_table(s)
                            s["league_champion"] = ranked[0]
                        st.session_state[LIVE_KEY] = s
                        st.rerun()
                with col3:
                    st.write(" ")
                    st.write(" ")
                    if st.button("Sim Rest", key="live_sim_league_rest"):
                        s = m10_step_league(s, 62)
                        s["phase"] = "cup"
                        ranked, _ = m10_league_table(s)
                        s["league_champion"] = ranked[0]
                        st.session_state[LIVE_KEY] = s
                        st.rerun()

        if s["league_next_round"] > 1:
            ranked, table = m10_league_table(s)

            last10 = {t: [] for t in TEAMS}
            for r in s["league_results"]:
                if r["competition"] == "league":
                    h, a = r["home_team"], r["away_team"]
                    hs, ass = r["home_score"], r["away_score"]
                    if hs > ass:
                        last10[h].append("W")
                        last10[a].append("L")
                    elif ass > hs:
                        last10[h].append("L")
                        last10[a].append("W")
                    else:
                        last10[h].append("D")
                        last10[a].append("D")

            l10_str = {}
            for t in TEAMS:
                recent = last10[t][-10:]
                w = recent.count("W")
                l = recent.count("L")
                d = recent.count("D")
                l10_str[t] = f"{w}-{l}-{d}"

            st.dataframe(
                pd.DataFrame([
                    {"Rank": i + 1, "Team": t, "Pts": table[t]["pts"], "GD": table[t]["gd"], "W": table[t]["w"], "D": table[t]["d"], "L": table[t]["l"], "Last 10": l10_str[t]}
                    for i, t in enumerate(ranked)
                ]),
                hide_index=True, use_container_width=True,
            )

            with st.expander("📜 View League Game Log (All Simulated Games)"):
                if s["league_results"]:
                    logs = []
                    for r in s["league_results"]:
                        logs.append({
                            "Date": r.get("date", "TBD"),
                            "Matchup": f"{r['away_team']} at {r['home_team']}",
                            "Score": f"{r['away_score']} - {r['home_score']}",
                            "Winner": r["winner"] or "Draw",
                        })
                    df_logs = pd.DataFrame(logs)
                    df_logs["temp_date"] = pd.to_datetime("2026 " + df_logs["Date"], format="%Y %b %d")
                    df_logs = df_logs.sort_values("temp_date").drop(columns=["temp_date"])
                    st.dataframe(df_logs, hide_index=True, use_container_width=True)
                else:
                    st.info("No games simulated yet.")
        else:
            st.info("League has not started yet.")

    with st.container():
        st.markdown("### 🏆 Cup")

        if s["phase"] in ("league",):
            st.info("🔒 Finish league phase to unlock.")
        elif s["cup"] is None:
            if st.button("Initialize Cup", key="live_init_cup"):
                s["cup"] = init_cup(s)
                st.session_state[LIVE_KEY] = s
                st.rerun()
        else:
            cup = s["cup"]

            cup_tab1, cup_tab2 = st.tabs(["Group Stage", "Knockout Stage"])

            with cup_tab1:
                if not all(cup["group_done"]):
                    st.write("Simulate groups individually or all at once.")
                    cols = st.columns(8)
                    for gi in range(8):
                        with cols[gi]:
                            if cup["group_done"][gi]:
                                st.success(f"Grp {chr(65 + gi)}")
                            else:
                                if st.button(f"Sim {chr(65 + gi)}", key=f"sim_grp_{gi}"):
                                    s = step_cup_group(s, gi)
                                    if all(s["cup"]["group_done"]):
                                        s = finalize_cup_groups(s)
                                    st.session_state[LIVE_KEY] = s
                                    st.rerun()

                    st.write(" ")
                    if st.button("Sim All Groups", key="sim_all_groups"):
                        for gi in range(8):
                            if not s["cup"]["group_done"][gi]:
                                s = step_cup_group(s, gi)
                        s = finalize_cup_groups(s)
                        st.session_state[LIVE_KEY] = s
                        st.rerun()

                cup = s["cup"]
                show_group_tables(cup)

            with cup_tab2:
                cup = s["cup"]

                if cup["r16"] is None and cup["seeds"] is None:
                    st.info("Finish group stage first.")
                else:
                    if cup["final"] is None:
                        if st.button("⏩ Sim Rest of Cup", key="sim_rest_cup"):
                            if cup["r16"] is None:
                                s = step_cup_r16(s)
                            if cup["qf"] is None:
                                s = step_cup_qf(s)
                            if cup["sf"] is None:
                                s = step_cup_sf(s)
                            if cup["final"] is None:
                                s = step_cup_final(s)
                            s["phase"] = "soe"
                            st.session_state[LIVE_KEY] = s
                            st.rerun()

                    if cup["r16"] is None:
                        if cup["seeds"]:
                            st.markdown("### Round of 16 Matchups")
                            for i, (hi, lo) in enumerate(cup["r16_matchups"]):
                                st.write(f"**{hi}** vs **{lo}**")
                                c1, c2 = st.columns([1, 1])
                                with c1:
                                    mode = st.radio("Action", ["Sim", "Manual"], key=f"cup_r16_mode_{i}", horizontal=True, label_visibility="collapsed")
                                with c2:
                                    if mode == "Manual":
                                        win = st.selectbox("Winner", [hi, lo], key=f"cup_r16_win_{i}", label_visibility="collapsed")
                                        s["cup_overrides"][("r16", i)] = win

                            if st.button("Sim R16", key="sim_r16"):
                                s = step_cup_r16(s)
                                st.session_state[LIVE_KEY] = s
                                st.rerun()
                    else:
                        st.markdown("**R16 Results**")
                        show_series(cup["r16"], cup_mode=True)

                        if cup["qf"] is None:
                            st.markdown("### Quarterfinal Matchups")
                            for i, (hi, lo) in enumerate(cup["qf_matchups"]):
                                st.write(f"**{hi}** vs **{lo}**")
                                c1, c2 = st.columns([1, 1])
                                with c1:
                                    mode = st.radio("Action", ["Sim", "Manual"], key=f"cup_qf_mode_{i}", horizontal=True, label_visibility="collapsed")
                                with c2:
                                    if mode == "Manual":
                                        win = st.selectbox("Winner", [hi, lo], key=f"cup_qf_win_{i}", label_visibility="collapsed")
                                        s["cup_overrides"][("qf", i)] = win

                            if st.button("Sim QF", key="sim_qf"):
                                s = step_cup_qf(s)
                                st.session_state[LIVE_KEY] = s
                                st.rerun()
                        else:
                            st.markdown("**QF Results**")
                            show_series(cup["qf"], cup_mode=True)

                            if cup["sf"] is None:
                                st.markdown("### Semifinal Matchups")
                                for i, (hi, lo) in enumerate(cup["sf_matchups"]):
                                    st.write(f"**{hi}** vs **{lo}**")
                                    c1, c2 = st.columns([1, 1])
                                    with c1:
                                        mode = st.radio("Action", ["Sim", "Manual"], key=f"cup_sf_mode_{i}", horizontal=True, label_visibility="collapsed")
                                    with c2:
                                        if mode == "Manual":
                                            win = st.selectbox("Winner", [hi, lo], key=f"cup_sf_win_{i}", label_visibility="collapsed")
                                            s["cup_overrides"][("sf", i)] = win

                                if st.button("Sim SF", key="sim_sf"):
                                    s = step_cup_sf(s)
                                    st.session_state[LIVE_KEY] = s
                                    st.rerun()
                            else:
                                st.markdown("**SF Results**")
                                show_series(cup["sf"], cup_mode=True)

                                if cup["final"] is None:
                                    hi = cup["sf"][0]["winner"]
                                    lo = cup["sf"][1]["winner"]
                                    st.markdown("### Cup Final")
                                    st.write(f"**{hi}** vs **{lo}**")

                                    c1, c2 = st.columns([1, 1])
                                    with c1:
                                        mode = st.radio("Action", ["Sim", "Manual"], key="cup_final_mode", horizontal=True, label_visibility="collapsed")
                                    with c2:
                                        if mode == "Manual":
                                            win = st.selectbox("Winner", [hi, lo], key="cup_final_win", label_visibility="collapsed")
                                            s["cup_overrides"][("final", 0)] = win

                                    if st.button("Sim Cup Final", key="sim_cup_final"):
                                        s = step_cup_final(s)
                                        s["phase"] = "soe"
                                        st.session_state[LIVE_KEY] = s
                                        st.rerun()
                                else:
                                    st.success(f"🏆 Cup Champion: **{cup['final']['winner']}**")
                                    show_games([cup["final"]])

    with st.container():
        st.markdown("### 🥈 SOE")

        if s["phase"] in ("league", "cup"):
            st.info("🔒 Finish Cup to unlock.")
        elif s["soe"] is None:
            if st.button("Initialize SOE", key="live_init_soe"):
                s["soe"] = init_soe(s)
                st.session_state[LIVE_KEY] = s
                st.rerun()
        else:
            soe = s["soe"]

            if soe["final"] is None:
                if st.button("⏩ Sim Rest of SOE", key="sim_rest_soe"):
                    for stg in ["r32", "r16", "qf", "sf"]:
                        if s["soe"][stg] is None:
                            s = step_soe(s, stg)
                    if s["soe"]["final"] is None:
                        s = step_soe_final(s)
                    s["phase"] = "playoffs"
                    st.session_state[LIVE_KEY] = s
                    st.rerun()

            for stage in ["r32", "r16", "qf", "sf"]:
                if soe[stage] is None:
                    st.markdown(f"### {stage.upper()} Matchups")
                    for i, (hi, lo) in enumerate(soe[f"{stage}_matchups"]):
                        st.write(f"**{hi}** vs **{lo}**")
                        c1, c2 = st.columns([1, 1])
                        with c1:
                            mode = st.radio("Action", ["Sim", "Manual"], key=f"soe_{stage}_mode_{i}", horizontal=True, label_visibility="collapsed")
                        with c2:
                            if mode == "Manual":
                                win = st.selectbox("Winner", [hi, lo], key=f"soe_{stage}_win_{i}", label_visibility="collapsed")
                                s["soe_overrides"][(stage, i)] = win

                    if st.button(f"Sim {stage.upper()}", key=f"sim_soe_{stage}"):
                        s = step_soe(s, stage)
                        st.session_state[LIVE_KEY] = s
                        st.rerun()
                    break
                else:
                    st.markdown(f"**{stage.upper()} Results**")
                    show_series(soe[stage])

            if all(soe[x] is not None for x in ["r32", "r16", "qf", "sf"]):
                if soe["final"] is None:
                    w = [x["winner"] for x in soe["sf"]]
                    st.markdown("### SOE Final")
                    st.write(f"**{w[0]}** vs **{w[1]}**")

                    c1, c2 = st.columns([1, 1])
                    with c1:
                        mode = st.radio("Action", ["Sim", "Manual"], key="soe_final_mode", horizontal=True, label_visibility="collapsed")
                    with c2:
                        if mode == "Manual":
                            win = st.selectbox("Winner", [w[0], w[1]], key="soe_final_win", label_visibility="collapsed")
                            s["soe_overrides"][("final", 0)] = win

                    if st.button("Sim SOE Final", key="sim_soe_final"):
                        s = step_soe_final(s)
                        s["phase"] = "playoffs"
                        st.session_state[LIVE_KEY] = s
                        st.rerun()
                else:
                    st.success(f"🥈 SOE Champion: **{soe['final']['winner']}**")
                    show_games([soe["final"]])

    with st.container():
        st.markdown("### 🏆 Playoffs")

        if s["phase"] in ("league", "cup", "soe"):
            st.info("🔒 Finish SOE to unlock.")
        elif s["playoffs"] is None:
            if st.button("Initialize Playoffs", key="live_init_playoffs"):
                s["playoffs"] = init_playoffs(s)
                st.session_state[LIVE_KEY] = s
                st.rerun()
        else:
            p = s["playoffs"]
            _, table = m10_league_table(s)

            st.markdown("**Playoff Seeds**")
            seed_rows = [{"Seed": k, "Team": v, "Qualification": p["qual_reasons"][v]} for k, v in sorted(p["seeds"].items())]
            st.dataframe(pd.DataFrame(seed_rows), hide_index=True, use_container_width=True)

            if p["stage"] != "done":
                col1, col2 = st.columns(2)
                with col1:
                    if st.button("⏩ Sim Rest of Round", key="sim_rest_round"):
                        s = step_playoffs_rest_of_round(s)
                        st.session_state[LIVE_KEY] = s
                        st.rerun()
                with col2:
                    if st.button("⏩⏩ Sim Rest of Playoffs", key="sim_rest_playoffs"):
                        s = step_playoffs_entire(s)
                        st.session_state[LIVE_KEY] = s
                        st.rerun()

                stage = p["stage"]
                if stage == "wc":
                    matchups = p["wc_matchups"]
                    comp = "Wild Card"
                elif stage == "div":
                    matchups = p["div_matchups"]
                    comp = "Divisional"
                elif stage == "bc":
                    matchups = p["bc_matchups"]
                    comp = "Bracket Championship"
                elif stage == "sb":
                    matchups = p["sb_matchups"]
                    comp = "Super Bowl"

                st.markdown(f"### {comp} Matchups")

                show_matchup_previews(matchups, label="", seeds=p["seeds"], is_playoff=True, p_data=p, current_table=table)

                for i, (hi, lo) in enumerate(matchups):
                    is_current = (i == p["current_idx"])
                    label_prefix = "▶️ " if is_current else ("✅ " if i < p["current_idx"] else "")

                    st.write(f"{label_prefix}**({p['seeds'].get(hi, '?')}) {hi}** vs **({p['seeds'].get(lo, '?')}) {lo}**")

                    if is_current:
                        c1, c2 = st.columns([1, 1])
                        with c1:
                            mode = st.radio("Action", ["Sim", "Manual"], key=f"playoff_{stage}_mode_{i}", horizontal=True, label_visibility="collapsed")
                        with c2:
                            if mode == "Manual":
                                win = st.selectbox("Winner", [hi, lo], key=f"playoff_{stage}_win_{i}", label_visibility="collapsed")
                                s["playoff_overrides"][(stage, i)] = win
                            else:
                                if (stage, i) in s["playoff_overrides"]:
                                    del s["playoff_overrides"][(stage, i)]
                    else:
                        st.write("")

                if p["current_idx"] < len(matchups):
                    if st.button(f"Sim Next {comp} Game", key=f"sim_next_{stage}"):
                        mode_key = f"playoff_{stage}_mode_{p['current_idx']}"
                        win_key = f"playoff_{stage}_win_{p['current_idx']}"

                        f_win = None
                        if st.session_state.get(mode_key) == "Manual":
                            f_win = st.session_state.get(win_key)

                        s = sim_one_playoff_game(s, forced_winner=f_win)
                        st.session_state[LIVE_KEY] = s
                        st.rerun()

            st.markdown("---")
            for stg, label in [("wc", "Wild Card"), ("div", "Divisional"), ("bc", "Bracket Championship"), ("sb", "Super Bowl")]:
                if p[stg]:
                    st.markdown(f"**{label} Results**")
                    show_games(p[stg])

            if p["stage"] == "done":
                st.success(f"🏆 Super Bowl Champion: **{p['sb'][0]['winner']}**")
                if st.button("✅ Finalize Season & Apply Rating Changes", type="primary"):
                    new_ratings, deltas = evolve_ratings(s)
                    st.session_state["GLOBAL_RATINGS"] = new_ratings

                    hist_entry = {
                        "Season": s["season"],
                        "Seed": s["run_seed"],
                        "League Champ": s["league_champion"],
                        "Cup Champ": s["cup"]["final"]["winner"],
                        "SOE Champ": s["soe"]["final"]["winner"],
                        "SB Champ": s["playoffs"]["sb"][0]["winner"],
                        "Deltas": deltas,
                        "Ranked": m10_league_table(s)[0],
                        "Table": m10_league_table(s)[1],
                        "Cup Final": s["cup"]["final"],
                        "SOE Final": s["soe"]["final"],
                        "SB Final": s["playoffs"]["sb"][0],
                        "Cup Data": s["cup"],
                        "SOE Data": s["soe"],
                        "Playoff Data": s["playoffs"],
                        "All Games": s["league_results"],
                    }
                    st.session_state["history"].append(hist_entry)
                    update_all_time_stats(hist_entry)

                    st.session_state["next_season"] += 1
                    st.session_state[LIVE_KEY] = None
                    st.rerun()
