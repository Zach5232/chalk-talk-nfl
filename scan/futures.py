"""Futures: a daily board of every season-long market we can price, plus value alerts, in Discord #futures.

Sources
  * Kalshi (free): winners, conference/division winners, make-the-playoffs, CFP rounds, March Madness rounds.
  * Odds API outrights (about 4 credits a market a day): Super Bowl, NBA, Stanley Cup, CFB and March Madness
    champions, golf majors -- every book, incl. Pinnacle and Betfair where they price it.

Fair chance per team / player
  * Winner markets: each book de-vigged across the whole field (power method), weighted Pinnacle / Betfair 3x,
    LowVig 1.5x, other books 1x, plus Kalshi's bid/ask midpoint at 2x (1x if its spread is wide); renormalized.
  * Markets with no sharp book (CFB / March Madness champions): Kalshi is the anchor (owner's call, Nov 25).
  * Props that only Kalshi lists (divisions, make-the-playoffs, rounds): Kalshi midpoint -- shown on the board for
    watching; no alert, since there is nothing independent to compare against yet.

Alerts (bar 5%, 8% under a 3% fair chance), one message per team/player per market, edited in place when a
clearly better number appears (2%+ more EV). Stake shown: 1/16 Kelly. Bet it can be tapped more than once -- each
bet is kept with its own price and book. Board: one pinned message per sport, edited daily, with each pick's fair
chance, its 7-day move, and the best price. Daily snapshots in Firestore (scan_futures) build the movement history.
Counts only in the public log.
"""
import glob
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import requests

import scan as S

KAL = S.KALSHI
SPORT_LABEL = {"nfl": "🏈 NFL", "nba": "🏀 NBA", "nhl": "🏒 NHL", "ncaaf": "🏈 College football",
               "ncaab": "🏀 College basketball", "golf": "⛳ Golf"}

# key, label, sport, Kalshi series (or None), Odds API outright key (or None)
MARKETS = [
    ("sb", "Super Bowl", "nfl", "KXSB", "americanfootball_nfl_super_bowl_winner"),
    ("afc", "AFC champion", "nfl", "KXNFLAFCCHAMP", None),
    ("nfc", "NFC champion", "nfl", "KXNFLNFCCHAMP", None),
    ("nflpo", "Make the NFL playoffs", "nfl", "KXNFLPLAYOFF", None),
    ("nfl1", "AFC/NFC #1 seed", "nfl", "KXNFL1SEED", None),
    ("afce", "AFC East", "nfl", "KXNFLAFCEAST", None), ("afcn", "AFC North", "nfl", "KXNFLAFCNORTH", None),
    ("afcs", "AFC South", "nfl", "KXNFLAFCSOUTH", None), ("afcw", "AFC West", "nfl", "KXNFLAFCWEST", None),
    ("nfce", "NFC East", "nfl", "KXNFLNFCEAST", None), ("nfcn", "NFC North", "nfl", "KXNFLNFCNORTH", None),
    ("nfcs", "NFC South", "nfl", "KXNFLNFCSOUTH", None), ("nfcw", "NFC West", "nfl", "KXNFLNFCWEST", None),
    ("nba", "NBA champion", "nba", "KXNBA", "basketball_nba_championship_winner"),
    ("nbae", "NBA East", "nba", "KXNBAEAST", None), ("nbaw", "NBA West", "nba", "KXNBAWEST", None),
    ("nbapo", "Make the NBA playoffs", "nba", "KXNBAPLAYOFF", None),
    ("nbacup", "NBA Cup", "nba", "KXNBACUP", None),
    ("nbaatl", "Atlantic", "nba", "KXNBAATLANTIC", None), ("nbacen", "Central", "nba", "KXNBACENTRAL", None),
    ("nbase", "Southeast", "nba", "KXNBASOUTHEAST", None), ("nbanw", "Northwest", "nba", "KXNBANORTHWEST", None),
    ("nbapac", "Pacific", "nba", "KXNBAPACIFIC", None), ("nbasw", "Southwest", "nba", "KXNBASOUTHWEST", None),
    ("nhl", "Stanley Cup", "nhl", "KXNHL", "icehockey_nhl_championship_winner"),
    ("nhle", "NHL East", "nhl", "KXNHLEAST", None), ("nhlw", "NHL West", "nhl", "KXNHLWEST", None),
    ("nhlpo", "Make the NHL playoffs", "nhl", "KXNHLPLAYOFF", None),
    ("nhlpres", "Presidents' Trophy", "nhl", "KXNHLPRES", None),
    ("nhlatl", "Atlantic", "nhl", "KXNHLATLANTIC", None), ("nhlmet", "Metropolitan", "nhl", "KXNHLMETROPOLITAN", None),
    ("nhlcen", "Central", "nhl", "KXNHLCENTRAL", None), ("nhlpac", "Pacific", "nhl", "KXNHLPACIFIC", None),
    ("cfb", "CFB national champion", "ncaaf", "KXNCAAF", "americanfootball_ncaaf_championship_winner"),
    ("cfp", "Make the CFP", "ncaaf", "KXNCAAFPLAYOFF", None),
    ("cfpqf", "CFP quarterfinals", "ncaaf", "KXNCAAFQF", None),
    ("cfpsf", "CFP semifinals", "ncaaf", "KXNCAAFSF", None),
    ("cfptop", "CFP top seed", "ncaaf", "KXNCAAFTOPSEED", None),
    ("sec", "SEC champion", "ncaaf", "KXNCAAFSEC", None), ("b10", "Big Ten champion", "ncaaf", "KXNCAAFB10", None),
    ("b12", "Big 12 champion", "ncaaf", "KXNCAAFB12", None), ("acc", "ACC champion", "ncaaf", "KXNCAAFACC", None),
    ("aac", "AAC champion", "ncaaf", "KXNCAAFAAC", None), ("mwc", "Mountain West champion", "ncaaf", "KXNCAAFMWC", None),
    ("sbelt", "Sun Belt champion", "ncaaf", "KXNCAAFSBELT", None), ("mac", "MAC champion", "ncaaf", "KXNCAAFMAC", None),
    ("cusa", "C-USA champion", "ncaaf", "KXNCAAFCUSA", None),
    ("mm", "March Madness champion", "ncaab", "KXMARMAD", "basketball_ncaab_championship_winner"),
    ("mmround", "March Madness rounds", "ncaab", "KXMARMADROUND", None),
    ("masters", "Masters", "golf", None, "golf_masters_tournament_winner"),
    ("pgachamp", "PGA Championship", "golf", None, "golf_pga_championship_winner"),
    ("usopen", "US Open (golf)", "golf", None, "golf_us_open_winner"),
    ("open", "The Open", "golf", None, "golf_the_open_championship_winner"),
    # awards + win totals (owner, Dec 6): no sportsbook prices on the Odds API -- Kalshi + Polymarket only
    ("nflmvp", "NFL MVP", "nfl", "KXNFLMVP", None), ("nflopoy", "NFL Offensive POY", "nfl", "KXNFLOPOTY", None),
    ("nfldpoy", "NFL Defensive POY", "nfl", "KXNFLDPOTY", None), ("nfloroy", "NFL Offensive ROY", "nfl", "KXNFLOROTY", None),
    ("nfldroy", "NFL Defensive ROY", "nfl", "KXNFLDROTY", None), ("nflcpoy", "NFL Comeback POY", "nfl", "KXNFLCPOTY", None),
    ("nflcoy", "NFL Coach of the Year", "nfl", "KXNFLCOTY", None),
    ("nflwins", "NFL win totals", "nfl", "KXNFLWINS", None),
    ("nbamvp", "NBA MVP", "nba", "KXNBAMVP", None), ("nbaroy", "NBA Rookie of the Year", "nba", "KXNBAROY", None),
    ("nbadpoy", "NBA Defensive POY", "nba", "KXNBADPOY", None), ("nbacoy", "NBA Coach of the Year", "nba", "KXNBACOY", None),
    ("nbawins", "NBA win totals", "nba", "KXNBAWINS", None),
    ("hart", "Hart (NHL MVP)", "nhl", "KXNHLHART", None), ("calder", "Calder (NHL rookie)", "nhl", "KXNHLCALDER", None),
    ("norris", "Norris (NHL defenseman)", "nhl", "KXNHLNORRIS", None), ("vezina", "Vezina (NHL goalie)", "nhl", "KXNHLVEZINA", None),
    ("artross", "Art Ross (NHL points)", "nhl", "KXNHLROSS", None), ("richard", "Rocket Richard (NHL goals)", "nhl", "KXNHLRICHARD", None),
    ("heisman", "Heisman", "ncaaf", "KXHEISMAN", None), ("cfbcoy", "CFB Coach of the Year", "ncaaf", "KXNCAAFCOTY", None),
]
# Polymarket event per market (free, no credits): a second price next to Kalshi where no book prices it
POLY_SLUG = {"nflmvp": "pro-football-2026-mvp-winner",
             "nflopoy": "pro-football-2026-27-ap-offensive-player-of-the-year-winner",
             "nfldpoy": "pro-football-2026-27-ap-defensive-player-of-the-year-winner",
             "nfloroy": "pro-football-2026-27-ap-offensive-rookie-of-the-year-winner",
             "nfldroy": "pro-football-2026-27-ap-defensive-rookie-of-the-year-winner",
             "nflcpoy": "pro-football-2026-27-ap-comeback-player-of-the-year-winner",
             "nflcoy": "pro-football-2026-27-ap-coach-of-the-year-winner",
             "nbamvp": "nba-2026-27-mvp", "nbaroy": "nba-2026-27-rookie-of-the-year-20260624161716143",
             "nbadpoy": "nba-2026-27-defensive-player-of-the-year", "nbacoy": "nba-2026-27-coach-of-the-year",
             "hart": "nhl-hart-memorial-trophy-winner-2026-27", "calder": "nhl-2026-27-calder-trophy-20260625172243021",
             "norris": "nhl-james-norris-memorial-trophy-winner-2026-27", "vezina": "nhl-vezina-trophy-winner-2026-27",
             "artross": "nhl-art-ross-trophy-winner-2026-27", "richard": "nhl-maurice-rocket-richard-trophy-winner-2026-27",
             "heisman": "ncaa-football-2026-heisman-award-winner-20260731185656435",
             "cfbcoy": "ncaa-football-coach-of-the-year-20260803150734256"}
