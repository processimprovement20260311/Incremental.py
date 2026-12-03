import streamlit as st
import pandas as pd
import json
import hashlib
import random
import io
import zipfile
from dataclasses import dataclass
from datetime import date, timedelta

# ============================================================
# 1. ENGINE CORE
# ============================================================
Q_HALF = 12

@dataclass
class Ratings:
    OFF: float
    DEF: float
    SPT: float
    Overall: float

MASK64 = (1 << 64) - 1
def _rotl(x, k): return ((x << k) | (x >> (64 - k))) & MASK64

class Xoshiro:
    def __init__(self, seed):
        s, z = [], seed & MASK64
        for _ in range(4):
            z = (z + 0x9E3779B97F4A7C15) & MASK64
            x = z; x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & MASK64
            x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & MASK64
            x = x ^ (x >> 31); s.append(x & MASK64)
        self.s = s
    def _next64(self):
        s = self.s; r = (_rotl((s[1]*5) & MASK64, 7) * 9) & MASK64; t = (s[1] << 17) & MASK64
        s[2] ^= s[0]; s[3] ^= s[1]; s[1] ^= s[2]; s[0] ^= s[3]; s[2] ^= t; s[3] = _rotl(s[3], 45)
        return r
    def next_float(self): return (self._next64() >> 11) / float(1 << 53)
    def next_int(self, lo, hi): return lo + int(self.next_float() * (hi - lo + 1))

def subseed(master, label):
    return int.from_bytes(hashlib.sha256(f"{master}:{label}".encode()).digest()[:8], "big") & MASK64

class SubStreams:
    def __init__(self, seed):
        self.streams = {l: Xoshiro(subseed(seed, l)) for l in ["league_games", "cup_draw", "cup_games", "soe_draw", "soe_games", "playoff_games", "overtime"]}
    def get(self, l): return self.streams[l]

def clamp(x, lo, hi): return min(max(x, lo), hi)
def rhu(x): return int(x + 0.5) if x >= 0 else -int(-x + 0.5)

TEAMS = ["JRD", "TAY", "BRE", "BRK", "STF", "ASH", "RSN", "TRN", "SZE", "BRN", "HIL", "ANG", "OLV", "TOR", "ADR", "AND", "KEL", "CAS", "GNN", "KRS", "CRT", "KAT", "LXI", "HAL", "AMB", "JLN", "SRA", "RCH", "RLY", "NTL", "GRG", "SPH"]

RAW_RATINGS = {
    "STF": {"OFF": 91, "DEF": 99, "SPT": 91}, "BRK": {"OFF": 91, "DEF": 99, "SPT": 94}, "JRD": {"OFF": 97, "DEF": 92, "SPT": 95},
    "TAY": {"OFF": 97, "DEF": 92, "SPT": 95}, "BRE": {"OFF": 94, "DEF": 95, "SPT": 95}, "ASH": {"OFF": 96, "DEF": 94, "SPT": 91},
    "TRN": {"OFF": 93, "DEF": 94, "SPT": 94}, "RSN": {"OFF": 92, "DEF": 95, "SPT": 90}, "SZE": {"OFF": 89, "DEF": 91, "SPT": 90},
    "BRN": {"OFF": 87, "DEF": 87, "SPT": 90}, "AND": {"OFF": 86, "DEF": 87, "SPT": 81}, "ANG": {"OFF": 88, "DEF": 88, "SPT": 84},
    "HIL": {"OFF": 86, "DEF": 89, "SPT": 75}, "TOR": {"OFF": 87, "DEF": 80, "SPT": 90}, "CAS": {"OFF": 86, "DEF": 83, "SPT": 79},
    "ADR": {"OFF": 83, "DEF": 86, "SPT": 73}, "KRS": {"OFF": 78, "DEF": 83, "SPT": 80}, "OLV": {"OFF": 84, "DEF": 82, "SPT": 80},
    "GNN": {"OFF": 77, "DEF": 86, "SPT": 81}, "LXI": {"OFF": 81, "DEF": 76, "SPT": 79}, "SPH": {"OFF": 79, "DEF": 79, "SPT": 75},
    "NTL": {"OFF": 74, "DEF": 81, "SPT": 75}, "JLN": {"OFF": 82, "DEF": 69, "SPT": 82}, "RCH": {"OFF": 74, "DEF": 80, "SPT": 75},
    "HAL": {"OFF": 87, "DEF": 87, "SPT": 90}, "SRA": {"OFF": 79, "DEF": 66, "SPT": 77}, "AMB": {"OFF": 69, "DEF": 72, "SPT": 74},
    "CRT": {"OFF": 69, "DEF": 69, "SPT": 75}, "KEL": {"OFF": 72, "DEF": 66, "SPT": 76}, "KAT": {"OFF": 67, "DEF": 73, "SPT": 79},
    "RLY": {"OFF": 69, "DEF": 61, "SPT": 75}, "GRG": {"OFF": 69, "DEF": 67, "SPT": 69}
}

