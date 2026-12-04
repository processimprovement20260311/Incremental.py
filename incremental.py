import time
import hashlib
import json
import os
from dataclasses import dataclass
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

@dataclass
class Ratings:
    OFF: float
    DEF: float
    SPT: float
    Overall: float

RAW_RATINGS = {
    "STF": {"OFF":91,"DEF":99,"SPT":91}, "BRK": {"OFF":91,"DEF":99,"SPT":94},
    "JRD": {"OFF":97,"DEF":92,"SPT":95}, "TAY": {"OFF":97,"DEF":92,"SPT":95},
    "BRE": {"OFF":94,"DEF":95,"SPT":95}, "ASH": {"OFF":96,"DEF":94,"SPT":91},
    "TRN": {"OFF":93,"DEF":94,"SPT":94}, "RSN": {"OFF":92,"DEF":95,"SPT":90},
    "SZE": {"OFF":89,"DEF":91,"SPT":90}, "BRN": {"OFF":87,"DEF":89,"SPT":90},
    "AND": {"OFF":86,"DEF":89,"SPT":81}, "ANG": {"OFF":88,"DEF":85,"SPT":84},
    "HIL": {"OFF":86,"DEF":89,"SPT":75}, "TOR": {"OFF":87,"DEF":80,"SPT":90},
    "CAS": {"OFF":86,"DEF":83,"SPT":79}, "ADR": {"OFF":83,"DEF":86,"SPT":73},
    "KRS": {"OFF":78,"DEF":83,"SPT":80}, "OLV": {"OFF":84,"DEF":82,"SPT":80},
    "GNN": {"OFF":77,"DEF":86,"SPT":81}, "LXI": {"OFF":81,"DEF":76,"SPT":79},
    "SPH": {"OFF":79,"DEF":79,"SPT":75}, "NTL": {"OFF":74,"DEF":81,"SPT":75},
    "JLN": {"OFF":82,"DEF":69,"SPT":82}, "RCH": {"OFF":74,"DEF":80,"SPT":75},
    "HAL": {"OFF":84,"DEF":88,"SPT":90}, "SRA": {"OFF":79,"DEF":66,"SPT":77},
    "AMB": {"OFF":69,"DEF":72,"SPT":74}, "CRT": {"OFF":69,"DEF":69,"SPT":75},
    "KEL": {"OFF":72,"DEF":66,"SPT":76}, "KAT": {"OFF":67,"DEF":73,"SPT":79},
    "RLY": {"OFF":69,"DEF":61,"SPT":75}, "GRG": {"OFF":69,"DEF":73,"SPT":79}
}

BASE_RATINGS = {
    t: Ratings(
        v["OFF"], v["DEF"], v["SPT"],
        round((v["OFF"]*3 + v["DEF"]*3 + v["SPT"])/7, 2)
    ) for t, v in RAW_RATINGS.items()
}

TEAMS = list(BASE_RATINGS)

# ============================================================
# RANDOM NUMBER GENERATOR
# ============================================================
def rotl(x, k):
    return ((x << k) | (x >> (64-k))) & MASK64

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
        r = (rotl((s[1]*5)&MASK64, 7)*9)&MASK64
        t = (s[1]<<17)&MASK64
        s[2] ^= s[0]
        s[3] ^= s[1]
        s[1] ^= s[2]
        s[0] ^= s[3]
        s[2] ^= t
        s[3] = rotl(s[3], 45)
        return r

    def next_float(self):
        return (self.next64() >> 11)/float(1<<53)

    def next_int(self, lo, hi):
        return lo + int(self.next_float()*(hi-lo+1))

def subseed(master, label):
    h = hashlib.sha256(f"{master}:{label}".encode()).digest()
    return int.from_bytes(h[:8], "big") & MASK64

class SubStreams:
    def __init__(self, seed):
        self.streams = {
            l: Xoshiro(subseed(seed, l)) for l in [
                "league_schedule","league_games","cup_draw","cup_games",
                "soe_draw","soe_games","playoff_games","tiebreaks",
                "wildcard","overtime","hac_games","hac_draw"
            ]
        }

    def get(self, label):
        return self.streams[label]

def substream_shuffle(seq, rng):
    for i in range(len(seq)-1, 0, -1):
        j = rng.next_int(0, i)
        seq[i], seq[j] = seq[j], seq[i]
    return seq

# ============================================================
# GAME ENGINE
# ============================================================
COMP_STREAM_MAP = {
    "league":"league_games", "cup_group":"cup_games",
    "cup_knockout":"cup_games", "cup_final":"cup_games", "soe_r32":"soe_games",
    "soe_final":"soe_games", "playoff_wc":"playoff_games",
    "playoff_div":"playoff_games", "playoff_bracket":"playoff_games",
    "super_bowl":"playoff_games"
}

def clamp(x, lo, hi):
    return min(max(x, lo), hi)

def rhu(x):
    return int(x+0.5) if x >= 0 else -int(-x+0.5)

def weather_o_modifier(weather):
    return {
        "Clear":0, "Extreme Rain":-15, "Heavy Snow":-25,
        "Heavy Winds":-15, "Extreme Cold":-20
    }[weather]

def apply_weather_to_ratings(weather, hr, ar):
    mod = weather_o_modifier(weather)
    h = Ratings(
        max(1,hr.OFF+mod), max(1,hr.DEF+mod),
        hr.SPT, max(1,hr.Overall+mod)
    )
    a = Ratings(
        max(1,ar.OFF+mod), max(1,ar.DEF+mod),
        ar.SPT, max(1,ar.Overall+mod)
    )
    return h, a

def is_marquee_game(comp, rnd, game_date):
    return (
        comp in {"cup_final","soe_final","super_bowl"} or
        (comp=="league" and game_date==MARQUEE_OPENER_DATE)
    )

def sim_game(home, away, venue, must_win, subs, comp, rnd, game_date, ratings, season, forced_weather=None):
    rng = subs.get(COMP_STREAM_MAP.get(comp,"league_games"))
    
    if is_marquee_game(comp,rnd,game_date):
        weather = "Clear"
    elif forced_weather and forced_weather != "Random":
        weather = forced_weather
    else:
        r = rng.next_float()
        weather = (
            "Clear" if r<0.77 else
            "Extreme Rain" if r<0.82 else
            "Heavy Snow" if r<0.87 else
            "Heavy Winds" if r<0.92 else
            "Extreme Cold"
        )
    
    hr, ar = apply_weather_to_ratings(weather, ratings[home], ratings[away])
    
    hV=rng.next_int(25,75)
    hX=rng.next_int(30,70)
    hG=rng.next_int(20,80)
    hC=rng.next_int(30,70)
    
    aV=rng.next_int(25,75)
    aX=rng.next_int(30,70)
    aG=rng.next_int(20,80)
    aC=rng.next_int(30,70)
    
    hQ=rng.next_int(-Q_HALF,Q_HALF)+rng.next_int(-Q_HALF,Q_HALF)
    aQ=rng.next_int(-Q_HALF,Q_HALF)+rng.next_int(-Q_HALF,Q_HALF)
    
    hMb=clamp(50+(hr.OFF-ar.DEF)/3,30,70)
    aMb=clamp(50+(ar.OFF-hr.DEF)/3,30,70)
    
    hM=(hMb+hX)/2
    aM=(aMb+aX)/2
    
    hP=0.70*hr.Overall+0.12*hV+0.08*hM+0.05*hG+0.05*hC
    aP=0.70*ar.Overall+0.12*aV+0.08*aM+0.05*aG+0.05*aC
    
    hBoost=2 if venue=="home" else 0
    
    hAdj=hP+hBoost
    aAdj=aP
    
    hs=rhu(max(24+0.4*(hAdj-73)+hQ,0))
    ass=rhu(max(24+0.4*(aAdj-73)+aQ,0))
    
    winner=None
    ot=False
    
    if hs>ass:
        winner=home
    elif ass>hs:
        winner=away
    elif must_win:
        ot=True
        orng=subs.get("overtime")
        possessor_home=(orng.next_int(0,1)==0)
        
        while True:
            adj=hAdj if possessor_home else aAdj
            eot=24+0.4*((adj-5)-73)
            pr=clamp(eot/48,0,1)
            
            if orng.next_float()<pr:
                t=orng.next_float()
                pts=6 if t<0.60 else (3 if t<0.98 else 2)
                
                if possessor_home:
                    hs+=pts
                    winner=home
                else:
                    ass+=pts
                    winner=away
                break
            
            possessor_home=not possessor_home
            
    return {
        "home_team":home,
        "away_team":away,
        "home_score":hs,
        "away_score":ass,
        "winner":winner,
        "went_to_overtime":ot,
        "weather":weather,
        "competition":comp,
        "round":rnd,
        "date":game_date
    }

