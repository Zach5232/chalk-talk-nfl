"""Season Monte Carlo for NBA and NHL futures (owner, Dec 5).

Team strength comes from the GAME markets (the sharpest prices): every completed game's closing moneyline (ESPN game
summary, DraftKings), de-vigged, fit as logit(P home wins) = r_home - r_away + home edge (weighted toward recent
games, lightly shrunk to average). Then the rest of the season is simulated thousands of times -- every remaining
game, then the real playoff format (NBA: top 6 + play-in for 7-8, best-of-7 rounds; NHL: points with OT losses,
top 3 per division + 2 wildcards per conference, bracket) -- giving each team's chance to make the playoffs, win
its division / conference / the title. Ratings get random noise per simulation (they're estimates).
Usage: python3 scan/montecarlo.py nba|nhl [cache dir] [sims]   (no credits; ESPN + NHL API are free)
"""
import json, math, os, sys, time
from datetime import datetime, timedelta, timezone
import numpy as np
import requests

ESPN = "https://site.api.espn.com/apis/site/v2/sports"
LEAGUE = {"nba": "basketball/nba", "nhl": "hockey/nhl"}
SEASON = {"nba": ("2026-10-20", "2027-04-12"), "nhl": ("2026-10-06", "2027-04-16")}
NHL_FIX = {"LA": "LAK", "NJ": "NJD", "SJ": "SJS", "TB": "TBL", "UTAH": "UTA"}
NBA_DIV = {"Atlantic": "BOS BKN NY PHI TOR", "Central": "CHI CLE DET IND MIL", "Southeast": "ATL CHA MIA ORL WSH",
           "Northwest": "DEN MIN OKC POR UTAH", "Pacific": "GS LAC LAL PHX SAC", "Southwest": "DAL HOU MEM NO SA"}
NBA_EAST = set("BOS BKN NY PHI TOR CHI CLE DET IND MIL ATL CHA MIA ORL WSH".split())
OT_SHARE = 0.23        # NHL: share of games that reach OT / shootout (loser gets a point)
RATING_NOISE = {"nba": 0.40, "nhl": 0.25}   # per-simulation rating uncertainty (logit). Set where the sim sat closest
# to Kalshi on Dec 5 (0.12 was far too confident), so gaps are measured against the market's own spread.


def get(url, tries=3):
    for i in range(tries):
        try:
            r = requests.get(url, timeout=30)
            if r.status_code == 200:
                return r.json()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1 + i)
    return None


def abbr(lg, a):
    return NHL_FIX.get(a, a) if lg == "nhl" else a


def schedule(lg, cache):
    """Every game of the season: completed (with score + closing moneylines) and remaining."""
    path = os.path.join(cache, f"{lg}_games.json")
    games = json.load(open(path)) if os.path.exists(path) else {}
    d0, d1 = (datetime.fromisoformat(x).date() for x in SEASON[lg])
    today = datetime.now(timezone.utc).date()
    day = d0
    while day <= d1:
        done_day = all(g.get("done") and g.get("ml") is not None for g in games.values() if g["day"] == str(day)) \
            and any(g["day"] == str(day) for g in games.values())
        if not (done_day and day < today - timedelta(days=1)):
            sb = get(f"{ESPN}/{LEAGUE[lg]}/scoreboard?dates={day.strftime('%Y%m%d')}")
            for e in (sb or {}).get("events", []):
                c = e["competitions"][0]
                if (e.get("season") or {}).get("type") not in (2, None):
                    continue   # regular season only
                t = {x["homeAway"]: x for x in c["competitors"]}
                g = games.get(e["id"], {})
                g.update(day=str(day), home=abbr(lg, t["home"]["team"]["abbreviation"]),
                         away=abbr(lg, t["away"]["team"]["abbreviation"]), done=e["status"]["type"]["completed"])
                if g["done"]:
                    g["hs"], g["as"] = int(t["home"].get("score") or 0), int(t["away"].get("score") or 0)
                    g["ot"] = (e["status"].get("period") or 0) > (3 if lg == "nhl" else 4)
                games[e["id"]] = g
        day += timedelta(days=1)
    for gid, g in games.items():   # closing moneylines for completed games (fetched once, cached)
        if g["done"] and "ml" not in g:
            s = get(f"{ESPN}/{LEAGUE[lg]}/summary?event={gid}") or {}
            pc = (s.get("pickcenter") or [{}])[0]
            h, a = (pc.get("homeTeamOdds") or {}).get("moneyLine"), (pc.get("awayTeamOdds") or {}).get("moneyLine")
            g["ml"] = [h, a] if h and a else None
    os.makedirs(cache, exist_ok=True)
    json.dump(games, open(path, "w"))
    return games