BASE_RATINGS = {team: Ratings(s["OFF"], s["DEF"], s["SPT"], round((s["OFF"]*3 + s["DEF"]*3 + s["SPT"]) / 7, 2)) for team, s in RAW_RATINGS.items()}

EXPECTED_RANKS = {}
sorted_teams = sorted(TEAMS, key=lambda t: BASE_RATINGS[t].Overall, reverse=True)
for i, team in enumerate(sorted_teams): EXPECTED_RANKS[team] = i + 1

BOTTOM_8 = set(sorted_teams[-8:])

# ============================================================
# 2. SIMULATION
# ============================================================
@st.cache_data
def load_master_schedule(filepath="masterschedule.json"):
    import os
    # This will print all files in the current directory to the Streamlit Cloud logs
    print("FILES IN DIRECTORY:", os.listdir())
    
    with open(filepath, "r") as f: 
        return json.load(f)
def sim_game(home, away, venue, must_win, subs, comp_name, ratings):
    rng = subs.get("league_games")
    hr = ratings[home]; ar = ratings[away]
    hV=rng.next_int(25,75); hX=rng.next_int(30,70); hG=rng.next_int(20,80); hC=rng.next_int(30,70)
    aV=rng.next_int(25,75); aX=rng.next_int(30,70); aG=rng.next_int(20,80); aC=rng.next_int(30,70)
    hQ=rng.next_int(-Q_HALF,Q_HALF)+rng.next_int(-Q_HALF,Q_HALF)
    aQ=rng.next_int(-Q_HALF,Q_HALF)+rng.next_int(-Q_HALF,Q_HALF)
    hMb = clamp(50 + (hr.OFF - ar.DEF)/3, 30, 70); aMb = clamp(50 + (ar.OFF - hr.DEF)/3, 30, 70)
    hP = 0.70*hr.Overall + 0.12*hV + 0.08*((hMb+hX)/2) + 0.05*hG + 0.05*hC
    aP = 0.70*ar.Overall + 0.12*aV + 0.08*((aMb+aX)/2) + 0.05*aG + 0.05*aC
    hBoost = 2 if venue == "home" else 0
    hs = rhu(max(24 + 0.4*((hP+hBoost) - 73) + hQ, 0)); as_ = rhu(max(24 + 0.4*(aP - 73) + aQ, 0))
    winner = None
    if hs > as_: winner = home
    elif as_ > hs: winner = away
    elif must_win:
        orng = subs.get("overtime"); poss = (orng.next_int(0, 1) == 0)
        while True:
            adj = (hP+hBoost) if poss else aP
            if orng.next_float() < clamp((24 + 0.4*((adj-5) - 73))/48, 0, 1):
                pts = 6 if orng.next_float() < 0.60 else (3 if orng.next_float() < 0.98 else 2)
                if poss: hs += pts; winner = home
                else: as_ += pts; winner = away
                break
            poss = not poss
    return {"home_team": home, "away_team": away, "home_score": hs, "away_score": as_, "winner": winner, "competition": comp_name}