WIN_KEYS = {"nflwins", "nbawins"}
# on the board, snapshotted daily and archived, but no alerts until the owner OKs a rule for them (Dec 6): the fair
# line here is two prediction markets, and Polymarket is the source that hurt us on far alternates
BOARD_ONLY = set(POLY_SLUG) | WIN_KEYS
POLY_MAX_SPREAD = 0.15     # a wider Polymarket book is no price at all


def tight(sel):
    """A quote worth counting in a fair line: spread no wider than 2c or a quarter of the price (Dec 6: Kalshi's
    Kucherov Hart quote is 0.3c / 10c -- a 5% 'mid' nobody trades at)."""
    return sel.get("mid") and (sel.get("spread") or 1) <= max(0.02, 0.25 * sel["mid"])
WEIGHT = {"pinnacle": 3.0, "betfair_ex_eu": 3.0, "lowvig": 1.5}
SHARP_BOOKS = {"pinnacle", "betfair_ex_eu"}
KALSHI_ANCHOR = {"cfb", "mm"}
PROP_KEYS = {"nflpo", "nbapo", "nhlpo", "cfp", "cfpqf", "cfpsf", "mmround", "nflwins", "nbawins"}   # many teams can hit: no 100% total           # no sharp book prices these on the Odds API: Kalshi anchors the fair line
BAR, BAR_LONG, LONG_P = 0.05, 0.08, 0.03
MIN_FAIR = 0.03            # no alerts on picks under a 3% fair chance -- longshot prices are where the noise lives
MAX_EV = 0.25              # an 'edge' above this on a future is a pricing mistake, not value
KALSHI_MIN_MID = 0.04      # below this Kalshi's price is mostly its 1c tick + lottery demand
KELLY_DIV = 16
BETTER_EV = 0.02
FUT_BOOKS = (S.BET_BOOKS - {"draftkings"}) | {"kalshi"}   # places you can bet


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def kalshi_events(series):
    """{event_ticker: {"title", "close", "sels": {name: dict(bid, ask, mid, spread, vol, ticker)}}} for open markets."""
    out, cursor = {}, None
    for _ in range(10):
        d = S._get(f"{KAL}/markets", dict(series_ticker=series, status="open", limit=1000, **({"cursor": cursor} if cursor else {})))
        for m in (d or {}).get("markets", []):
            name = (m.get("yes_sub_title") or m.get("subtitle") or "").strip()
            bid, ask = _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
            if not name or ask is None or ask <= 0 or ask >= 1:
                continue
            mid = (bid + ask) / 2 if bid and bid > 0 else None
            ev = out.setdefault(m["event_ticker"], dict(title=m.get("title") or "", sels={},
                                                         close=m.get("expected_expiration_time") or m.get("close_time")))
            ev["sels"][name] = dict(bid=bid or 0.0, ask=ask, mid=mid, spread=(ask - bid) if bid else None,
                                    vol=_f(m.get("volume_fp")) or 0.0, ticker=m.get("ticker"))
        cursor = (d or {}).get("cursor")
        if not cursor:
            break
        time.sleep(0.2)
    return out


GAMMA = "https://gamma-api.polymarket.com"


def _poly_sel(m):
    try:
        bid, ask = float(m.get("bestBid") or 0), float(m.get("bestAsk") or 0)
    except (TypeError, ValueError):
        return None
    if m.get("closed") or not 0 < ask < 1 or bid <= 0 or ask - bid > POLY_MAX_SPREAD:
        return None
    return dict(bid=bid, ask=ask, mid=(bid + ask) / 2, spread=ask - bid)