def imp(o):
    o = float(o)
    return 100 / (o + 100) if o > 0 else -o / (-o + 100)


def ratings(games, teams):
    """Weighted least squares: logit(P home) = r_h - r_a + hfa, recency-weighted, ridge toward 0."""
    idx = {t: i for i, t in enumerate(teams)}
    rows, ys, ws = [], [], []
    today = datetime.now(timezone.utc).date()
    for g in games.values():
        if not g.get("done") or not g.get("ml") or g["home"] not in idx or g["away"] not in idx:
            continue
        ph, pa = imp(g["ml"][0]), imp(g["ml"][1])
        p = ph / (ph + pa)
        x = np.zeros(len(teams) + 1)
        x[idx[g["home"]]], x[idx[g["away"]]], x[-1] = 1, -1, 1
        age = (today - datetime.fromisoformat(g["day"]).date()).days
        rows.append(x); ys.append(math.log(p / (1 - p))); ws.append(0.5 ** (age / 45))
    X, y, W = np.array(rows), np.array(ys), np.diag(ws)
    lam = np.eye(len(teams) + 1) * 2.0
    lam[-1, -1] = 0
    beta = np.linalg.solve(X.T @ W @ X + lam, X.T @ W @ y)
    r = beta[:-1] - beta[:-1].mean()
    return {t: r[i] for t, i in idx.items()}, beta[-1], len(rows)


def series(pa, sims, rng):
    """Best-of-7 with home team A (games 1,2,5,7 at A): pa = per-game P(A) at home, 1-pb away; returns A wins."""
    ha, aa = pa
    wins_a = np.zeros(sims, int); wins_b = np.zeros(sims, int)
    for gnum in range(7):
        p = ha if gnum in (0, 1, 4, 6) else aa
        live = (wins_a < 4) & (wins_b < 4)
        w = rng.random(sims) < p
        wins_a += live & w; wins_b += live & ~w
    return wins_a == 4