def compute_league_table(results):
    table = {t: {"pts": 0, "gd": 0, "gf": 0, "w": 0, "d": 0, "l": 0, "away_pts": 0, "h2h": {}} for t in TEAMS}
    for r in results:
        h, a = r["home_team"], r["away_team"]; hs, as_ = r["home_score"], r["away_score"]
        table[h]["gf"] += hs; table[h]["gd"] += hs - as_; table[a]["gf"] += as_; table[a]["gd"] += as_ - hs; table[a]["away_pts"] += as_
        h2h = table[h]["h2h"].setdefault(a, {"pts": 0, "gd": 0}); h2h["pts"] += 3 if hs > as_ else (1 if hs == as_ else 0); h2h["gd"] += hs - as_
        h2h2 = table[a]["h2h"].setdefault(h, {"pts": 0, "gd": 0}); h2h2["pts"] += 3 if as_ > hs else (1 if hs == as_ else 0); h2h2["gd"] += as_ - hs
        if hs > as_: table[h]["pts"] += 3; table[a]["l"] += 1
        elif as_ > hs: table[a]["pts"] += 3; table[h]["l"] += 1
        else: table[h]["pts"] += 1; table[a]["pts"] += 1
    by_pts = {}
    for t in TEAMS: by_pts.setdefault(table[t]["pts"], []).append(t)
    ranked = []
    for pts in sorted(by_pts.keys(), reverse=True):
        grp = by_pts[pts]
        if len(grp) > 1: grp.sort(key=lambda x: (-sum(table[x]["h2h"].get(o, {"pts": 0})["pts"] for o in grp if o != x), -table[x]["gd"], -table[x]["away_pts"]))
        ranked.extend(grp)
    return ranked, table

# ============================================================
# 3. TOURNAMENTS
# ============================================================
def sim_cup(subs, ratings):
    t_list = TEAMS[:]; draw_rng = subs.get("cup_draw")
    for i in range(len(t_list)-1, 0, -1):
        j = draw_rng.next_int(0, i); t_list[i], t_list[j] = t_list[j], t_list[i]
    groups = [t_list[i*4:(i+1)*4] for i in range(8)]
    winners, runners = [], []
    for grp in groups:
        pts = {x: 0 for x in grp}; gd = {x: 0 for x in grp}
        for i in range(4):
            for j in range(4):
                if i != j:
                    r = sim_game(grp[i], grp[j], "home", False, subs, "cup_group", ratings)
                    gd[grp[i]] += r["home_score"] - r["away_score"]; gd[grp[j]] += r["away_score"] - r["home_score"]
                    if r["winner"] == grp[i]: pts[grp[i]] += 3
                    elif r["winner"] == grp[j]: pts[grp[j]] += 3
                    else: pts[grp[i]] += 1; pts[grp[j]] += 1
        ordered = sorted(grp, key=lambda x: (-pts[x], -gd[x])); winners.append(ordered[0]); runners.append(ordered[1])
    seeds = winners + runners
    def play_bo7(hi, lo):
        wins = {hi: 0, lo: 0}
        for g in range(7):
            r = sim_game(hi, lo, "home", True, subs, "cup_knockout", ratings); wins[r["winner"]] += 1
        return hi if wins[hi] > wins[lo] else lo
    r16 = [play_bo7(seeds[i], seeds[15-i]) for i in range(8)]
    qf = [play_bo7(r16[a], r16[b]) for a,b in [(0,7),(3,4),(1,6),(2,5)]]
    sf = [play_bo7(qf[0], qf[1]), play_bo7(qf[2], qf[3])]
    return sim_game(sf[0], sf[1], "neutral", True, subs, "cup_final", ratings)

def sim_soe(subs, ratings):
    t = TEAMS[:]; draw_rng = subs.get("soe_draw")
    for i in range(len(t)-1, 0, -1):
        j = draw_rng.next_int(0, i); t[i], t[j] = t[j], t[i]
    def play_2leg(t1, t2):
        r1 = sim_game(t1, t2, "home", False, subs, "soe_r32", ratings); r2 = sim_game(t2, t1, "home", False, subs, "soe_r32", ratings)
        a1 = r1["home_score"] + r2["away_score"]; a2 = r1["away_score"] + r2["home_score"]
        if a1 > a2: return t1
        if a2 > a1: return t2
        return sim_game(t2, t1, "home", True, subs, "soe_r32", ratings)["winner"]
    r32 = [play_2leg(t[i*2], t[i*2+1]) for i in range(16)]
    r16 = [play_2leg(r32[i*2], r32[i*2+1]) for i in range(8)]
    qf = [play_2leg(r16[i*2], r16[i*2+1]) for i in range(4)]
    sf = [play_2leg(qf[i*2], qf[i*2+1]) for i in range(2)]
    return sim_game(sf[0], sf[1], "neutral", True, subs, "soe_final", ratings)