def poly_event(slug):
    """{name: dict(bid, ask, mid, spread)} for one Polymarket event (each outcome is its own yes/no market)."""
    d = S._get(f"{GAMMA}/events", dict(slug=slug)) or []
    ev = d[0] if isinstance(d, list) and d else {}
    out = {}
    for m in ev.get("markets") or []:
        sel = _poly_sel(m)
        if sel and m.get("groupItemTitle"):
            out[m["groupItemTitle"].strip()] = sel
    return out


def poly_nfl_wins():
    """{team full name: {"N+ wins": sel}} -- Polymarket's 'more than 8.5 wins' is Kalshi's '9+ wins'."""
    out = {}
    for page in (1, 2, 3):
        d = S._get(f"{GAMMA}/public-search", dict(q="2026 Win Total", limit_per_type=50, events_status="active",
                                                    page=page)) or {}
        evs = d.get("events") or []
        for e in evs:
            if not (e.get("slug") or "").startswith("pro-football-") or "win-total" not in e["slug"]:
                continue
            for m in e.get("markets") or []:
                g = re.match(r"Will the (.+?) (?:have|win) more than ([0-9.]+) (?:wins|games)", m.get("question") or "")
                sel = _poly_sel(m)
                if g and sel:
                    out.setdefault(g.group(1), {})[f"{int(float(g.group(2)) + 0.5)}+ wins"] = sel
        if len(evs) < 50:
            break
    return out


def poly_for(key, evs):
    """Polymarket prices per Kalshi event of this market ({event_ticker: {name: sel}}); {} when there are none."""
    try:
        if key in POLY_SLUG and len(evs) == 1:
            return {next(iter(evs)): poly_event(POLY_SLUG[key])}
        if key == "nflwins":
            teams = poly_nfl_wins()
            out = {}
            for et, ev in evs.items():   # Kalshi: 'Will the New York G pro football team ...' -> 'New York Giants'
                g = re.match(r"Will the (.+?) pro football team", ev.get("title") or "")
                hit = [t for t in teams if g and t.startswith(g.group(1))]
                if len(hit) == 1:
                    out[et] = teams[hit[0]]
            return out
    except Exception as e:  # noqa: BLE001 -- Polymarket down never stops the board
        S.log(f"futures [{key}] polymarket: {type(e).__name__}")
    return {}


REUSE_DIR = S.os.environ.get("FUT_REUSE_DIR")   # 'board' re-run (owner, Dec 16): today's archived book prices, 0 credits


def reused_books(key):
    """{book: {name: odds}} from today's archived 9 AM pull of this market -- no Odds API call."""
    import gzip
    fs = sorted(glob.glob(os.path.join(REUSE_DIR, datetime.now(timezone.utc).strftime("%Y-%m-%d"), f"futures_{key}_*.jsonl.gz")))
    if not fs:
        return {}
    *_, last = gzip.open(fs[-1], "rt").read().splitlines()
    return json.loads(last)["data"].get("books") or {}


def odds_outright(okey):
    """{book: {name: american odds}} from the Odds API (one call, every region)."""
    key = S.os.environ.get("ODDS_API_KEY")
    if not key:
        return {}, 0
    r = requests.get(f"{S.ODDS}/{okey}/odds", timeout=60, params=dict(
        apiKey=key, regions="us,us2,us_ex,eu", markets="outrights", oddsFormat="american"))
    S.note_used(r)
    if r.status_code in (404, 422) or not r.ok:
        return {}, 0
    books = {}
    for e in r.json():
        for b in e.get("bookmakers", []):
            for mk in b.get("markets", []):
                books.setdefault(b["key"], {}).update({o["name"]: o["price"] for o in mk.get("outcomes", [])})
    return books, int(r.headers.get("x-requests-last") or 0)


def match(name, names):
    """The one name in `names` that is the same team / player as `name`, or None."""
    n = S.norm(name)
    exact = [x for x in names if S.norm(x) == n]
    if exact:
        return exact[0]
    hits = [x for x in names if S.name_hits(name, x) or S.name_hits(x, name)]
    return hits[0] if len(hits) == 1 else None


def book_probs(prices):
    """De-vig one book's whole field (power method) -> {name: fair chance}.
    Placeholder prices (-1000 or shorter in a field of 8+, e.g. Betfair's -10000 on teams nobody trades) are dropped,
    and a book whose field still adds to over 175% is skipped -- backtest Dec 6: Betfair's NBA title feed had them all
    last season (field total up to 517%), which put the Wizards at 21% and cut the Thunder from 40% to 19%."""
    prices = {n: o for n, o in prices.items() if not (len(prices) >= 8 and o <= -1000)}
    names = list(prices)
    imps = [S.prob(prices[n]) for n in names]
    if len(names) < 3 or sum(imps) < 0.9 or sum(imps) > 1.75:
        return {}
    return dict(zip(names, S.devig_n(imps)))


def price_market(key, sport, sels, books, poly=None):
    """Fair chance per Kalshi/odds name, plus every bettable price. Returns (rows, anchored).
    `poly`: Polymarket prices for the same event (awards / win totals), a source and a place to bet."""
    names = list(sels) or sorted({n for b in books.values() for n in b})
    canon = {}   # book outcome name -> our name
    for b in books.values():
        for bn in b:
            if bn not in canon:
                canon[bn] = match(bn, names) if sels else bn
    acc = {n: [] for n in names}
    for bk, prices in books.items():
        for bn, p in book_probs(prices).items():
            n = canon.get(bn)
            if n in acc:
                acc[n].append((WEIGHT.get(bk, 1.0), p, bk))
    kal_mid = {n: s["mid"] for n, s in sels.items() if s.get("mid")}
    ksum = sum(kal_mid.values())
    winner = key not in PROP_KEYS
    for n, m in kal_mid.items():
        if winner and ksum > 1:
            m = m / ksum   # take out Kalshi's overround -- never scale UP (Dec 14 audit: when most of a field has no bid,
            # the few quoted names add to well under 100%, and scaling them up put McDavid's Art Ross at 97.8% vs Kalshi's 89%)
        wk = 2.0 if (sels[n].get("spread") or 1) <= 0.06 else 1.0
        if key in BOARD_ONLY and not tight(sels[n]):
            continue
        if books and sels[n]["mid"] < KALSHI_MIN_MID:
            continue   # Kalshi longshots trade at 1-2c no matter what (1c tick, lottery buyers): books price those
        acc.setdefault(n, []).append((wk if key not in KALSHI_ANCHOR else 3.0, m, "kalshi"))
    pmap = {}   # our name -> Polymarket name
    for pn in (poly or {}):
        n = match(pn, names) if sels else pn
        if n and n not in pmap.values():
            pmap[pn] = n
    # raw mids, not scaled by their own sum: Polymarket often lists only part of a field (no Shanahan in its NFL
    # Coach of the Year on Dec 6), and scaling a partial field up inflates everyone in it
    pmid = {pn: poly[pn]["mid"] for pn in pmap if tight(poly[pn])}
    for pn, m in pmid.items():
        if m < KALSHI_MIN_MID and pmap[pn] in kal_mid:
            continue   # same 1c-longshot noise as Kalshi
        acc.setdefault(pmap[pn], []).append((2.0 if poly[pn]["spread"] <= 0.06 else 1.0, m, "polymarket"))
    rows = []
    for n, xs in acc.items():
        if not xs:
            continue
        fair = sum(w * p for w, p, _ in xs) / sum(w for w, _, _ in xs)
        rows.append(dict(name=n, fair=fair, srcs={bk for _, _, bk in xs}))
    if winner and key not in BOARD_ONLY:   # board-only fields drop loose quotes: rescaling what's left inflates it
        tot = sum(r["fair"] for r in rows) or 1
        if not books:
            tot = max(tot, 1.0)   # Kalshi-only field (divisions, Presidents' Trophy...): same rule, down only
        for r in rows:
            r["fair"] /= tot
    anchored = any(bk in SHARP_BOOKS for b in [books] for bk in b) or key in KALSHI_ANCHOR
    for r in rows:   # bettable prices for this name
        offers = []
        for bk, prices in books.items():
            bn = next((x for x in prices if canon.get(x) == r["name"]), None)
            if bn is not None and bk in FUT_BOOKS:
                offers.append((bk, int(prices[bn]), None))
        s = sels.get(r["name"])
        if s:
            offers.append(("kalshi", S.american(s["ask"]), s["ask"]))
        pn = next((x for x, n in pmap.items() if n == r["name"]), None)
        if pn:
            offers.append(("polymarket", S.american(poly[pn]["ask"]), poly[pn]["ask"]))
        r["offers"] = offers
    return rows, anchored and bool(books or key in KALSHI_ANCHOR)


