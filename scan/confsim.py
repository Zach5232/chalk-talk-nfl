"""College basketball conference-champion tracker (owner, Dec 12 2026): PAPER ONLY -- no alerts, no bets.

Kalshi lists regular-season champion markets for the Big Ten, SEC, ACC, Big 12 and Big East. No sharp book prices
these, so this builds its own number once a day and saves it next to Kalshi's price, to see over 3-4 weeks whether
Kalshi moves toward it (and, in March, who actually won).

Team strength: Pinnacle's game spreads (what the market thinks of each roster, injuries included), taken from the
odds the scanner already bought and archived (private NHL-Model odds-archive branch) -- no new odds credits. Teams
with few lines lean on a results-based rating from ESPN (this season's scores + 70% of last season's rating; the
backtest of that rating, 158 conference races 2021-26, was well calibrated).
Rest of the season: ESPN's remaining conference schedule, 20,000 simulated seasons; ties split 1/N like Kalshi.

Backtest (results-only rating, Dec 15 cut): teams given 15-30% won 22.6%, 30-50% won 41.4% (all conferences);
in the big five the rating was too cautious (30-50% won 60%, 25 races) -- spread ratings are meant to fix that.

Saved to the private repo (confsim-archive branch). This public repo's log prints counts only: model numbers come
from paid odds.
"""
import gzip
import json
import math
import os
import re
import sys
import time
import concurrent.futures as cf
from datetime import date, datetime, timedelta, timezone

import numpy as np
import requests

OUT = sys.argv[1] if len(sys.argv) > 1 else "csim"          # local folder = clone of the confsim-archive branch
TOKEN = os.environ.get("ARCHIVE_TOKEN", "")
REPO = "Zach5232/NHL-Model"
SEASON = 2026                                                # season starting Nov 2026
CONFS = {"7": ("Big Ten", "KXNCAAMBBIGTENREG"), "23": ("SEC", "KXNCAAMBSECREG"), "2": ("ACC", "KXNCAAMBACCREG"),
         "8": ("Big 12", "KXNCAAMBBIG12REG"), "4": ("Big East", "KXNCAAMBBIGEASTREG")}
SIG_GAME = 11.0     # game-to-game spread of results around the expected margin (points)
TAU = 2.0           # uncertainty in each team's rating for the rest of the season (points)
CAP = 25
NSIM = 20000
SPREAD_W = 4.0      # one Pinnacle line counts like 4 game results
PRIOR_LAM = 5.0
ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard"


def log(*a):
    print(datetime.now(timezone.utc).strftime("%H:%M:%S"), *a, flush=True)


def norm(s):
    s = (s or "").lower().replace("&", "and").replace("saint ", "st ").replace("state", "st").replace("st.", "st")
    return re.sub(r"[^a-z]", "", s)


# ---------- ESPN (free) ----------
def espn_day(d):
    for i in range(3):
        try:
            r = requests.get(ESPN, params=dict(dates=f"{d:%Y%m%d}", groups=50, limit=500), timeout=30)
            r.raise_for_status()
            out = []
            for e in r.json().get("events", []):
                c = e["competitions"][0]
                t = {x["homeAway"]: x for x in c["competitors"]}
                if "home" not in t:
                    continue
                out.append(dict(d=f"{d}", typ=(c.get("type") or {}).get("abbreviation"), conf=bool(c.get("conferenceCompetition")),
                                neutral=bool(c.get("neutralSite")), final=c["status"]["type"]["name"] == "STATUS_FINAL",
                                h=t["home"]["team"]["id"], a=t["away"]["team"]["id"],
                                hn=t["home"]["team"].get("displayName"), an=t["away"]["team"].get("displayName"),
                                hl=t["home"]["team"].get("location"), al=t["away"]["team"].get("location"),
                                hc=t["home"]["team"].get("conferenceId"), ac=t["away"]["team"].get("conferenceId"),
                                hs=int(t["home"].get("score") or 0), as_=int(t["away"].get("score") or 0)))
            return out
        except Exception as e:  # noqa: BLE001
            time.sleep(2 * (i + 1))
            err = e
    log(f"espn {d}: {type(err).__name__}")
    return []


def espn_range(a, b):
    days = [a + timedelta(days=i) for i in range((b - a).days + 1)]
    with cf.ThreadPoolExecutor(8) as ex:
        return [g for day in ex.map(espn_day, days) for g in day]


def ratings(rows, prior=None, lam=0.0):
    """rows: (home, away, neutral, margin, weight). Ridge toward prior. Returns ({team: rating}, home edge)."""
    teams = sorted({r[0] for r in rows} | {r[1] for r in rows} | set(prior or {}))
    ix = {t: i for i, t in enumerate(teams)}
    n = len(teams)
    M = np.zeros((n + 1, n + 1))
    v = np.zeros(n + 1)
    for h, a, neu, m, w in rows:
        x = np.zeros(n + 1)
        x[ix[h]], x[ix[a]], x[n] = 1, -1, 0 if neu else 1
        M += w * np.outer(x, x)
        v += w * x * m
    pri = np.array([(prior or {}).get(t, 0.0) for t in teams] + [0.0])
    L = np.full(n + 1, lam if lam > 0 else 1e-3)
    L[n] = 1e-3
    sol = np.linalg.solve(M + np.diag(L), v + L * pri)
    return {t: sol[ix[t]] for t in teams}, sol[n]