def sim_playoffs(ranked, cup_champ, soe_champ, subs, ratings):
    champs = []
    for c in [ranked[0], cup_champ, soe_champ]:
        if c not in champs: champs.append(c)
    fmt = "13-Team" if ranked[0] == cup_champ else "14-Team"
    seeds = {i + 1: c for i, c in enumerate(champs)}
    wc_seed = len(champs) + 1; total = 14 if fmt == "14-Team" else 13
    available = [x for x in ranked if x not in seeds.values()]
    for i, x in enumerate(available[:total - len(champs) - 1]): seeds[wc_seed + 1 + i] = x
    wc_pool = [x for x in ranked if x not in seeds.values()]
    seeds[wc_seed] = wc_pool[subs.get("playoff_games").next_int(0, len(wc_pool)-1)]
    pairs = ([(3+i, 14-i) for i in range(6)] if fmt == "14-Team" else [(2+i, 13-i) for i in range(6)])
    wc_winners = [sim_game(seeds[hi], seeds[lo], "home", True, subs, "playoff_wc", ratings)["winner"] for hi, lo in pairs]
    seed_lk = {v: k for k, v in seeds.items()}
    if fmt == "14-Team":
        div_teams = [seeds[1], seeds[2]] + wc_winners; srt = sorted(div_teams, key=lambda x: seed_lk[x])
        div_winners = [sim_game(srt[i], srt[7-i], "home", True, subs, "playoff_div", ratings)["winner"] for i in range(4)]
    else:
        srt = sorted(wc_winners, key=lambda x: seed_lk[x])
        div_winners = [seeds[1]] + [sim_game(srt[i], srt[5-i], "home", True, subs, "playoff_div", ratings)["winner"] for i in range(3)]
    srt = sorted(div_winners, key=lambda x: seed_lk[x])
    bc_winners = [sim_game(srt[0], srt[3], "home", True, subs, "playoff_bc", ratings)["winner"], sim_game(srt[1], srt[2], "home", True, subs, "playoff_bc", ratings)["winner"]]
    return sim_game(bc_winners[0], bc_winners[1], "neutral", True, subs, "playoff_sb", ratings)

# ============================================================
# 4. RATING EVOLUTION (BENCHMARK ANCHOR + TIERS)
# ============================================================
def evolve_ratings(ranked, cup_champ, soe_champ, sb_champ, current_ratings):
    final_ratings = {}
    final_deltas = {}
    
    for rank_idx, team in enumerate(ranked):
        actual_rank = rank_idx + 1
        base_rating = BASE_RATINGS[team].Overall
        expected_rank = EXPECTED_RANKS[team]
        
        adjustment = 0.0
        
        # Standings Reward
        if actual_rank == 1: adjustment += 1.5
        elif actual_rank == 2: adjustment += 1.0
        elif actual_rank == 3: adjustment += 0.75
        elif actual_rank <= 10: adjustment += 0.25
        
        # Expectation Bonus
        adjustment += (expected_rank - actual_rank) * 0.15
        
        # Phase Bonuses
        phase_bonus = 0.0
        if team == cup_champ: phase_bonus += 1.0
        if team == soe_champ: phase_bonus += 1.0
        if team == sb_champ:  phase_bonus += 3.0
        
        # Tier Multipliers
        tier = 1 if base_rating >= 90 else (2 if base_rating >= 75 else 3)
        if tier == 1: phase_bonus *= 0.6
        elif tier == 3: phase_bonus *= 1.5
        
        adjustment += phase_bonus
        
        # Champion Floor
        is_champion = (team == cup_champ or team == soe_champ or team == sb_champ)
        if is_champion and adjustment < 0.5: adjustment = 0.5
        
        clamped_adj = clamp(adjustment, -4.0, 4.0)
        
        new_overall = clamp(base_rating + clamped_adj, 40.0, 99.0)
        actual_shift = new_overall - base_rating
        final_deltas[team] = actual_shift
        
        final_ratings[team] = Ratings(
            OFF=clamp(BASE_RATINGS[team].OFF + actual_shift, 40, 99),
            DEF=clamp(BASE_RATINGS[team].DEF + actual_shift, 40, 99),
            SPT=clamp(BASE_RATINGS[team].SPT + actual_shift, 40, 99),
            Overall=new_overall
        )
    return final_ratings, final_deltas