def simulate(lg, games, conf, div, sims=10000, seed=7):
    teams = sorted(conf)
    r, hfa, n_fit = ratings(games, teams)
    rng = np.random.default_rng(seed)
    T = len(teams); idx = {t: i for i, t in enumerate(teams)}
    R = np.array([r[t] for t in teams])[None, :] + rng.normal(0, RATING_NOISE[lg], (sims, T))
    pts = np.zeros((sims, T)); wins = np.zeros((sims, T))
    for g in games.values():   # games played
        if g.get("done") and g["home"] in idx and g["away"] in idx:
            h, a = idx[g["home"]], idx[g["away"]]
            hw = g["hs"] > g["as"]
            wins[:, h if hw else a] += 1
            pts[:, h if hw else a] += 2
            if lg == "nhl" and g.get("ot"):
                pts[:, a if hw else h] += 1
    for g in games.values():   # games to play
        if not g.get("done") and g["home"] in idx and g["away"] in idx:
            h, a = idx[g["home"]], idx[g["away"]]
            p = 1 / (1 + np.exp(-(R[:, h] - R[:, a] + hfa)))
            hw = rng.random(sims) < p
            wins[:, h] += hw; wins[:, a] += ~hw
            if lg == "nhl":
                ot = rng.random(sims) < OT_SHARE
                pts[:, h] += np.where(hw, 2, ot); pts[:, a] += np.where(hw, ot, 2)
    score = (pts if lg == "nhl" else wins) + rng.random((sims, T)) * 0.01   # random tiebreak
    out = {t: dict(playoffs=0., division=0., conference=0., title=0., rating=float(r[t])) for t in teams}

    def pgame(A, B):   # per-sim P(A beats B) at A's home and at B's home
        d = R[np.arange(sims), A] - R[np.arange(sims), B]
        return 1 / (1 + np.exp(-(d + hfa))), 1 / (1 + np.exp(-(d - hfa)))

    def play(A, B):   # A has home ice / court (better seed); returns winners array
        ha, aa = pgame(A, B)
        aw = np.zeros(sims, bool)
        wa = np.zeros(sims, int); wb = np.zeros(sims, int)
        for gnum in range(7):
            p = np.where(np.isin(gnum, (0, 1, 4, 6)), ha, aa)
            live = (wa < 4) & (wb < 4)
            w = rng.random(sims) < p
            wa += live & w; wb += live & ~w
        return np.where(wa == 4, A, B)

    def better(A, B):   # higher seed by regular-season score
        sa = score[np.arange(sims), A]; sb = score[np.arange(sims), B]
        return np.where(sa >= sb, A, B), np.where(sa >= sb, B, A)

    champs = {}
    for cname in sorted(set(conf.values())):
        ct = [t for t in teams if conf[t] == cname]
        ci = np.array([idx[t] for t in ct])
        order = ci[np.argsort(-score[:, ci], axis=1)]           # sims x n, best first
        for dname in sorted({div[t] for t in ct}):
            di = np.array([idx[t] for t in ct if div[t] == dname])
            top = di[np.argmax(score[:, di], axis=1)]
            for t in ct:
                if div[t] == dname:
                    out[t]["division"] += float(np.mean(top == idx[t]))
        if lg == "nba":
            s = [order[:, k] for k in range(10)]
            # play-in: 7v8 -> winner = 7 seed; loser vs (9v10 winner) -> 8 seed (single games, higher seed home)
            def one(A, B):
                ha, _ = pgame(A, B)
                return np.where(rng.random(sims) < ha, A, B)
            w78 = one(s[6], s[7]); l78 = np.where(w78 == s[6], s[7], s[6])
            w910 = one(s[8], s[9]); seed8 = one(l78, w910)
            seeds = s[:6] + [w78, seed8]
        else:
            seeds_list = []
            divs = sorted({div[t] for t in ct})
            dtops = []
            for dname in divs:
                di = np.array([idx[t] for t in ct if div[t] == dname])
                dord = di[np.argsort(-score[:, di], axis=1)]
                dtops.append(dord[:, :3])
            qualified = np.concatenate(dtops, axis=1)
            rest = []
            for k in range(order.shape[1]):
                rest.append(order[:, k])
            rest = np.stack(rest, axis=1)
            wc = np.zeros((sims, 2), int)
            for si in range(sims):
                q = set(qualified[si].tolist()); c = [x for x in rest[si] if x not in q]
                wc[si] = c[:2]
            # bracket: better division winner vs WC2, other vs WC1; 2v3 in each division
            d1w, d2w = dtops[0][:, 0], dtops[1][:, 0]
            s1 = score[np.arange(sims), d1w] >= score[np.arange(sims), d2w]
            topw = np.where(s1, d1w, d2w); othw = np.where(s1, d2w, d1w)
            topd = np.where(s1, 0, 1)
            m1 = play(topw, wc[:, 1]); m2 = play(othw, wc[:, 0])
            m3 = play(dtops[0][:, 1], dtops[0][:, 2]); m4 = play(dtops[1][:, 1], dtops[1][:, 2])
            # second round: winners within each division's half
            a_half = np.where(topd == 0, m1, m2); b_half = np.where(topd == 0, m2, m1)
            r2a = play(*better(a_half, m3)); r2b = play(*better(b_half, m4))
            cw = play(*better(r2a, r2b))
            seeds = None
            inpo = np.concatenate([dtops[0], dtops[1], wc], axis=1)
            for t in ct:
                out[t]["playoffs"] += float(np.mean((inpo == idx[t]).any(axis=1)))
        if lg == "nba":
            inpo = np.stack(seeds, axis=1)
            for t in ct:
                out[t]["playoffs"] += float(np.mean((inpo == idx[t]).any(axis=1)))
            q1 = play(seeds[0], seeds[7]); q2 = play(seeds[3], seeds[4]); q3 = play(seeds[2], seeds[5]); q4 = play(seeds[1], seeds[6])
            r2a = play(*better(q1, q2)); r2b = play(*better(q3, q4))
            cw = play(*better(r2a, r2b))
        for t in ct:
            out[t]["conference"] += float(np.mean(cw == idx[t]))
        champs[cname] = cw
    c1, c2 = list(champs.values())
    final = play(*better(c1, c2))
    for t in teams:
        out[t]["title"] = float(np.mean(final == idx[t]))
    return out, hfa, n_fit