def ev_of(fair, odds, book, sport):
    return fair * (1 + S.payout(odds, book, sport)) - 1


def best_offer(r, sport):
    best = None
    for bk, odds, pr in r["offers"]:
        e = ev_of(r["fair"], odds, bk, sport)
        if best is None or e > best[3]:
            best = (bk, odds, pr, e)
    return best


def kelly_stake(fair, odds, book, sport):
    b = S.payout(odds, book, sport)
    f = (fair * (b + 1) - 1) / b if b > 0 else 0
    return max(1, round(max(f, 0) / KELLY_DIV * S.BANKROLL))


# ---------------- Discord ----------------
_FCH = [None]


def futures_channel():
    if _FCH[0] is None:
        try:
            gid = S.bot("GET", f"/channels/{S.channel_id()}")["guild_id"]
            chans = S.bot("GET", f"/guilds/{gid}/channels") or []
            _FCH[0] = next((c["id"] for c in chans if "future" in (c.get("name") or "").lower() and c.get("type") == 0), "")
        except Exception as e:  # noqa: BLE001
            S.log(f"futures channel lookup failed: {type(e).__name__}")
            _FCH[0] = ""
    return _FCH[0]


_BTH = [None]


def board_thread(st):
    """The 'board' thread (in or near #futures) the owner made for the daily board; #futures itself if none."""
    if _BTH[0] is None:
        _BTH[0] = st.get("board_thread") or ""
        try:
            gid = S.bot("GET", f"/channels/{S.channel_id()}")["guild_id"]
            ths = (S.bot("GET", f"/guilds/{gid}/threads/active") or {}).get("threads", [])
            fc = futures_channel()
            if fc:   # an archived thread still counts (posting to it reopens it)
                ths += (S.bot("GET", f"/channels/{fc}/threads/archived/public") or {}).get("threads", [])
            hit = next((t["id"] for t in ths if "board" in (t.get("name") or "").lower()), None)
            if hit:
                _BTH[0] = hit
        except Exception as e:  # noqa: BLE001
            S.log(f"board thread lookup failed: {type(e).__name__}")
    return _BTH[0] or futures_channel()


CASHOUT_ROW = {"type": 1, "components": [{"type": 2, "style": 2, "label": "Cash-out offer", "custom_id": "cashout",
                                          "emoji": {"name": "💵"}}]}
CASHOUT_FROM = "2026-12-07"   # the running scanner learns the button at its 7 AM hand-off; before that a tap opens 'Log your bet'
HEDGE_AT = 0.10          # show the Kalshi lock-in once a bet could win 10%+ of the bankroll


def post(text, edit_id=None, buttons=False, ch=None, comps=None):
    if S.DRY or not S.BOT:
        print("   [futures]" + (" [edit]" if edit_id else ""), text.replace("\n", " | ")[:400])
        return edit_id or f"dry-{abs(hash(text)) % 10**8}"
    ch = ch or futures_channel()
    if not ch:
        return None
    body = {"content": text[:1990], **({"components": S.BUTTONS} if buttons else {}), **({"components": comps} if comps else {})}
    if edit_id:
        try:
            S.bot("PATCH", f"/channels/{ch}/messages/{edit_id}", json=body)
            return edit_id
        except Exception:  # noqa: BLE001
            pass
    m = S.bot("POST", f"/channels/{ch}/messages", json=body)
    if buttons:
        S.BOT_MSGS.add(m["id"])
    return m["id"]


def pin(mid, ch=None):
    if S.DRY or not S.BOT or not mid:
        return
    try:
        S.bot("PUT", f"/channels/{ch or futures_channel()}/pins/{mid}")
    except Exception:  # noqa: BLE001 -- needs Manage Messages; the board still works unpinned
        pass


def pct(p):
    return f"{p * 100:.1f}%" if p >= 0.01 else f"{p * 100:.2f}%"


def odds_str(o):
    return f"{o:+d}"


# ---------------- the daily run ----------------
def delete_msg(mid):
    if S.DRY or not S.BOT or not mid:
        return True
    try:
        S.bot("DELETE", f"/channels/{futures_channel()}/messages/{mid}")
        return True
    except requests.HTTPError as e:
        return e.response is not None and e.response.status_code == 404   # already gone


def cleanup(seen=None):
    """Delete alerts that are no longer plays -- unless you bet them (those stay, with the 🚫 note, for tracking)."""
    now = datetime.now(timezone.utc)
    seen = seen if seen is not None else {p["_id"]: p for p in S.fs_recent("scan_plays", "start", now.isoformat())
                                          if p.get("kind") == "future"}
    n = 0
    for pid, x in seen.items():
        if x.get("withdrawn") and not x.get("taken") and x.get("msg_id") and not x.get("deleted"):
            if delete_msg(x["msg_id"]):
                x["deleted"] = now.isoformat()
                S.fs_set(f"scan_plays/{pid}", {k: v for k, v in x.items() if k != "_id"})
                n += 1
            time.sleep(0.3)
    S.log(f"futures cleanup: {n} old alert(s) deleted")
    return n