# ============================================================
# 5. UI
# ============================================================
st.set_page_config(page_title="LCT Evolving Engine", page_icon="🏈", layout="wide")
st.title("🏈 LCT Evolving Engine")

if 'master_seed' not in st.session_state: st.session_state.master_seed = random.randint(1, 999999)
if 'season' not in st.session_state:
    st.session_state.season = 1
    st.session_state.ratings = BASE_RATINGS
    st.session_state.history = []

try: master_schedule = load_master_schedule()
except Exception as e:
    st.error(f"Could not load `masterschedule.json`: {e}"); st.stop()

with st.sidebar:
    st.header("Career Settings")
    st.info(f"**Master Seed:** `{st.session_state.master_seed}`")
    if st.button("🔄 Start New Career", use_container_width=True):
        st.session_state.master_seed = random.randint(1, 999999)
        st.session_state.season = 1; st.session_state.ratings = BASE_RATINGS; st.session_state.history = []; st.rerun()
    st.markdown("---")
    sim_count = st.number_input("Seasons to Simulate", min_value=1, max_value=1000, value=1, step=1)
    if st.button(f"▶️ Simulate {sim_count} Seasons", type="primary", use_container_width=True):
        progress_bar = st.progress(0); status_text = st.empty()
        for i in range(sim_count):
            season = st.session_state.season
            status_text.write(f"Simulating Season {season}...")
            subs = SubStreams(st.session_state.master_seed + season)
            season_sched = master_schedule[str(((season - 1) % 31) + 1)]
            
            league_results = [sim_game(g["home"], g["away"], g["venue"], False, subs, "league", st.session_state.ratings) for g in season_sched]
            ranked, table = compute_league_table(league_results)
            
            cup_final = sim_cup(subs, st.session_state.ratings); cup_champ = cup_final["winner"]
            soe_final = sim_soe(subs, st.session_state.ratings); soe_champ = soe_final["winner"]
            sb_final = sim_playoffs(ranked, cup_champ, soe_champ, subs, st.session_state.ratings); sb_champ = sb_final["winner"]
            
            new_ratings, deltas = evolve_ratings(ranked, cup_champ, soe_champ, sb_champ, st.session_state.ratings)
            
            st.session_state.history.append({
                "Season": season, "League Champ": ranked[0], "Cup Champ": cup_champ, "SOE Champ": soe_champ, "SB Champ": sb_champ,
                "Deltas": deltas, "Ranked": ranked, "Table": table, "Cup Final": cup_final, "SOE Final": soe_final, "SB Final": sb_final
            })
            st.session_state.ratings = new_ratings; st.session_state.season += 1
            progress_bar.progress((i + 1) / sim_count)
        status_text.success("Simulation Complete!"); st.rerun()

    st.markdown("---"); st.subheader("Current Ratings")
    df_r = pd.DataFrame([{"Team": k, "Overall": round(v.Overall, 2), "Base": round(BASE_RATINGS[k].Overall, 2)} for k, v in st.session_state.ratings.items()])
    st.dataframe(df_r.sort_values("Overall", ascending=False), hide_index=True, use_container_width=True)

if not st.session_state.history:
    st.info("Configure settings and click Simulate.")