def structure(lg):
    if lg == "nhl":
        st = (get("https://api-web.nhle.com/v1/standings/now") or {}).get("standings", [])
        return ({s["teamAbbrev"]["default"]: s["conferenceName"] for s in st},
                {s["teamAbbrev"]["default"]: s["divisionName"] for s in st})
    div = {t: d for d, ts in NBA_DIV.items() for t in ts.split()}
    return {t: ("East" if t in NBA_EAST else "West") for t in div}, div


KALSHI_FIX = {"SAS": "SA", "GSW": "GS", "NYK": "NY", "NOP": "NO", "UTA": "UTAH", "WAS": "WSH", "PHO": "PHX",
              "LA": "LAK", "NJ": "NJD", "SJ": "SJS", "TB": "TBL", "UTAH": "UTA", "VEG": "VGK", "MON": "MTL", "CLB": "CBJ"}
MARKETS = {"nba": [("KXNBA", "title"), ("KXNBAEAST", "conference"), ("KXNBAWEST", "conference"),
                   ("KXNBAPLAYOFF", "playoffs"), ("KXNBAATLANTIC", "division"), ("KXNBACENTRAL", "division"),
                   ("KXNBASOUTHEAST", "division"), ("KXNBANORTHWEST", "division"), ("KXNBAPACIFIC", "division"),
                   ("KXNBASOUTHWEST", "division")],
           "nhl": [("KXNHL", "title"), ("KXNHLEAST", "conference"), ("KXNHLWEST", "conference"),
                   ("KXNHLPLAYOFF", "playoffs"), ("KXNHLATLANTIC", "division"), ("KXNHLMETROPOLITAN", "division"),
                   ("KXNHLCENTRAL", "division"), ("KXNHLPACIFIC", "division")]}


def compare(lg, out):
    """Simulation vs Kalshi's price (mid, and the ask you'd pay) for every futures market Kalshi lists."""
    sys.path.insert(0, os.path.dirname(__file__))
    import futures
    rows = []
    for series, what in MARKETS[lg]:
        for et, ev in futures.kalshi_events(series).items():
            for name, s in ev["sels"].items():
                code = (s.get("ticker") or "").rsplit("-", 1)[-1]
                t = KALSHI_FIX.get(code, code)
                if lg == "nhl" and t not in out:
                    t = {v: k for k, v in NHL_FIX.items()}.get(t, t)
                if t not in out:
                    continue
                mc = out[t][what]
                mid = s["mid"] if s.get("mid") is not None else s["ask"] / 2
                rows.append((series, t, mc, mid, s["ask"], (1 - s["bid"]) if s.get("bid") else None))
    print(f"\n{lg.upper()} simulation vs Kalshi (yes price; buying 'no' costs 1 - bid):")
    print("  market            team   sim      Kalshi mid   gap    yes ask -> edge   no ask -> edge")
    for series, t, mc, mid, ask, nask in sorted(rows, key=lambda r: -abs(r[2] - r[3])):
        ey = mc - ask
        en = (1 - mc) - nask if nask is not None else None
        flag = " <<" if max(ey, en or -1) >= 0.05 else ""
        print(f"  {series:17s} {t:5s} {mc:6.1%}   {mid:6.1%}     {mc - mid:+6.1%}   {ask:5.2f} -> {ey:+6.1%}   "
              f"{(nask if nask is not None else float('nan')):5.2f} -> {(en if en is not None else float('nan')):+6.1%}{flag}")
    return rows


if __name__ == "__main__":
    lg = sys.argv[1]
    cache = sys.argv[2] if len(sys.argv) > 2 else "mc_cache"
    sims = int(sys.argv[3]) if len(sys.argv) > 3 else 10000
    conf, div = structure(lg)
    games = schedule(lg, cache)
    done = sum(1 for g in games.values() if g.get("done")); left = len(games) - done
    out, hfa, n = simulate(lg, games, conf, div, sims)
    print(f"{lg.upper()} Monte Carlo: {sims} seasons; ratings from {n} closing lines; {done} played, {left} left; "
          f"home edge {hfa:+.2f} (logit)")
    print("  team   rating  playoffs  division  conference   title")
    for t, o in sorted(out.items(), key=lambda kv: -kv[1]["title"]):
        print(f"  {t:5s}  {o['rating']:+.2f}   {o['playoffs']:6.1%}   {o['division']:6.1%}    {o['conference']:6.1%}   {o['title']:6.1%}")
    compare(lg, out)
    json.dump(out, open(os.path.join(cache, f"{lg}_mc.json"), "w"))