# ============================================================
# LEAGUE SCHEDULE
# ============================================================
def circle_method_rounds(teams):
    arr=teams[:]
    rounds=[]
    
    for r in range(len(teams)-1):
        pairs=[
            (arr[i],arr[len(teams)-1-i])
            for i in range(len(teams)//2)
        ]
        rounds.append(pairs)
        arr=[arr[0]]+[arr[-1]]+arr[1:-1]
    
    return rounds

def build_master_schedule(teams):
    base=circle_method_rounds(teams)
    oriented=[]
    
    for ri,pairs in enumerate(base):
        games=[]
        for a,b in pairs:
            games.append(
                (a,b) if (ri+teams.index(a))%2==0 else (b,a)
            )
        oriented.append(games)
    
    return {"teams":teams,"base_rounds":oriented}

def load_or_build_master_schedule(teams):
    if os.path.exists(MASTER_SCHEDULE_PATH):
        try:
            with open(MASTER_SCHEDULE_PATH) as f:
                data=json.load(f)
            if data.get("teams")==teams:
                return data
        except Exception:
            pass
            
    data=build_master_schedule(teams)
    
    with open(MASTER_SCHEDULE_PATH,"w") as f:
        json.dump(data,f,indent=2)
    
    return data

def build_league_season_schedule(master, season_num, defending_champ=None):
    teams=master["teams"]
    base=master["base_rounds"]
    
    nso_idx=(season_num-1)%31
    regular=[(nso_idx+k)%31 for k in range(1,31)]
    
    schedule=[]
    
    for rn,bi in enumerate(regular,start=1):
        for h,a in base[bi]:
            schedule.append({
                "round":rn,"home":h,"away":a,"venue":"home"
            })
    
    for h,a in base[nso_idx]:
        schedule.append({
            "round":31,"home":h,"away":a,"venue":"neutral"
        })
        schedule.append({
            "round":32,"home":a,"away":h,"venue":"neutral"
        })
    
    for rn,bi in enumerate(regular,start=33):
        for h,a in base[bi]:
            schedule.append({
                "round":rn,"home":a,"away":h,"venue":"home"
            })
    
    if season_num>=2 and defending_champ:
        for g in schedule:
            if g["round"]==1 and defending_champ in (g["home"],g["away"]):
                if g["away"]==defending_champ:
                    opponent=g["home"]
                    g["home"],g["away"]=defending_champ,opponent
                    
                    for x in schedule:
                        if x["round"]>=33 and x["home"]==opponent and x["away"]==defending_champ:
                            x["home"],x["away"]=defending_champ,opponent
                            break
                break
    
    counts={t:0 for t in teams}
    
    for g in schedule:
        counts[g["home"]]+=1
        counts[g["away"]]+=1
    
    assert all(v==62 for v in counts.values())
    assert len(schedule)==992
    
    return schedule

def assign_league_dates(schedule, season_num):
    def daterange(start,end):
        out=[]
        while start<=end:
            out.append(start)
            start+=timedelta(days=1)
        return out
    
    Y=2026
    
    r1=[g for g in schedule if g["round"]==1]
    r2=[g for g in schedule if 2<=g["round"]<=30]
    r31=[g for g in schedule if 31<=g["round"]<=32]
    r33=[g for g in schedule if 33<=g["round"]<=61]
    r62=[g for g in schedule if g["round"]==62]
    
    # Governance 2.5: Season 1 uses Master Schedule Round 1 fixture. 
    # Subsequent seasons: defending champ hosts. 
    # If no defending champ (Season 1 or reset), we need to pick a random game from R1
    # instead of defaulting to STF's slot.
    if season_num == 1:
        # Pick a random game from round 1 to be the marquee opener
        opener = random.choice(r1)
    else:
        # Defending champ should already be home due to build_league_season_schedule
        # But just in case, find the game involving the defending champ
        # Actually, build_league_season_schedule ensures the defending champ is home in R1.
        # So we just find the game where they are home.
        # If no defending champ is set for some reason, default to random.
        opener = next((g for g in r1 if g["home"] == getattr(assign_league_dates, 'last_champ', None)), random.choice(r1))

    opener["date"] = "Mar 03"
    
    # Remove the opener from the pool so it doesn't get double-dated
    pool=[g for g in r1 if g is not opener] + r2
    
    window=daterange(date(Y,3,4),date(Y,5,22))
    used={}
    idx=0
    
    for g in pool:
        for attempt in range(len(window)):
            d=window[(idx+attempt)%len(window)]
            key=d.isoformat()
            used.setdefault(key,set())
            
            if g["home"] not in used[key] and g["away"] not in used[key]:
                g["date"]=d.strftime("%b %d")
                used[key].update([g["home"],g["away"]])
                idx=(idx+attempt+1)%len(window)
                break
    
    nso_days=daterange(date(Y,5,23),date(Y,5,26))
    
    for i,g in enumerate(r31):
        g["date"]=nso_days[min(i//8, len(nso_days)-1)].strftime("%b %d")
    
    window=daterange(date(Y,6,1),date(Y,8,26))
    used={}
    idx=0
    
    for g in r33:
        for attempt in range(len(window)):
            d=window[(idx+attempt)%len(window)]
            key=d.isoformat()
            used.setdefault(key,set())
            
            if g["home"] not in used[key] and g["away"] not in used[key]:
                g["date"]=d.strftime("%b %d")
                used[key].update([g["home"],g["away"]])
                idx=(idx+attempt+1)%len(window)
                break
    
    for g in r62:
        g["date"]="Aug 27"
    
    return schedule

# ============================================================
# LEAGUE TABLE
# ============================================================
def compute_league_table(schedule, results, tiebreak_rng=None):
    table={
        t:{
            "pts":0,"gd":0,"gf":0,"w":0,"d":0,"l":0,
            "away_pts":0,"h2h":{}
        }
        for t in TEAMS
    }
    
    for r in results:
        h,a=r["home_team"],r["away_team"]
        hs,ass=r["home_score"],r["away_score"]
        
        if r["competition"]!="league":
            continue
        
        table[h]["gf"]+=hs
        table[h]["gd"]+=hs-ass
        table[a]["gf"]+=ass
        table[a]["gd"]+=ass-hs
        table[a]["away_pts"]+=ass
        
        for team,opponent,score,other in [
            (h,a,hs,ass),(a,h,ass,hs)
        ]:
            item=table[team]["h2h"].setdefault(
                opponent,{"pts":0,"gd":0}
            )
            item["pts"]+=3 if score>other else (1 if score==other else 0)
            item["gd"]+=score-other
        
        if hs>ass:
            table[h]["pts"]+=3
            table[h]["w"]+=1
            table[a]["l"]+=1
        elif ass>hs:
            table[a]["pts"]+=3
            table[a]["w"]+=1
            table[h]["l"]+=1
        else:
            table[h]["pts"]+=1
            table[a]["pts"]+=1
            table[h]["d"]+=1
            table[a]["d"]+=1
    
    groups={}
    
    for t in TEAMS:
        groups.setdefault(table[t]["pts"],[]).append(t)
    
    ranked=[]
    
    for pts in sorted(groups,reverse=True):
        grp=groups[pts]
        
        def h2h_pts(t):
            return sum(table[t]["h2h"].get(o,{"pts":0})["pts"]
                       for o in grp if o!=t)
        
        def h2h_gd(t):
            return sum(table[t]["h2h"].get(o,{"gd":0})["gd"]
                       for o in grp if o!=t)
        
        grp.sort(key=lambda t:(
            -h2h_pts(t),-table[t]["gd"],
            -h2h_gd(t),-table[t]["away_pts"]
        ))
        
        ranked.extend(grp)
    
    return ranked,table

# ============================================================
# SOE TIE RESOLUTION
# ============================================================
def resolve_soe_tie(t1,t2,r1,r2,subs,leg2_date, forced_weather=None):
    a1=r1["home_score"]+r2["away_score"]
    a2=r1["away_score"]+r2["home_score"]
    
    if a1>a2:
        return t1,False,None
    if a2>a1:
        return t2,False,None
    
    if r2["away_score"]>r1["away_score"]:
        return t1,False,None
    if r1["away_score"]>r2["away_score"]:
        return t2,False,None
    
    game=sim_game(
        t2,t1,"home",True,subs,"soe_r32","L2-OT",
        leg2_date,BASE_RATINGS,0,
        forced_weather=forced_weather
    )
    
    return game["winner"],True,game

# ============================================================
# MODE 10 STATE MACHINE
# ============================================================
def game_subs(seed,season,tag,idx):
    return SubStreams( subseed(seed,f"S{season}:{tag}:{idx}") )

def m10_new_state(seed,season_num=1,defending_champ=None, forced_weather=None):
    master=load_or_build_master_schedule(TEAMS)
    
    # Pass defending champ to assign_league_dates so it knows who to make the opener
    assign_league_dates.last_champ = defending_champ
    
    schedule=assign_league_dates(
        build_league_season_schedule(
            master,season_num,defending_champ
        ), season_num
    )
    
    return {
        "run_seed":seed,
        "season":season_num,
        "phase":"league",
        "weather":forced_weather,
        "schedule":schedule,
        "league_results":[],
        "league_next_round":1,
        "cup":None,
        "soe":None,
        "playoffs":None,
        "last_top8": []
    }

def m10_step_league(state,upto_round):
    start=state["league_next_round"]
    
    existing={
        (r["round_num"],r["home_team"],r["away_team"])
        for r in state["league_results"]
    }
    
    for idx,g in enumerate(state["schedule"]):
        rn=g["round"]
        
        if rn<start or rn>upto_round:
            continue
        
        key=(rn,g["home"],g["away"])
        
        if key in existing:
            continue
        
        subs=game_subs(state["run_seed"],state["season"],"L",idx)
        
        r=sim_game(
            g["home"],g["away"],g["venue"],False,subs,
            "league",f"R{rn}",g["date"],BASE_RATINGS,
            state["season"],state["weather"]
        )
        
        r["round_num"]=rn
        state["league_results"].append(r)
    
    state["league_next_round"]=upto_round+1
    
    return state

def m10_league_table(state):
    return compute_league_table( state["schedule"],state["league_results"] )

# ---------------- CUP ----------------
def init_cup(state):
    teams=TEAMS[:]
    draw=SubStreams(
        subseed(state["run_seed"],f"S{state['season']}:cup_draw")
    )
    
    substream_shuffle(teams,draw.get("cup_draw"))
    
    return {
        "groups":[teams[i*4:(i+1)*4] for i in range(8)],
        "stage":"group",
        "group_results":[],
        "group_done":[False]*8,
        "winners":None,
        "runners":None,
        "seeds":None,
        "r16":None,
        "r16_matchups":None,
        "qf":None,
        "qf_matchups":None,
        "sf":None,
        "sf_matchups":None,
        "final":None
    }

def step_cup_group(state,gi):
    cup=state["cup"]
    
    if cup["group_done"][gi]:
        return state
    
    grp=cup["groups"][gi]
    
    for i in range(4):
        for j in range(4):
            if i==j:
                continue
            
            idx=gi*1000+i*4+j
            subs=game_subs(state["run_seed"],state["season"],"CG",idx)
            
            r=sim_game(
                grp[i],grp[j],"home",False,subs,
                "cup_group","G","TBD",BASE_RATINGS,
                state["season"],state["weather"]
            )
            
            r["group"]=chr(65+gi)
            cup["group_results"].append(r)
    
    cup["group_done"][gi]=True
    
    return state

def cup_group_table(cup,gi):
    grp=cup["groups"][gi]
    pts={t:0 for t in grp}
    gd={t:0 for t in grp}
    gf={t:0 for t in grp}
    
    for r in cup["group_results"]:
        if r.get("group")!=chr(65+gi):
            continue
        
        h,a=r["home_team"],r["away_team"]
        hs,ass=r["home_score"],r["away_score"]
        
        gf[h]+=hs
        gf[a]+=ass
        gd[h]+=hs-ass
        gd[a]+=ass-hs
        
        if hs>ass:
            pts[h]+=3
        elif ass>hs:
            pts[a]+=3
        else:
            pts[h]+=1
            pts[a]+=1
    
    ordered=sorted(grp,key=lambda t:(-pts[t],-gd[t],-gf[t]))
    
    return ordered,pts,gd,gf

def finalize_cup_groups(state):
    cup=state["cup"]
    winners=[]
    runners=[]
    
    for gi in range(8):
        ordered,_,_,_=cup_group_table(cup,gi)
        winners.append(ordered[0])
        runners.append(ordered[1])
    
    cup["winners"]=winners
    cup["runners"]=runners
    cup["seeds"]=winners+runners
    cup["stage"]="r16"
    
    # Pre-generate R16 matchups
    seeds=cup["seeds"]
    cup["r16_matchups"]=[
        (seeds[i], seeds[15-i]) for i in range(8)
    ]
    
    return state

def play_bo7(state,hi,lo,tag,idx):
    wins={hi:0,lo:0}
    games=[]
    
    for g in range(7):
        subs=game_subs(
            state["run_seed"],state["season"],tag,idx*10+g
        )
        
        r=sim_game(
            hi,lo,"home",True,subs,"cup_knockout",
            "Bo7","TBD",BASE_RATINGS,state["season"],
            state["weather"]
        )
        
        wins[r["winner"]]+=1
        games.append(r)
    
    winner=hi if wins[hi]>wins[lo] else lo
    
    return {
        "winner":winner,
        "matchup":f"{hi} vs {lo}",
        "series":f"{wins[hi]}-{wins[lo]}",
        "games":games
    }

def step_cup_r16(state):
    cup=state["cup"]
    if cup["r16"] is not None:
        return state
    
    cup["r16"]=[
        play_bo7(state,hi,lo,"C16",i)
        for i,(hi,lo) in enumerate(cup["r16_matchups"])
    ]
    
    # Pre-generate QF matchups
    w=[x["winner"] for x in cup["r16"]]
    # Governance 3.5: QF A = W1 vs W8; QF B = W4 vs W5; QF C = W2 vs W7; QF D = W3 vs W6
    pairs=[(0,7),(3,4),(1,6),(2,5)]
    cup["qf_matchups"]=[
        (w[a], w[b]) for a,b in pairs
    ]
    
    cup["stage"]="qf"
    return state

def step_cup_qf(state):
    cup=state["cup"]
    if cup["qf"] is not None:
        return state
    
    cup["qf"]=[
        play_bo7(state,hi,lo,"CQF",k)
        for k,(hi,lo) in enumerate(cup["qf_matchups"])
    ]
    
    # Pre-generate SF matchups
    w=[x["winner"] for x in cup["qf"]]
    # Governance 3.5: SF1 = QF A vs QF B; SF2 = QF C vs QF D
    cup["sf_matchups"]=[
        (w[0], w[1]),
        (w[2], w[3])
    ]
    
    cup["stage"]="sf"
    return state

def step_cup_sf(state):
    cup=state["cup"]
    if cup["sf"] is not None:
        return state
    
    cup["sf"]=[
        play_bo7(state,hi,lo,"CSF",k)
        for k,(hi,lo) in enumerate(cup["sf_matchups"])
    ]
    
    cup["stage"]="final"
    return state

def step_cup_final(state):
    cup=state["cup"]
    
    if cup["final"] is not None:
        return state
    
    hi=cup["sf"][0]["winner"]
    lo=cup["sf"][1]["winner"]
    
    subs=game_subs(state["run_seed"],state["season"],"CFIN",0)
    
    cup["final"]=sim_game(
        hi,lo,"neutral",True,subs,"cup_final",
        "Final","Oct 26",BASE_RATINGS,state["season"],
        state["weather"]
    )
    
    cup["stage"]="done"
    
    return state

# ---------------- SOE ----------------
def init_soe(state):
    teams=TEAMS[:]
    
    draw=SubStreams(
        subseed(state["run_seed"],f"S{state['season']}:soe_draw")
    )
    
    substream_shuffle(teams,draw.get("soe_draw"))
    
    # Pre-generate R32 matchups
    r32_matchups=[
        (teams[i*2], teams[i*2+1]) for i in range(len(teams)//2)
    ]
    
    return {
        "teams":teams,
        "stage":"r32",
        "r32":None,
        "r32_matchups":r32_matchups,
        "r16":None,
        "r16_matchups":None,
        "qf":None,
        "qf_matchups":None,
        "sf":None,
        "sf_matchups":None,
        "final":None
    }

def soe_two_leg(state,t1,t2,tag,idx):
    s1=game_subs(state["run_seed"],state["season"],tag+"A",idx)
    s2=game_subs(state["run_seed"],state["season"],tag+"B",idx)
    
    r1=sim_game(
        t1,t2,"home",False,s1,"soe_r32","L1","TBD",
        BASE_RATINGS,state["season"],state["weather"]
    )
    
    r2=sim_game(
        t2,t1,"home",False,s2,"soe_r32","L2","TBD",
        BASE_RATINGS,state["season"],state["weather"]
    )
    
    tie_subs=game_subs(
        state["run_seed"],state["season"],tag+"OT",idx
    )
    
    winner,ot,ot_game=resolve_soe_tie(
        t1,t2,r1,r2,tie_subs,"TBD", forced_weather=state["weather"]
    )
    
    a1=r1["home_score"]+r2["away_score"]
    a2=r1["away_score"]+r2["home_score"]
    
    aggregate=f"{a1}-{a2}"
    
    if a1==a2:
        aggregate+=" (OT)" if ot else " (Away Pts)"
    
    return {
        "winner":winner,
        "matchup":f"{t1} vs {t2}",
        "aggregate":aggregate,
        "games":[r1,r2]+([ot_game] if ot_game else [])
    }

def step_soe(state,stage):
    soe=state["soe"]
    
    if soe[stage] is not None:
        return state
    
    if stage=="r32":
        matchups = soe["r32_matchups"]
        tag="S32"
    else:
        previous={"r16":"r32","qf":"r16","sf":"qf"}[stage]
        matchups = soe[f"{stage}_matchups"]
        tag={"r16":"S16","qf":"SQF","sf":"SSF"}[stage]
    
    soe[stage]=[
        soe_two_leg(
            state,hi,lo,tag,i
        )
        for i,(hi,lo) in enumerate(matchups)
    ]
    
    # Pre-generate next stage matchups
    winners=[x["winner"] for x in soe[stage]]
    next_stage={
        "r32":"r16","r16":"qf","qf":"sf","sf":"final"
    }[stage]
    
    if next_stage != "final":
        next_matchups=[
            (winners[i*2], winners[i*2+1])
            for i in range(len(winners)//2)
        ]
        soe[f"{next_stage}_matchups"]=next_matchups
    
    soe["stage"]=next_stage
    
    return state

def step_soe_final(state):
    soe=state["soe"]
    
    if soe["final"] is not None:
        return state
    
    w=[x["winner"] for x in soe["sf"]]
    
    subs=game_subs(state["run_seed"],state["season"],"SFIN",0)
    
    soe["final"]=sim_game(
        w[0],w[1],"neutral",True,subs,"soe_final",
        "Final","Nov 24",BASE_RATINGS,state["season"],
        state["weather"]
    )
    
    soe["stage"]="done"
    
    return state

# ---------------- PLAYOFFS ----------------
def init_playoffs(state):
    ranked,_=m10_league_table(state)
    
    league_champ=ranked[0]
    cup_champ=state["cup"]["final"]["winner"]
    soe_champ=state["soe"]["final"]["winner"]
    
    fmt="13-Team" if league_champ==cup_champ else "14-Team"
    
    seeds={}
    qual_reasons={}
    
    if fmt == "14-Team":
        seeds[1] = league_champ
        qual_reasons[league_champ] = "League Champion"
        seeds[2] = cup_champ
        qual_reasons[cup_champ] = "Cup Champion"
        seeds[3] = soe_champ
        qual_reasons[soe_champ] = "SOE Champion"
        
        # Wild card goes to seed 4
        available_for_wc = [t for t in ranked if t not in (league_champ, cup_champ, soe_champ)]
        wc_rng = SubStreams(subseed(state["run_seed"], f"S{state['season']}:wc")).get("wildcard")
        wc_team = available_for_wc[wc_rng.next_int(0, len(available_for_wc)-1)]
        
        seeds[4] = wc_team
        qual_reasons[wc_team] = "Wild Card"
        
        # Fill 5-14 with next best
        remaining = [t for t in ranked if t not in seeds.values()]
        for i, t in enumerate(remaining[:10]):
            seeds[5+i] = t
            rank = ranked.index(t) + 1
            qual_reasons[t] = f"League {rank}th Place"
            
    else: # 13-Team
        if league_champ != soe_champ:
            # Scenario A: League/Cup double champ, different SOE champ
            seeds[1] = league_champ
            qual_reasons[league_champ] = "League & Cup Champion"
            seeds[2] = soe_champ
            qual_reasons[soe_champ] = "SOE Champion"
            
            available_for_wc = [t for t in ranked if t not in (league_champ, soe_champ)]
            wc_rng = SubStreams(subseed(state["run_seed"], f"S{state['season']}:wc")).get("wildcard")
            wc_team = available_for_wc[wc_rng.next_int(0, len(available_for_wc)-1)]
            
            seeds[3] = wc_team
            qual_reasons[wc_team] = "Wild Card"
            
            remaining = [t for t in ranked if t not in seeds.values()]
            for i, t in enumerate(remaining[:10]):
                seeds[4+i] = t
                rank = ranked.index(t) + 1
                qual_reasons[t] = f"League {rank}th Place"
                
        else:
            # Scenario B: Triple champ
            seeds[1] = league_champ
            qual_reasons[league_champ] = "Triple Champion"
            
            available_for_wc = [t for t in ranked if t != league_champ]
            wc_rng = SubStreams(subseed(state["run_seed"], f"S{state['season']}:wc")).get("wildcard")
            wc_team = available_for_wc[wc_rng.next_int(0, len(available_for_wc)-1)]
            
            seeds[2] = wc_team
            qual_reasons[wc_team] = "Wild Card"
            
            remaining = [t for t in ranked if t not in seeds.values()]
            for i, t in enumerate(remaining[:11]):
                seeds[3+i] = t
                rank = ranked.index(t) + 1
                qual_reasons[t] = f"League {rank}th Place"

    # Pre-generate WC matchups
    if fmt=="14-Team":
        wc_pairs=[(seeds[3+i], seeds[14-i]) for i in range(6)]
    else:
        wc_pairs=[(seeds[2+i], seeds[13-i]) for i in range(6)]
    
    return {
        "format":fmt,
        "ranked":ranked,
        "league_champ":league_champ,
        "cup_champ":cup_champ,
        "soe_champ":soe_champ,
        "seeds":seeds,
        "qual_reasons":qual_reasons,
        "stage":"wc",
        "wc":None,
        "wc_matchups":wc_pairs,
        "div":None,
        "div_matchups":None,
        "bc":None,
        "bc_matchups":None,
        "sb":None
    }

def step_playoffs(state,stage):
    p=state["playoffs"]
    seeds=p["seeds"]
    
    if p[stage] is not None:
        return state
    
    seed_lk={v:k for k,v in seeds.items()}
    
    if stage=="wc":
        p["wc"]=[]
        
        for i,(hi,lo) in enumerate(p["wc_matchups"]):
            subs=game_subs(
                state["run_seed"],state["season"],"PWC",i
            )
            
            p["wc"].append(sim_game(
                hi,lo,"home",True,subs,
                "playoff_wc","WC","TBD",BASE_RATINGS,
                state["season"],state["weather"]
            ))
        
        # Pre-generate Divisional matchups
        wc_w=[r["winner"] for r in p["wc"]]
        
        if p["format"]=="14-Team":
            teams=[seeds[1],seeds[2]]+wc_w
        else:
            teams=wc_w
        
        teams=sorted(teams,key=lambda t:seed_lk[t])
        
        count=4 if p["format"]=="14-Team" else 3
        
        p["div_matchups"]=[]
        for i in range(count):
            p["div_matchups"].append(
                (teams[i], teams[-1-i])
            )
        
        p["stage"]="div"
        
    elif stage=="div":
        p["div"]=[]
        
        for i,(hi,lo) in enumerate(p["div_matchups"]):
            subs=game_subs(
                state["run_seed"],state["season"],"PDIV",i
            )
            
            p["div"].append(sim_game(
                hi,lo,"home",True,subs,
                "playoff_div","Div","TBD",BASE_RATINGS,
                state["season"],state["weather"]
            ))
        
        # Pre-generate BC matchups
        winners=[r["winner"] for r in p["div"]]
        
        if p["format"]=="13-Team":
            winners=[seeds[1]]+winners
        
        winners=sorted(winners,key=lambda t:seed_lk[t])
        
        p["bc_matchups"]=[
            (winners[0], winners[3]),
            (winners[1], winners[2])
        ]
        
        p["stage"]="bc"
        
    elif stage=="bc":
        p["bc"]=[]
        
        for i,(hi,lo) in enumerate(p["bc_matchups"]):
            subs=game_subs(
                state["run_seed"],state["season"],"PBC",i
            )
            
            p["bc"].append(sim_game(
                hi,lo,"home",True,subs,
                "playoff_bracket","BC","TBD",BASE_RATINGS,
                state["season"],state["weather"]
            ))
        
        p["stage"]="sb"
        
    elif stage=="sb":
        winners=[r["winner"] for r in p["bc"]]
        
        subs=game_subs(
            state["run_seed"],state["season"],"PSB",0
        )
        
        p["sb"]=sim_game(
            winners[0],winners[1],"neutral",True,subs,
            "super_bowl","SB","Dec 23",BASE_RATINGS,
            state["season"],state["weather"]
        )
        
        p["stage"]="done"
    
    return state

# ============================================================
# ALL-TIME STATS TRACKER (OPTION A)
# ============================================================
def update_all_time_stats(history_entry):
    if 'All_Time_Stats' not in st.session_state:
        st.session_state['All_Time_Stats'] = {
            "H2H": {}, 
            "Titles": {t: {"League": 0, "Cup": 0, "SOE": 0, "SB": 0} for t in TEAMS},
            "Playoff_Apps": {t: 0 for t in TEAMS}
        }
    
    stats = st.session_state['All_Time_Stats']
    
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
        g = history_entry["Playoff Data"]["sb"]
        season_games.append((g["home_team"], g["away_team"], "Playoffs", g["home_score"], g["away_score"]))
        
    for h, a, comp, hs, ass in season_games:
        if (h, a) not in stats["H2H"]: stats["H2H"][(h, a)] = {}
        if (a, h) not in stats["H2H"]: stats["H2H"][(a, h)] = {}
        
        if comp not in stats["H2H"][(h, a)]: stats["H2H"][(h, a)][comp] = [0, 0, 0]
        if comp not in stats["H2H"][(a, h)]: stats["H2H"][(a, h)][comp] = [0, 0, 0]
        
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
# RESULTS DISPLAY HELPERS
# ============================================================
def show_games(games):
    if not games:
        st.info("No games completed yet.")
        return
    
    rows=[]
    
    for g in games:
        rows.append({
            "Date":g.get("date","TBD"),
            "Matchup": f"{g['away_team']} at {g['home_team']}",
            "Score": f"{g['away_score']} - {g['home_score']}",
            "Winner":g["winner"] or "Draw"
        })
    
    st.dataframe(
        pd.DataFrame(rows),
        hide_index=True,
        use_container_width=True
    )

def show_playoff_games(games):
    if not games:
        st.info("No games completed yet.")
        return
    
    rows=[]
    for g in games:
        rows.append({
            "Date": g.get("date", "TBD"),
            "Matchup": f"{g['away_team']} at {g['home_team']}",
            "Score": f"{g['away_score']} - {g['home_score']}",
            "Winner": g["winner"] or "Draw"
        })
        
    st.dataframe(
        pd.DataFrame(rows),
        hide_index=True,
        use_container_width=True
    )

def show_series(series, cup_mode=False):
    if not series:
        st.info("No completed matchups yet.")
        return
    
    rows=[]
    
    for x in series:
        if cup_mode:
            # Find the home team from the games
            home_team = x["games"][0]["home_team"] if x["games"] else "?"
            away_team = x["games"][0]["away_team"] if x["games"] else "?"
            matchup_str = f"{away_team} at {home_team}"
        else:
            matchup_str = x["matchup"]

        rows.append({
            "Matchup": matchup_str,
            "Winner": x["winner"],
            "Series/Aggregate": x.get("series", x.get("aggregate",""))
        })
    
    st.dataframe(
        pd.DataFrame(rows),
        hide_index=True,
        use_container_width=True
    )

def show_group_tables(cup):
    for gi in range(8):
        st.markdown(f"**Group {chr(65+gi)}**")
        
        if not cup["group_done"][gi]:
            st.dataframe(
                pd.DataFrame([
                    {
                        "Position": i+1,
                        "Team": t,
                        "Points": 0,
                        "GD": 0,
                        "GF": 0,
                        "Status": ""
                    }
                    for i, t in enumerate(cup["groups"][gi])
                ]),
                hide_index=True,
                use_container_width=True
            )
        else:
            ordered,pts,gd,gf=cup_group_table(cup,gi)
            
            st.dataframe(
                pd.DataFrame([
                    {
                        "Position":i+1,
                        "Team":t,
                        "Points":pts[t],
                        "GD":gd[t],
                        "GF":gf[t],
                        "Status":(
                            "Group Champion" if i==0 else
                            "Runner-up" if i==1 else ""
                        )
                    }
                    for i,t in enumerate(ordered)
                ]),
                hide_index=True,
                use_container_width=True
            )

def get_h2h_string(team_a, team_b):
    if 'All_Time_Stats' not in st.session_state: return "No H2H Data"
    h2h = st.session_state['All_Time_Stats']["H2H"].get((team_a, team_b), {})
    if not h2h: return "First Meeting"
    
    parts = []
    for comp in ["League", "Playoffs", "Cup", "SOE"]:
        if comp in h2h and sum(h2h[comp]) > 0:
            w, l, d = h2h[comp]
            parts.append(f"{comp}: {w}-{l}")
    
    if not parts: return "First Meeting"
    return " | ".join(parts)

def get_playoff_path(team, p_data):
    path = []
    seeds = p_data["seeds"]
    my_seed = next((k for k, v in seeds.items() if v == team), "?")
    
    if my_seed == 1 or (p_data["format"] == "14-Team" and my_seed == 2):
        path.append("Bye (Seed {})".format(my_seed))
        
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
                        for px in path: st.write(f"- {px}")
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
                        for px in path: st.write(f"- {px}")
                    else:
                        st.write("- TBD")

# ============================================================
# RATING EVOLUTION (BENCHMARK ANCHOR + TIERS)
# ============================================================
def evolve_ratings(state):
    ranked, _ = m10_league_table(state)
    cup_champ = state["cup"]["final"]["winner"] if state["cup"] and state["cup"]["final"] else None
    soe_champ = state["soe"]["final"]["winner"] if state["soe"] and state["soe"]["final"] else None
    sb_champ = state["playoffs"]["sb"]["winner"] if state["playoffs"] and state["playoffs"]["sb"] else None
    
    expected_ranks = {}
    sorted_base = sorted(TEAMS, key=lambda t: BASE_RATINGS[t].Overall, reverse=True)
    for i, team in enumerate(sorted_base): expected_ranks[team] = i + 1
    
    bottom_8 = set(sorted_base[-8:])
    
    new_ratings = {}
    deltas = {}
    
    for rank_idx, team in enumerate(ranked):
        actual_rank = rank_idx + 1
        base_rating = BASE_RATINGS[team].Overall
        expected_rank = expected_ranks[team]
        
        adjustment = 0.0
        
        if actual_rank == 1: adjustment += 1.5
        elif actual_rank == 2: adjustment += 1.0
        elif actual_rank == 3: adjustment += 0.75
        elif actual_rank <= 10: adjustment += 0.25
        
        adjustment += (expected_rank - actual_rank) * 0.15
        
        phase_bonus = 0.0
        if team == cup_champ: phase_bonus += 1.0
        if team == soe_champ: phase_bonus += 1.0
        if team == sb_champ:  phase_bonus += 3.0
        
        tier = 1 if base_rating >= 90 else (2 if base_rating >= 75 else 3)
        if tier == 1: phase_bonus *= 0.6
        elif tier == 3: phase_bonus *= 1.5
        
        adjustment += phase_bonus
        
        is_champion = (team == cup_champ or team == soe_champ or team == sb_champ)
        if is_champion and adjustment < 0.5: adjustment = 0.5
        
        clamped_adj = clamp(adjustment, -4.0, 4.0)
        
        new_overall = clamp(base_rating + clamped_adj, 40.0, 99.0)
        actual_shift = new_overall - base_rating
        deltas[team] = actual_shift
        
        new_ratings[team] = Ratings(
            OFF=clamp(BASE_RATINGS[team].OFF + actual_shift, 40, 99),
            DEF=clamp(BASE_RATINGS[team].DEF + actual_shift, 40, 99),
            SPT=clamp(BASE_RATINGS[team].SPT + actual_shift, 40, 99),
            Overall=new_overall
        )
        
    return new_ratings, deltas

# ============================================================
# STREAMLIT APPLICATION
# ============================================================
st.set_page_config( page_title="LCT Mode 10 Simulator", page_icon="🏈", layout="wide" )
st.title("🏈 LCT Incremental Season Simulator")
st.caption("Standalone Mode 10 — Incremental Season Engine")

if 'CURRENT_WEATHER' not in st.session_state:
    st.session_state['CURRENT_WEATHER'] = "Random"

if 'GLOBAL_RATINGS' not in st.session_state:
    st.session_state['GLOBAL_RATINGS'] = BASE_RATINGS.copy()

if 'history' not in st.session_state:
    st.session_state['history'] = []

if 'next_season' not in st.session_state:
    st.session_state['next_season'] = 1

if 'All_Time_Stats' not in st.session_state:
    st.session_state['All_Time_Stats'] = {
        "H2H": {},
        "Titles": {t: {"League": 0, "Cup": 0, "SOE": 0, "SB": 0} for t in TEAMS},
        "Playoff_Apps": {t: 0 for t in TEAMS}
    }

with st.sidebar:
    st.header("Simulation Settings")
    
    st.session_state['CURRENT_WEATHER']=st.selectbox(
        "Weather",
        [
            "Random","Clear","Extreme Rain",
            "Heavy Snow","Heavy Winds","Extreme Cold"
        ],
        index=["Random","Clear","Extreme Rain","Heavy Snow","Heavy Winds","Extreme Cold"].index(st.session_state['CURRENT_WEATHER'])
    )
    
    seed_input=st.text_input("Master seed (blank = automatic)", value="")
    
    st.divider()
    sim_count = st.number_input("Seasons to Simulate at once", min_value=1, max_value=1000, value=1, step=1)
    st.divider()
    
    st.subheader("Team Ratings")
    
    ratings_list = []
    for t in TEAMS:
        base_val = BASE_RATINGS[t].Overall
        curr_val = st.session_state['GLOBAL_RATINGS'][t].Overall
        ratings_list.append({
            "Team": t, 
            "Base": round(base_val, 2), 
            "Current": round(curr_val, 2)
        })
    
    df_ratings = pd.DataFrame(ratings_list).sort_values("Current", ascending=False)
    
    st.dataframe(
        df_ratings,
        hide_index=True, 
        use_container_width=True
    )

master_seed=None
if seed_input.strip():
    try: master_seed=int(seed_input.strip())
    except ValueError: st.sidebar.error("Seed must be an integer."); st.stop()

if MODE10_KEY not in st.session_state:
    st.session_state[MODE10_KEY]=None
if LIVE_KEY not in st.session_state:
    st.session_state[LIVE_KEY]=None

# ============================================================
# MAIN LOOP & BATCH SIMULATION
# ============================================================
tabs = st.tabs(["Recent Results", "Historical Archive", "Analytics Dashboard", "Download Data", "Live Competition"])

if st.sidebar.button(f"▶️ Simulate {sim_count} Seasons", type="primary", use_container_width=True):
    progress_bar = st.progress(0)
    status_text = st.empty()

    batch_weather = st.session_state['CURRENT_WEATHER']
    if batch_weather == "Random":
        batch_weather = None

    if master_seed is not None:
        batch_seed = master_seed
    else:
        batch_seed = (
            st.session_state['history'][-1].get("Seed")
            if st.session_state['history'] else None
        )
        if batch_seed is None:
            batch_seed = random.randint(1, 999999)

    defending_champ = (
        st.session_state['history'][-1]["SB Champ"]
        if st.session_state['history'] else None
    )

    start_season = st.session_state['next_season']

    for loop_idx in range(sim_count):
        season_num = start_season + loop_idx
        status_text.write(f"Simulating Season {season_num}...")

        s = m10_new_state(
            batch_seed,
            season_num=season_num,
            defending_champ=defending_champ,
            forced_weather=batch_weather,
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
        s = step_playoffs(s, "wc")
        s = step_playoffs(s, "div")
        s = step_playoffs(s, "bc")
        s = step_playoffs(s, "sb")
        s["phase"] = "done"

        new_ratings, deltas = evolve_ratings(s)
        st.session_state['GLOBAL_RATINGS'] = new_ratings

        hist_entry = {
            "Season": season_num,
            "Seed": batch_seed,
            "League Champ": s["league_champion"],
            "Cup Champ": s["cup"]["final"]["winner"],
            "SOE Champ": s["soe"]["final"]["winner"],
            "SB Champ": s["playoffs"]["sb"]["winner"],
            "Deltas": deltas,
            "Ranked": ranked,
            "Table": table,
            "Cup Final": s["cup"]["final"],
            "SOE Final": s["soe"]["final"],
            "SB Final": s["playoffs"]["sb"],
            "Cup Data": s["cup"],
            "SOE Data": s["soe"],
            "Playoff Data": s["playoffs"]
        }
        
        st.session_state['history'].append(hist_entry)
        update_all_time_stats(hist_entry)

        defending_champ = s["playoffs"]["sb"]["winner"]

        progress_bar.progress((loop_idx + 1) / sim_count)

    st.session_state['next_season'] = start_season + sim_count
    status_text.success(f"Simulated Seasons {start_season}–{start_season + sim_count - 1}!")
    st.rerun()

if st.sidebar.button("🔄 Reset Career (delete all)", use_container_width=True):
    st.session_state['history'] = []
    st.session_state['GLOBAL_RATINGS'] = BASE_RATINGS.copy()
    st.session_state['next_season'] = 1
    st.session_state[MODE10_KEY] = None
    st.session_state[LIVE_KEY] = None
    st.session_state['All_Time_Stats'] = {
        "H2H": {},
        "Titles": {t: {"League": 0, "Cup": 0, "SOE": 0, "SB": 0} for t in TEAMS},
        "Playoff_Apps": {t: 0 for t in TEAMS}
    }
    st.rerun()

# ============================================================
# RENDER TABS
# ============================================================
with tabs[0]:
    if st.session_state['history']:
        last = st.session_state['history'][-1]
        st.header(f"Season {last['Season']} Results")
        c1, c2 = st.columns(2)
        with c1: st.success(f"🏆 Super Bowl: **{last['SB Champ']}**"); st.info(f"🥇 League: **{last['League Champ']}**")
        with c2: st.info(f"🥈 Cup: **{last['Cup Champ']}**"); st.info(f"🥉 SOE: **{last['SOE Champ']}**")
        df_f = [{"Rank": i+1, "Team": t, "Pts": last["Table"][t]["pts"], "Rating Change": round(last["Deltas"][t], 2)} for i, t in enumerate(last["Ranked"])]
        st.dataframe(pd.DataFrame(df_f), hide_index=True, use_container_width=True)
    else:
        st.info("No seasons simulated yet.")

with tabs[1]:
    if st.session_state['history']:
        st.header("📚 Historical Archive")
        archive_view = st.radio("View Mode", ["Season by Season", "Team Profile"], horizontal=True)
        
        if archive_view == "Season by Season":
            # Filter by Playoff Format
            format_filter = st.radio("Filter by Playoff Format", ["All", "14-Team", "13-Team"], horizontal=True)
            
            filtered_history = st.session_state['history']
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
                    st.dataframe(pd.DataFrame([{"Rank": i+1, "Team": t, "Pts": h["Table"][t]["pts"]} for i, t in enumerate(h["Ranked"])]), hide_index=True, use_container_width=True)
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
                        ("Super Bowl", "sb")
                    ]
                    for label, key in playoff_stages:
                        st.markdown(f"**{label}**")
                        data = h["Playoff Data"][key]
                        if key == "sb":
                            show_games([data]) if data else st.info("Not played.")
                        else:
                            show_games(data)
        else:
            sel_team = st.selectbox("Select Team", sorted(TEAMS))
            profile_data = []
            for h in st.session_state['history']:
                rank = h["Ranked"].index(sel_team) + 1
                delta = h["Deltas"][sel_team]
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
                    "League Rank": rank, 
                    "Rating Change": round(delta, 2), 
                    "Championships": ", ".join(cups) if cups else "-",
                    "Playoff Qualification": made_playoffs
                })
            st.dataframe(pd.DataFrame(profile_data), hide_index=True, use_container_width=True)
    else:
        st.info("No seasons simulated yet.")

with tabs[2]:
    if st.session_state['history']:
        st.header("📊 Analytics Dashboard")
        roi_data = []
        for team in TEAMS:
            wins = [sum(1 for h in st.session_state['history'] if h[k] == team) for k in ["League Champ", "Cup Champ", "SOE Champ", "SB Champ"]]
            total = sum(wins); net = st.session_state['GLOBAL_RATINGS'][team].Overall - BASE_RATINGS[team].Overall
            
            playoff_apps = sum(1 for h in st.session_state['history'] if team in h["Playoff Data"]["seeds"].values())
            
            roi_data.append({
                "Team": team, 
                "Base": round(BASE_RATINGS[team].Overall, 2), 
                "Final": round(st.session_state['GLOBAL_RATINGS'][team].Overall, 2), 
                "Net": round(net, 2), 
                "Lg": wins[0], 
                "Cup": wins[1], 
                "SOE": wins[2], 
                "SB": wins[3], 
                "Playoffs": playoff_apps,
                "Total": total
            })
        st.dataframe(pd.DataFrame(roi_data).sort_values("Total", ascending=False), hide_index=True, use_container_width=True)
    else:
        st.info("No seasons simulated yet.")

with tabs[3]:
    st.header("📥 Download Data")
    if st.session_state['history']:
        if st.button("Generate CSV ZIP File"):
            df_sum = pd.DataFrame([{"Season": h["Season"], "League": h["League Champ"], "Cup": h["Cup Champ"], "SOE": h["SOE Champ"], "SB": h["SB Champ"]} for h in st.session_state['history']])
            df_std = pd.DataFrame([{"Season": h["Season"], "Rank": i+1, "Team": t, "Pts": h["Table"][t]["pts"], "Change": h["Deltas"][t]} for h in st.session_state['history'] for i, t in enumerate(h["Ranked"])])
            df_gm = pd.DataFrame([{"Season": h["Season"], "Phase": p, "Away": h[p]["away_team"], "AwayScore": h[p]["away_score"], "Home": h[p]["home_team"], "HomeScore": h[p]["home_score"], "Winner": h[p]["winner"]} for h in st.session_state['history'] for p in ["Cup Final", "SOE Final", "SB Final"]])
            zip_buffer = io.BytesIO()
            with zipfile.ZipFile(zip_buffer, "a", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("Summary.csv", df_sum.to_csv(index=False)); zf.writestr("Standings.csv", df_std.to_csv(index=False)); zf.writestr("Finals.csv", df_gm.to_csv(index=False))
            st.download_button(label="⬇️ Download ZIP", data=zip_buffer.getvalue(), file_name="lct_history.zip", mime="application/zip")
    else:
        st.info("No data to download.")

# ============================================================
# TAB 5: LIVE COMPETITION
# ============================================================
with tabs[4]:
    st.header("🎮 Live Competition")
    
    live = st.session_state.get(LIVE_KEY)
    
    # --- START / RESUME BUTTON ---
    if live is None:
        st.info("No season in progress. Start one to take manual control of the simulation.")
        
        if st.button("▶️ Start New Live Season", type="primary"):
            batch_weather = st.session_state['CURRENT_WEATHER']
            if batch_weather == "Random": batch_weather = None
            
            if master_seed is not None:
                live_seed = master_seed
            else:
                live_seed = (
                    st.session_state['history'][-1].get("Seed")
                    if st.session_state['history'] else random.randint(1, 999999)
                )
                
            defending = (
                st.session_state['history'][-1]["SB Champ"]
                if st.session_state['history'] else None
            )
            
            season_num = st.session_state['next_season']
            
            st.session_state[LIVE_KEY] = m10_new_state(
                live_seed, season_num=season_num,
                defending_champ=defending, forced_weather=batch_weather
            )
            st.rerun()
            
        st.stop()

    # --- LIVE STATE EXISTS ---
    s = live
    st.subheader(f"Season {s['season']} — Live Control")
    st.caption(f"Master Seed: `{s['run_seed']}` | Weather: `{s['weather'] or 'Random'}`")
    
    # --- PHASE 1: LEAGUE ---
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
                        key="live_league_rounds"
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
            st.dataframe(
                pd.DataFrame([
                    {"Rank": i+1, "Team": t, "Pts": table[t]["pts"], "GD": table[t]["gd"], "W": table[t]["w"], "D": table[t]["d"], "L": table[t]["l"]}
                    for i, t in enumerate(ranked)
                ]),
                hide_index=True, use_container_width=True
            )
            
            with st.expander("📜 View League Game Log (All Simulated Games)"):
                if s["league_results"]:
                    logs = []
                    for r in s["league_results"]:
                        logs.append({
                            "Date": r.get("date", "TBD"),
                            "Matchup": f"{r['away_team']} at {r['home_team']}",
                            "Score": f"{r['away_score']} - {r['home_score']}",
                            "Winner": r["winner"] or "Draw"
                        })
                    st.dataframe(pd.DataFrame(logs), hide_index=True, use_container_width=True)
                else:
                    st.info("No games simulated yet.")
        else:
            st.info("League has not started yet.")

    # --- PHASE 2: CUP ---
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
                                st.success(f"Grp {chr(65+gi)}")
                            else:
                                if st.button(f"Sim {chr(65+gi)}", key=f"sim_grp_{gi}"):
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
                            if cup["r16"] is None: s = step_cup_r16(s)
                            if cup["qf"] is None: s = step_cup_qf(s)
                            if cup["sf"] is None: s = step_cup_sf(s)
                            if cup["final"] is None: s = step_cup_final(s)
                            s["phase"] = "soe"
                            st.session_state[LIVE_KEY] = s
                            st.rerun()
                    
                    if cup["r16"] is None:
                        if cup["seeds"]:
                            st.markdown("### Round of 16 Matchups")
                            matches = [f"{lo} at {hi}" for hi,lo in cup["r16_matchups"]]
                            st.dataframe(pd.DataFrame([{"Matchup": m} for m in matches]), hide_index=True, use_container_width=True)
                            
                            if st.button("Sim R16", key="sim_r16"):
                                s = step_cup_r16(s)
                                st.session_state[LIVE_KEY] = s
                                st.rerun()
                    else:
                        st.markdown("**R16 Results**")
                        show_series(cup["r16"], cup_mode=True)
                        
                        if cup["qf"] is None:
                            st.markdown("### Quarterfinal Matchups")
                            matches = [f"{lo} at {hi}" for hi,lo in cup["qf_matchups"]]
                            st.dataframe(pd.DataFrame([{"Matchup": m} for m in matches]), hide_index=True, use_container_width=True)
                            
                            if st.button("Sim QF", key="sim_qf"):
                                s = step_cup_qf(s)
                                st.session_state[LIVE_KEY] = s
                                st.rerun()
                        else:
                            st.markdown("**QF Results**")
                            show_series(cup["qf"], cup_mode=True)
                            
                            if cup["sf"] is None:
                                st.markdown("### Semifinal Matchups")
                                matches = [f"{lo} at {hi}" for hi,lo in cup["sf_matchups"]]
                                st.dataframe(pd.DataFrame([{"Matchup": m} for m in matches]), hide_index=True, use_container_width=True)
                                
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
                                    st.write(f"{hi} vs {lo}")
                                    if st.button("Sim Cup Final", key="sim_cup_final"):
                                        s = step_cup_final(s)
                                        s["phase"] = "soe"
                                        st.session_state[LIVE_KEY] = s
                                        st.rerun()
                                else:
                                    st.success(f"🏆 Cup Champion: **{cup['final']['winner']}**")
                                    show_games([cup["final"]])

    # --- PHASE 3: SOE ---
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
                        if s["soe"][stg] is None: s = step_soe(s, stg)
                    if s["soe"]["final"] is None: s = step_soe_final(s)
                    s["phase"] = "playoffs"
                    st.session_state[LIVE_KEY] = s
                    st.rerun()

            for stage in ["r32", "r16", "qf", "sf"]:
                if soe[stage] is None:
                    st.markdown(f"### {stage.upper()} Matchups")
                    matches = [f"{t1} vs {t2}" for t1,t2 in soe[f"{stage}_matchups"]]
                    st.dataframe(pd.DataFrame([{"Matchup": m} for m in matches]), hide_index=True, use_container_width=True)
                    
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
                    st.write(f"{w[0]} vs {w[1]}")
                    if st.button("Sim SOE Final", key="sim_soe_final"):
                        s = step_soe_final(s)
                        s["phase"] = "playoffs"
                        st.session_state[LIVE_KEY] = s
                        st.rerun()
                else:
                    st.success(f"🥈 SOE Champion: **{soe['final']['winner']}**")
                    show_games([soe["final"]])

    # --- PHASE 4: PLAYOFFS ---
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
            
            if p["sb"] is None:
                if st.button("⏩ Sim Rest of Playoffs", key="sim_rest_playoffs"):
                    for stg in ["wc", "div", "bc", "sb"]:
                        if s["playoffs"][stg] is None: s = step_playoffs(s, stg)
                    s["phase"] = "done"
                    st.session_state[LIVE_KEY] = s
                    st.rerun()

            for stage, label in [("wc", "Wild Card"), ("div", "Divisional"), ("bc", "Bracket Championship")]:
                if p[stage] is None:
                    show_matchup_previews(
                        p[f"{stage}_matchups"], 
                        f"{label} Matchups", 
                        seeds=p["seeds"], 
                        is_playoff=True, 
                        p_data=p, 
                        current_table=table
                    )
                    if st.button(f"Sim {label}", key=f"sim_po_{stage}"):
                        s = step_playoffs(s, stage)
                        st.session_state[LIVE_KEY] = s
                        st.rerun()
                    break
                else:
                    st.markdown(f"**{label} Results**")
                    show_playoff_games(p[stage])
            
            if p["bc"] is not None:
                if p["sb"] is None:
                    w = [x["winner"] for x in p["bc"]]
                    show_matchup_previews(
                        [(w[0], w[1])], 
                        "Super Bowl", 
                        seeds=p["seeds"], 
                        is_playoff=True, 
                        p_data=p, 
                        current_table=table
                    )
                    if st.button("Sim Super Bowl", key="sim_sb"):
                        s = step_playoffs(s, "sb")
                        s["phase"] = "done"
                        st.session_state[LIVE_KEY] = s
                        st.rerun()
                else:
                    st.success(f"🏆 Super Bowl Champion: **{p['sb']['winner']}**")
                    show_playoff_games([p["sb"]])

    # --- SEASON COMPLETION ---
    if s["phase"] == "done":
        st.markdown("---")
        st.success("🎉 Season Complete!")
        
        if st.button("Finalize & Save Season", type="primary"):
            new_ratings, deltas = evolve_ratings(s)
            st.session_state['GLOBAL_RATINGS'] = new_ratings
            
            ranked, table = m10_league_table(s)
            hist_entry = {
                "Season": s["season"],
                "Seed": s["run_seed"],
                "League Champ": s["league_champion"],
                "Cup Champ": s["cup"]["final"]["winner"],
                "SOE Champ": s["soe"]["final"]["winner"],
                "SB Champ": s["playoffs"]["sb"]["winner"],
                "Deltas": deltas,
                "Ranked": ranked,
                "Table": table,
                "Cup Final": s["cup"]["final"],
                "SOE Final": s["soe"]["final"],
                "SB Final": s["playoffs"]["sb"],
                "Cup Data": s["cup"],
                "SOE Data": s["soe"],
                "Playoff Data": s["playoffs"]
            }
            st.session_state['history'].append(hist_entry)
            update_all_time_stats(hist_entry)
            
            st.session_state['next_season'] += 1
            st.session_state[LIVE_KEY] = None
            st.rerun()