else:
    tabs = st.tabs(["Recent Results", "Historical Archive", "Analytics Dashboard", "Download Data"])
    
    with tabs[0]:
        last = st.session_state.history[-1]
        st.header(f"Season {last['Season']} Results")
        c1, c2 = st.columns(2)
        with c1: st.success(f"🏆 Super Bowl: **{last['SB Champ']}**"); st.info(f"🥇 League: **{last['League Champ']}**")
        with c2: st.info(f"🥈 Cup: **{last['Cup Champ']}**"); st.info(f"🥉 SOE: **{last['SOE Champ']}**")
        df_f = [{"Rank": i+1, "Team": t, "Pts": last["Table"][t]["pts"], "Rating Change": round(last["Deltas"][t], 2)} for i, t in enumerate(last["Ranked"])]
        st.dataframe(pd.DataFrame(df_f), hide_index=True, use_container_width=True)
        
    with tabs[1]:
        st.header("📚 Historical Archive")
        archive_view = st.radio("View", ["Season by Season", "Team Profile"], horizontal=True)
        if archive_view == "Season by Season":
            sel_season = st.selectbox("Select Season", sorted([h["Season"] for h in st.session_state.history], reverse=True))
            h = next(x for x in st.session_state.history if x["Season"] == sel_season)
            t1, t2, t3, t4 = st.tabs(["League Standings", "Cup", "SOE", "Playoffs"])
            with t1: st.dataframe(pd.DataFrame([{"Rank": i+1, "Team": t, "Pts": h["Table"][t]["pts"]} for i, t in enumerate(h["Ranked"])]), hide_index=True, use_container_width=True)
            with t2: st.write(f"Cup Final: **{h['Cup Final']['winner']}** ({h['Cup Final']['home_team']} {h['Cup Final']['home_score']} - {h['Cup Final']['away_score']} {h['Cup Final']['away_team']})")
            with t3: st.write(f"SOE Final: **{h['SOE Final']['winner']}** ({h['SOE Final']['home_team']} {h['SOE Final']['home_score']} - {h['SOE Final']['away_score']} {h['SOE Final']['away_team']})")
            with t4: st.write(f"Super Bowl: **{h['SB Final']['winner']}** ({h['SB Final']['home_team']} {h['SB Final']['home_score']} - {h['SB Final']['away_score']} {h['SB Final']['away_team']})")
        else:
            sel_team = st.selectbox("Select Team", sorted(TEAMS))
            profile_data = []
            for h in st.session_state.history:
                rank = h["Ranked"].index(sel_team) + 1; delta = h["Deltas"][sel_team]
                cups = [c for c, t in [("League", h["League Champ"]), ("Cup", h["Cup Champ"]), ("SOE", h["SOE Champ"]), ("SB", h["SB Champ"])] if t == sel_team]
                profile_data.append({"Season": h["Season"], "League Rank": rank, "Rating Change": round(delta, 2), "Championships": ", ".join(cups) if cups else "-"})
            st.dataframe(pd.DataFrame(profile_data), hide_index=True, use_container_width=True)

    with tabs[2]:
        st.header("📊 Analytics Dashboard")
        roi_data = []
        for team in TEAMS:
            wins = [sum(1 for h in st.session_state.history if h[k] == team) for k in ["League Champ", "Cup Champ", "SOE Champ", "SB Champ"]]
            total = sum(wins); net = st.session_state.ratings[team].Overall - BASE_RATINGS[team].Overall
            roi_data.append({"Team": team, "Base": round(BASE_RATINGS[team].Overall, 2), "Final": round(st.session_state.ratings[team].Overall, 2), "Net": round(net, 2), "Lg": wins[0], "Cup": wins[1], "SOE": wins[2], "SB": wins[3], "Total": total, "ROI": round(net / total, 2) if total > 0 else 0})
        st.dataframe(pd.DataFrame(roi_data).sort_values("Total", ascending=False), hide_index=True, use_container_width=True)

    with tabs[3]:
        st.header("📥 Download Data")
        if st.button("Generate CSV ZIP File"):
            df_sum = pd.DataFrame([{"Season": h["Season"], "League": h["League Champ"], "Cup": h["Cup Champ"], "SOE": h["SOE Champ"], "SB": h["SB Champ"]} for h in st.session_state.history])
            df_std = pd.DataFrame([{"Season": h["Season"], "Rank": i+1, "Team": t, "Pts": h["Table"][t]["pts"], "Change": h["Deltas"][t]} for h in st.session_state.history for i, t in enumerate(h["Ranked"])])
            df_gm = pd.DataFrame([{"Season": h["Season"], "Phase": p, "Home": h[p]["home_team"], "HomeScore": h[p]["home_score"], "Away": h[p]["away_team"], "AwayScore": h[p]["away_score"], "Winner": h[p]["winner"]} for h in st.session_state.history for p in ["Cup Final", "SOE Final", "SB Final"]])
            zip_buffer = io.BytesIO()
            with zipfile.ZipFile(zip_buffer, "a", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("Summary.csv", df_sum.to_csv(index=False)); zf.writestr("Standings.csv", df_std.to_csv(index=False)); zf.writestr("Finals.csv", df_gm.to_csv(index=False))
            st.download_button(label="⬇️ Download ZIP", data=zip_buffer.getvalue(), file_name="lct_history.zip", mime="application/zip")
