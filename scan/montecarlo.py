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
LAST_SEASON = {"nba": ("2025-10-21", "2026-04-12"), "nhl": ("2025-10-07", "2026-04-16")}   # for the preseason prior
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


def schedule(lg, cache, season=None, tag="", box=True):
    """Every game of the season: completed (with score + closing moneylines) and remaining."""
    path = os.path.join(cache, f"{lg}{tag}_games.json")
    games = json.load(open(path)) if os.path.exists(path) else {}
    d0, d1 = (datetime.fromisoformat(x).date() for x in (season or SEASON[lg]))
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
    def closing(gid):   # closing moneylines (+ who played how much) for completed games (fetched once, cached)
        s = get(f"{ESPN}/{LEAGUE[lg]}/summary?event={gid}") or {}
        pc = (s.get("pickcenter") or [{}])[0]
        h, a = (pc.get("homeTeamOdds") or {}).get("moneyLine"), (pc.get("awayTeamOdds") or {}).get("moneyLine")
        box = {}
        for side in (s.get("boxscore") or {}).get("players") or []:
            team = abbr(lg, side["team"]["abbreviation"]); mins = box.setdefault(team, {})
            for st in side.get("statistics") or []:
                keys = st.get("keys") or []
                k = keys.index("minutes") if "minutes" in keys else keys.index("timeOnIce") if "timeOnIce" in keys else None
                if k is None or st.get("name") == "goalies":
                    continue   # goalies' minutes say nothing about value
                for a_ in st.get("athletes") or []:
                    v = (a_.get("stats") or [None] * (k + 1))[k] if len(a_.get("stats") or []) > k else None
                    try:
                        m = float(v.split(":")[0]) + float(v.split(":")[1]) / 60 if ":" in str(v) else float(v)
                    except (TypeError, ValueError, IndexError):
                        continue
                    mins[a_["athlete"]["id"]] = round(m, 1)
        return [h, a] if h and a else None, box
    need = [gid for gid, g in games.items() if g["done"] and ("ml" not in g or (box and "box" not in g))]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as ex:
        for gid, (ml, bx) in zip(need, ex.map(closing, need)):
            games[gid]["ml"] = ml
            if box:
                games[gid]["box"] = bx
    os.makedirs(cache, exist_ok=True)
    json.dump(games, open(path, "w"))
    return games


def imp(o):
    o = float(o)
    return 100 / (o + 100) if o > 0 else -o / (-o + 100)


def ratings(games, teams, prior=None, k=2.0, asof=None):
    """Weighted least squares: logit(P home) = r_h - r_a + hfa, recency-weighted, ridge toward the preseason prior
    (0 when there's none) with strength k (~ pseudo-games at full weight). asof: fit only games before that day."""
    idx = {t: i for i, t in enumerate(teams)}
    rows, ys, ws = [], [], []
    today = asof or datetime.now(timezone.utc).date()
    for g in games.values():
        if not g.get("done") or not g.get("ml") or g["home"] not in idx or g["away"] not in idx:
            continue
        day = datetime.fromisoformat(g["day"]).date()
        if day >= today and asof:
            continue
        ph, pa = imp(g["ml"][0]), imp(g["ml"][1])
        p = ph / (ph + pa)
        x = np.zeros(len(teams) + 1)
        x[idx[g["home"]]], x[idx[g["away"]]], x[-1] = 1, -1, 1
        age = (today - day).days
        rows.append(x); ys.append(math.log(p / (1 - p))); ws.append(0.5 ** (age / 45))
    X, y, W = np.array(rows).reshape(-1, len(teams) + 1), np.array(ys), np.diag(ws)
    lam = np.eye(len(teams) + 1) * k
    lam[-1, -1] = 0
    target = np.zeros(len(teams) + 1)
    if prior:
        target[:-1] = [prior.get(t, 0.0) for t in teams]
        target[:-1] -= target[:-1].mean()
    hfa0 = np.zeros(len(teams) + 1); hfa0[-1] = 1e-6
    beta = np.linalg.solve(X.T @ W @ X + lam + np.diag(hfa0), X.T @ W @ y + lam @ target)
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


def simulate(lg, games, conf, div, sims=10000, seed=7, prior=None, k=2.0, asof=None):
    teams = sorted(conf)
    r, hfa, n_fit = ratings(games, teams, prior, k, asof)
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


KEY_SHARE = {"nba": 0.12, "nhl": 0.065}   # share of team minutes / ice time that makes a player "key"