def result_rows(games):
    return [(g["h"], g["a"], g["neutral"], max(-CAP, min(CAP, g["hs"] - g["as_"])), 1.0) for g in games if g["final"]]


# ---------- Pinnacle lines from the private archive ----------
def gh(path, raw=False):
    h = {"Authorization": f"token {TOKEN}", "Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json"}
    r = requests.get(f"https://api.github.com/repos/{REPO}/contents/{path}", params={"ref": "odds-archive"}, headers=h, timeout=60)
    r.raise_for_status()
    return r.content if raw else r.json()


def update_lines(cache):
    """cache: {'files': [...], 'games': {odds_id: {...}}}. Adds new ncaab_main files (last pre-start line per game)."""
    seen = set(cache["files"])
    today = datetime.now(timezone.utc).date()
    d = today - timedelta(days=21)
    new = 0
    while d <= today:
        try:
            listing = gh(f"{d}")
        except requests.HTTPError:
            d += timedelta(days=1)
            continue
        for f in listing:
            name = f["name"]
            if not name.startswith("ncaab_main_") or f"{d}/{name}" in seen:
                continue
            try:
                body = gzip.decompress(gh(f"{d}/{name}", raw=True)).decode()
            except Exception as e:  # noqa: BLE001
                log(f"archive read failed: {type(e).__name__}")
                continue
            for line in body.splitlines():
                rec = json.loads(line)
                t = rec["t"]
                for ev in rec.get("data") or []:
                    if not isinstance(ev, dict) or "commence_time" not in ev or t >= ev["commence_time"]:
                        continue
                    pin, cons = None, []
                    for bk in ev.get("bookmakers", []):
                        for mk in bk.get("markets", []):
                            if mk["key"] != "spreads":
                                continue
                            pt = next((o.get("point") for o in mk["outcomes"] if o["name"] == ev["home_team"]), None)
                            if pt is None:
                                continue
                            cons.append(pt)
                            if bk["key"] == "pinnacle":
                                pin = pt
                    if not cons:
                        continue
                    old = cache["games"].get(ev["id"])
                    if old and old["t"] >= t:
                        continue
                    cache["games"][ev["id"]] = dict(t=t, start=ev["commence_time"], home=ev["home_team"], away=ev["away_team"],
                                                    pin=pin, cons=float(np.median(cons)))
            cache["files"].append(f"{d}/{name}")
            new += 1
        d += timedelta(days=1)
    return new


# ---------- Kalshi (free) ----------
def kalshi(series):
    try:
        for i in range(4):
            r = requests.get("https://api.elections.kalshi.com/trade-api/v2/markets",
                             params=dict(series_ticker=series, status="open", limit=200), timeout=30)
            if r.status_code != 429 and r.status_code < 500:
                break
            time.sleep(3 * (i + 1))
        r.raise_for_status()
        out = {}
        for m in r.json().get("markets", []):
            b, a = float(m.get("yes_bid_dollars") or 0), float(m.get("yes_ask_dollars") or 0)
            out[norm((m.get("yes_sub_title") or "").replace("(FL)", ""))] = dict(
                name=m.get("yes_sub_title"), ticker=m["ticker"], bid=b, ask=a,
                mid=(b + a) / 2 if b > 0 and a > 0 else None, last=float(m.get("last_price_dollars") or 0),
                vol=float(m.get("volume_fp") or 0))
        return out
    except Exception as e:  # noqa: BLE001
        log(f"kalshi {series}: {type(e).__name__}")
        return {}


def simulate(cid, games, R, hca, rng):
    cg = [g for g in games if g["typ"] == "STD" and g["conf"] and g["hc"] == cid and g["ac"] == cid]
    teams = sorted({g["h"] for g in cg} | {g["a"] for g in cg})
    ti = {t: i for i, t in enumerate(teams)}
    W0, L0, left = np.zeros(len(teams)), np.zeros(len(teams)), []
    for g in cg:
        if g["final"]:
            hw = g["hs"] > g["as_"]
            W0[ti[g["h"]]] += hw
            L0[ti[g["h"]]] += 1 - hw
            W0[ti[g["a"]]] += 1 - hw
            L0[ti[g["a"]]] += hw
        else:
            left.append(g)
    base = np.array([R.get(t, 0.0) for t in teams])
    r = base[None, :] + rng.normal(0, TAU, (NSIM, len(teams)))
    H = np.array([ti[g["h"]] for g in left], dtype=int)
    A = np.array([ti[g["a"]] for g in left], dtype=int)
    nh = np.array([0 if g["neutral"] else 1 for g in left])
    mu = r[:, H] - r[:, A] + hca * nh
    p = 0.5 * (1 + np.vectorize(math.erf)(mu / (SIG_GAME * math.sqrt(2)))) if len(left) else np.zeros((NSIM, 0))
    hw = rng.random(p.shape) < p
    W, L = np.tile(W0, (NSIM, 1)), np.tile(L0, (NSIM, 1))
    for j in range(len(left)):
        W[:, H[j]] += hw[:, j]
        L[:, H[j]] += ~hw[:, j]
        W[:, A[j]] += ~hw[:, j]
        L[:, A[j]] += hw[:, j]
    pct = W / np.maximum(W + L, 1)
    tie = np.abs(pct - pct.max(1, keepdims=True)) < 1e-9
    prob = (tie / tie.sum(1, keepdims=True)).mean(0)
    return teams, prob, base, W0, L0, len(left)


