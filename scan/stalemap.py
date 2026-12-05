"""Staleness map (owner, Dec 5): where do prices sit behind the market, and do those 'stale' prices hold up?

Replays the private odds archive in time order. At every moment, each venue's price on each market / number is
compared to fair line v0 built from every OTHER venue's fresh prices (books from the latest pull, exchanges from the
latest ~3-min snapshot; nothing older than FRESH_MIN; equal weights; $0 / tiny exchange orders ignored). A price
that is 2%+ better than that fair line opens a 'stale episode', which lasts until it stops being 2%+ better.
Each episode is then checked against the closing line (the same fair line at the last snapshot before the start):
did the close agree it was a good price (CLV > 0)?
Output: counts and percentages by sport, market type (main / alternate / team total), venue, ET hour and
minutes-before-start. Usage: python3 scan/stalemap.py <archive dir> [days]
"""
import glob, gzip, json, os, sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
sys.path.insert(0, os.path.dirname(__file__))
import scan as S

FRESH_MIN, BAR, CAP, MIN_SIZE = 10, 0.02, 0.12, 25
ET = timezone(timedelta(hours=-5))


def rows(d, kind, sport):
    for f in sorted(glob.glob(os.path.join(d, "*", f"{sport}_{kind}_*.jsonl.gz"))):
        with gzip.open(f, "rt") as fh:
            for line in fh:
                try:
                    yield json.loads(line)
                except ValueError:
                    pass


def run(d, sport):
    three = bool(S.SPORTS.get(sport, {}).get("three_way"))
    obs = []   # (t, gid, kind, line, venue, pa, pb, size_a, size_b, start, home, away) -- pa/pb = implied (ask) probs
    pin_main = {}
    for rec in rows(d, "main", sport):
        t = datetime.fromisoformat(rec["t"])
        for ev in rec["data"]:
            q = S.quotes(ev, three)
            for kind, rs in q.items():
                for r in rs:
                    if "d" in r:
                        continue          # soccer 3-way moneyline: not a two-sided market
                    if r["book"] == S.SHARP and kind != "h2h":
                        pin_main[(ev["id"], kind)] = r["line"]
                    obs.append((t, ev["id"], kind, r["line"], r["book"], S.prob(r["a"]), S.prob(r["b"]), None, None,
                                ev["commence_time"], ev["home_team"], ev["away_team"], r["a"], r["b"]))
    for rec in rows(d, "alt", sport):
        t = datetime.fromisoformat(rec["t"])
        ev = rec["data"]
        if not isinstance(ev, dict) or "id" not in ev:
            continue
        for kind, rs in S.alt_rows(ev, three_way=three).items():
            for r in rs:
                obs.append((t, ev["id"], kind, r["line"], r["book"], S.prob(r["a"]), S.prob(r["b"]), None, None,
                            ev["commence_time"], ev["home_team"], ev["away_team"], r["a"], r["b"]))
    for rec in rows(d, "exchange", sport):
        t = datetime.fromisoformat(rec["t"])
        two = defaultdict(dict)
        for bk, gid, home, away, start, kind, side, line, pr, size, vst in rec["data"]:
            if side in ("a", "b"):
                two[(gid, kind, line, bk, start, home, away)][side] = (pr, size)
        for (gid, kind, line, bk, start, home, away), v in two.items():
            if "a" in v and "b" in v:
                obs.append((t, gid, kind, line, bk, v["a"][0], v["b"][0], v["a"][1], v["b"][1], start, home, away,
                            S.american(v["a"][0]), S.american(v["b"][0])))
    obs.sort(key=lambda o: o[0])
    latest = defaultdict(dict)       # (gid, kind, line) -> venue -> obs
    open_ep, eps, last_fair = {}, [], {}

    def fair(key, t, without):
        use = []
        for v, o in latest[key].items():
            if v == without or (t - o[0]).total_seconds() > FRESH_MIN * 60:
                continue
            if o[7] is not None and min(o[7] or 0, o[8] or 0) < MIN_SIZE:
                continue
            use.append(o[5] / (o[5] + o[6]))
        return (sum(use) / len(use), len(use)) if len(use) >= 2 else (None, 0)

    for o in obs:
        t, gid, kind, line, venue = o[:5]
        start = datetime.fromisoformat(o[9].replace("Z", "+00:00"))
        if t >= start:
            continue
        key = (gid, kind, line)
        latest[key][venue] = o
        fa, n_all = fair(key, t, None)
        if fa is not None:
            last_fair[key] = (t, fa)
        for v, ov in list(latest[key].items()):
            if (t - ov[0]).total_seconds() > FRESH_MIN * 60:
                continue
            fv, n = fair(key, t, v)
            for si, side in ((0, "a"), (1, "b")):
                ek = (key, v, side)
                if fv is None or (ov[7] is not None and (ov[7 + si] or 0) < MIN_SIZE):
                    ev_ = None
                else:
                    ps = fv if side == "a" else 1 - fv
                    odds = ov[12 + si]
                    ev_ = ps * (1 + S.payout(odds, v, sport)) - 1
                if ev_ is not None and BAR <= ev_ <= CAP:
                    if ek not in open_ep:
                        mk = ("team total" if kind.startswith("tt_") else "main" if kind == "h2h" or
                              pin_main.get((gid, kind)) == line else "alternate")
                        open_ep[ek] = dict(sport=sport, gid=gid, kind=kind, line=line, venue=v, side=side, market=mk,
                                           t0=t, t1=t, ev=ev_, odds=ov[12 + si], start=start)
                    else:
                        open_ep[ek]["t1"] = t
                        open_ep[ek]["ev"] = max(open_ep[ek]["ev"], ev_)
                elif ek in open_ep:
                    eps.append(open_ep.pop(ek))
    eps += list(open_ep.values())
    for e in eps:   # the close: fair line (all venues) at the last snapshot before the start
        lf = last_fair.get((e["gid"], e["kind"], e["line"]))
        if lf:
            pc = lf[1] if e["side"] == "a" else 1 - lf[1]
            e["clv"] = pc * (1 + S.payout(e["odds"], e["venue"], sport)) - 1
            e["close_min"] = (e["start"] - lf[0]).total_seconds() / 60
    return eps


