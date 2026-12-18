import hashlib
import json
import os
from dataclasses import dataclass, is_dataclass, asdict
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

# ---- Evolution tuning knobs (Capped Era Target + Earned Dynasty Momentum) ----
CYCLE_CFG = {
    "target_mean": 82.0,
    "target_stdev": 10.0,
    "target_floor": 52.0,
    "target_ceiling": 91.0,
    "drift_rate": 0.14,
    "era_shift_chance": 0.14,

    "form_decay": 0.20,
    "form_cap": 20.0,
    "hard_floor": 40.0,
    "hard_ceiling": 99.99,

    "results_pull_rate": 0.08,
    "results_window": 5,
    "results_map_mean": 82.0,
    "results_map_slope": 55.0,
    "results_map_lo": 65.0,
    "results_map_hi": 105.0,
}

# ---- Career Rating tuning knobs ----
CAREER_CFG = {
    "sb_trophy": 100,
    "league_trophy": 45,
    "cup_trophy": 35,
    "soe_trophy": 25,

    "repeat_step": 0.25,
    "repeat_cap": 2.0,

    "multi_trophy_bonus": 30,
    "defending_opener_bonus": 0,

    "playoff_qualify_pts": 8,
    "playoff_win_pts": 10,
    "cup_qf": 4, "cup_sf": 6, "cup_final": 10,
    "soe_qf": 3, "soe_sf": 5, "soe_final": 8,

    "league_eff_max": 30,
    "appear_streak_threshold": 3,
    "appear_streak_rate": 1.5,
    "appear_streak_cap": 15,

    "appear_drought_threshold": 6,
    "appear_drought_rate": 1.0,
    "appear_drought_cap": 8,
    "win_drought_threshold": 7,
    "win_drought_rate": 0.75,
    "win_drought_cap": 6,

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
# LCT CALENDAR UTILITIES
# ============================================================
LCT_MONTH_LENGTHS = {
    1: 29, 2: 29,
    3: 32, 4: 32, 5: 32, 6: 32, 7: 32, 8: 32,
    9: 32, 10: 32, 11: 32, 12: 32,
}

LCT_MONTH_NAMES = [
    "", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
]

LCT_MONTH_START_DOY = {}
_cum = 0
for _m in range(1, 13):
    LCT_MONTH_START_DOY[_m] = _cum
    _cum += LCT_MONTH_LENGTHS[_m]
LCT_YEAR_DAYS = _cum


def lct_doy(month, day):
    return LCT_MONTH_START_DOY[month] + (day - 1)


def lct_format(doy):
    doy = max(0, min(LCT_YEAR_DAYS - 1, doy))
    for m in range(1, 13):
        start = LCT_MONTH_START_DOY[m]
        length = LCT_MONTH_LENGTHS[m]
        if start <= doy < start + length:
            day = (doy - start) + 1
            return f"{LCT_MONTH_NAMES[m]} {day:02d}"
    return "Dec 32"


def lct_sort_key(date_str):
    if not date_str or date_str == "TBD":
        return 9999
    parts = date_str.split()
    if len(parts) != 2:
        return 9999
    mon_name, day_str = parts[0], parts[1]
    try:
        day = int(day_str)
    except ValueError:
        return 9999
    for m in range(1, 13):
        if LCT_MONTH_NAMES[m] == mon_name:
            return lct_doy(m, max(1, min(LCT_MONTH_LENGTHS[m], day)))
    return 9999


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


def sim_game(
    home, away, venue, must_win, subs, comp, rnd, game_date, ratings, season,
    forced_weather=None, forced_winner=None, home_boost=0.0, away_boost=0.0
):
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

    hBoost = (2 if venue == "home" else 0) + home_boost
    aBoost = away_boost

    hAdj = hP + hBoost
    aAdj = aP + aBoost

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


def _split_games_across_days(games, start_doy, end_doy, rng):
    n_days = end_doy - start_doy + 1
    n_games = len(games)
    if n_days <= 0:
        for g in games:
            g["date"] = lct_format(start_doy)
        return start_doy

    if n_games <= n_days:
        chosen_days = []
        for i in range(n_games):
            offset = int((i + 0.5) * n_days / n_games)
            chosen_days.append(min(n_days - 1, offset))
        seen = set()
        final_days = []
        for d in chosen_days:
            if d not in seen:
                seen.add(d)
                final_days.append(d)
            else:
                for cand in range(n_days):
                    if cand not in seen:
                        seen.add(cand)
                        final_days.append(cand)
                        break
        for g, d_off in zip(games, final_days):
            g["date"] = lct_format(start_doy + d_off)
        return start_doy + max(final_days) if final_days else start_doy

    base = n_games // n_days
    rem = n_games % n_days
    counts = [base + (1 if i < rem else 0) for i in range(n_days)]

    idx = 0
    last_used = start_doy
    for d_off, c in enumerate(counts):
        day_doy = start_doy + d_off
        if c > 0:
            last_used = day_doy
        for _ in range(c):
            if idx < n_games:
                games[idx]["date"] = lct_format(day_doy)
                idx += 1
    return last_used


def assign_league_dates(schedule, season_num):
    r1 = [g for g in schedule if g["round"] == 1]
    r2_to_30 = [g for g in schedule if 2 <= g["round"] <= 30]
    r31_32 = [g for g in schedule if 31 <= g["round"] <= 32]
    r33_to_61 = [g for g in schedule if 33 <= g["round"] <= 61]
    r62 = [g for g in schedule if g["round"] == 62]

    if season_num == 1:
        opener = random.choice(r1)
    else:
        last_champ = getattr(assign_league_dates, "last_champ", None)
        opener = next(
            (g for g in r1 if g["home"] == last_champ),
            random.choice(r1),
        )

    opener["date"] = MARQUEE_OPENER_DATE
    rem_r1 = [g for g in r1 if g is not opener]

    win1_start = lct_doy(3, 4)
    win1_end = lct_doy(5, 22)
    total_days_1 = win1_end - win1_start + 1
    total_games_1 = len(rem_r1) + len(r2_to_30)

    rounds_w1 = []
    if rem_r1:
        rounds_w1.append(("R1", rem_r1))
    for r_num in range(2, 31):
        games_r = [g for g in r2_to_30 if g["round"] == r_num]
        if games_r:
            rounds_w1.append((f"R{r_num}", games_r))

    n_buckets = len(rounds_w1)
    alloc = []
    remaining_days = total_days_1
    remaining_games = total_games_1
    for i, (label, games) in enumerate(rounds_w1):
        buckets_left = n_buckets - i - 1
        if buckets_left == 0:
            days_for_this = remaining_days
        else:
            ideal = int(round(remaining_days * (len(games) / max(1, remaining_games))))
            days_for_this = max(1, min(remaining_days - buckets_left, ideal))
        alloc.append(days_for_this)
        remaining_days -= days_for_this
        remaining_games -= len(games)

    cur_doy = win1_start
    for (label, games), days_for_this in zip(rounds_w1, alloc):
        end_d = cur_doy + days_for_this - 1
        _split_games_across_days(games, cur_doy, end_d, None)
        cur_doy = end_d + 1

    win2_start = lct_doy(5, 23)
    r31_games = [g for g in r31_32 if g["round"] == 31]
    r32_games = [g for g in r31_32 if g["round"] == 32]

    for i, g in enumerate(r31_games):
        g["date"] = lct_format(win2_start + (i // 8))
    for i, g in enumerate(r32_games):
        g["date"] = lct_format(win2_start + 2 + (i // 8))

    win3_start = lct_doy(6, 1)
    win3_end = lct_doy(8, 26)
    total_days_3 = win3_end - win3_start + 1

    rounds_w3 = []
    for r_num in range(33, 62):
        games_r = [g for g in r33_to_61 if g["round"] == r_num]
        if games_r:
            rounds_w3.append((f"R{r_num}", games_r))

    n_buckets_3 = len(rounds_w3)
    total_games_3 = len(r33_to_61)

    alloc3 = []
    remaining_days = total_days_3
    remaining_games = total_games_3
    for i, (label, games) in enumerate(rounds_w3):
        buckets_left = n_buckets_3 - i - 1
        if buckets_left == 0:
            days_for_this = remaining_days
        else:
            ideal = int(round(remaining_days * (len(games) / max(1, remaining_games))))
            days_for_this = max(1, min(remaining_days - buckets_left, ideal))
        alloc3.append(days_for_this)
        remaining_days -= days_for_this
        remaining_games -= len(games)

    cur_doy = win3_start
    for (label, games), days_for_this in zip(rounds_w3, alloc3):
        end_d = cur_doy + days_for_this - 1
        _split_games_across_days(games, cur_doy, end_d, None)
        cur_doy = end_d + 1

    for g in r62:
        g["date"] = lct_format(lct_doy(8, 27))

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

    opener_team = None
    opener_away = None
    for g in schedule:
        if g["round"] == 1 and g.get("date") == MARQUEE_OPENER_DATE:
            opener_team = g["home"]
            opener_away = g["away"]
            break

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
        "defending_champ": defending_champ,
        "opener_home_team": opener_team,
        "opener_away_team": opener_away,
        "opener_played": False,
        "revenge_boost_team": opener_away if (season_num >= 2 and opener_away) else None,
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

        home_boost = 0.0
        away_boost = 0.0

        if (
            state["season"] >= 2
            and g["round"] == 1
            and g.get("date") == MARQUEE_OPENER_DATE
            and state.get("defending_champ")
            and g["home"] == state["defending_champ"]
        ):
            home_boost = 75.0

        if (
            state["season"] >= 2
            and g["round"] == 2
            and state.get("revenge_boost_team")
        ):
            rt = state["revenge_boost_team"]
            if g["home"] == rt:
                home_boost += 5.0
            elif g["away"] == rt:
                away_boost += 5.0

        r = sim_game(
            g["home"], g["away"], g["venue"], False, subs,
            "league", f"R{rn}", g["date"], ratings,
            state["season"], state["weather"],
            home_boost=home_boost,
            away_boost=away_boost,
        )

        r["round_num"] = rn
        state["league_results"].append(r)

        if g["round"] == 1 and g.get("date") == MARQUEE_OPENER_DATE:
            state["opener_played"] = True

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

    if forced_winner in (hi, lo):
        series_loser = lo if forced_winner == hi else hi
        forced_game_winners = [forced_winner] * 4 + [series_loser] * 3
        rng_shuffle = random.Random(subseed(state["run_seed"], f"S{state['season']}:{tag}:{idx}:manualshuffle"))
        rng_shuffle.shuffle(forced_game_winners)
    else:
        forced_game_winners = [None] * 7

    for g in range(7):
        subs = game_subs(
            state["run_seed"], state["season"], tag, idx * 10 + g,
        )

        r = sim_game(
            hi, lo, "home", True, subs, "cup_knockout",
            "Bo7", "TBD", ratings, state["season"],
            state["weather"],
            forced_winner=forced_game_winners[g]
        )

        wins[r["winner"]] += 1
        games.append(r)

    winner = hi if wins[hi] > wins[lo] else lo
    winner_wins = max(wins[hi], wins[lo])
    loser_wins = min(wins[hi], wins[lo])

    return {
        "winner": winner,
        "matchup": f"{hi} vs {lo}",
        "series": f"{winner_wins}-{loser_wins}",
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


def advance_playoff_stage_if_needed(state):
    p = state["playoffs"]
    if p is None:
        return False
    stage = p["stage"]
    if stage == "done":
        return False

    matchups_key = {
        "wc": "wc_matchups",
        "div": "div_matchups",
        "bc": "bc_matchups",
        "sb": "sb_matchups",
    }[stage]
    matchups = p.get(matchups_key) or []
    idx = p["current_idx"]

    if idx < len(matchups):
        return False

    seeds = p["seeds"]
    seed_lk = {v: k for k, v in seeds.items()}

    if stage == "wc":
        wc_w = [g["winner"] for g in p["wc"]]
        if p["format"] == "14-Team":
            teams = [seeds[1], seeds[2]] + wc_w
            count = 4
        else:
            teams = wc_w
            count = 3
        teams = sorted(teams, key=lambda t: seed_lk[t])
        p["div_matchups"] = [(teams[i], teams[-1 - i]) for i in range(count)]
        p["stage"] = "div"
        p["current_idx"] = 0

    elif stage == "div":
        winners = [g["winner"] for g in p["div"]]
        if p["format"] == "13-Team":
            winners = [seeds[1]] + winners
        winners = sorted(winners, key=lambda t: seed_lk[t])
        p["bc_matchups"] = [(winners[0], winners[3]), (winners[1], winners[2])]
        p["stage"] = "bc"
        p["current_idx"] = 0

    elif stage == "bc":
        winners = [g["winner"] for g in p["bc"]]
        winners = sorted(winners, key=lambda t: seed_lk[t])
        p["sb_matchups"] = [(winners[0], winners[1])]
        p["stage"] = "sb"
        p["current_idx"] = 0

    elif stage == "sb":
        p["stage"] = "done"
        p["current_idx"] = 0

    return True


def sim_one_playoff_game(state, forced_winner=None):
    p = state["playoffs"]
    stage = p["stage"]

    if stage == "done":
        return state

    advance_playoff_stage_if_needed(state)
    stage = p["stage"]
    if stage == "done":
        return state

    idx = p["current_idx"]
    ratings = get_season_ratings(state)
    seeds = p["seeds"]

    if forced_winner is None:
        forced_winner = state.get("playoff_overrides", {}).get((stage, idx))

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
    else:
        return state

    if idx >= len(matchups):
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
    advance_playoff_stage_if_needed(state)
    return state


def step_playoffs_rest_of_round(state):
    p = state["playoffs"]
    advance_playoff_stage_if_needed(state)
    stage = p["stage"]
    if stage == "done":
        return state
    while p["stage"] == stage and p["stage"] != "done":
        sim_one_playoff_game(state)
    advance_playoff_stage_if_needed(state)
    return state


def step_playoffs_entire(state):
    p = state["playoffs"]
    while p["stage"] != "done":
        sim_one_playoff_game(state)
    return state


# ============================================================
# RATING EVOLUTION
# ============================================================
def _init_team_cycles(seed):
    rng = random.Random(subseed(seed, "team_cycles_init"))
    cycles = {}
    for t in TEAMS:
        target = rng.gauss(CYCLE_CFG["target_mean"], CYCLE_CFG["target_stdev"])
        target = clamp(target, CYCLE_CFG["target_floor"], CYCLE_CFG["target_ceiling"])
        cycles[t] = {
            "core": round(BASE_RATINGS[t].Overall, 4),
            "target": round(target, 4),
            "form": 0.0,
            "win_pct_hist": [],
        }
    return cycles


def _get_team_cycles(state):
    if "TEAM_CYCLES" not in st.session_state or st.session_state["TEAM_CYCLES"] is None:
        seed = state.get("run_seed", 1)
        st.session_state["TEAM_CYCLES"] = _init_team_cycles(seed)
    for t, c in st.session_state["TEAM_CYCLES"].items():
        if "win_pct_hist" not in c:
            c["win_pct_hist"] = []
    return st.session_state["TEAM_CYCLES"]


def _compute_title_bonus(state):
    bonus = {t: 0.0 for t in TEAMS}

    if state.get("playoffs") and state["playoffs"].get("sb"):
        sb_game = state["playoffs"]["sb"][0]
        bonus[sb_game["winner"]] += 2.50
        loser = sb_game["away_team"] if sb_game["winner"] == sb_game["home_team"] else sb_game["home_team"]
        bonus[loser] += 1.00

    if state.get("league_champion"):
        bonus[state["league_champion"]] += 1.40

    if state.get("cup") and state["cup"].get("final"):
        cup_fin = state["cup"]["final"]
        bonus[cup_fin["winner"]] += 1.15
        loser = cup_fin["away_team"] if cup_fin["winner"] == cup_fin["home_team"] else cup_fin["home_team"]
        bonus[loser] += 0.45

    if state.get("soe") and state["soe"].get("final"):
        soe_fin = state["soe"]["final"]
        bonus[soe_fin["winner"]] += 0.90
        loser = soe_fin["away_team"] if soe_fin["winner"] == soe_fin["home_team"] else soe_fin["home_team"]
        bonus[loser] += 0.35

    if state.get("playoffs"):
        p = state["playoffs"]
        for t in p.get("seeds", {}).values():
            bonus[t] += 0.25
        for stage in ["wc", "div", "bc"]:
            for g in p.get(stage) or []:
                bonus[g["winner"]] += 0.30

    return bonus


def _results_implied_rating(rolling_win_pct, title_bonus=0.0):
    cfg = CYCLE_CFG
    reg_implied = cfg["results_map_mean"] + (rolling_win_pct - 0.50) * cfg["results_map_slope"]

    # Convert postseason title_bonus (0 to ~8.3) into a win-pct-equivalent lift.
    # Max title_bonus (~8.3) maps to a 0.85 win-pct equivalent.
    post_wp = 0.50 + (title_bonus / 8.3) * 0.35 if title_bonus > 0 else 0.50
    post_implied = cfg["results_map_mean"] + (post_wp - 0.50) * cfg["results_map_slope"]

    # Blend: 65% regular season, 35% postseason
    implied = 0.65 * reg_implied + 0.35 * post_implied
    return clamp(implied, cfg["results_map_lo"], cfg["results_map_hi"])


def evolve_ratings(state):
    cfg = CYCLE_CFG
    current_ratings = get_season_ratings(state)
    ranked, table = m10_league_table(state)
    cycles = _get_team_cycles(state)

    rng = random.Random(subseed(state["run_seed"], f"S{state['season']}:evolve"))
    title_bonus = _compute_title_bonus(state)

    new_ratings = {}
    deltas = {}
    diagnostics = {}

    season_win_pct = {}
    rolling_win_pct = {}
    for team in TEAMS:
        rec = table[team]
        gp = max(1, rec["w"] + rec["d"] + rec["l"])
        wp = (rec["w"] + 0.5 * rec["d"]) / gp
        season_win_pct[team] = wp

        c = cycles[team]
        hist = c["win_pct_hist"]
        hist.append(round(wp, 4))
        if len(hist) > cfg["results_window"]:
            del hist[0]
        rolling_win_pct[team] = sum(hist) / len(hist)

    raw_scores = {}
    for team in TEAMS:
        c = cycles[team]

        if rng.random() < cfg["era_shift_chance"]:
            c["target"] = round(
                clamp(
                    rng.gauss(cfg["target_mean"], cfg["target_stdev"]),
                    cfg["target_floor"], cfg["target_ceiling"],
                ),
                4,
            )

        c["core"] = c["core"] + cfg["drift_rate"] * (c["target"] - c["core"])

        implied = _results_implied_rating(rolling_win_pct[team], title_bonus[team])
        c["core"] = c["core"] + cfg["results_pull_rate"] * (implied - c["core"])
        c["core"] = max(c["core"], implied) if title_bonus[team] >= 5.0 else c["core"]
        c["core"] = round(c["core"], 4)

        c["form"] = c["form"] * (1.0 - cfg["form_decay"])
        c["form"] += (season_win_pct[team] - 0.50) * 2.0
        c["form"] += title_bonus[team]
        c["form"] = round(
            clamp(c["form"], -cfg["form_cap"], cfg["form_cap"]),
            4,
        )

        raw_scores[team] = c["core"] + c["form"]

        diagnostics[team] = {
            "core": c["core"],
            "target": c["target"],
            "form": c["form"],
            "rolling_win_pct": round(rolling_win_pct[team], 4),
            "results_implied": round(implied, 2),
            "raw_score": round(raw_scores[team], 2),
        }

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
        diagnostics[t]["new_overall"] = new_ov

    st.session_state["TEAM_CYCLES"] = cycles
    return new_ratings, deltas, diagnostics


# ============================================================
# ERA LABELS (UI TRANSLATION LAYER)
# ============================================================
def get_era_label(target):
    if target <= 70:
        return "Rebuild Era"
    if target <= 78:
        return "Developing"
    if target <= 85:
        return "Contender"
    return "Golden Era"


def get_era_trend(cycles_entry):
    core = cycles_entry.get("core", 0.0)
    target = cycles_entry.get("target", 0.0)
    hist = cycles_entry.get("win_pct_hist", [])
    gap = target - core
    if abs(gap) < 1.5:
        return "Stable"
    return "Climbing" if gap > 0 else "Falling"


# ============================================================
# DIAGNOSTICS
# ============================================================
def check_grg_condition(history, current_ratings):
    if not history:
        return []
    cfg = CYCLE_CFG
    window = cfg["results_window"]
    recent = history[-window:]

    flagged = []
    for t in TEAMS:
        cur = current_ratings[t].Overall
        if cur < 90.0:
            continue

        wps = []
        for h in recent:
            rec = h["Table"][t]
            gp = max(1, rec["w"] + rec["d"] + rec["l"])
            wps.append((rec["w"] + 0.5 * rec["d"]) / gp)
        rolling_wp = sum(wps) / len(wps) if wps else 0.0

        titles = sum(
            1 for h in recent
            if t in (h["League Champ"], h["Cup Champ"], h["SOE Champ"], h["SB Champ"])
        )

        if rolling_wp <= 0.45 and titles == 0:
            flagged.append({
                "Team": t,
                "Current": round(cur, 2),
                "Rolling Win%": round(rolling_wp, 3),
                "Titles (last {} seasons)".format(window): titles,
            })

    return flagged


def check_dynasty_condition(history, current_ratings):
    if not history:
        return []
    window = min(10, len(history))
    recent = history[-window:]

    flagged = []
    for t in TEAMS:
        cur = current_ratings[t].Overall
        titles = sum(
            1 for h in recent
            if t in (h["League Champ"], h["Cup Champ"], h["SOE Champ"], h["SB Champ"])
        )
        sb_wins = sum(1 for h in recent if h["SB Champ"] == t)

        if titles >= 3 and cur < 95.0:
            flagged.append({
                "Team": t,
                "Current": round(cur, 2),
                "Titles (last {} seasons)".format(window): titles,
                "SB Wins": sb_wins,
            })

    return flagged


# ============================================================
# CAREER RATING
# ============================================================
def _team_playoff_result(history_entry, team):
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

    received_bye = (seed_num == 1) or (p["format"] == "14-Team" and seed_num == 2)

    playoff_wins = 0
    lost_first_game = False

    for stage in ["wc", "div", "bc", "sb"]:
        for g in p.get(stage) or []:
            if g["winner"] == team:
                playoff_wins += 1
            elif team in (g["home_team"], g["away_team"]):
                if stage == "sb" or not lost_first_game:
                    pass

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


def _career_state_init():
    return {
        t: {
            "S_sum": 0.0, "seasons": 0,
            "title_streak_league": 0, "title_streak_cup": 0,
            "title_streak_soe": 0, "title_streak_sb": 0,
            "appear_streak": 0, "appear_drought": 0, "win_drought": 0,
            "T_total": 0.0, "R_total": 0.0, "C_total": 0.0, "P_total": 0.0,
        }
        for t in TEAMS
    }


def _career_accumulate_season(state, h):
    """Advance per-team career accumulators by one season (in place)."""
    cfg = CAREER_CFG
    league_champ = h["League Champ"]
    cup_champ = h["Cup Champ"]
    soe_champ = h["SOE Champ"]
    sb_champ = h["SB Champ"]

    for t in TEAMS:
        st_t = state[t]
        st_t["seasons"] += 1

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

        R = 0.0
        pr = _team_playoff_result(h, t)
        cr = _team_cup_result(h, t)
        sr = _team_soe_result(h, t)

        if pr["qualified"]:
            if not (pr["wildcard_lottery"] and pr["playoff_wins"] == 0 and not pr["received_bye"]):
                R += cfg["playoff_qualify_pts"]

        playoff_win_units = pr["playoff_wins"] + (1 if pr["received_bye"] else 0)
        R += cfg["playoff_win_pts"] * playoff_win_units

        if cr == "final":
            R += cfg["cup_qf"] + cfg["cup_sf"] + cfg["cup_final"]
        elif cr == "sf":
            R += cfg["cup_qf"] + cfg["cup_sf"]
        elif cr == "qf":
            R += cfg["cup_qf"]

        if sr == "final":
            R += cfg["soe_qf"] + cfg["soe_sf"] + cfg["soe_final"]
        elif sr == "sf":
            R += cfg["soe_qf"] + cfg["soe_sf"]
        elif sr == "qf":
            R += cfg["soe_qf"]

        C = (h["Table"][t]["pts"] / 186.0) * cfg["league_eff_max"]

        if pr["qualified"]:
            st_t["appear_streak"] += 1
        else:
            st_t["appear_streak"] = 0
        if st_t["appear_streak"] >= cfg["appear_streak_threshold"]:
            C += min(st_t["appear_streak"] * cfg["appear_streak_rate"], cfg["appear_streak_cap"])

        P = 0.0
        if not pr["qualified"]:
            st_t["appear_drought"] += 1
        else:
            st_t["appear_drought"] = 0
        if st_t["appear_drought"] >= cfg["appear_drought_threshold"]:
            P += min(
                (st_t["appear_drought"] - (cfg["appear_drought_threshold"] - 1)) * cfg["appear_drought_rate"],
                cfg["appear_drought_cap"],
            )

        won_or_bye = pr["playoff_wins"] > 0 or pr["received_bye"]
        if pr["qualified"] and not won_or_bye:
            st_t["win_drought"] += 1
        elif won_or_bye:
            st_t["win_drought"] = 0
        if st_t["win_drought"] >= cfg["win_drought_threshold"]:
            P += min(
                (st_t["win_drought"] - (cfg["win_drought_threshold"] - 1)) * cfg["win_drought_rate"],
                cfg["win_drought_cap"],
            )

        S_t = T + R + C - P
        st_t["S_sum"] += S_t
        st_t["T_total"] += T
        st_t["R_total"] += R
        st_t["C_total"] += C
        st_t["P_total"] += P


def _career_snapshot(state):
    cfg = CAREER_CFG
    avg_S = {t: state[t]["S_sum"] / max(1, state[t]["seasons"]) for t in TEAMS}
    vals = [avg_S[t] for t in TEAMS]
    mean = sum(vals) / len(vals)
    var = sum((v - mean) ** 2 for v in vals) / max(1, len(vals) - 1)
    stdev = var ** 0.5 if var > 0 else 1.0

    out = {}
    for t in TEAMS:
        z = (avg_S[t] - mean) / stdev if stdev > 0 else 0.0
        rating = clamp(cfg["final_mean"] + z * cfg["final_stdev"],
                       cfg["final_clamp_lo"], cfg["final_clamp_hi"])
        n = max(1, state[t]["seasons"])
        out[t] = {
            "rating": round(rating, 2),
            "avg_S": round(avg_S[t], 2),
            "T_avg": round(state[t]["T_total"] / n, 2),
            "R_avg": round(state[t]["R_total"] / n, 2),
            "C_avg": round(state[t]["C_total"] / n, 2),
            "P_avg": round(state[t]["P_total"] / n, 2),
        }
    return out


def compute_career_ratings(history):
    if not history:
        return {}
    state = _career_state_init()
    for h in history:
        _career_accumulate_season(state, h)
    return _career_snapshot(state)


def compute_career_prefix_series(history, team):
    """O(N) prefix career ratings for one team. Returns list aligned with history."""
    if not history:
        return []
    state = _career_state_init()
    series = []
    for h in history:
        _career_accumulate_season(state, h)
        snap = _career_snapshot(state)
        series.append(snap[team]["rating"])
    return series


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

    for r in history_entry["All Games"]:
        season_games.append((r["home_team"], r["away_team"], "League", r["home_score"], r["away_score"]))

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
# ANALYTICS TABLE BUILDERS
# ============================================================
TABLE1_COLUMNS = [
    "Team", "Base", "Current", "Career",
    "LG", "Cup", "SOE", "SB", "Total", "Playoffs",
    "Avg LG", "Cup KO", "SOE SF", "Double", "Triple",
    "Longest Title Drought", "Longest Playoff Streak",
]

TABLE2_COLUMNS = [
    "Team", "Career",
    "S", "T", "R", "C", "P",
    "Playoff Win %", "Cup KO Win %", "SOE Win %", "LG Avg Points",
]


def _build_team_counters(history):
    """Single O(N) pass. Returns per-team dict of every counter analytics needs."""
    counters = {
        t: {
            "titles": {"League": 0, "Cup": 0, "SOE": 0, "SB": 0},
            "playoffs": 0,
            "rank_sum": 0.0,
            "cup_ko_apps": 0,
            "soe_sf_apps": 0,
            "double": 0,
            "triple": 0,
            "title_seasons": [],
            "po_streak_best": 0,
            "po_streak_cur": 0,
            "po_wins": 0, "po_games": 0,
            "cup_ko_wins": 0, "cup_ko_games": 0,
            "soe_wins": 0, "soe_ties": 0,
            "lg_pts_sum": 0.0,
        }
        for t in TEAMS
    }

    for h in history:
        season_idx = h["Season"]
        lg, cup, soe, sb = h["League Champ"], h["Cup Champ"], h["SOE Champ"], h["SB Champ"]
        ranked = h["Ranked"]
        p = h["Playoff Data"]
        cupd = h["Cup Data"]
        soed = h["SOE Data"]
        seed_values = set(p["seeds"].values())

        for t in TEAMS:
            c = counters[t]
            if t == lg:  c["titles"]["League"] += 1
            if t == cup: c["titles"]["Cup"] += 1
            if t == soe: c["titles"]["SOE"] += 1
            if t == sb:  c["titles"]["SB"] += 1

            if lg == t and cup == t and sb == t:
                c["double"] += 1
            if lg == t and cup == t and soe == t and sb == t:
                c["triple"] += 1

            if t in (lg, cup, soe, sb):
                c["title_seasons"].append(season_idx)

            c["rank_sum"] += (ranked.index(t) + 1)
            c["lg_pts_sum"] += h["Table"][t]["pts"]

            if t in seed_values:
                c["playoffs"] += 1
                c["po_streak_cur"] += 1
                if c["po_streak_cur"] > c["po_streak_best"]:
                    c["po_streak_best"] = c["po_streak_cur"]
            else:
                c["po_streak_cur"] = 0

            for stage in ["wc", "div", "bc", "sb"]:
                for g in p.get(stage) or []:
                    if t in (g["home_team"], g["away_team"]):
                        c["po_games"] += 1
                        if g["winner"] == t:
                            c["po_wins"] += 1

            if cupd.get("seeds") and t in cupd["seeds"]:
                c["cup_ko_apps"] += 1
            for stage in ["r16", "qf", "sf"]:
                for series in cupd.get(stage) or []:
                    if t in series["matchup"].split(" vs "):
                        c["cup_ko_games"] += 1
                        if series["winner"] == t:
                            c["cup_ko_wins"] += 1
            final = cupd.get("final")
            if final and t in (final["home_team"], final["away_team"]):
                c["cup_ko_games"] += 1
                if final["winner"] == t:
                    c["cup_ko_wins"] += 1

            for stage in ["r32", "r16", "qf", "sf"]:
                for series in soed.get(stage) or []:
                    if t in series["matchup"].split(" vs "):
                        c["soe_ties"] += 1
                        if series["winner"] == t:
                            c["soe_wins"] += 1
            sfinal = soed.get("final")
            if sfinal and t in (sfinal["home_team"], sfinal["away_team"]):
                c["soe_ties"] += 1
                if sfinal["winner"] == t:
                    c["soe_wins"] += 1

            for series in soed.get("sf") or []:
                if t in series["matchup"].split(" vs "):
                    c["soe_sf_apps"] += 1
                    break

    return counters


def _longest_gap(title_seasons, n):
    if n == 0:
        return 0
    if not title_seasons:
        return n
    gaps = [title_seasons[0] - 1, n - title_seasons[-1]]
    for i in range(len(title_seasons) - 1):
        gaps.append(max(0, title_seasons[i + 1] - title_seasons[i] - 1))
    return max(gaps)


def build_analytics_tables(history, current_ratings, career=None):
    if career is None:
        career = compute_career_ratings(history)

    counters = _build_team_counters(history)
    n = len(history)
    rows1 = []
    rows2 = []

    for team in TEAMS:
        c = counters[team]
        wins = [c["titles"][k] for k in ["League", "Cup", "SOE", "SB"]]
        car = career.get(team, {})

        rows1.append({
            "Team": team,
            "Base": round(BASE_RATINGS[team].Overall, 2),
            "Current": round(current_ratings[team].Overall, 2),
            "Career": car.get("rating", 0.0),
            "LG": wins[0],
            "Cup": wins[1],
            "SOE": wins[2],
            "SB": wins[3],
            "Total": sum(wins),
            "Playoffs": c["playoffs"],
            "Avg LG": round(c["rank_sum"] / n, 2) if n else 0.0,
            "Cup KO": c["cup_ko_apps"],
            "SOE SF": c["soe_sf_apps"],
            "Double": c["double"],
            "Triple": c["triple"],
            "Longest Title Drought": _longest_gap(c["title_seasons"], n),
            "Longest Playoff Streak": c["po_streak_best"],
        })

        rows2.append({
            "Team": team,
            "Career": car.get("rating", 0.0),
            "S": car.get("avg_S", 0.0),
            "T": car.get("T_avg", 0.0),
            "R": car.get("R_avg", 0.0),
            "C": car.get("C_avg", 0.0),
            "P": car.get("P_avg", 0.0),
            "Playoff Win %": round(100 * c["po_wins"] / c["po_games"], 1) if c["po_games"] else 0.0,
            "Cup KO Win %": round(100 * c["cup_ko_wins"] / c["cup_ko_games"], 1) if c["cup_ko_games"] else 0.0,
            "SOE Win %": round(100 * c["soe_wins"] / c["soe_ties"], 1) if c["soe_ties"] else 0.0,
            "LG Avg Points": round(c["lg_pts_sum"] / n, 1) if n else 0.0,
        })

    df1 = pd.DataFrame(rows1)[TABLE1_COLUMNS]
    df1 = df1.sort_values("Career", ascending=False).reset_index(drop=True)
    df2 = pd.DataFrame(rows2)[TABLE2_COLUMNS]
    df2 = df2.sort_values("Career", ascending=False).reset_index(drop=True)

    return df1, df2


# ============================================================
# SAVE / LOAD
# ============================================================
def _encode_override_dict(d):
    if not d:
        return {}
    out = {}
    for k, v in d.items():
        if isinstance(k, tuple):
            out["|".join(str(x) for x in k)] = v
        else:
            out[str(k)] = v
    return out


def _decode_override_dict(d, int_second=True):
    if not d:
        return {}
    out = {}
    for k, v in d.items():
        if isinstance(k, str) and "|" in k:
            parts = k.split("|")
            if int_second and len(parts) >= 2:
                try:
                    parts[-1] = int(parts[-1])
                except ValueError:
                    pass
            out[tuple(parts)] = v
        else:
            out[k] = v
    return out


def _sanitize_for_json(obj):
    if is_dataclass(obj) and not isinstance(obj, type):
        return _sanitize_for_json(asdict(obj))
    if isinstance(obj, dict):
        return {str(k): _sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_for_json(x) for x in obj]
    if isinstance(obj, set):
        return [_sanitize_for_json(x) for x in obj]
    return obj


def _serialize_ratings_map(ratings_map):
    return {
        t: {
            "OFF": r.OFF, "DEF": r.DEF, "SPT": r.SPT, "Overall": r.Overall,
        }
        for t, r in ratings_map.items()
    }


def _deserialize_ratings_map(serial_map):
    out = {}
    if not serial_map:
        return out
    for t, d in serial_map.items():
        if isinstance(d, dict):
            out[t] = Ratings(
                float(d["OFF"]), float(d["DEF"]), float(d["SPT"]), float(d["Overall"])
            )
        elif isinstance(d, Ratings):
            out[t] = d
    return out


def _encode_state_for_save():
    ratings_map = st.session_state.get("GLOBAL_RATINGS", BASE_RATINGS)
    ratings_serial = _serialize_ratings_map(ratings_map)

    cycles = st.session_state.get("TEAM_CYCLES")
    if cycles is not None:
        cycles_serial = {t: dict(v) for t, v in cycles.items()}
    else:
        cycles_serial = None

    ats = st.session_state.get("All_Time_Stats", {})
    h2h_serial = {}
    for (a, b), comps in ats.get("H2H", {}).items():
        h2h_serial[f"{a}|{b}"] = comps

    ats_serial = {
        "H2H": h2h_serial,
        "Titles": {t: dict(v) for t, v in ats.get("Titles", {}).items()},
        "Playoff_Apps": dict(ats.get("Playoff_Apps", {})),
    }

    live_raw = st.session_state.get(LIVE_KEY)
    live_serial = None
    if live_raw is not None:
        live_serial = dict(live_raw)
        if isinstance(live_serial.get("season_ratings"), dict):
            live_serial["season_ratings"] = _serialize_ratings_map(live_serial["season_ratings"])
        live_serial["cup_overrides"] = _encode_override_dict(live_raw.get("cup_overrides", {}))
        live_serial["soe_overrides"] = _encode_override_dict(live_raw.get("soe_overrides", {}))
        live_serial["playoff_overrides"] = _encode_override_dict(live_raw.get("playoff_overrides", {}))
        live_serial = _sanitize_for_json(live_serial)

    payload = {
        "format_version": SAVE_FORMAT_VERSION,
        "history": st.session_state.get("history", []),
        "global_ratings": ratings_serial,
        "team_cycles": cycles_serial,
        "all_time_stats": ats_serial,
        "next_season": st.session_state.get("next_season", 1),
        "current_weather": st.session_state.get("CURRENT_WEATHER", "Random"),
        "live_state": live_serial,
    }
    return payload


def _decode_state_from_save(payload):
    if not isinstance(payload, dict):
        return False, "Invalid save file: not a JSON object."
    if payload.get("format_version") != SAVE_FORMAT_VERSION:
        return False, f"Unsupported save format version: {payload.get('format_version')}"

    try:
        history = payload.get("history", [])
        st.session_state["history"] = history

        restored_ratings = _deserialize_ratings_map(payload.get("global_ratings", {}))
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

        live_loaded = payload.get("live_state")
        if live_loaded is not None:
            if isinstance(live_loaded.get("season_ratings"), dict):
                live_loaded["season_ratings"] = _deserialize_ratings_map(live_loaded["season_ratings"])
            live_loaded["cup_overrides"] = _decode_override_dict(live_loaded.get("cup_overrides", {}))
            live_loaded["soe_overrides"] = _decode_override_dict(live_loaded.get("soe_overrides", {}))
            live_loaded["playoff_overrides"] = _decode_override_dict(live_loaded.get("playoff_overrides", {}))
        st.session_state[LIVE_KEY] = live_loaded
        st.session_state[_CAREER_CACHE_KEY] = None
    except Exception as e:
        return False, f"Failed to restore save: {e}"

    return True, ""


# ============================================================
# RESULTS DISPLAY HELPERS
# ============================================================
def show_games(games, show_filters=True, key_prefix="games"):
    if not games:
        st.info("No games completed yet.")
        return

    rows = []
    for g in games:
        rows.append({
            "Date": g.get("date", "TBD"),
            "Competition": g.get("competition", ""),
            "Matchup": f"{g['away_team']} at {g['home_team']}",
            "Score": f"{g['away_score']} - {g['home_score']}",
            "Winner": g["winner"] or "Draw",
        })

    df = pd.DataFrame(rows)
    df["_date_sort"] = df["Date"].apply(lct_sort_key)
    df = df.sort_values("_date_sort").drop(columns=["_date_sort"])

    if show_filters and len(df) > 1:
        c1, c2, c3 = st.columns(3)
        all_teams = sorted(set(
            [r.split(" at ")[1] for r in df["Matchup"]]
            + [r.split(" at ")[0] for r in df["Matchup"]]
        ))
        with c1:
            team_filter = st.selectbox("Filter by team", ["All Teams"] + all_teams, key=f"{key_prefix}_team")
        with c2:
            comps = sorted(df["Competition"].unique().tolist())
            comp_filter = st.selectbox("Filter by competition", ["All"] + comps, key=f"{key_prefix}_comp")
        with c3:
            playoff_only = st.checkbox("Playoff/knockout games only", key=f"{key_prefix}_po")

        if team_filter != "All Teams":
            df = df[df["Matchup"].str.contains(team_filter, regex=False)]
        if comp_filter != "All":
            df = df[df["Competition"] == comp_filter]
        if playoff_only:
            df = df[df["Competition"].isin(["Cup", "SOE", "Playoffs", "cup_knockout", "soe_r32", "soe_final", "playoff_wc", "playoff_div", "playoff_bracket", "super_bowl", "cup_final"])]

    st.dataframe(df, hide_index=True, use_container_width=True)


def show_series(series, cup_mode=False, key_prefix="series"):
    if not series:
        st.info("No completed matchups yet.")
        return

    for i, x in enumerate(series):
        if cup_mode:
            home_team = x["games"][0]["home_team"] if x["games"] else "?"
            away_team = x["games"][0]["away_team"] if x["games"] else "?"
            matchup_str = f"{away_team} at {home_team}"
        else:
            matchup_str = x["matchup"]

        c1, c2 = st.columns([3, 1])
        with c1:
            st.write(f"**{matchup_str}** — Winner: **{x['winner']}** ({x.get('series', x.get('aggregate', ''))})")
        with c2:
            games = x.get("games", [])
            if games:
                with st.expander(f"View {len(games)} games", expanded=False):
                    rows = []
                    for gi, g in enumerate(games, 1):
                        rows.append({
                            "G": gi,
                            "Date": g.get("date", "TBD"),
                            "Matchup": f"{g['away_team']} at {g['home_team']}",
                            "Score": f"{g['away_score']} - {g['home_score']}",
                            "Winner": g["winner"],
                        })
                    st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)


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
    total_w = total_l = total_d = 0
    for comp in ["League", "Playoffs", "Cup", "SOE"]:
        if comp in h2h and sum(h2h[comp]) > 0:
            w, l, d = h2h[comp]
            total_w += w
            total_l += l
            total_d += d
            parts.append(f"{comp}: {w}-{l}-{d}")

    if not parts:
        return "First Meeting"

    combined = f"Combined: {total_w}-{total_l}-{total_d}"
    return " | ".join(parts) + " || " + combined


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


def show_matchup_previews(matchups, label="Upcoming Matchups", seeds=None, is_playoff=False, p_data=None, current_table=None, era_labels=None):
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
                if era_labels and home_team in era_labels:
                    st.caption(f"Era: {era_labels[home_team]}")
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
                if era_labels and away_team in era_labels:
                    st.caption(f"Era: {era_labels[away_team]}")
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
st.set_page_config(page_title="LCT Mode 10 Simulator", layout="wide")
st.title("LCT Incremental Season Simulator")
st.caption("Capped Era Target + Earned Dynasty Momentum")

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

_CAREER_CACHE_KEY = "_career_cache"
_hist_len = len(st.session_state["history"])
_last_season = st.session_state["history"][-1]["Season"] if st.session_state["history"] else 0
_cache_key = (_hist_len, _last_season)
_cache = st.session_state.get(_CAREER_CACHE_KEY)
if _cache is None or _cache.get("key") != _cache_key:
    _career_data = compute_career_ratings(st.session_state["history"])
    st.session_state[_CAREER_CACHE_KEY] = {"key": _cache_key, "data": _career_data}
else:
    _career_data = _cache["data"]

with st.sidebar:
    st.header("Simulation Settings")

    live_for_header = st.session_state.get(LIVE_KEY)
    seed_display = live_for_header["run_seed"] if live_for_header else (
        st.session_state["history"][-1].get("Seed") if st.session_state["history"] else "auto"
    )
    season_display = live_for_header["season"] if live_for_header else st.session_state["next_season"]
    st.info(f"**Seed:** {seed_display} | **Season:** {season_display} | **Weather:** {st.session_state['CURRENT_WEATHER']}")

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
tabs = st.tabs(["Recent Results", "Historical Archive", "Analytics Dashboard", "Download Data", "Live Competition", "Diagnostics"])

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

        new_ratings, deltas, diagnostics = evolve_ratings(s)
        st.session_state["GLOBAL_RATINGS"] = new_ratings

        hist_entry = {
            "Season": season_num,
            "Seed": batch_seed,
            "League Champ": s["league_champion"],
            "Cup Champ": s["cup"]["final"]["winner"],
            "SOE Champ": s["soe"]["final"]["winner"],
            "SB Champ": s["playoffs"]["sb"][0]["winner"],
            "Deltas": deltas,
            "Diagnostics": diagnostics,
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
    if st.session_state.get("_confirm_reset", False):
        st.session_state["history"] = []
        st.session_state["GLOBAL_RATINGS"] = clone_ratings_map(BASE_RATINGS)
        st.session_state["next_season"] = 1
        st.session_state[MODE10_KEY] = None
        st.session_state[LIVE_KEY] = None
        st.session_state["TEAM_CYCLES"] = None
        st.session_state[_CAREER_CACHE_KEY] = None
        st.session_state["_confirm_reset"] = False
        st.session_state["All_Time_Stats"] = {
            "H2H": {},
            "Titles": {t: {"League": 0, "Cup": 0, "SOE": 0, "SB": 0} for t in TEAMS},
            "Playoff_Apps": {t: 0 for t in TEAMS},
        }
        st.rerun()
    else:
        st.session_state["_confirm_reset"] = True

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
        archive_view = st.radio("View Mode", ["Season by Season", "Team Profile", "Franchise Eras"], horizontal=True)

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

                st.info(f"**Season {h['Season']}** — League: **{h['League Champ']}** | Cup: **{h['Cup Champ']}** | SOE: **{h['SOE Champ']}** | SB: **{h['SB Champ']}**")

                t1, t2, t3, t4 = st.tabs(["League Standings", "Cup Bracket", "SOE Bracket", "Playoffs"])
                with t1:
                    st.dataframe(pd.DataFrame([{"Rank": i + 1, "Team": t, "Pts": h["Table"][t]["pts"]} for i, t in enumerate(h["Ranked"])]), hide_index=True, use_container_width=True)

                    with st.expander("📜 View League Game Log (All Simulated Games)"):
                        if "All Games" in h and h["All Games"]:
                            show_games(h["All Games"], show_filters=True, key_prefix=f"hist_allgames_{h['Season']}")
                        else:
                            st.info("No games simulated yet.")

                with t2:
                    show_group_tables(h["Cup Data"])
                    st.markdown("**Knockout Stage**")
                    for r in ["r16", "qf", "sf"]:
                        if h["Cup Data"][r]:
                            st.write(f"{r.upper()}")
                            show_series(h["Cup Data"][r], cup_mode=True, key_prefix=f"cup_{r}")
                    st.write(f"Cup Final: **{h['Cup Final']['winner']}**")
                    show_games([h["Cup Final"]], show_filters=False, key_prefix="cup_final")
                with t3:
                    for r in ["r32", "r16", "qf", "sf"]:
                        st.markdown(f"**{r.upper()}**")
                        show_series(h["SOE Data"][r], key_prefix=f"soe_{r}")
                    st.write(f"SOE Final: **{h['SOE Final']['winner']}**")
                    show_games([h["SOE Final"]], show_filters=False, key_prefix="soe_final")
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
                            show_games(data, show_filters=False, key_prefix="po_sb") if data else st.info("Not played.")
                        else:
                            show_games(data, show_filters=False, key_prefix=f"po_{key}")
        elif archive_view == "Team Profile":
            sel_team = st.selectbox("Select Team", sorted(TEAMS))
            profile_data = []

            career_series = compute_career_prefix_series(st.session_state["history"], sel_team)
            running_current = BASE_RATINGS[sel_team].Overall

            for i, h in enumerate(st.session_state["history"]):
                rank = h["Ranked"].index(sel_team) + 1
                running_current = round(running_current + h["Deltas"][sel_team], 2)
                career_val = career_series[i]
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

                # Era at that season from diagnostics
                diag = h.get("Diagnostics", {}).get(sel_team, {})
                target_val = diag.get("target", 0.0)
                era_label = get_era_label(target_val) if target_val else "Unknown"
                era_display = f"{era_label} ({target_val:.1f})" if target_val else "-"

                profile_data.append({
                    "Season": h["Season"],
                    "Career Rating": round(career_val, 2),
                    "Current Rating": running_current,
                    "Era": era_display,
                    "Championships": ", ".join(cups) if cups else "-",
                    "Playoff Qualification": made_playoffs,
                })
            df_profile = pd.DataFrame(profile_data)
            st.dataframe(df_profile, hide_index=True, use_container_width=True)

            if not df_profile.empty:
                chart_df = df_profile[["Season", "Current Rating", "Career Rating"]].set_index("Season")
                st.line_chart(chart_df)
        else:
            # Franchise Eras view
            st.subheader("🏛️ Franchise Eras — Current")
            st.caption(
                "The 'Era' is each team's long-term destiny drawn when the career started. "
                "Rebuild Era (≤70), Developing (70–78), Contender (78–85), Golden Era (85–91). "
                "Luck can reach 'Very Good' (91); only championships earn 99."
            )

            cycles = st.session_state.get("TEAM_CYCLES")
            if cycles is None:
                st.info("Era cards are drawn after Season 1. Simulate at least one season.")
            else:
                era_rows = []
                for t in TEAMS:
                    c = cycles.get(t, {})
                    target = c.get("target", 0.0)
                    core = c.get("core", 0.0)
                    era_rows.append({
                        "Team": t,
                        "Era": get_era_label(target),
                        "Target": round(target, 1),
                        "Core": round(core, 1),
                        "Trend": get_era_trend(c),
                    })
                df_eras = pd.DataFrame(era_rows).sort_values("Target", ascending=False).reset_index(drop=True)
                st.dataframe(df_eras, hide_index=True, use_container_width=True)

                st.subheader("📈 Era History Over Time")
                st.caption(
                    "Era Target by season for each team. A jump means the team's era shifted "
                    "(new coach, new star, or lost talent)."
                )
                history = st.session_state["history"]
                if history:
                    era_hist_rows = []
                    for h in history:
                        diag = h.get("Diagnostics", {})
                        row = {"Season": h["Season"]}
                        for t in TEAMS:
                            tv = diag.get(t, {}).get("target", None)
                            if tv is not None:
                                row[t] = get_era_label(tv)
                        era_hist_rows.append(row)
                    df_eh = pd.DataFrame(era_hist_rows).set_index("Season")
                    st.dataframe(df_eh, hide_index=True, use_container_width=True)

                    # Trend chart: season on x, team on y
                    # We'll show target values as a line chart for a few teams
                    st.markdown("**Target trajectory for selected teams:**")
                    teams_chart = st.multiselect(
                        "Select teams to chart",
                        sorted(TEAMS),
                        default=["AMB", "ASH", "RCH", "HIL"],
                        key="era_chart_teams",
                    )
                    if teams_chart:
                        chart_rows = []
                        for h in history:
                            diag = h.get("Diagnostics", {})
                            row = {"Season": h["Season"]}
                            for t in teams_chart:
                                row[t] = diag.get(t, {}).get("target", 0.0)
                            chart_rows.append(row)
                        df_chart = pd.DataFrame(chart_rows).set_index("Season")
                        st.line_chart(df_chart)
    else:
        st.info("No seasons simulated yet.")

with tabs[2]:
    if st.session_state["history"]:
        st.header("📊 Analytics Dashboard")

        df_summary, df_formula = build_analytics_tables(
            st.session_state["history"],
            st.session_state["GLOBAL_RATINGS"],
            career=_career_data,
        )

        st.subheader("📋 Career Summary")
        st.dataframe(df_summary, hide_index=True, use_container_width=True)

        st.subheader("🔬 Career Formula Breakdown")
        st.dataframe(df_formula, hide_index=True, use_container_width=True)

        st.caption(
            "Career Rating is computed from the full season history at display time. "
            "It uses the per-season S_t formula (trophies + deep runs + consistency − drought penalties), "
            "averaged across all seasons and z-score normalized to mean 50 / stdev 12, clamped 0–100. "
            "Double = seasons winning League + Cup + SB. Triple = seasons winning League + Cup + SOE + SB. "
            "Playoff Win % / Cup KO Win % / SOE Win % are percentages (SOE Win % counts aggregate ties). "
            "LG Avg Points = average league points per season."
        )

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

            df_summary_export, df_formula_export = build_analytics_tables(
                st.session_state["history"],
                st.session_state["GLOBAL_RATINGS"],
                career=_career_data,
            )

            zip_buffer = io.BytesIO()
            with zipfile.ZipFile(zip_buffer, "a", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("Summary.csv", df_sum.to_csv(index=False))
                zf.writestr("Standings.csv", df_std.to_csv(index=False))
                zf.writestr("Finals.csv", df_gm.to_csv(index=False))
                zf.writestr("CareerSummary.csv", df_summary_export.to_csv(index=False))
                zf.writestr("CareerFormula.csv", df_formula_export.to_csv(index=False))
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
    else:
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
                        show_games(s["league_results"], show_filters=True, key_prefix="live_leaguelog")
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
                                            st.session_state[LIVE_KEY] = s
                                            st.info(f"Manual Winner: {win}")

                                if st.button("Sim R16", key="sim_r16"):
                                    s = step_cup_r16(s)
                                    st.session_state[LIVE_KEY] = s
                                    st.rerun()
                        else:
                            st.markdown("**R16 Results**")
                            show_series(cup["r16"], cup_mode=True, key_prefix="live_cup_r16")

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
                                            st.session_state[LIVE_KEY] = s
                                            st.info(f"Manual Winner: {win}")

                                if st.button("Sim QF", key="sim_qf"):
                                    s = step_cup_qf(s)
                                    st.session_state[LIVE_KEY] = s
                                    st.rerun()
                            else:
                                st.markdown("**QF Results**")
                                show_series(cup["qf"], cup_mode=True, key_prefix="live_cup_qf")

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
                                                st.session_state[LIVE_KEY] = s
                                                st.info(f"Manual Winner: {win}")

                                    if st.button("Sim SF", key="sim_sf"):
                                        s = step_cup_sf(s)
                                        st.session_state[LIVE_KEY] = s
                                        st.rerun()
                                else:
                                    st.markdown("**SF Results**")
                                    show_series(cup["sf"], cup_mode=True, key_prefix="live_cup_sf")

                                    if cup["final"] is None:
                                        hi = cup["sf"][0]["winner"]
                                        lo = cup["sf"][1]["winner"]
                                        st.markdown(f"### Cup Final\n**{hi}** vs **{lo}** (Neutral)")
                                        mode = st.radio("Action", ["Sim", "Manual"], key="cup_final_mode", horizontal=True)
                                        if mode == "Manual":
                                            win = st.selectbox("Winner", [hi, lo], key="cup_final_win")
                                            s["cup_overrides"][("final", 0)] = win
                                            st.session_state[LIVE_KEY] = s
                                            st.info(f"Manual Winner: {win}")
                                        if st.button("Sim Cup Final", key="sim_cup_final"):
                                            s = step_cup_final(s)
                                            s["phase"] = "soe"
                                            st.session_state[LIVE_KEY] = s
                                            st.rerun()
                                    else:
                                        st.markdown("**Cup Final**")
                                        st.success(f"🏆 {cup['final']['winner']} wins the Cup!")
                                        show_games([cup["final"]], show_filters=False, key_prefix="live_cup_final")
                                        if st.button("Advance to SOE", key="advance_to_soe"):
                                            s["phase"] = "soe"
                                            st.session_state[LIVE_KEY] = s
                                            st.rerun()

        with st.container():
            st.markdown("### 🎯 SOE")

            if s["phase"] in ("league",):
                st.info("🔒 Finish league phase to unlock.")
            elif s["soe"] is None:
                if s["cup"] is None or s["cup"]["final"] is None:
                    st.info("🔒 Finish the Cup first.")
                else:
                    if st.button("Initialize SOE", key="live_init_soe"):
                        s["soe"] = init_soe(s)
                        st.session_state[LIVE_KEY] = s
                        st.rerun()
            else:
                soe = s["soe"]

                if soe["final"] is None:
                    if st.button("⏩ Sim Rest of SOE", key="sim_rest_soe"):
                        for stg in ["r32", "r16", "qf", "sf"]:
                            if soe[stg] is None:
                                s = step_soe(s, stg)
                                soe = s["soe"]
                        if soe["final"] is None:
                            s = step_soe_final(s)
                        s["phase"] = "playoffs"
                        st.session_state[LIVE_KEY] = s
                        st.rerun()

                stage_labels = [("r32", "Round of 32"), ("r16", "Round of 16"), ("qf", "Quarterfinals"), ("sf", "Semifinals")]
                for stg, label in stage_labels:
                    if soe[stg] is not None:
                        st.markdown(f"**{label} Results**")
                        show_series(soe[stg], key_prefix=f"live_soe_{stg}")
                    elif soe[f"{stg}_matchups"]:
                        st.markdown(f"### {label} Matchups")
                        for i, (hi, lo) in enumerate(soe[f"{stg}_matchups"]):
                            st.write(f"**{hi}** vs **{lo}**")
                            c1, c2 = st.columns([1, 1])
                            with c1:
                                mode = st.radio("Action", ["Sim", "Manual"], key=f"soe_{stg}_mode_{i}", horizontal=True, label_visibility="collapsed")
                            with c2:
                                if mode == "Manual":
                                    win = st.selectbox("Winner", [hi, lo], key=f"soe_{stg}_win_{i}", label_visibility="collapsed")
                                    s["soe_overrides"][(stg, i)] = win
                                    st.session_state[LIVE_KEY] = s
                                    st.info(f"Manual Winner: {win}")

                        if st.button(f"Sim {label}", key=f"sim_soe_{stg}"):
                            s = step_soe(s, stg)
                            st.session_state[LIVE_KEY] = s
                            st.rerun()

                if soe["final"] is None and soe["sf"] is not None:
                    hi = soe["sf"][0]["winner"]
                    lo = soe["sf"][1]["winner"]
                    st.markdown(f"### SOE Final\n**{hi}** vs **{lo}** (Neutral)")
                    mode = st.radio("Action", ["Sim", "Manual"], key="soe_final_mode", horizontal=True)
                    if mode == "Manual":
                        win = st.selectbox("Winner", [hi, lo], key="soe_final_win")
                        s["soe_overrides"][("final", 0)] = win
                        st.session_state[LIVE_KEY] = s
                        st.info(f"Manual Winner: {win}")
                    if st.button("Sim SOE Final", key="sim_soe_final"):
                        s = step_soe_final(s)
                        s["phase"] = "playoffs"
                        st.session_state[LIVE_KEY] = s
                        st.rerun()
                elif soe["final"] is not None:
                    st.markdown("**SOE Final**")
                    st.success(f"🏆 {soe['final']['winner']} wins the SOE!")
                    show_games([soe["final"]], show_filters=False, key_prefix="live_soe_final")
                    if st.button("Advance to Playoffs", key="advance_to_playoffs"):
                        s["phase"] = "playoffs"
                        st.session_state[LIVE_KEY] = s
                        st.rerun()

        with st.container():
            st.markdown("### 🏆 Playoffs")

            if s["phase"] in ("league", "cup", "soe"):
                st.info("🔒 Finish all preceding phases first.")
            elif s["playoffs"] is None:
                if s["soe"] is None or s["soe"]["final"] is None:
                    st.info("🔒 Finish the SOE first.")
                else:
                    if st.button("Initialize Playoffs", key="live_init_playoffs"):
                        s["playoffs"] = init_playoffs(s)
                        st.session_state[LIVE_KEY] = s
                        st.rerun()
            else:
                if advance_playoff_stage_if_needed(s):
                    st.session_state[LIVE_KEY] = s

                p = s["playoffs"]

                stage_label_map = {
                    "wc": "Wild Card",
                    "div": "Divisional",
                    "bc": "Bracket Championship",
                    "sb": "Super Bowl",
                    "done": "Complete",
                }

                st.markdown(f"**Format:** {p['format']} | **Stage:** {stage_label_map.get(p['stage'], p['stage'])}")

                with st.expander("View Playoff Seeds & Qualification", expanded=False):
                    seed_rows = [{"Seed": k, "Team": v, "Qualification": p["qual_reasons"][v]} for k, v in sorted(p["seeds"].items())]
                    st.dataframe(pd.DataFrame(seed_rows), hide_index=True, use_container_width=True)

                if p["stage"] != "done":
                    stage_info = {
                        "wc": ("wc_matchups", "Wild Card", "wc"),
                        "div": ("div_matchups", "Divisional", "div"),
                        "bc": ("bc_matchups", "Bracket Championship", "bc"),
                        "sb": ("sb_matchups", "Super Bowl", "sb"),
                    }
                    mk_key, stage_title, hist_key = stage_info[p["stage"]]
                    matchups = p[mk_key]
                    idx = p["current_idx"]
                    completed_games = p[hist_key]

                    current_table = m10_league_table(s)[1]

                    # Era labels for preview
                    era_labels = {}
                    cycles = st.session_state.get("TEAM_CYCLES")
                    if cycles:
                        for t in TEAMS:
                            if t in cycles:
                                era_labels[t] = f"{get_era_label(cycles[t].get('target', 0))} ({cycles[t].get('target', 0):.1f})"

                    if idx < len(matchups):
                        st.markdown(f"#### {stage_title} — Game {idx + 1} of {len(matchups)}")

                        if completed_games:
                            with st.expander(f"✅ Completed {stage_title} Games ({len(completed_games)}/{len(matchups)})", expanded=True):
                                show_games(completed_games, show_filters=False, key_prefix=f"po_done_{p['stage']}")

                        show_matchup_previews(
                            matchups[idx:],
                            label=f"Upcoming {stage_title} Matchups",
                            seeds=p["seeds"],
                            is_playoff=True,
                            p_data=p,
                            current_table=current_table,
                            era_labels=era_labels,
                        )

                        hi, lo = matchups[idx]
                        st.markdown(f"**Current Game:** {hi} vs {lo}")

                        c1, c2 = st.columns([1, 1])
                        with c1:
                            mode = st.radio("Action", ["Sim", "Manual"], key=f"po_{p['stage']}_{idx}_mode", horizontal=True, label_visibility="collapsed")
                        with c2:
                            if mode == "Manual":
                                win = st.selectbox("Winner", [hi, lo], key=f"po_{p['stage']}_{idx}_win", label_visibility="collapsed")
                                s["playoff_overrides"][(p["stage"], idx)] = win
                                st.session_state[LIVE_KEY] = s
                                st.info(f"Manual Winner: {win}")

                        btn1, btn2, btn3 = st.columns([1, 1, 1])
                        with btn1:
                            if st.button(f"Sim Next {stage_title} Game", key="sim_next_playoff"):
                                s = sim_one_playoff_game(s)
                                st.session_state[LIVE_KEY] = s
                                st.rerun()
                        with btn2:
                            if st.button("Sim Rest of Round", key="sim_rest_round"):
                                s = step_playoffs_rest_of_round(s)
                                st.session_state[LIVE_KEY] = s
                                st.rerun()
                        with btn3:
                            if st.button("Sim Rest of Playoffs", key="sim_rest_playoffs"):
                                s = step_playoffs_entire(s)
                                st.session_state[LIVE_KEY] = s
                                st.rerun()

                    else:
                        st.markdown(f"#### {stage_title} Complete")
                        show_games(completed_games, show_filters=False, key_prefix=f"po_complete_{p['stage']}")

                        next_stage_map = {
                            "wc": ("div", "Divisional"),
                            "div": ("bc", "Bracket Championship"),
                            "bc": ("sb", "Super Bowl"),
                        }
                        if p["stage"] in next_stage_map:
                            next_key, next_label = next_stage_map[p["stage"]]
                            btn1, btn2 = st.columns(2)
                            with btn1:
                                if st.button(f"Proceed to {next_label}", key="proceed_next_round"):
                                    advance_playoff_stage_if_needed(s)
                                    st.session_state[LIVE_KEY] = s
                                    st.rerun()
                            with btn2:
                                if st.button("Sim Remainder of Playoffs", key="sim_remainder_playoffs"):
                                    s = step_playoffs_entire(s)
                                    st.session_state[LIVE_KEY] = s
                                    st.rerun()

                for label, key in [("Wild Card", "wc"), ("Divisional", "div"), ("Bracket Championship", "bc"), ("Super Bowl", "sb")]:
                    data = p[key]
                    if data and not (p["stage"] == key and p["current_idx"] < len(p.get({"wc": "wc_matchups", "div": "div_matchups", "bc": "bc_matchups", "sb": "sb_matchups"}[key]) or [])):
                        with st.expander(f"📊 {label} Results ({len(data)} games)", expanded=(p["stage"] == "done" and key == "sb")):
                            show_games(data, show_filters=False, key_prefix=f"po_all_{key}")

                if p["stage"] == "done":
                    st.success(f"🏆 {p['sb'][0]['winner']} wins the Super Bowl!")
                    if st.button("Finalize Season & Evolve Ratings", key="finalize_season"):
                        new_ratings, deltas, diagnostics = evolve_ratings(s)
                        st.session_state["GLOBAL_RATINGS"] = new_ratings

                        hist_entry = {
                            "Season": s["season"],
                            "Seed": s["run_seed"],
                            "League Champ": s["league_champion"],
                            "Cup Champ": s["cup"]["final"]["winner"],
                            "SOE Champ": s["soe"]["final"]["winner"],
                            "SB Champ": s["playoffs"]["sb"][0]["winner"],
                            "Deltas": deltas,
                            "Diagnostics": diagnostics,
                            "Ranked": p["ranked"],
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
                        st.session_state["next_season"] = s["season"] + 1
                        st.session_state[LIVE_KEY] = None
                        st.session_state[_CAREER_CACHE_KEY] = None
                        st.rerun()

# ============================================================
# TAB 6: DIAGNOSTICS
# ============================================================
with tabs[5]:
    st.header("🔬 Diagnostics")

    if not st.session_state["history"]:
        st.info("Simulate at least one season to see diagnostics.")
    else:
        st.subheader("GRG Condition Check (Luck-Driven Ceiling)")
        st.caption(
            "Teams with Current ≥ 90, rolling 5-season win% ≤ 0.45, and zero titles "
            "in that window. Ideally this list is empty — the target cap should prevent it."
        )
        flagged = check_grg_condition(
            st.session_state["history"],
            st.session_state["GLOBAL_RATINGS"],
        )
        if flagged:
            st.warning(f"{len(flagged)} team(s) flagged:")
            st.dataframe(pd.DataFrame(flagged), hide_index=True, use_container_width=True)
        else:
            st.success("No GRG-shaped teams detected.")

        st.divider()

        st.subheader("Dynasty Condition Check (Trapped Dynasties)")
        st.caption(
            "Teams with ≥3 titles in the last 10 seasons but Current < 95. Ideally "
            "this list is empty — earned momentum should let dynasties reach 95+."
        )
        flagged_dyn = check_dynasty_condition(
            st.session_state["history"],
            st.session_state["GLOBAL_RATINGS"],
        )
        if flagged_dyn:
            st.warning(f"{len(flagged_dyn)} team(s) flagged:")
            st.dataframe(pd.DataFrame(flagged_dyn), hide_index=True, use_container_width=True)
        else:
            st.success("No trapped dynasties detected.")

        st.divider()

        st.subheader("Per-Season Diagnostics (last 10 seasons)")
        recent = st.session_state["history"][-10:]
        diag_rows = []
        for h in recent:
            diag = h.get("Diagnostics", {})
            for t in TEAMS:
                if t not in diag:
                    continue
                d = diag[t]
                diag_rows.append({
                    "Season": h["Season"],
                    "Team": t,
                    "Core": d.get("core"),
                    "Target": d.get("target"),
                    "Form": d.get("form"),
                    "Rolling Win%": d.get("rolling_win_pct"),
                    "Results Implied": d.get("results_implied"),
                    "Raw Score": d.get("raw_score"),
                    "New Overall": d.get("new_overall"),
                })
        if diag_rows:
            df_diag = pd.DataFrame(diag_rows)
            teams_sel = st.multiselect(
                "Filter teams",
                sorted(TEAMS),
                default=["NTL", "SPH", "TOR", "TRN"],
                key="diag_team_filter",
            )
            if teams_sel:
                df_diag = df_diag[df_diag["Team"].isin(teams_sel)]
            st.dataframe(df_diag, hide_index=True, use_container_width=True)
        else:
            st.info("No diagnostics stored yet (simulate a new season to populate).")

        st.divider()

        st.subheader("League Distribution")
        vals = [st.session_state["GLOBAL_RATINGS"][t].Overall for t in TEAMS]
        import statistics
        st.write({
            "Mean": round(statistics.mean(vals), 2),
            "Stdev": round(statistics.stdev(vals), 2),
            "Min": round(min(vals), 2),
            "Max": round(max(vals), 2),
            "Count >= 99": sum(1 for v in vals if v >= 99),
            "Count <= 45": sum(1 for v in vals if v <= 45),
        })
        st.caption(
            "Target: mean 82.0, stdev 12.0. Count>=99 should be 0–2 (dynasties only); "
            "Count<=45 should be 0–1 (no black hole)."
        )

        st.divider()

        st.subheader("Tuning Knobs")
        st.json({
            "results_pull_rate": CYCLE_CFG["results_pull_rate"],
            "results_window": CYCLE_CFG["results_window"],
            "results_map_mean": CYCLE_CFG["results_map_mean"],
            "results_map_slope": CYCLE_CFG["results_map_slope"],
            "results_map_lo": CYCLE_CFG["results_map_lo"],
            "results_map_hi": CYCLE_CFG["results_map_hi"],
            "drift_rate": CYCLE_CFG["drift_rate"],
            "target_mean": CYCLE_CFG["target_mean"],
            "target_stdev": CYCLE_CFG["target_stdev"],
            "target_floor": CYCLE_CFG["target_floor"],
            "target_ceiling": CYCLE_CFG["target_ceiling"],
            "form_decay": CYCLE_CFG["form_decay"],
            "form_cap": CYCLE_CFG["form_cap"],
            "hard_floor": CYCLE_CFG["hard_floor"],
            "hard_ceiling": CYCLE_CFG["hard_ceiling"],
        })