def main():
    os.makedirs(OUT, exist_ok=True)
    today = datetime.now(timezone.utc).date()
    # prior: last season's results-based rating (cached)
    pf = f"{OUT}/prior_{SEASON - 1}.json"
    if os.path.exists(pf):
        prev = json.load(open(pf))
    else:
        prev, _ = ratings(result_rows(espn_range(date(SEASON - 1, 11, 1), date(SEASON, 3, 20))))
        json.dump(prev, open(pf, "w"))
    games = espn_range(date(SEASON, 11, 1), date(SEASON + 1, 3, 10))
    log(f"espn: {sum(g['final'] for g in games)} finals, {sum(not g['final'] for g in games)} scheduled")
    R0, hca0 = ratings(result_rows(games), {t: 0.7 * v for t, v in prev.items()}, PRIOR_LAM)
    # lines
    cf_ = f"{OUT}/lines_cache.json"
    cache = json.load(open(cf_)) if os.path.exists(cf_) else {"files": [], "games": {}}
    added = update_lines(cache) if TOKEN else 0
    json.dump(cache, open(cf_, "w"))
    # ESPN id <-> Odds API name, and neutral flags from ESPN by date + teams
    by_name = {}
    for g in games:
        for tid, nm in ((g["h"], g["hn"]), (g["a"], g["an"])):
            by_name[norm(nm)] = tid
    def espn_id(nm):
        return by_name.get(norm(nm))   # exact only: fuzzy matching mixed up FIU / Florida, A&M-CC / Texas A&M
    neutral = {(g["d"], g["h"], g["a"]): g["neutral"] for g in games}
    rows, miss = [], 0
    for x in cache["games"].values():
        h, a = espn_id(x["home"]), espn_id(x["away"])
        if not h or not a:
            miss += 1
            continue
        d = x["start"][:10]
        dprev = str(date.fromisoformat(d) - timedelta(days=1))   # evening tips are the next UTC day
        neu = neutral.get((dprev, h, a), neutral.get((d, h, a), False))
        line = x["pin"] if x["pin"] is not None else x["cons"]
        rows.append((h, a, neu, -line, SPREAD_W))
    log(f"lines: {added} new archive files, {len(rows)} games with a spread ({miss} unmatched teams)")
    R, hca = ratings(rows + result_rows(games), {t: v for t, v in R0.items()}, PRIOR_LAM) if rows else (R0, hca0)
    name = {}
    for g in games:
        name[g["h"]], name[g["a"]] = g["hl"] or g["hn"], g["al"] or g["an"]
    rng = np.random.default_rng(int(today.strftime("%Y%m%d")))
    snap = dict(t=datetime.now(timezone.utc).isoformat(), hca=round(float(hca), 2), confs={})
    gaps = 0
    for cid, (cname, series) in CONFS.items():
        teams, prob, base, W0, L0, nleft = simulate(cid, games, R, hca, rng)
        k = kalshi(series)
        rows_ = []
        for t, p, rt, w, l in zip(teams, prob, base, W0, L0):
            km = k.get(norm(name[t])) or {}
            rows_.append(dict(team=name[t], espn_id=t, model=round(float(p), 4), rating=round(float(rt), 2),
                              rating_results=round(float(R0.get(t, 0.0)), 2), w=int(w), l=int(l), kalshi=km or None))
            if km.get("ask") and p > km["ask"] + 0.05 or km.get("bid") and p < km["bid"] - 0.05:
                gaps += 1
        snap["confs"][cname] = dict(series=series, games_left=nleft, teams=sorted(rows_, key=lambda r: -r["model"]))
    with gzip.open(f"{OUT}/snap_{today}.json.gz", "wt") as fh:
        json.dump(snap, fh)
    log(f"saved: {len(snap['confs'])} conferences, {sum(len(c['teams']) for c in snap['confs'].values())} teams, "
        f"{gaps} model-vs-Kalshi gaps of 5+ pts (paper only, no alerts)")


if __name__ == "__main__":
    main()