def injury_tags(lg, inj):
    """team -> note where an injury makes the sim's game-line ratings misleading going forward.
    Ratings come from recent closing lines: a key player out for a while is baked in (sim too LOW if he's coming
    back); a key player who just went out long-term is not (sim too HIGH)."""
    today = datetime.now(timezone.utc).date()
    tags = {}
    for x in inj or []:
        if x["share"] < KEY_SHARE[lg] or not x["gp"]:
            continue
        try:
            back = (datetime.fromisoformat(x["back"][:10]).date() - today).days if x.get("back") else None
        except ValueError:
            back = None
        name = (x["player"] or "?").split()[-1]
        if x["missed"] >= 5 and back is not None and back <= 45:
            tags.setdefault(x["team"], []).append(f"{name} back ~{back}d: sim likely LOW")
        elif x["missed"] <= 3 and (back is None or back >= 14):
            tags.setdefault(x["team"], []).append(f"{name} just out{f' ~{back}d' if back is not None else ''}: sim likely HIGH")
    return {t: "; ".join(v) for t, v in tags.items()}


def compare(lg, out, inj=None):
    """Simulation vs Kalshi's price (mid, and the ask you'd pay) for every futures market Kalshi lists.
    A gap on a team with an injury tag is the injury, not value."""
    tags = injury_tags(lg, inj)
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
        flag = (" <<" if max(ey, en or -1) >= 0.05 else "") + (f"  [{tags[t]}]" if t in tags else "")
        print(f"  {series:17s} {t:5s} {mc:6.1%}   {mid:6.1%}     {mc - mid:+6.1%}   {ask:5.2f} -> {ey:+6.1%}   "
              f"{(nask if nask is not None else float('nan')):5.2f} -> {(en if en is not None else float('nan')):+6.1%}{flag}")
    return rows


PRIOR_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mc_prior.json")
PRIOR = {"nba": (0.5, 1.0), "nhl": (0.7, 1.0)}   # (shrink of last season, strength k). Backtest Dec 5: next-3-day
# closing-line error, this season -- NBA 0.144 vs 0.177 before, NHL 0.028 vs 0.034. Nearly all of the gain is in the
# first month (and from the lighter ridge); by December the prior barely moves anything.


def load_prior(lg):
    """Preseason prior: last season's final ratings (from its closing lines), shrunk toward average."""
    try:
        last = json.load(open(PRIOR_FILE))[lg]
    except (OSError, KeyError, ValueError):
        return None, 2.0
    s, k = PRIOR[lg]
    return {t: s * v for t, v in last.items()}, k


def injuries(lg, games):
    """Players listed Out / on IR (ESPN), with how much they play and how long they've already been missing.
    A flag, not an adjustment: recent closing lines already price an absence the team has been playing through;
    the gaps are a star who JUST went out long-term (ratings too high) or is about to return (too low)."""
    d = get(f"{ESPN}/{LEAGUE[lg]}/injuries") or {}
    played = sorted((g for g in games.values() if g.get("done") and g.get("box")), key=lambda g: g["day"])
    out = []
    for t in d.get("injuries", []):
        for i in t.get("injuries", []):
            if i.get("status") == "Day-To-Day":
                continue
            a = i.get("athlete") or {}
            team = abbr(lg, (a.get("team") or {}).get("abbreviation", ""))
            href = ((a.get("headshot") or {}).get("href") or "") + " " + " ".join(l.get("href", "") for l in a.get("links") or [])
            pid = next((x.split(".")[0] for x in href.replace("/id/", "/players/full/").split("/players/full/")[1:]), None)
            tg = [g for g in played if team in g["box"]]
            mins = [g["box"][team][pid] for g in tg if pid in g["box"][team]]
            team_min = sum(sum(g["box"][team].values()) for g in tg) / max(len(tg), 1)
            last = max((k for k, g in enumerate(tg) if pid in g["box"][team]), default=None)
            out.append(dict(team=team, player=a.get("displayName"), status=i.get("status"),
                            back=(i.get("details") or {}).get("returnDate"), gp=len(mins), team_gp=len(tg),
                            min=round(sum(mins) / len(mins), 1) if mins else 0.0,
                            share=round(sum(mins) / len(mins) / team_min, 3) if mins and team_min else 0.0,
                            missed=(len(tg) - 1 - last) if last is not None else len(tg)))
    return sorted(out, key=lambda x: -x["share"])