def run(force=False):
    now = datetime.now(timezone.utc)
    today = now.astimezone(S.ET).strftime("%Y-%m-%d")
    st = S.fs_get("scan_state/futures") or {}
    if st.get("day") == today and not force:
        return S.log("futures: already ran today")
    if REUSE_DIR and not glob.glob(os.path.join(REUSE_DIR, now.strftime("%Y-%m-%d"), "futures_*")):
        return S.log("futures: board redraw skipped -- no archived prices for today yet")   # don't mark the day done
    credits = 0
    board = {}       # sport -> list of (market label, rows)
    alerts = 0
    seen = {p["_id"]: p for p in S.fs_recent("scan_plays", "start", now.isoformat()) if p.get("kind") == "future"}
    bets = load_my_futures()   # owner (Dec 16): his own bets shown under the team on the board, not a separate post
    matched = set()
    for key, label, sport, series, okey in MARKETS:
        try:
            evs = kalshi_events(series) if series else {}
            polys = poly_for(key, evs)
            books, c = (reused_books(key), 0) if REUSE_DIR else odds_outright(okey) if okey else ({}, 0)
            credits += c
        except Exception as e:  # noqa: BLE001 -- one market down never stops the board
            S.log(f"futures [{key}]: {type(e).__name__}: {str(e)[:80]}")
            continue
        groups = list(evs.items()) or ([("", dict(title=label, sels={}, close=None))] if books else [])
        fairs = {}
        for et, ev in groups:
            sub = label + (f" · {round_label(et)}" if len(groups) > 1 else "")
            rows, anchored = price_market(key, sport, ev["sels"], books if len(groups) == 1 else {}, polys.get(et))
            if not rows:
                continue
            rows.sort(key=lambda r: -r["fair"])
            fairs[et] = {r["name"]: round(r["fair"], 5) for r in rows}
            snap_id = f"{key}_{re.sub(r'[^A-Za-z0-9]', '', et) or 'x'}"
            prev = S.fs_get(f"scan_futures/{snap_id}_{(now - timedelta(days=7)).astimezone(S.ET).strftime('%Y-%m-%d')}") or {}
            S.fs_set(f"scan_futures/{snap_id}_{today}", dict(day=today, market=key, label=sub, sport=sport,
                                                             fair={r["name"]: round(r["fair"], 5) for r in rows}))
            wk = prev.get("fair") or {}
            for r in rows:
                r["move"] = (r["fair"] - wk[r["name"]]) if r["name"] in wk else None
                r["best"] = best_offer(r, sport if sport != "golf" else "nfl")
            attach_my_bets(key, et, rows, ev["sels"], bets, matched)
            board.setdefault(sport, []).append((sub, rows))
            if anchored and not S.is_paper() and not REUSE_DIR:   # silent day / board re-run: no alerts
                alerts += alert_market(key, sub, sport, et, ev, rows, seen, now)
        # every book's raw prices + Kalshi + the board's blended fair line -> private archive (sim tracker compares
        # sim vs Kalshi vs Pinnacle / Circa / Betfair / all books; paid odds never go in this public repo's logs)
        if not REUSE_DIR:   # a board re-run re-uses the archive: don't write a second copy
            S.archive("futures", key, dict(label=label, books=books, kalshi={et: ev["sels"] for et, ev in evs.items()},
                                           poly=polys, fair=fairs), now)
    if not S.is_paper():
        S.log(f"my futures: {len(bets)} bet(s), {len(matched)} on the board")
        dashboards(board, st, unmatched=[b for i, b in enumerate(bets) if i not in matched])
    S.fs_set("scan_state/futures", dict(st, day=today, at=now.isoformat()))
    S.log(f"futures: {sum(len(v) for v in board.values())} markets, {alerts} alert(s)/update(s), {credits} credits")


def round_label(event_ticker):
    tag = (event_ticker or "").split("-")[-1]
    tag = re.sub(r"^\d+", "", tag)   # '27R16' -> 'R16'
    names = {"R76": "make the tournament", "R68": "make the tournament", "R64": "make round of 64",
             "R32": "make round of 32", "R16": "Sweet 16", "R8": "Elite 8", "F4": "Final Four", "T2": "title game"}
    return names.get(tag, tag or event_ticker)


