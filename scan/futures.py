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
]
WEIGHT = {"pinnacle": 3.0, "betfair_ex_eu": 3.0, "lowvig": 1.5}
SHARP_BOOKS = {"pinnacle", "betfair_ex_eu"}
KALSHI_ANCHOR = {"cfb", "mm"}
PROP_KEYS = {"nflpo", "nfl1", "nbapo", "nhlpo", "cfp", "cfpqf", "cfpsf", "mmround"}   # many teams can hit: no 100% total           # no sharp book prices these on the Odds API: Kalshi anchors the fair line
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


def price_market(key, sport, sels, books):
    """Fair chance per Kalshi/odds name, plus every bettable price. Returns (rows, anchored)."""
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
        if winner and ksum > 0:
            m = m / ksum   # a winner field must add to 100%
        wk = 2.0 if (sels[n].get("spread") or 1) <= 0.06 else 1.0
        if books and sels[n]["mid"] < KALSHI_MIN_MID:
            continue   # Kalshi longshots trade at 1-2c no matter what (1c tick, lottery buyers): books price those
        acc.setdefault(n, []).append((wk if key not in KALSHI_ANCHOR else 3.0, m, "kalshi"))
    rows = []
    for n, xs in acc.items():
        if not xs:
            continue
        fair = sum(w * p for w, p, _ in xs) / sum(w for w, _, _ in xs)
        rows.append(dict(name=n, fair=fair, srcs={bk for _, _, bk in xs}))
    if winner:
        tot = sum(r["fair"] for r in rows) or 1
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


def post(text, edit_id=None, buttons=False, ch=None):
    if S.DRY or not S.BOT:
        print("   [futures]" + (" [edit]" if edit_id else ""), text.replace("\n", " | ")[:400])
        return edit_id or f"dry-{abs(hash(text)) % 10**8}"
    ch = ch or futures_channel()
    if not ch:
        return None
    body = {"content": text[:1990], **({"components": S.BUTTONS} if buttons else {})}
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
    credits = 0
    board = {}       # sport -> list of (market label, rows)
    alerts = 0
    seen = {p["_id"]: p for p in S.fs_recent("scan_plays", "start", now.isoformat()) if p.get("kind") == "future"}
    for key, label, sport, series, okey in MARKETS:
        try:
            evs = kalshi_events(series) if series else {}
            books, c = odds_outright(okey) if okey else ({}, 0)
            credits += c
        except Exception as e:  # noqa: BLE001 -- one market down never stops the board
            S.log(f"futures [{key}]: {type(e).__name__}: {str(e)[:80]}")
            continue
        groups = list(evs.items()) or ([("", dict(title=label, sels={}, close=None))] if books else [])
        fairs = {}
        for et, ev in groups:
            sub = label + (f" · {round_label(et)}" if len(groups) > 1 else "")
            rows, anchored = price_market(key, sport, ev["sels"], books if len(groups) == 1 else {})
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
            board.setdefault(sport, []).append((sub, rows))
            if anchored:
                alerts += alert_market(key, sub, sport, et, ev, rows, seen, now)
        # every book's raw prices + Kalshi + the board's blended fair line -> private archive (sim tracker compares
        # sim vs Kalshi vs Pinnacle / Circa / Betfair / all books; paid odds never go in this public repo's logs)
        S.archive("futures", key, dict(label=label, books=books, kalshi={et: ev["sels"] for et, ev in evs.items()},
                                       fair=fairs), now)
    dashboards(board, st)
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
        if r["fair"] < MIN_FAIR or e < bar or e > MAX_EV or (len(r["srcs"]) < 2 and key not in KALSHI_ANCHOR):
            continue
        if bk == "kalshi" and key in KALSHI_ANCHOR:
            continue   # Kalshi is the fair line here: can't be value against itself
        pid = re.sub(r"[^A-Za-z0-9_.+-]", "_", f"fut_{key}_{et}_{r['name']}")
        live.add(pid)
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
        base = x.get("msg_text") or x.get("msg_base") or ""
        stale_note = "🚫 **No longer a play" in base
        if x.get("value_now") is not None and abs(x["value_now"] - now_v) < 0.005 and not stale_note:
            continue          # no real change since the last edit
        icon = "📈" if now_v >= then_v else "📉"
        vline = (f"{icon} **Your bet now: {now_v:+.1%}** (was {then_v:+.1%} when you bet · fair "
                 f"{pct(then_f)} → {pct(r['fair'])}, {datetime.now(S.ET).strftime('%b %-d')})")
        if x.get("status_line") and x["status_line"] not in base:
            base += f"\n{x['status_line']}"
        base = "\n".join(ln for ln in base.split("\n")
                         if not ln.startswith(("📈 **Your bet now", "📉 **Your bet now", "🚫 **No longer a play")))
        x["msg_text"] = base
        post(base + "\n" + vline, edit_id=x["msg_id"])
        x.update(value_now=round(now_v, 4), value_line=vline)
        S.fs_set(f"scan_plays/{pid}", {k: v for k, v in x.items() if k != "_id"})
    return n


def dashboards(board, st):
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
    for sport, mkts in board.items():
        lines = ["\u200b", f"# {SPORT_LABEL.get(sport, sport)} futures",
                 f"-# {datetime.now(S.ET).strftime('%a %b %-d')} · fair chance · 7-day move · fair odds · best price · "
                 "✅ better than fair (under the 5% bar) · 🎯 posted as a play"]
        for sub, rows in mkts:
            key = next((k for k, lab, *_ in MARKETS if sub.startswith(lab)), "")
            if key in PROP_KEYS:   # make-the-playoffs style: the contested teams, not the locks
                show = [r for r in rows if 0.10 <= r["fair"] <= 0.90][:14] or rows[:8]
            else:
                show = rows[:8]
            lines.append("")
            lines.append(f"### {sub}")
            for r in show:
                mv = ""
                if r.get("move") is not None and abs(r["move"]) >= 0.005:
                    mv = f" ({'▲' if r['move'] > 0 else '▼'}{abs(r['move']) * 100:.1f})"
                b = r.get("best")
                good = ""
                if b and b[3] > 0:   # best price beats the fair line: how much, and whether it's an alert
                    good = f" 🎯 +{b[3]:.1%} play" if r.get("alerted") else f" ✅ +{b[3]:.1%}"
                bp = f" · best {odds_str(b[1])} {S.BOOK_NAMES.get(b[0], b[0])}{good}" if b else ""
                lines.append(f"• {r['name']} — **{pct(r['fair'])}**{mv} · fair **{odds_str(S.american(r['fair']))}**{bp}")
        lines += ["", "━━━━━━━━━━━━━━━━━━━━", "\u200b"]   # divider + space before the next sport
        text, chunks = "", []
        for ln in lines:
            if len(text) + len(ln) + 1 > 1900:
                chunks.append(text)
                text = ""
            text += ln + "\n"
        chunks.append(text)
        old = ids.get(sport) or []
        new = []
        for i, ch in enumerate(chunks):
            mid = post(ch, edit_id=old[i] if i < len(old) else None, ch=bch)
            if mid and (i >= len(old) or mid != old[i]):
                pin(mid, bch)
            new.append(mid)
        for extra in old[len(chunks):]:   # board got shorter: blank the leftover message
            post("​", edit_id=extra, ch=bch)
        ids[sport] = new
    st["dash"] = ids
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