def run(lg, cache, sims=10000, verbose=True):
    conf, div = structure(lg)
    games = schedule(lg, cache)
    prior, k = load_prior(lg)
    out, hfa, n = simulate(lg, games, conf, div, sims, prior=prior, k=k)
    if verbose:
        done = sum(1 for g in games.values() if g.get("done")); left = len(games) - done
        print(f"{lg.upper()} Monte Carlo: {sims} seasons; ratings from {n} closing lines; {done} played, {left} left; "
              f"home edge {hfa:+.2f} (logit); prior {'last season x%.1f, k=%g' % (PRIOR[lg][0], k) if prior else 'none'}")
        print("  team   rating  playoffs  division  conference   title")
        for t, o in sorted(out.items(), key=lambda kv: -kv[1]["title"]):
            print(f"  {t:5s}  {o['rating']:+.2f}   {o['playoffs']:6.1%}   {o['division']:6.1%}    {o['conference']:6.1%}   {o['title']:6.1%}")
    return out, games


GAMMA = "https://gamma-api.polymarket.com"
POLY = {"nba": [("NBA: 2027 Champion", "title"), ("NBA: 2027 Eastern Conference Champion", "conference"),
                ("NBA: 2027 Western Conference Champion", "conference"), ("NBA: Team to Make Playoffs", "playoffs")],
        "nhl": [("NHL: 2027 Champion", "title"), ("NHL: 2027 Eastern Conference Champion", "conference"),
                ("NHL: 2027 Western Conference Champion", "conference")]}
BOOK_VIEWS = {"pinnacle": "pinnacle", "circa": "circasports", "betfair": "betfair_ex_eu"}


def team_names(lg):
    """Full name / short name -> our abbreviation (ESPN team list)."""
    d = get(f"{ESPN}/{LEAGUE[lg]}/teams") or {}
    out = {}
    for t in ((d.get("sports") or [{}])[0].get("leagues") or [{}])[0].get("teams", []):
        t = t["team"]; a = abbr(lg, t["abbreviation"])
        for k in ("displayName", "shortDisplayName", "name", "location"):
            if t.get(k):
                out[t[k].lower()] = a
    if lg == "nba":
        out["los angeles clippers"] = "LAC"   # ESPN says "LA Clippers"
    return out


def to_abbr(name, names):
    n = (name or "").lower().strip()
    if n in names:
        return names[n]
    hits = {a for k, a in names.items() if len(k) > 3 and (k in n or n in k)}
    return hits.pop() if len(hits) == 1 else None


def poly_futures(lg, names):
    """Polymarket (free, no credits): {(what, team): mid} for title / conference / make-playoffs markets."""
    out = {}
    for title, what in POLY[lg]:
        q = requests.utils.quote(title.split(": ", 1)[1] if ": " in title else title)
        res = get(f"{GAMMA}/public-search?q={lg}%20{q}&limit_per_type=10&events_status=active") or {}
        ev = next((e for e in res.get("events", []) if e.get("title") == title and not e.get("closed")), None)
        for m in (ev or {}).get("markets", []):
            if m.get("closed"):
                continue
            t = to_abbr(m.get("groupItemTitle"), names)
            try:
                bid, ask = m.get("bestBid"), m.get("bestAsk")
                mid = (float(bid) + float(ask)) / 2 if bid and ask else float(json.loads(m["outcomePrices"])[0])
            except (TypeError, ValueError, KeyError, IndexError):
                continue
            if t:
                out[(what, t)] = round(mid, 4)
    return out


def book_futures(lg, names, day):
    """Sportsbook title odds the daily futures board pulled (archive/<day>/futures_<lg>_*.jsonl.gz -- no extra
    credits): per team, the de-vigged fair from Pinnacle / Circa / Betfair alone, all books equally, and the board's
    blend. Only the title market: the Odds API has no conference / division futures."""
    import glob, gzip
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import futures
    rec = None
    for f in sorted(glob.glob(os.path.join("archive", day, f"futures_{lg}_*.jsonl.gz"))):
        for line in gzip.open(f, "rt"):
            rec = json.loads(line)["data"]
    if not rec:
        return {}, []
    books = rec.get("books") or {}
    per = {}   # team -> {view: p}
    allb = {}
    for bk, prices in books.items():
        for bn, p in futures.book_probs(prices).items():
            t = to_abbr(bn, names)
            if not t:
                continue
            allb.setdefault(t, []).append(p)
            for view, key in BOOK_VIEWS.items():
                if bk == key:
                    per.setdefault(t, {})[view] = round(p, 4)
    for t, ps in allb.items():
        per.setdefault(t, {})["books"] = round(sum(ps) / len(ps), 4)
    for fair in (rec.get("fair") or {}).values():
        for n, p in fair.items():
            t = to_abbr(n, names)
            if t:
                per.setdefault(t, {})["board"] = p
    return per, sorted(books)