def alert_market(key, sub, sport, et, ev, rows, seen, now):
    n = 0
    live = set()
    fee_sport = sport if sport != "golf" else "nfl"
    for r in rows:
        b = r["best"]
        if not b:
            continue
        bk, odds, pr, e = b
        bar = BAR_LONG if r["fair"] < LONG_P else BAR
        if key in BOARD_ONLY:
            continue   # awards / win totals: board only until the owner OKs an alert rule
        if r["fair"] < MIN_FAIR or e < bar or e > MAX_EV or (len(r["srcs"]) < 2 and key not in KALSHI_ANCHOR):
            continue
        if bk == "kalshi" and key in KALSHI_ANCHOR:
            continue   # Kalshi is the fair line here: can't be value against itself
        pid = re.sub(r"[^A-Za-z0-9_.+-]", "_", f"fut_{key}_{et}_{r['name']}")
        live.add(pid)
        if r.get("mine"):
            continue   # owner (Dec 16): already bet it -- no play, no 🎯
        r["alerted"] = True
        old = seen.get(pid)
        if old and e < (old.get("ev") or 0) + BETTER_EV:
            continue
        stake = kelly_stake(r["fair"], odds, bk, fee_sport)
        price = S.price_str(odds, bk, pr)
        bkn = S.BOOK_NAMES.get(bk, bk)
        head = (f"🔄 **Better number** -- first posted at {old['first_price']} @ {old['first_book']}\n" if old else "")
        text = (f"{head}🏆 **{SPORT_LABEL.get(sport, sport)} future** · {sub}\n"
                f"**{r['name']} · {price} @ {bkn}**\n"
                f"Fair {pct(r['fair'])} ({odds_str(S.american(r['fair']))}) · EV {e:+.1%} · bet ${stake} (1/16 Kelly) · "
                f"money locked until {(ev.get('close') or '')[:10] or 'the season ends'}")
        shown = text + (f"\n{old['status_line']}" if (old or {}).get("status_line") else "")   # keep your bets on it
        mid = post(shown, edit_id=(old or {}).get("msg_id"), buttons=True)
        close = ev.get("close") or (now + timedelta(days=180)).isoformat()
        doc = dict(old or {}, kind="future", sport=sport, fut=key, event_id=et, label=f"{r['name']} -- {sub}", side="a",
                   line=None, book=bk, odds=odds, odds_alerted=odds, price_prob=pr, ev=round(e, 4),
                   p_fair=round(r["fair"], 5), fair_odds=S.american(r["fair"]), stake_usd=stake, bar=bar,
                   start=close.replace("Z", "+00:00"), home=r["name"], away="", alerted=True, msg_id=mid,
                   msg_text=text, msg_base=text, via="bot", alerted_at=now.isoformat(), ch=futures_channel() if not S.DRY else None,
                   first_price=(old or {}).get("first_price") or price, first_book=(old or {}).get("first_book") or bkn)
        S.fs_set(f"scan_plays/{pid}", doc)
        seen[pid] = dict(doc, _id=pid)
        n += 1
    # earlier alerts in this market that no longer clear the bar: say so on the message (bets you logged stay)
    fair = {r["name"]: r for r in rows}
    for pid, x in list(seen.items()):
        if x.get("fut") != key or x.get("event_id") != et or pid in live or x.get("withdrawn"):
            continue
        r = fair.get(x.get("home"))
        why = (f"fair now {pct(r['fair'])}, best EV {r['best'][3]:+.1%}" if r and r.get("best") else "no longer priced")
        if r and r["fair"] < MIN_FAIR:
            why = f"longshot (fair {pct(r['fair'])}) -- pricing noise, not value"
        txt = ((x.get("msg_base") or x.get("msg_text") or "") + (f"\n{x['status_line']}" if x.get("status_line") else "")
               + f"\n🚫 **No longer a play** -- {why}")
        if x.get("taken"):   # you bet it: no 'no longer a play' -- the 'Your bet now' line below tracks its value
            x.update(withdrawn=now.isoformat())
        else:                # never bet: just remove it
            x.update(withdrawn=now.isoformat(), deleted=now.isoformat() if delete_msg(x.get("msg_id")) else None)
        S.fs_set(f"scan_plays/{pid}", {k: v for k, v in x.items() if k != "_id"})
        n += 1
    # your futures in this market: what each bet is worth at today's fair line (edited once a day, when it moves)
    fee_sport = sport if sport != "golf" else "nfl"
    for pid, x in list(seen.items()):
        if x.get("fut") != key or x.get("event_id") != et or not x.get("taken") or not x.get("msg_id"):
            continue
        r = fair.get(x.get("home"))
        if not r:
            continue
        bets = x.get("bets") or [dict(stake=x.get("stake_taken") or 0, odds=x.get("taken_odds") or x.get("odds"),
                                       book=x.get("taken_book") or x.get("book"))]
        tot = sum(b.get("stake") or 0 for b in bets) or 1
        now_v = sum((b.get("stake") or 0) * (r["fair"] * (1 + S.payout(b.get("odds") or x["odds"], b.get("book") or x["book"],
                                                                          fee_sport)) - 1) for b in bets) / tot
        then_f = x.get("p_fair") or r["fair"]
        then_v = sum((b.get("stake") or 0) * (then_f * (1 + S.payout(b.get("odds") or x["odds"], b.get("book") or x["book"],
                                                                          fee_sport)) - 1) for b in bets) / tot
        # cash out or hold: what the bet is worth at today's fair line, in dollars (owner, Dec 6)
        win_usd = sum((b.get("stake") or 0) * (1 + S.payout(b.get("odds") or x["odds"], b.get("book") or x["book"], fee_sport))
                      for b in bets)
        hold_usd = r["fair"] * win_usd
        btn_ok = datetime.now(S.ET).strftime("%Y-%m-%d") >= CASHOUT_FROM
        base = x.get("msg_text") or x.get("msg_base") or ""
        stale_note = "🚫 **No longer a play" in base
        if (x.get("value_now") is not None and abs(x["value_now"] - now_v) < 0.005 and not stale_note
                and x.get("hold_usd") is not None and (x.get("cashout_btn") or not btn_ok)):
            continue          # no real change since the last edit
        icon = "📈" if now_v >= then_v else "📉"
        vline = (f"{icon} **Your bet now: {now_v:+.1%}** (was {then_v:+.1%} when you bet · fair "
                 f"{pct(then_f)} → {pct(r['fair'])}, {datetime.now(S.ET).strftime('%b %-d')})")
        if x.get("status_line") and x["status_line"] not in base:
            base += f"\n{x['status_line']}"
        cline = (f"💵 **Hold value ${hold_usd:,.2f}** (pays ${win_usd:,.2f} if it wins) · a cash-out is only worth "
                 f"taking above ${hold_usd:,.2f} " + ("-- tap Cash-out offer to check one" if btn_ok else ""))
        ks = (ev.get("sels") or {}).get(x.get("home")) or {}
        if win_usd - tot >= HEDGE_AT * S.BANKROLL and ks.get("bid"):
            q = 1 - ks["bid"]                       # Kalshi 'No' costs 1 - the Yes bid
            c = q + 0.07 * q * (1 - q)              # + Kalshi's fee
            locked = win_usd * (1 - c)              # buy win_usd 'No' contracts: same money back either way
            cline += (f"\n🛡️ Lock in **${locked:,.2f}** either way: buy {win_usd:,.0f} 'No' on Kalshi at {q * 100:.0f}¢ "
                      f"(${win_usd * c:,.2f}) -- costs ${hold_usd - locked:,.2f} of value vs holding")
        base = "\n".join(ln for ln in base.split("\n")
                         if not ln.startswith(("📈 **Your bet now", "📉 **Your bet now", "🚫 **No longer a play",
                                               "💵 **Hold value", "🛡️ Lock in")))
        x["msg_text"] = base
        post(base + "\n" + vline + "\n" + cline, edit_id=x["msg_id"], comps=S.BUTTONS + [CASHOUT_ROW] if btn_ok else None)
        x.update(cashout_btn=btn_ok, value_now=round(now_v, 4), value_line=vline, hold_usd=round(hold_usd, 2), win_usd=round(win_usd, 2),
                 fair_now=round(r["fair"], 5))
        S.fs_set(f"scan_plays/{pid}", {k: v for k, v in x.items() if k != "_id"})
    return n



SHORT_BOOK = {"fanduel": "FD", "betmgm": "MGM", "williamhill_us": "Caesars", "betonlineag": "BetOnline", "espnbet": "ESPN",
              "betrivers": "BetRivers", "ballybet": "Bally", "kalshi": "Kalshi", "polymarket": "Poly", "novig": "Novig",
              "prophetx": "PX", "fanatics": "Fanatics", "hardrockbet": "HardRock", "fliff": "Fliff", "bet365": "bet365", "thescore": "theScore"}
SHOW_WINNER, SHOW_PROP = 6, 10   # rows per market on the board (owner, Dec 14: shorter board)
MOVE_SHOW = 0.03                 # 'biggest moves' list: 3+ points in 7 days


def _bk(b):
    return SHORT_BOOK.get(b, S.BOOK_NAMES.get(b, b))


def _good(key, r):
    """(text, ev) when the best price beats the fair line, else ('', None)."""
    b = r.get("best")
    if not b or b[3] <= 0 or r.get("mine"):
        return "", None   # already bet (owner, Dec 16): no ✅ / 🎯, so it isn't taken twice
    if r["fair"] < MIN_FAIR or b[3] > MAX_EV:
        return "", None   # Dec 14 audit: +300000 longshots showed as '+287%' -- the same floor / cap the alerts use
    if key in BOARD_ONLY and len(r["srcs"]) < 2:
        return "", None   # two prediction markets that don't both price it: no 'better than fair' call
    return (f" 🎯 +{b[3]:.1%}" if r.get("alerted") else f" ✅ +{b[3]:.1%}"), b[3]


def _mv(r):
    m = r.get("move")
    return f" {'▲' if m > 0 else '▼'}{abs(m) * 100:.1f}" if m is not None and abs(m) >= 0.005 else ""


def _row(key, r):
    b = r.get("best")
    good, _ = _good(key, r)
    bp = f" · {_bk(b[0])} {odds_str(b[1])}{good}" if b else ""
    return f"• {r['name']} **{pct(r['fair'])}**{_mv(r)} ({odds_str(S.american(r['fair']))}){bp}" + \
        "".join("\n  " + _ticket(r, b) for b in r.get("mine") or [])