def table(title, eps, keyf, mn=5):
    g = defaultdict(list)
    for e in eps:
        g[keyf(e)].append(e)
    print(f"\n{title}")
    print("  group                              episodes  games  median EV  median lasted  close agreed (CLV+)  avg CLV")
    for k, xs in sorted(g.items(), key=lambda kv: -len(kv[1])):
        if len(xs) < mn:
            continue
        lasted = sorted((x["t1"] - x["t0"]).total_seconds() / 60 for x in xs)
        evs = sorted(x["ev"] for x in xs)
        cl = [x["clv"] for x in xs if "clv" in x and x.get("close_min", 99) <= 30]
        cs = f"{sum(c > 0 for c in cl) / len(cl):6.0%} of {len(cl):4d}   {sum(cl) / len(cl):+6.1%}" if cl else "      -                -"
        print(f"  {str(k)[:34]:34s} {len(xs):8d} {len({x['gid'] for x in xs}):6d}   {evs[len(evs) // 2]:+6.1%}"
              f"   {lasted[len(lasted) // 2]:6.0f} min      {cs}")


if __name__ == "__main__":
    d = sys.argv[1]
    sports = ["ncaab", "nba", "nhl", "nfl", "ncaaf", "epl", "ucl", "mls"]
    eps = []
    for sp in sports:
        try:
            eps += run(d, sp)
        except Exception as e:  # noqa: BLE001
            print(f"[{sp}] skipped: {type(e).__name__}: {e}")
    print(f"stale episodes (a price 2%+ better than fair line v0 from the other venues): {len(eps)} "
          f"over {len({e['gid'] for e in eps})} games; close agreed = CLV > 0 vs the close taken within 30 min of start")
    table("By sport", eps, lambda e: e["sport"])
    table("By market type", eps, lambda e: e["market"])
    table("By sport and market", eps, lambda e: (e["sport"], e["market"]))
    table("By sport, market and bet (over/under, home/away)", eps,
          lambda e: (e["sport"], e["market"], {"total": "over", "tt_home": "TT over", "tt_away": "TT over"}.get(e["kind"], "home")
                     if e["side"] == "a" else {"total": "under", "tt_home": "TT under", "tt_away": "TT under"}.get(e["kind"], "away")), mn=3)
    table("By venue", eps, lambda e: e["venue"])
    table("By venue and market", eps, lambda e: (e["venue"], e["market"]))
    table("By ET hour it appeared", eps, lambda e: e["t0"].astimezone(ET).hour)
    table("By time before start", eps, lambda e: ("<30m" if (e["start"] - e["t0"]).total_seconds() < 1800 else
                                                  "30-90m" if (e["start"] - e["t0"]).total_seconds() < 5400 else
                                                  "1.5-3h" if (e["start"] - e["t0"]).total_seconds() < 10800 else
                                                  "3-6h" if (e["start"] - e["t0"]).total_seconds() < 21600 else "6h+"))