def sources(lg, rows, day):
    """Every outside price next to the sim: Kalshi (rows), Polymarket, and the sportsbooks for the title."""
    names = team_names(lg)
    poly = poly_futures(lg, names)
    bks, present = book_futures(lg, names, day)
    table = {}
    for series, t, mc, mid, ask, nask in rows:
        what = next(w for sr, w in MARKETS[lg] if sr == series)
        table.setdefault(f"{what}:{t}", dict(what=what, team=t, sim=round(mc, 4)))[f"kalshi_{series}"] = mid
    for (what, t), p in poly.items():
        table.setdefault(f"{what}:{t}", dict(what=what, team=t))["poly"] = p
    for t, v in bks.items():
        table.setdefault(f"title:{t}", dict(what="title", team=t)).update(v)
    return table, dict(poly=len(poly), books=present)


def track(cache, sims=10000):
    """Once a day: sim + Kalshi prices + injury flags per league -> archive/<date>/futmc_<lg>.json.gz (pushed to the
    PRIVATE archive by the workflow; Kalshi prices never go in this public repo's logs). Prints counts only."""
    import gzip
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    os.makedirs(os.path.join("archive", day), exist_ok=True)
    for lg in ("nba", "nhl"):
        try:
            out, games = run(lg, cache, sims, verbose=False)
            import io, contextlib
            with contextlib.redirect_stdout(io.StringIO()):
                inj = injuries(lg, games)
                rows = compare(lg, out, inj)
            try:
                table, have = sources(lg, rows, day)
            except Exception as e:  # noqa: BLE001
                table, have = {}, dict(error=f"{type(e).__name__}: {e}")
            rec = dict(ts=datetime.now(timezone.utc).isoformat(timespec="seconds"), league=lg, sims=sims, sources=table,
                       have=have,
                       prior=PRIOR[lg], sim=out,
                       kalshi=[dict(series=r[0], team=r[1], sim=round(r[2], 4), mid=r[3], ask=r[4], no_ask=r[5]) for r in rows],
                       injuries=inj, tags=injury_tags(lg, inj))
            with gzip.open(os.path.join("archive", day, f"futmc_{lg}.json.gz"), "wt") as f:
                json.dump(rec, f)
            gaps = sorted(abs(r[2] - r[3]) for r in rows)
            print(f"futures sim {lg}: {len(rows)} Kalshi markets, median gap {gaps[len(gaps) // 2] if gaps else 0:.1%}, "
                  f"{len(inj)} players out, {len(injury_tags(lg, inj))} teams injury-tagged; Polymarket {have.get('poly', 0)} prices; "
                  f"books: {', '.join(have.get('books') or []) or 'none this run'}")
        except Exception as e:  # noqa: BLE001
            print(f"futures sim {lg} failed: {type(e).__name__}: {e}")


if __name__ == "__main__":
    if sys.argv[1] == "track":
        cache = sys.argv[2] if len(sys.argv) > 2 else "mc_cache"
        track(cache, int(sys.argv[3]) if len(sys.argv) > 3 else 10000)
        sys.exit(0)
    lg = sys.argv[1]
    cache = sys.argv[2] if len(sys.argv) > 2 else "mc_cache"
    sims = int(sys.argv[3]) if len(sys.argv) > 3 else 10000
    out, games = run(lg, cache, sims)
    inj = injuries(lg, games)
    rows = compare(lg, out, inj)
    table, have = sources(lg, rows, datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    cols = ["sim", "kalshi", "poly", "pinnacle", "circa", "betfair", "books"]
    print(f"\n{lg.upper()} every source side by side (books: {', '.join(have['books']) or 'none archived today'}):")
    print("  market      team  " + "  ".join(f"{c:>8s}" for c in cols))
    for k, v in sorted(table.items(), key=lambda kv: (kv[1]["what"], -(kv[1].get("sim") or 0))):
        v = dict(v, kalshi=next((x for kk, x in v.items() if kk.startswith("kalshi_")), None))
        if (v.get("sim") or 0) < 0.02 and (v.get("kalshi") or 0) < 0.02:
            continue
        print(f"  {v['what']:10s}  {v['team']:5s} " + "  ".join(f"{v[c]:8.1%}" if v.get(c) is not None else f"{'-':>8s}" for c in cols))
    print(f"\n{lg.upper()} players out (ESPN), by share of team minutes; 'missed' = games already missed (lines price those):")
    for x in inj[:15]:
        print(f"  {x['team']:5s} {x['player'][:22]:22s} {x['status'][:15]:15s} {x['min']:5.1f} min ({x['share']:.0%})  "
              f"missed {x['missed']:2d} of {x['team_gp']}  back {x['back'] or '?'}")
    json.dump(out, open(os.path.join(cache, f"{lg}_mc.json"), "w"))