def _ticket(r, b):
    """One of the owner's bets on this team, valued at today's fair chance (Kalshi ones also at Kalshi's bid)."""
    cost, pays = float(b.get("cost") or 0), float(b.get("pays") or 0)
    hold = r["fair"] * pays
    book = (b.get("book") or "kalshi").lower()
    t = f"🎟️ {_bk(book)} ${cost:,.2f} → ${pays:,.2f} · worth ${hold:,.2f} ({hold / cost - 1:+.0%})" if cost else "🎟️ bet"
    bid = (b.get("_bid") or 0) if book == "kalshi" else 0
    if bid:
        t += f" · cash-out ${max(pays * (bid - 0.07 * bid * (1 - bid)), 0):,.2f}"
    return t


def proj_wins(rows):
    """Median wins from a win-total ladder: where P(N+ wins) crosses 50% (linear between rungs)."""
    lad = sorted((int(re.sub(r"\D", "", r["name"]) or 0), r["fair"]) for r in rows)
    for (a, pa), (b, pb) in zip(lad, lad[1:]):
        if pa >= 0.5 >= pb and pa > pb:
            return a + (b - a) * (pa - 0.5) / (pa - pb)
    if lad and lad[0][1] < 0.5:
        return lad[0][0] - 0.5      # under the lowest rung
    return lad[-1][0] + 0.5 if lad else None


def sport_lines(sport, mkts, unmatched=()):
    """One sport's board (owner, Dec 14 layout review): what's worth a look first, then each market, compact."""
    lines = ["\u200b", f"# {SPORT_LABEL.get(sport, sport)} futures",
             f"-# {datetime.now(S.ET).strftime('%a %b %-d')} · fair chance · 7-day move · (fair odds) · best price · "
             "✅ better than fair · 🎯 posted as a play · 🎟️ your bet"]
    mine = [(r, b) for _, rows in mkts for r in rows for b in r.get("mine") or []]
    if mine:
        cost = sum(float(b.get("cost") or 0) for _, b in mine)
        worth = sum(r["fair"] * float(b.get("pays") or 0) for r, b in mine)
        lines.append(f"🎟️ **Your {len(mine)} bet(s):** paid ${cost:,.2f} · worth ${worth:,.2f} at fair ({worth / cost - 1:+.0%})"
                     if cost else f"🎟️ **Your {len(mine)} bet(s)**")
    keyof = lambda sub: next((k for k, lab, *_ in MARKETS if sub.startswith(lab)), "")
    good, moves = [], []
    for sub, rows in mkts:
        key = keyof(sub)
        short = sub.replace(" · ", " ")
        for r in rows:
            g, e = _good(key, r)
            if e is not None:
                good.append((e, f"• {short}: {r['name']} {_bk(r['best'][0])} {odds_str(r['best'][1])} · fair {pct(r['fair'])}{g}"))
            if key not in WIN_KEYS and key != "mmround" and r.get("move") is not None and abs(r["move"]) >= MOVE_SHOW:
                moves.append((abs(r["move"]), f"• {short}: {r['name']} {pct(r['fair'])}{_mv(r)}"))
    if good:
        lines += ["", "### ✅ Better than fair today"] + [t for _, t in sorted(good, key=lambda x: -x[0])[:8]]
    if moves:
        lines += ["", "### 📈 Biggest moves (7 days)"] + [t for _, t in sorted(moves, key=lambda x: -x[0])[:6]]
    wins_done = set()
    for sub, rows in mkts:
        key = keyof(sub)
        if key in WIN_KEYS:   # one compact block: each team's projected wins (where its ladder crosses 50%)
            if key in wins_done:
                continue
            wins_done.add(key)
            lab = next(lab for k, lab, *_ in MARKETS if k == key)
            proj = []
            for sub2, rows2 in mkts:
                if sub2.startswith(lab) and rows2:
                    w = proj_wins(rows2)
                    if w is not None:
                        proj.append((w, sub2.split(" · ")[-1]))
            if proj:
                proj.sort(key=lambda x: -x[0])
                lines += ["", f"### {lab} -- projected wins (Kalshi + Polymarket)"]
                for i in range(0, len(proj), 6):
                    lines.append(" · ".join(f"{t} **{w:.1f}**" for w, t in proj[i:i + 6]))
            continue
        if key == "mmround":   # one line per team across the rounds, instead of a list per round
            if key in wins_done:
                continue
            wins_done.add(key)
            lab = next(lab for k, lab, *_ in MARKETS if k == key)
            rounds = [("Sweet 16", "S16"), ("Elite 8", "E8"), ("Final Four", "F4"), ("title game", "final")]
            by = {}
            for sub2, rows2 in mkts:
                if sub2.startswith(lab):
                    rd = sub2.split(" · ")[-1]
                    for r in rows2:
                        by.setdefault(r["name"], {})[rd] = r["fair"]
            top = sorted(by, key=lambda t: -(by[t].get("Final Four") or 0))[:SHOW_PROP]
            if top:
                lines += ["", f"### {lab} (chance to reach)"]
                for t in top:
                    lines.append(f"• {t} — " + " · ".join(f"{ab} **{pct(by[t][rd])}**" for rd, ab in rounds if rd in by[t]))
            continue
        # owner (Dec 17): teams he holds don't use up the list -- it still shows SHOW_WINNER / SHOW_PROP teams he
        # could bet, plus every one he holds, plus any other ✅ (better than fair) further down
        free = [r for r in rows if not r.get("mine")]
        if key in PROP_KEYS:   # make-the-playoffs style: the contested teams, not the locks
            show = [r for r in free if 0.10 <= r["fair"] <= 0.90][:SHOW_PROP] or free[:SHOW_WINNER]
        else:
            show = free[:SHOW_WINNER]
        show = show + [r for r in rows if r not in show and (r.get("mine") or _good(key, r)[1] is not None)]
        show.sort(key=lambda r: -r["fair"])
        lines += ["", f"### {sub}"] + [_row(key, r) for r in show]
    if unmatched:
        lines += ["", "🎟️ not priced today: " + " · ".join(f"{b.get('pick')} ({b.get('market')})" for b in unmatched)]
    lines += ["", "━━━━━━━━━━━━━━━━━━━━", "\u200b"]   # divider + space before the next sport
    return lines


MY_FUTURES_FILE = os.environ.get("SCAN_MY_FUTURES", "state/my_futures.json")   # private repo, branch scanner-fixes


def load_my_futures():
    """my_futures.json (private repo only): [{"market": key, "pick": name, "book": key, "cost": $, "pays": $ if it wins,
    "placed": "YYYY-MM-DD", "event": optional Kalshi event}]. The public log gets counts only."""
    try:
        return json.load(open(MY_FUTURES_FILE)) if os.path.exists(MY_FUTURES_FILE) else []
    except Exception as e:  # noqa: BLE001
        S.log(f"my futures: unreadable ({type(e).__name__})")
        return []


def attach_my_bets(key, et, rows, sels, bets, matched):
    """Hang each of the owner's bets on its team's row (r['mine']); `matched` collects the bet indexes placed."""
    names = [r["name"] for r in rows]
    for i, b in enumerate(bets):
        if i in matched or b.get("market") != key or (b.get("event") and b["event"] != et):
            continue
        n = match(b.get("pick", ""), names)
        r = next((x for x in rows if x["name"] == n), None) if n else None
        if r is None:
            continue
        matched.add(i)
        r.setdefault("mine", []).append(dict(b, _bid=(sels.get(n) or {}).get("bid") or 0))


DASH_V = 3       # board layout version: a change re-posts the whole board once, in order
DASH_SPARE = 1   # blank spare messages kept under each sport's dashboard, so it can grow without a new post


def dash_chunks(lines, size=1900):
    """Split a dashboard into Discord-sized messages (whole lines)."""
    text, chunks = "", []
    for ln in lines:
        if text and len(text) + len(ln) + 1 > size:
            chunks.append(text)
            text = ""
        text += ln + "\n"
    chunks.append(text)
    return chunks


def dashboards(board, st, unmatched=()):
    """One pinned message per sport (edited daily): top of each market, fair chance, 7-day move, best price."""
    bch = board_thread(st) if not S.DRY else None
    ids = dict(st.get("dash") or {})
    if not S.DRY and st.get("dash_ch", futures_channel()) != bch:   # board moved: clear the old messages
        for old_ids in ids.values():
            for mid in old_ids:
                try:
                    S.bot("DELETE", f"/channels/{st.get('dash_ch') or futures_channel()}/messages/{mid}")
                except Exception:  # noqa: BLE001
                    pass
        ids = {}
    all_chunks = {}
    sport_of = {k: sp for k, _, sp, *_ in MARKETS}
    for sport, mkts in board.items():
        all_chunks[sport] = dash_chunks(sport_lines(sport, mkts, [b for b in unmatched if sport_of.get(b.get("market")) == sport]))
    # owner (Dec 14): the board is edited in place, never added to. A sport that outgrows its messages used to get a new
    # one at the bottom (out of order, a new post). Now: each sport keeps DASH_SPARE blank spare message(s); if it still
    # outgrows them, the whole board is deleted and re-posted once, in order, with fresh spares.
    rebuild = st.get("dash_v") != DASH_V or \
        any(len(ch) > len(ids.get(sp) or []) for sp, ch in all_chunks.items() if ids.get(sp)) or \
        (ids and any(not ids.get(sp) for sp in all_chunks))
    if rebuild and not S.DRY:
        for old_ids in ids.values():
            for mid in old_ids:
                try:
                    S.bot("DELETE", f"/channels/{bch}/messages/{mid}")
                except Exception:  # noqa: BLE001
                    pass
        ids = {}
    for sport in [sp for sp in ids if sp not in all_chunks]:   # a sport left the board: blank its messages
        for mid in ids[sport]:
            post("\u200b", edit_id=mid, ch=bch)
    moved = False
    for sport, chunks in all_chunks.items():
        old = ids.get(sport) or []
        slots = old if old else [None] * (len(chunks) + DASH_SPARE)
        new = []
        for i, mid0 in enumerate(slots):
            ch = chunks[i] if i < len(chunks) else "\u200b"   # board got shorter (or a spare): a blank message
            mid = post(ch, edit_id=mid0, ch=bch)
            if mid and mid != mid0 and i < len(chunks):
                pin(mid, bch)
            moved = moved or bool(mid0 and mid != mid0)   # an edit failed (message deleted?): it went to the bottom
            new.append(mid)
        ids[sport] = new
    st["dash"] = ids
    st["dash_v"] = 0 if moved else DASH_V   # out of order: rebuild the board on the next run
    st["dash_ch"] = bch
    if _BTH[0]:
        st["board_thread"] = _BTH[0]


def clv_report():
    """Futures CLV (owner, Dec 6): every futures alert this season -- did the board's fair line move toward it after it
    posted? From the board's daily snapshots (scan_futures/<market>_<event>_<day>). Detail -> the private trophy room;
    the log gets counts only."""
    now = datetime.now(timezone.utc)
    today = now.astimezone(S.ET).date()
    alerts = [x for x in S.fs_recent("scan_plays", "start", now.isoformat()) if x.get("kind") == "future" and x.get("alerted_at")]
    rows = []
    for x in alerts:
        snap = f"{x['fut']}_{re.sub(r'[^A-Za-z0-9]', '', x['event_id']) or 'x'}"
        d0 = datetime.fromisoformat(x["alerted_at"]).astimezone(S.ET).date()
        path = []
        d = d0
        while d <= today:
            doc = S.fs_get(f"scan_futures/{snap}_{d.strftime('%Y-%m-%d')}") or {}
            f = (doc.get("fair") or {}).get(x.get("home"))
            if f is not None:
                path.append((d, f))
            d += timedelta(days=1)
        if not path:
            continue
        sport = x["sport"] if x["sport"] != "golf" else "nfl"
        pay = S.payout(x["odds"], x["book"], sport)
        f0, f1 = x["p_fair"], path[-1][1]
        rows.append(dict(x=x, f0=f0, f1=f1, ev0=f0 * (1 + pay) - 1, ev1=f1 * (1 + pay) - 1, days=(path[-1][0] - d0).days,
                         be=1 / (1 + pay)))
    if not rows:
        return S.log("futclv: no alerts with snapshots")
    up = [r for r in rows if r["f1"] > r["f0"] + 1e-4]
    dn = [r for r in rows if r["f1"] < r["f0"] - 1e-4]
    still = [r for r in rows if r["ev1"] > 0]
    real = [r for r in rows if r["f0"] >= MIN_FAIR]
    lines = [f"### 📊 Futures CLV -- {len(rows)} alerts since they posted (board's fair line then vs now)",
             f"Fair moved **toward** the alert on {len(up)}, against on {len(dn)}, flat {len(rows) - len(up) - len(dn)}. "
             f"Still +EV at the alert price now: **{len(still)} of {len(rows)}**. "
             f"Average fair change {sum(r['f1'] - r['f0'] for r in rows) / len(rows) * 100:+.2f} pts "
             f"(alerts with fair {pct(MIN_FAIR)}+: {sum(r['f1'] - r['f0'] for r in real) / max(len(real), 1) * 100:+.2f} pts, n {len(real)}).",
             "```", f"{'alert':34s} {'price':>7s} {'fair then':>9s} {'now':>6s} {'EV then':>8s} {'now':>7s} {'days':>4s}  bet"]
    for r in sorted(rows, key=lambda r: -(r["ev1"] - r["ev0"])):
        x = r["x"]
        lines.append(f"{x['label'][:34]:34s} {odds_str(x['odds']):>7s} {r['f0']:9.1%} {r['f1']:6.1%} {r['ev0']:+8.1%} "
                     f"{r['ev1']:+7.1%} {r['days']:4d}  {'✅' if x.get('taken') else ''}")
    lines.append("```")
    msg = "\n".join(lines)
    for i in range(0, len(msg), 1900):
        S.report_send(msg[i:i + 1900] if i == 0 else "```\n" + msg[i:i + 1900].strip("`\n") + "\n```")
    S.log(f"futclv: {len(rows)} alerts; fair toward {len(up)}, against {len(dn)}; still +EV {len(still)}")
