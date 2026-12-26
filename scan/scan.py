"""
Value scanner: NFL, NBA, college basketball, NHL and college football game lines (moneyline, spread, total) at every book and exchange
you can bet, priced against the sharp market. No model -- the fair line is the market itself.

    python3 scan/scan.py watch [--minutes 330]   loop: free exchange checks every ~3 min, paid confirm pulls on triggers
    python3 scan/scan.py pull [sport]            one paid pull now (all sports if none given)
    python3 scan/scan.py grade                   finals (ESPN, free) -> win/loss, profit, closing-line value

How it decides:
  * Fair line = weighted consensus of every book, each devigged at its own number (Pinnacle 3x, exchanges 2x, others
    1x), leaving out the book being checked. A play must beat that consensus AND Pinnacle alone by the bar (3%; 4% for
    Kalshi / Polymarket and anything more than 6 hours before start -- both closed badly in the NHL price-play test).
  * Free every cycle: Novig, Kalshi and Polymarket prices vs the last fair line. Paid pulls (Odds API, ~3 credits for a
    whole sport: 10 named books x 3 markets) only when something says the fair line may be stale:
      - an exchange price clears the bar against a fair line older than 10 minutes (confirm before alerting)
      - exchanges moved 2.5+ points on a game since the last pull (news; slow books may lag)
      - a logged play starts within 20 minutes (closing line for grading)
      - nothing pulled for 3 hours and games start within 12 hours (baseline)
  * Hard credit cap per month (SCAN_CREDIT_CAP, default 3000) and an even daily share of what's left.

Discord: each game/market/side is posted once, with cents (exchanges) or implied % (books) next to the American odds.
A better number later edits that same message ("Better number at ...", showing the first price) -- no repost.

Storage: Firestore scan_state/* and scan_plays/*. This repo is public: no odds are written to it and the log prints
counts only (prices go to Firestore and Discord). SCAN_DRY=1 keeps state in local files and prints alerts instead.
"""
import argparse, collections, csv, io, json, math, os, queue, re, sys, threading, time
from datetime import datetime, timedelta, timezone
from statistics import NormalDist
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
N = NormalDist()
DRY = os.environ.get("SCAN_DRY", "").lower() in ("1", "true", "yes")
POST = os.environ.get("SCAN_POST", "1").lower() in ("1", "true", "yes")
# paper mode (owner, Nov 28): Discord completely silent -- every play still found, logged and graded on results
PAPER = os.environ.get("SCAN_PAPER", "").lower() in ("1", "true", "yes")
PAPER_DAYS = {d.strip() for d in os.environ.get("SCAN_PAPER_DAYS", "").split(",") if d.strip()}   # ET dates run silent


def is_paper():
    """Silent mode: the scanner runs, logs and grades every play, but nothing posts to Discord. Always (SCAN_PAPER) or
    on the listed ET days (SCAN_PAPER_DAYS -- owner, Sun Dec 6: Mon Dec 7 runs with no alerts)."""
    return PAPER or (bool(PAPER_DAYS) and datetime.now(timezone(timedelta(hours=-5))).strftime("%Y-%m-%d") in PAPER_DAYS)
PROJECT = "stock-model-42fb2"
ODDS = "https://api.the-odds-api.com/v4/sports"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
NOVIG = "https://api.novig.com/v3/public"
GAMMA = "https://gamma-api.polymarket.com"
UA = {"User-Agent": "value-scan", "Accept": "application/json"}

SPORTS = {
    "nfl":   dict(odds="americanfootball_nfl", novig="NFL", poly=["nfl"], label="NFL",
                  kalshi=dict(h2h="KXNFLGAME", spread="KXNFLSPREAD", total="KXNFLTOTAL"),
                  sd=dict(spread=13.5, total=13.5, tt_home=9.5, tt_away=9.5), max_move=0.0),
    "nba":   dict(odds="basketball_nba", novig="NBA", poly=["nba"], label="NBA",
                  kalshi=dict(h2h="KXNBAGAME", spread="KXNBASPREAD", total="KXNBATOTAL"),
                  sd=dict(spread=12.0, total=17.0, tt_home=10.4, tt_away=10.4), max_move=2.5),
    "ncaab": dict(odds="basketball_ncaab", novig="NCAAB", poly=["cbb", "ncaab"], label="CBB",
                  kalshi=dict(h2h="KXNCAAMBGAME", spread="KXNCAAMBSPREAD", total="KXNCAAMBTOTAL"),
                  sd=dict(spread=11.0, total=16.0, tt_home=9.7, tt_away=9.7), max_move=2.5),
    "ncaaf": dict(odds="americanfootball_ncaaf", novig="NCAAF", poly=["cfb"], label="CFB",
                  kalshi=dict(h2h="KXNCAAFGAME", spread="KXNCAAFSPREAD", total="KXNCAAFTOTAL"),
                  sd=dict(spread=15.0, total=15.0, tt_home=10.6, tt_away=10.6), max_move=0.0),   # key numbers: exact lines only, like the NFL
    # soccer: 3-way moneyline (home / away / draw, 90 min + stoppage) and half-goal totals. alerts=False: priced
    # and graded but not posted, until its record says it's worth betting. Owner (Dec 10): all soccer log-only again --
    # corrected 3-way closes, Dec 2-9: moneylines -1.8% to -2.2% CLV (~36 plays), totals -4.1% (7).
    "epl":     dict(alerts=False, odds="soccer_epl", novig="EPL", poly=["epl"], label="EPL", three_way=True, espn="soccer/eng.1",
                    kalshi=dict(h2h="KXEPLGAME", total="KXEPLTOTAL", spread="KXEPLSPREAD"), sd=dict(total=1.7, spread=1.6), max_move=0.0, markets="h2h,totals"),
    "ucl":     dict(alerts=False, odds="soccer_uefa_champs_league", novig=None, poly=["ucl"], label="UCL", three_way=True,
                    espn="soccer/uefa.champions", kalshi=dict(h2h="KXUCLGAME", total="KXUCLTOTAL", spread="KXUCLSPREAD"), sd=dict(total=1.7, spread=1.6),
                    max_move=0.0, markets="h2h,totals"),
    "laliga":  dict(alerts=False, odds="soccer_spain_la_liga", novig=None, poly=["lal"], label="La Liga", three_way=True,
                    espn="soccer/esp.1", kalshi=dict(h2h="KXLALIGAGAME", total="KXLALIGATOTAL"), sd=dict(total=1.7, spread=1.6),
                    max_move=0.0, markets="h2h,totals"),
    "seriea":  dict(alerts=False, odds="soccer_italy_serie_a", novig=None, poly=["sea"], label="Serie A", three_way=True,
                    espn="soccer/ita.1", kalshi=dict(h2h="KXSERIEAGAME", total="KXSERIEATOTAL"), sd=dict(total=1.7, spread=1.6),
                    max_move=0.0, markets="h2h,totals"),
    "bundes":  dict(alerts=False, odds="soccer_germany_bundesliga", novig=None, poly=["bun"], label="Bundesliga", three_way=True,
                    espn="soccer/ger.1", kalshi=dict(h2h="KXBUNDESLIGAGAME", total="KXBUNDESLIGATOTAL"),
                    sd=dict(total=1.7, spread=1.6), max_move=0.0, markets="h2h,totals"),
    "ligue1":  dict(alerts=False, odds="soccer_france_ligue_one", novig=None, poly=["fl1"], label="Ligue 1", three_way=True,
                    espn="soccer/fra.1", kalshi=dict(h2h="KXLIGUE1GAME", total="KXLIGUE1TOTAL"), sd=dict(total=1.7, spread=1.6),
                    max_move=0.0, markets="h2h,totals"),
    "mls":     dict(alerts=False, odds="soccer_usa_mls", novig="MLS", poly=["mls"], label="MLS", three_way=True,
                    espn="soccer/usa.1", kalshi=dict(h2h="KXMLSGAME", total="KXMLSTOTAL", spread="KXMLSSPREAD"), sd=dict(total=1.7, spread=1.6),
                    max_move=0.0, markets="h2h,totals"),
    # owner (Dec 10): Europa + Conference League (Thursdays), log-only from the start, in the BTTS / corners test too
    "uel":     dict(alerts=False, odds="soccer_uefa_europa_league", novig=None, poly=[], label="UEL", three_way=True,
                    espn="soccer/uefa.europa", kalshi={}, sd=dict(total=1.7, spread=1.6), max_move=0.0, markets="h2h,totals"),
    "uecl":    dict(alerts=False, odds="soccer_uefa_europa_conference_league", novig=None, poly=[], label="UECL", three_way=True,
                    espn="soccer/uefa.europa.conf", kalshi={}, sd=dict(total=1.7, spread=1.6), max_move=0.0, markets="h2h,totals"),
    # tennis: the Odds API lists each tournament separately ('tennis_atp_paris_masters'); every active one is pulled
    "atp":     dict(odds=None, odds_prefix="tennis_atp", novig="ATP", poly=["atp"], label="ATP",
                    kalshi=dict(h2h="KXATPMATCH"), sd={}, max_move=0.0, markets="h2h"),
    "wta":     dict(odds=None, odds_prefix="tennis_wta", novig="WTA", poly=["wta"], label="WTA",
                    kalshi=dict(h2h="KXWTAMATCH"), sd={}, max_move=0.0, markets="h2h"),
    "nhl":   dict(odds="icehockey_nhl", novig="NHL", poly=["nhl"], label="NHL",
                  kalshi=dict(h2h="KXNHLGAME", spread="KXNHLSPREAD", total="KXNHLTOTAL"),
                  sd=dict(spread=2.3, total=2.3, tt_home=1.3, tt_away=1.3), max_move=0.0, markets="h2h,totals"),
}
SHARP = "pinnacle"
# 10 named books = 1 region of credits per market (fewer books cost the same). Two jobs:
#   BET_BOOKS -- where the owner bets (the only books alerts can name)
#   the rest  -- pricing only (Pinnacle): sharpens the consensus fair line but is never alerted
# No DraftKings (unfunded), Fanatics or Bovada.
# Kalshi and Polymarket come from their free feeds every minute, so they don't take paid slots.
# DraftKings was log-only (Nov 24): dropped for Circa. The log-only switch stays for any future test book.
LOG_ONLY_BOOKS = {"draftkings", "hardrockbet"}
NOFUNDS = {}   # book -> ISO time its 'no funds' pause ends (a No funds tap pauses that book until 7 AM next day)


def book_paused(book, now=None):
    t = NOFUNDS.get(book)
    if not t:
        return False
    try:
        return (now or datetime.now(timezone.utc)) < datetime.fromisoformat(t)
    except ValueError:
        return False


def save_nofunds():
    try:
        fs_set("scan_state/nofunds", {k: v for k, v in NOFUNDS.items() if book_paused(k)})
    except Exception:  # noqa: BLE001
        pass


def load_nofunds():
    try:
        NOFUNDS.update(fs_get("scan_state/nofunds") or {})
    except Exception:  # noqa: BLE001
        pass
BOOKS = ["pinnacle", "circasports", "novig", "fanduel", "betrivers", "ballybet", "betmgm", "betonlineag", "williamhill_us",
         "espnbet"]
BET_BOOKS = {"hardrockbet", "draftkings", "novig", "prophetx", "kalshi", "polymarket", "fanduel", "betrivers", "ballybet", "betmgm", "betonlineag",
             "williamhill_us", "espnbet"}
# Circa: as sharp as Pinnacle in football and first to move (Nov 17-23 study) -> 3x; in basketball it adds nothing the
# blend doesn't already have (Nov 23-24 backtests) -> 1x. Other sports: 1x until the live test says otherwise.
CIRCA_W = {"nfl": 3.0, "ncaaf": 3.0}


def books_for(sport):
    """The 10 books in a sport's paid pull. Soccer: Betfair Exchange (the sharpest soccer market; fair line only -- not
    open to US bettors) takes Circa's slot, since Circa barely prices soccer."""
    if SPORTS.get(sport, {}).get("three_way"):
        return ["betfair_ex_eu" if b == "circasports" else b for b in BOOKS]
    # US sports (owner, Nov 30): Novig comes from its own live API, injected each cycle -- not the Odds API's copy,
    # which is only as fresh as our last paid pull. Its slot goes to Hard Rock: a data source only, never bet.
    return ["hardrockbet" if b == "novig" else b for b in BOOKS]
WEIGHTS = {"betfair_ex_eu": 3.0, "pinnacle": 3.0, "circasports": 1.0, "novig": 2.0, "prophetx": 2.0, "kalshi": 2.0, "polymarket": 2.0}
# pregame taker fees, checked on real slips (see nhl-model model_config.json exchange_fees)
FEES = {"kalshi": ("parabolic", 0.07), "polymarket": ("parabolic", 0.07)}
FEES_BY_SPORT = {}
BAR = 0.03                 # EV after fees vs consensus and vs Pinnacle
BAR_STRICT = 0.04          # Kalshi / Polymarket, and plays found more than EARLY_H before start
STRICT_BOOKS = {"kalshi", "polymarket"}
EARLY_H = 6
LONGSHOT_P = 0.20          # sides the market gives under 20% also need the stricter bar
TEST_SPORTS = {"nfl", "ncaaf", "nhl", "nba", "ncaab", "epl", "ucl", "mls", "laliga", "seriea", "bundes", "ligue1", "uel", "uecl"}   # sharp markets: 1%-to-bar plays are logged + graded (not posted) as a test
TEST_MIN = 0.01
OVERCAP_MAX = 0.30         # 12-30% "edges" (above MAX_EV) are logged + graded, not posted, to test the cap
POST_WITHIN_H = float(os.environ.get("SCAN_POST_WITHIN_H", "4"))   # plays further out are held: logged + graded, and
# posted only if still there inside 4 hours (owner, Dec 6 -- Dec 2-6: finds 4h+ early lost 5.7% on 1,700 plays, beat
# the close 34%; under 4h +0.7%, 43%. A bigger edge didn't help: early 5%+ edges still lost 4.1%)
STALE_BOOK_MIN = 5.0   # a sportsbook price this many minutes old in the feed is not posted (owner, Dec 6: Caesars is
# notorious for stale feeds -- Dec 2-6 Caesars plays on a 5+ min old price: 6 wins vs 13.3 expected, CLV -18.7%)
MAX_EV = 0.12              # above this it's a stale quote or a mismatched game, not value
MIN_BOOKS = 3              # books left in the consensus after removing the one being checked
MIN_SIZE_USD = 25          # exchange liquidity at the quoted price
REPOST_CENTS = 10          # alert the same play again only if the price improved this much
BANKROLL = float(os.environ.get("SCAN_BANKROLL", "2000"))
EXPOSURE_CAP = float(os.environ.get("SCAN_EXPOSURE", "0"))   # 0 = off. If set (e.g. 0.5): over that share pending, only 5%+ EV posts
EXPOSURE_OVERRIDE_EV = 0.05
KELLY = 1 / 4   # owner (Dec 14): raised from 1/8 after 172 bets at +2.8% avg CLV (Juice Reel); test tier $10
MAX_STAKE = 0.02


def bet_size(usd):
    """1/8 Kelly in dollars, to the dollar ($1 minimum) -- no other rounding or limits."""
    return max(1, round(usd))
HOURS_AHEAD = 24
CREDIT_CAP = int(os.environ.get("SCAN_CREDIT_CAP", "20000"))   # the whole plan (owner, Dec 6: the CFB / NHL models are retired -- no credits kept back for them)
PLAN_RESET_DAY = 1   # the Odds API plan renews on the 1st (owner confirmed Dec 2)
CYCLE_S = 60               # moneylines every minute (free) ...
FULL_EVERY = 3             # ... spreads and totals every 3rd cycle
STALE_FAIR_MIN = 10        # an exchange play against a fair line older than this is confirmed by a pull first
MOVE_TRIGGER = 0.025
BASE_GAP_MIN = 600         # option A (owner, Dec 4): one early look per sport, then credits go to the hot windows
HOT_WINDOW_H = 1.5         # last 90 min before a start: sportsbooks / Pinnacle re-pulled every HOT_GAP_MIN
HOT_GAP_MIN = 15
HOT_WINDOW_H_WEEKEND = 2.0   # owner (Dec 6): weekends -- credits go to the last 2 hours (Dec 2-6: finds 1-2h out held up
HOT_GAP_MIN_WEEKEND = 10     # best for sportsbooks, the last hour best for exchanges), re-pulled every 10 min
MOVE_WINDOW_H = 3          # exchange-move / confirm re-pricing only for games starting within this
MORNING_WINDOWS = {"ncaab": (9, 11, 20)}
QUICK_GAP_MIN = 3          # owner (Dec 4): when an exchange moves near game time, re-pull just that market within minutes
MKT = {"h2h": "h2h", "spread": "spreads", "total": "totals"}   # (from ET hour, to ET hour, every N min): owner's 9-11 AM CBB line-move window
SWEEP_GAP_MIN = int(os.environ.get("SWEEP_GAP_MIN", "30"))   # re-pull sportsbooks this often when games are close ...
SWEEP_WITHIN_H = 6                                             # ... i.e. start within this many hours
EMPTY_RETRY_MIN = 90       # a sport with no known upcoming games re-pulls this often (an empty pull can be a glitch)
MIN_PULL_GAP_MIN = 15
STEAM_MOVE = 0.015          # an exchange's two-sided mid moving this much in a minute = a line move (logged; who leads is measured, not assumed)
STEAM_PULL_GAP_MIN = 10      # ... -> re-price the sportsbooks within minutes (paper test: are any books still behind?)
STEAM_TAG_MIN = 6           # plays found this soon after an exchange move are tagged (paper test)
FINAL_CLOSE_MIN = 5        # a close taken more than this before the start is re-taken once within it
CLOSE_WINDOW_MIN = 12       # closing-line pull this close to the start (and any later pre-game pull updates it)
# ---- owner's testing days (Dec 7: "tomorrow add this in, it will be a testing day") ----
TEST_DAYS = {d.strip() for d in os.environ.get("SCAN_TEST_DAYS", "").split(",") if d.strip()}   # ET dates
PINFAST_SPORTS = {"nba", "nhl", "ncaab", "nfl", "ncaaf"}
PINFAST_GAP_S = 110          # Pinnacle-only pull about every 2 minutes ...
PINFAST_WITHIN_MIN = 60      # ... for games starting within the hour ...
PINFAST_FROM_H = 17          # ... from 5 PM ET (the evening slate)
PINFAST_MOVE = 0.015         # Pinnacle's no-vig price moving this much between two fast pulls = a Pinnacle move
MOVE_ALT_GAP_MIN = 10        # test day: a game's alternates are re-priced after an exchange / Pinnacle move, at most every 10 min
CLOSE_ALT_GAP_MIN = 15       # a game with an alternate-line play gets one alternates pull inside the closing window,
                             # unless its alternates were pulled this recently (owner, Dec 7: settle the exchange-alt question)
TEST_CAPS = {"pinfast": 500, "movealt": 150, "altclose": 200, "soccerx": 120}   # credits per ET day per test (outside the normal daily share)
# ---- owner (Dec 10): the value is in the last 90 minutes (Dec 2-9 posted plays: within 90 min +1.5% CLV, beat 70%,
# 31-21; 1.5-4 h -0.8%, 44%) -- from Fri Dec 11: post only inside the hot window (90 min, weekends 2 h), exchange-move
# re-pricing only inside it, no 9-11 AM CBB window, no closing-alternates pull ----
WINDOW_FROM = datetime(2026, 12, 11, 5, 0, tzinfo=timezone.utc)   # midnight ET


def _wkend(now):
    return now.astimezone(ET).weekday() >= 5


def post_window_h(now):
    """Hours before a start inside which a play is posted (earlier finds are logged + graded, not posted)."""
    if now < WINDOW_FROM:
        return POST_WITHIN_H
    return HOT_WINDOW_H_WEEKEND if _wkend(now) else HOT_WINDOW_H


HOT_GAP_MIN_NEW = 10   # owner (Dec 10, "do 1"): from Dec 11 the window is re-checked every 10 min, weekdays and weekends
# (weekends were set to 10 but the 15-min minimum pull gap held them at 15; the gap no longer applies to the hot window)


# owner (Dec 12, "do the soccer to basketball swap"): log-only leagues (soccer) get no hot-window / quick / move pulls --
# only the early look and the closing line (enough to grade). The credits go to weekend basketball: within 45 min of a
# tip, ncaab / nba are re-pulled every 5 min. Review with the Dec 15 data.
SWAP_FROM = datetime(2026, 12, 12, 16, 0, tzinfo=timezone.utc)
FAST_TIP_SPORTS = set()   # off (Dec 13): Saturday ncaab tips every half hour, so 5-min pulls ran all afternoon and used
# the whole day's credits by 5:45 PM ET -- the evening slate got almost no sportsbook pulls. Was {"ncaab", "nba"}.
FAST_TIP_MIN = 45
FAST_TIP_GAP = 5
LOG_ONLY_PULL_REASONS = ("baseline", "closing line", "no games known")


def fast_tip_gap(s, upcoming, now, gap):
    """Weekend basketball: the hot-window gap drops to FAST_TIP_GAP when a game tips within FAST_TIP_MIN."""
    if now < SWAP_FROM or s not in FAST_TIP_SPORTS or not _wkend(now):
        return gap
    if any(now < datetime.fromisoformat(g["start"]) < now + timedelta(minutes=FAST_TIP_MIN) for g in upcoming.values()):
        return min(gap, FAST_TIP_GAP)
    return gap


def log_only_reasons(s, reasons, now):
    """Log-only leagues: drop every pull reason but the early look, the closing line and the empty-day retry."""
    if now < SWAP_FROM or SPORTS[s].get("alerts", True):
        return reasons
    return [r for r in reasons if r.startswith(LOG_ONLY_PULL_REASONS)]


def hot_gap_min(now):
    if now < WINDOW_FROM:
        return HOT_GAP_MIN_WEEKEND if _wkend(now) else HOT_GAP_MIN
    return HOT_GAP_MIN_NEW


def move_window_h(now):
    """Exchange moves / stale exchange prices trigger a re-price only for games starting within this."""
    return MOVE_WINDOW_H if now < WINDOW_FROM else post_window_h(now)


# owner (Dec 10): soccer both-teams-to-score + corner totals, log-only test. Pinnacle prices both and 5 of our books do
# too (soccerprobe Dec 10). Per-match pulls (~2 credits each): one just after lineups (~60 min out), one for the close.
SOCCER_X_SPORTS = {"epl", "ucl", "uel", "uecl"}
SOCCER_X_MARKETS = "btts,alternate_totals_corners"
SOCCER_X_AT = ((45, 65, "lineups"), (3, 12, "close"))   # minutes before kickoff


def soccer_extras(sport, S, now, st):
    """Pull BTTS + corner totals for matches in a window; raw prices -> private archive; log counts of 2%+ edges
    vs Pinnacle's no-vig price (never posted -- the review computes CLV from the archive)."""
    done = S.setdefault("sx_done", {})
    for gid, g in list(S["games"].items()):
        mins = (datetime.fromisoformat(g["start"]) - now).total_seconds() / 60
        for lo, hi, tag in SOCCER_X_AT:
            if not (lo <= mins <= hi) or tag in done.get(gid, []):
                continue
            if not test_ok(st, now, "soccerx", 4):
                return
            done.setdefault(gid, []).append(tag)
            r = requests.get(f"{ODDS}/{SPORTS[sport]['odds']}/events/{gid}/odds", timeout=30, params=dict(
                apiKey=os.environ.get("ODDS_API_KEY"), bookmakers=",".join(books_for(sport)),
                markets=SOCCER_X_MARKETS, oddsFormat="american"))
            test_charge(st, now, "soccerx", int(r.headers.get("x-requests-last") or 0))
            if not r.ok:
                log(f"[{sport}] soccer extras ({tag}): HTTP {r.status_code}")
                continue
            data = r.json() or {}
            archive(sport, f"sx_{tag}", dict(gid=gid, start=g["start"], data=data), now)
            pin, offers = {}, []
            for b in data.get("bookmakers", []):
                for m in b.get("markets", []):
                    by = {}
                    for o in m.get("outcomes", []):
                        by.setdefault(o.get("point"), []).append(o)
                    for pt, os_ in by.items():
                        if len(os_) != 2:
                            continue
                        if b["key"] == "pinnacle":
                            q = [prob(o["price"]) for o in os_]
                            for o, v in zip(os_, q):
                                pin[(m["key"], pt, o["name"])] = v / sum(q)
                        else:
                            offers += [(m["key"], pt, o["name"], b["key"], o["price"]) for o in os_]
            edges = sum(1 for mk, pt, nm, bk, pr in offers if (mk, pt, nm) in pin
                        and pin[(mk, pt, nm)] * (1 + payout(pr, bk, sport)) - 1 >= 0.02)
            log(f"[{sport}] soccer extras ({tag}): {len(pin)} Pinnacle prices, {len(offers)} book prices, "
                f"{edges} at 2%+ vs Pinnacle (log-only)")


def test_day(now):
    return now.astimezone(ET).strftime("%Y-%m-%d") in TEST_DAYS


def test_ok(st, now, bucket, cost):
    d = now.astimezone(ET).strftime("%Y-%m-%d")
    return (st["used"] + cost <= CREDIT_CAP
            and (st.get("tests") or {}).get(d, {}).get(bucket, 0) + cost <= TEST_CAPS[bucket])


def test_charge(st, now, bucket, cost):
    d = now.astimezone(ET).strftime("%Y-%m-%d")
    t = {k: v for k, v in (st.get("tests") or {}).items() if k >= (now - timedelta(days=10)).strftime("%Y-%m-%d")}
    t.setdefault(d, {})[bucket] = t.get(d, {}).get(bucket, 0) + cost
    st["tests"] = t
    charge(st, now, cost)


START_BUFFER_MIN = 3       # no plays this close to (or after) the start: prices turn live and the fair line is pregame


def log(*a):
    print(datetime.now(ET).strftime("%H:%M:%S"), *a, flush=True)


# ---------------- prices ----------------
def prob(odds):
    odds = float(odds)
    return 100 / (odds + 100) if odds > 0 else -odds / (-odds + 100)


def american(p):
    p = min(max(p, 1e-6), 1 - 1e-6)
    return round(-100 * p / (1 - p)) if p >= 0.5 else round(100 * (1 - p) / p)


# Novig's pre-game taker fee from Dec 1 2026: 0.03 x P x (1 - P) per contract (makers pay nothing)
NOVIG_FEE_FROM = datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc)   # midnight ET
# ProphetX from Dec 9 2026 (its fee schedule, owner's email): taker 0.025 x P x (1 - P) per contract, maker 0.01;
# orders placed before keep the old terms (2% of net winnings; NHL had its own 0.035 x P x (1 - P))
PX_FEE_FROM = datetime(2026, 12, 9, 5, 0, tzinfo=timezone.utc)   # midnight ET
PX_TAKER, PX_MAKER = 0.025, 0.01
FEE_CLOCK = [None]   # when grading, the time the bet was placed (so a Nov 30 bet graded Dec 1 has no fee)


def fee_for(sport, book):
    if book == "novig":
        t = FEE_CLOCK[0] or datetime.now(timezone.utc)
        return ("parabolic", 0.03) if t >= NOVIG_FEE_FROM else None
    if book == "prophetx":
        t = FEE_CLOCK[0] or datetime.now(timezone.utc)
        if t >= PX_FEE_FROM:
            return ("parabolic", PX_TAKER)
        return ("parabolic", 0.035) if sport == "nhl" else ("winnings", 0.02)
    return FEES_BY_SPORT.get((sport, book)) or FEES.get(book)


def payout(odds, book, sport):
    """Profit per 1 risked, after the exchange fee."""
    odds = float(odds)
    pay = odds / 100 if odds > 0 else 100 / -odds
    kind, rate = fee_for(sport, book) or (None, 0)
    if kind == "parabolic":
        p = 1 / (1 + pay)
        return 1 / (p + rate * p * (1 - p)) - 1
    return pay * (1 - rate) if kind else pay


def dnb_views(g):
    """Soccer: 'draw no bet' (a draw refunds) priced from each book's 3-way line -- P(home) / (P(home) + P(away)) --
    saved as a handicap-0 spread view, so ProphetX's 2-way moneyline (a DNB market) can be checked against it."""
    h2h = (g.get("views") or {}).get("h2h") or []
    dv = [[bk, w, 0.0, round(q[0] / (q[0] + q[1]), 5)] for bk, w, l0, q in h2h if isinstance(q, list) and q[0] + q[1] > 0]
    if dv:
        g["views"]["spread"] = [v for v in g["views"].get("spread", []) if v[2] != 0.0] + dv


def mover(sport, kind, line, q):
    """A book's devigged chance q that side A wins at `line` -> fn(new_line). spread: side A = home, line = home
    handicap; total: side A = over."""
    if kind == "h2h":
        return lambda new: q
    z = N.inv_cdf(min(max(q, 1e-4), 1 - 1e-4))
    sd = SPORTS[sport]["sd"][kind]
    if kind == "spread":
        mu = sd * z - line
        return lambda new: N.cdf((mu + new) / sd)
    mu = line + sd * z
    return lambda new: 1 - N.cdf((new - mu) / sd)


TT_MAX_MOVE = {"nba": 2.0, "ncaab": 2.0, "nfl": 1.5, "ncaaf": 1.5, "nhl": 0.0}   # team totals: Pinnacle has one number


def max_move(sport, kind):
    return TT_MAX_MOVE.get(sport, 0.0) if kind.startswith("tt_") else SPORTS[sport]["max_move"]


def sides_of(row):
    return ("a", "b", "d") if "d" in row else ("a", "b")


def bally_flipped(r, rows):
    """Bally Bet's feed sometimes swaps the sign of a +-0.5 spread (Dec 12, 13, 14: same prices as BetRivers -- same
    Kambi platform -- with the points flipped; Raptors +0.5 -109 posted when Bally's real line was Raptors -0.5 -109).
    Drop a Bally spread that mirrors BetRivers, and Bally's +-0.5 lines when BetRivers can't vouch for them."""
    if r["book"] != "ballybet":
        return False
    twin = next((x for x in rows if x["book"] == "betrivers"), None)
    if twin is None:
        return abs(r["line"]) == 0.5
    return r["line"] == -twin["line"] and r["line"] != 0 and {r["a"], r["b"]} == {twin["a"], twin["b"]}


def quotes(event, three_way=False):
    """{kind: [{book, line, a, b[, d]}]}, a = home / over, b = away / under, d = draw (soccer moneyline)."""
    home, away = event["home_team"], event["away_team"]
    out = {"h2h": [], "spread": [], "total": []}
    for bm in event.get("bookmakers", []):
        for mk in bm.get("markets", []):
            o = {x["name"]: x for x in mk.get("outcomes", [])}
            if mk["key"] == "h2h" and three_way and home in o and away in o and "Draw" in o and len(o) == 3:
                out["h2h"].append(dict(book=bm["key"], line=None, a=o[home]["price"], b=o[away]["price"], d=o["Draw"]["price"]))
            elif mk["key"] == "h2h" and not three_way and home in o and away in o and len(o) == 2:
                out["h2h"].append(dict(book=bm["key"], line=None, a=o[home]["price"], b=o[away]["price"]))
            elif mk["key"] == "spreads" and home in o and away in o and o[home].get("point") == -o[away].get("point", 1e9):
                out["spread"].append(dict(book=bm["key"], line=o[home]["point"], a=o[home]["price"], b=o[away]["price"]))
            elif mk["key"] == "totals" and "Over" in o and "Under" in o and o["Over"].get("point") == o["Under"].get("point"):
                out["total"].append(dict(book=bm["key"], line=o["Over"]["point"], a=o["Over"]["price"], b=o["Under"]["price"]))
    out["spread"] = [r for r in out["spread"] if not bally_flipped(r, out["spread"])]
    for k, rows in out.items():   # drop dead quotes and lines far from the pack
        rows = [r for r in rows if all(100 <= abs(float(r[s])) <= 1500 for s in sides_of(r))]
        if three_way and k == "total":   # soccer: half-goal lines only (quarter lines half-push)
            rows = [r for r in rows if r["line"] is not None and (r["line"] * 2) % 2 == 1]
        if k != "h2h" and rows:
            mid = sorted(r["line"] for r in rows)[len(rows) // 2]
            rows = [r for r in rows if abs(r["line"] - mid) <= 3]
        out[k] = rows
    return out


def devig(ia, ib):
    """Power method: fair p = implied ** k with k chosen so the two sides sum to 1. Same as the proportional method on
    even lines, but on lopsided ones it puts the book's margin on the longshot, where books actually load it
    (proportional devig makes big underdogs look more likely than they are)."""
    if ia + ib <= 1:
        return ia / (ia + ib)
    lo, hi = 1.0, 3.0
    for _ in range(50):
        k = (lo + hi) / 2
        if ia ** k + ib ** k > 1:
            lo = k
        else:
            hi = k
    k = (lo + hi) / 2
    return ia ** k / (ia ** k + ib ** k)


def devig_n(imps):
    """Power-method devig for any number of outcomes (soccer: home / away / draw)."""
    if sum(imps) <= 1:
        return [x / sum(imps) for x in imps]
    lo, hi = 1.0, 3.0
    for _ in range(50):
        k = (lo + hi) / 2
        if sum(x ** k for x in imps) > 1:
            lo = k
        else:
            hi = k
    k = (lo + hi) / 2
    t = sum(x ** k for x in imps)
    return [x ** k / t for x in imps]


def fair_views(sport, kind, rows):
    """Compact per-book views saved with each game: [book, weight, line, devigged P(side A)] -- or, for a 3-way
    moneyline, [book, weight, None, [P(home), P(away), P(draw)]]."""
    out = []
    for r in rows:
        if "d" in r:
            q = [round(x, 5) for x in devig_n([prob(r["a"]), prob(r["b"]), prob(r["d"])])]
        else:
            q = round(devig(prob(r["a"]), prob(r["b"])), 5)
        w = CIRCA_W.get(sport, 1.0) if r["book"] == "circasports" else WEIGHTS.get(r["book"], 1.0)
        out.append([r["book"], w, r["line"], q])
    return out


SIDE_IX = {"a": 0, "b": 1, "d": 2}


def fair_side(sport, kind, views, line, side, without=None, only=None, mm=None):
    """Consensus chance that `side` wins at `line` (2-way or 3-way), or None if too few books."""
    if views and isinstance(views[0][3], list):
        use = [(w, q[SIDE_IX[side]]) for bk, w, l0, q in views if bk != without and (only is None or bk == only)]
        if not use or (only is None and len(use) < MIN_BOOKS):
            return None
        return sum(w * q for w, q in use) / sum(w for w, _ in use)
    if side == "d":
        return None
    pa = fair_at(sport, kind, views, line, without=without, only=only, mm=mm)
    return None if pa is None else (pa if side == "a" else 1 - pa)


def fair_at(sport, kind, views, line, without=None, only=None, mm=None):
    """Consensus P(side A) at `line` from saved views, or None if too few books. `mm` widens how far a book's line
    may be moved to this number (estimates only)."""
    mm = max_move(sport, kind) if mm is None else mm
    best = {}   # each book once: its view at (or nearest to) the line being priced
    for bk, w, l0, q in views:
        if bk == without or (only is not None and bk != only):
            continue
        d = 0.0 if kind == "h2h" else abs(l0 - line)
        if d <= mm + 1e-9 and (bk not in best or d < best[bk][0]):
            best[bk] = (d, w, l0, q)
    use = [(w, mover(sport, kind, l0, q)) for d, w, l0, q in best.values()]
    need = 2 if SPORTS[sport].get("three_way") else MIN_BOOKS   # soccer spreads / totals: fewer books list each number
    if not use or (only is None and (len(use) < need or (need == 2 and SHARP not in best))):
        return None
    return sum(w * fn(line) for w, fn in use) / sum(w for w, _ in use)


SPORT_BAR = {"nfl": 0.02, "ncaaf": 0.02, "nhl": 0.015, "ncaab": 0.02, "nba": 0.02, "laliga": 0.03, "seriea": 0.03, "bundes": 0.03, "ligue1": 0.03}   # sharp markets + CBB (logger: 2% bar, +2% CLV)


def _fair_w(sport, kind, views, line, side, without, weight):
    """Like fair_side, but with a custom weight per (book, base weight) -- for the logged fair-line variants."""
    if not views:
        return None
    if isinstance(views[0][3], list):
        use = [(weight(bk, w), q[SIDE_IX[side]]) for bk, w, l0, q in views if bk != without]
        use = [(w, q) for w, q in use if w > 0]
        if len(use) < MIN_BOOKS:
            return None
        return sum(w * q for w, q in use) / sum(w for w, _ in use)
    if side == "d":
        return None
    mm = max_move(sport, kind)
    best = {}
    for bk, w, l0, q in views:
        if bk == without:
            continue
        d = 0.0 if kind == "h2h" else abs(l0 - line)
        if d <= mm + 1e-9 and (bk not in best or d < best[bk][0]):
            best[bk] = (d, weight(bk, w), l0, q)
    use = [(w, mover(sport, kind, l0, q)) for d, w, l0, q in best.values() if w > 0]
    if len(use) < MIN_BOOKS:
        return None
    pa = sum(w * fn(line) for w, fn in use) / sum(w for w, _ in use)
    return pa if side == "a" else 1 - pa


FRESH_HALF_MIN = 30        # 'fresh' variant: a book's weight halves for every 30 minutes since its last update


def book_views(sport, kind_g, kind=None, side=None, line=None):
    """Each book's own no-vig chance for this side at this number (moved to it within the sport's limit) -- logged per
    play so each book's sharpness can be measured sport by sport."""
    g = kind_g
    views = (g.get("views") or {}).get(kind)
    out = {}
    for bk in {v[0] for v in views or []}:
        q = fair_side(sport, kind, views, line, side, only=bk)
        if q is not None:
            out[bk] = round(q, 4)
    return out


def fair_variants(sport, g, kind, side, line, book, now):
    """The fair chance for this side under each candidate method, for the side-by-side test (vs Pinnacle's close):
    live (what alerts use) · pin (Pinnacle only) · equal (every book weight 1) · fresh (stale prices discounted)
    · exblend (live averaged with the exchanges' live bid/ask midpoint, when there is one)."""
    views = (g.get("views") or {}).get(kind)
    if not views:
        return {}
    upd = (g.get("upd") or {}).get(kind) or {}

    def age_w(bk, w):
        t = upd.get(bk) or g.get("at")
        try:
            age = (now - datetime.fromisoformat(t.replace("Z", "+00:00"))).total_seconds() / 60
        except (AttributeError, ValueError):
            return w
        return w * 0.5 ** (max(age, 0) / FRESH_HALF_MIN)
    out = dict(live=fair_side(sport, kind, views, line, side, without=book),
               pin=fair_side(sport, kind, views, line, side, only=SHARP),
               equal=_fair_w(sport, kind, views, line, side, book, lambda bk, w: 1.0),
               fresh=_fair_w(sport, kind, views, line, side, book, age_w),
               # the Circa test: same blend with Circa left out, and Circa alone
               nocirca=_fair_w(sport, kind, views, line, side, book, lambda bk, w: 0.0 if bk == "circasports" else w),
               circa1x=_fair_w(sport, kind, views, line, side, book, lambda bk, w: 1.0 if bk == "circasports" else w),
               circa3x=_fair_w(sport, kind, views, line, side, book, lambda bk, w: 3.0 if bk == "circasports" else w),
               circa=fair_side(sport, kind, views, line, side, only="circasports"),
               # the exchange test: are exchange prices sharp enough to deserve 2x? (0x = books only, 1x = like a book)
               noex=_fair_w(sport, kind, views, line, side, book, lambda bk, w: 0.0 if bk in EXCHANGES else w),
               ex1x=_fair_w(sport, kind, views, line, side, book, lambda bk, w: 1.0 if bk in EXCHANGES else w))
    mid = (g.get("exmid") or {}).get(f"{kind}|{line}")
    if mid and out["live"] is not None and (now - datetime.fromisoformat(mid[1])).total_seconds() < 600 and side in ("a", "b"):
        m = mid[0] if side == "a" else 1 - mid[0]
        out["exblend"] = (out["live"] + m) / 2
    return {k: round(v, 4) for k, v in out.items() if v is not None}


def exchange_mids(games, quotes_, now):
    """Live bid/ask midpoint per game / market / line from the exchanges' two-sided prices (for the exblend variant)."""
    by = {}
    for x in quotes_:
        if x["side"] in ("a", "b"):
            by.setdefault((x["gid"], x["kind"], x["line"], x["book"]), {})[x["side"]] = x["prob"]
    agg = {}
    for (gid, kind, line, bk), v in by.items():
        if "a" in v and "b" in v and 0.98 <= v["a"] + v["b"] <= 1.15:
            agg.setdefault((gid, kind, line), []).append((v["a"] + 1 - v["b"]) / 2)
    for (gid, kind, line), mids in agg.items():
        g = games.get(gid)
        if g is not None:
            g.setdefault("exmid", {})[f"{kind}|{line}"] = (round(sum(mids) / len(mids), 4), now.isoformat())


def bar_for(book, hours_to_start, sport=None):
    if book in STRICT_BOOKS or hours_to_start > EARLY_H:
        return BAR_STRICT
    return SPORT_BAR.get(sport, BAR)


FAR_ALT_PTS, FAR_ALT_BAR = 3.0, 0.04   # 3+ points off Pinnacle's main line, not priced by Pinnacle: 4% bar


V0 = os.environ.get("SCAN_FAIR", "v0") == "v0"   # owner (Dec 5): simple v0 fair line drives the (paper) alerts
CHOOSY = {"prophetx": {"bar": 0.04, "min_size": 100}}   # owner (Dec 5): be choosy -- main lines only, 4%+, $100+ on offer
FAR_EX = {"books": {"kalshi", "polymarket"}, "pts": 3.0, "min_p": 0.35}   # owner (Dec 5): no far / long-shot alternates
# on prediction markets -- 3+ pts off Pinnacle's main line or priced under 35c. Logged as tests, never alerted.
# (Widened to every book for one run by mistake; the sportsbook alerts it pulled are re-posted at startup.)
EX_ALT_LOG_ONLY = True   # owner (Dec 8): exchange alternates (any line off Pinnacle's main) are logged + graded, never posted --
                         # vs Pinnacle's real alternate close (Dec 7) they lost -2.8% (beat 30%, n=103); sportsbook alternates +2.6% (74%)
MAIN_ONLY_SPORTS = {"epl"}   # owner (Dec 5): no EPL alternate-line alerts (main lines + draw no bet still alert)


FAR_NO_POLY = {"pts": 3.0, "books": {"polymarket"}}   # far alternates (3+ pts off Pinnacle's line): fair without these


def v0_fair(sport, g, kind, side, line, book, now):
    """Fair line v0: fresh prices only, every source counted equally (books, Pinnacle, exchanges' live prices), the
    book being priced left out; spreads / totals / team totals only at numbers that real prices cover (exact, or
    between two numbers a source actually prices -- no long-range formula). (p, sources) or (None, 0)."""
    views = (g.get("views") or {}).get(kind) or []
    if kind == "h2h" and SPORTS[sport].get("three_way"):   # soccer: home / away / draw, every source equal
        use = [q for bk, w, l0, q in views if bk != book and isinstance(q, list) and len(q) == 3]
        if len(use) < 2:
            return None, 0
        return sum(q[SIDE_IX[side]] for q in use) / len(use), len(use)
    if kind == "h2h":
        use = [(bk, q) for bk, w, l0, q in views if bk != book and not isinstance(q, list)]
        if len(use) < MIN_BOOKS:
            return None, 0
        pa = sum(q for _, q in use) / len(use)
        return (pa if side == "a" else 1 - pa), len(use)
    exv = [v[:4] for v in ((g.get("exviews") or {}).get(kind) or {}).values()
           if (now - datetime.fromisoformat(v[4])).total_seconds() <= EXVIEW_MAX_MIN * 60]
    pin_ = [l0 for bk, w, l0, q in views if bk == SHARP and l0 is not None]
    if line is not None and pin_ and abs(line - pin_[0]) >= FAR_NO_POLY["pts"]:
        # owner (Dec 6): no Polymarket in far alternates' fair line -- replay Dec 2-6: it was the highest source on
        # most of them; far plays with it in the fair lost 12.5%, the 810 plays this cuts lost 12.7%
        views = [x for x in views if x[0] not in FAR_NO_POLY["books"]]
        exv = [x for x in exv if x[0] not in FAR_NO_POLY["books"]]
    av = alt_variants(sport, kind, views, line, side, book, exv)
    v = av.get("i_equal")
    if not v or v[1] < 2:
        return None, 0
    return v[0], v[1]


def evaluate(sport, g, kind, side, line, book, odds, now, price_prob=None, allow_test=False):
    """Fair line v0 decides (owner, Dec 5); the old rule's finds that v0 doesn't back are kept as logged tests."""
    p_old = _evaluate_all(sport, g, kind, side, line, book, odds, now, price_prob, allow_test)
    if not V0:
        return p_old
    dnb = bool(SPORTS[sport].get("three_way") and kind == "spread" and line == 0)
    try:
        if dnb:   # draw no bet: from the 3-way consensus -- win if this side wins, refund on a draw
            ph, nsrc = v0_fair(sport, g, "h2h", "a", None, book, now)
            pa_, _ = v0_fair(sport, g, "h2h", "b", None, book, now)
            pdr, _ = v0_fair(sport, g, "h2h", "d", None, book, now)
            pv = None if None in (ph, pa_, pdr) else (ph if side == "a" else pa_)
            p_lose = None if pv is None else (pa_ if side == "a" else ph)
        else:
            pv, nsrc = v0_fair(sport, g, kind, side, line, book, now)
    except Exception:  # noqa: BLE001
        pv, nsrc = None, 0
    if pv is not None:
        pay = payout(odds, book, sport)
        ev = (pv * pay - p_lose) if dnb else (pv * (pay + 1) - 1)
        hrs = (datetime.fromisoformat(g["start"]) - now).total_seconds() / 3600
        bar = bar_for(book, hrs, sport)
        if pv < LONGSHOT_P:
            bar = max(bar, BAR_STRICT)
        px_alt = False
        if sport in MAIN_ONLY_SPORTS and kind != "h2h" and not (kind == "spread" and line == 0):
            views_ = (g.get("views") or {}).get(kind) or []
            pin_ = [l0 for bk, w, l0, q in views_ if bk == SHARP and l0 is not None]
            px_alt = kind.startswith("tt_") or not pin_ or line is None or abs(line - pin_[0]) > 1e-9
        if book in CHOOSY:   # owner (Dec 5): ProphetX main lines only, 4%+ (its alternates rarely held up; fills worse)
            bar = max(bar, CHOOSY[book]["bar"])
            views_ = (g.get("views") or {}).get(kind) or []
            pin_ = [l0 for bk, w, l0, q in views_ if bk == SHARP and l0 is not None]
            px_alt = px_alt or kind.startswith("tt_") or (kind != "h2h" and pin_ and line is not None and abs(line - pin_[0]) > 1e-9)
        if book in EXCHANGES and EX_ALT_LOG_ONLY and kind != "h2h":   # owner (Dec 8): exchange alternates log-only
            views_ = (g.get("views") or {}).get(kind) or []
            pin_ = [l0 for bk, w, l0, q in views_ if bk == SHARP and l0 is not None]
            px_alt = px_alt or kind.startswith("tt_") or not pin_ or line is None or abs(line - pin_[0]) > 1e-9
        if min(pv, price_prob if price_prob is not None else prob(odds)) < POST_FLOOR_P:
            px_alt = True   # owner (Dec 5): never post under a 15% chance -- still logged and graded (paper test)
        if hrs * 60 >= START_BUFFER_MIN and bar <= ev <= MAX_EV and not px_alt:
            views = (g.get("views") or {}).get(kind) or []
            pin = [l0 for bk, w, l0, q in views if bk == SHARP and l0 is not None]
            ppw = None
            try:
                ppw = fair_side(sport, kind, views, line, side, only=SHARP) if views else None
            except Exception:  # noqa: BLE001
                pass
            stake = min(ev / pay * KELLY, MAX_STAKE)
            pp_ = price_prob if price_prob is not None else prob(odds)
            tier, why = play_tier(g, kind, side, line, book, pv, ppw, nsrc, pp_, dnb)
            usd = bet_size(stake * BANKROLL)
            if tier == "test":
                usd = min(usd, TEST_STAKE_USD)
            d = dict(sport=sport, kind=kind, side=side, line=line, book=book, odds=int(odds), label=label(g, kind, side, line),
                     p_fair=round(pv, 4), fair_odds=american(pv), ev=round(ev, 4),
                     ev_pin=round(ppw * (pay + 1) - 1, 4) if ppw is not None else None,
                     stake_pct=round(stake, 4), stake_usd=usd, to_win=round(usd * pay, 2),
                     good_to=american(pv / (1 + bar)), bar=bar, tier=tier, tier_why=why,
                     pin_p=round(ppw, 4) if ppw is not None else None,
                     price_prob=round(price_prob if price_prob is not None else prob(odds), 4),
                     off_main=round(abs(line - pin[0]), 1) if (pin and line is not None) else 0.0,
                     pin_exact=any(abs(l0 - line) < 1e-9 for l0 in pin) if (pin and line is not None) else None,
                     v0=True, v0_sources=nsrc)
            if p_old and p_old.get("av"):
                d["av"] = p_old["av"]
            if tier == "test" and min(pv, pp_) < TEST_FLOOR_P:
                d.update(test=True, below_test_floor=True)   # owner (Dec 5): tests under 30% are tracked, not posted
            return d
    if p_old is not None:   # the old rule (or a test) found it but v0 doesn't back it: log only
        p_old["test"] = True
        p_old["legacy"] = True
    return p_old


def far_ex(book, kind, line, pp, g=None, off_main=None):
    """A far or long-shot alternate (owner, Dec 5: too many low-probability alts -- 'feels like a trap')."""
    if (FAR_EX["books"] is not None and book not in FAR_EX["books"]) or kind == "h2h" or line is None:
        return False
    if off_main is None and g is not None:
        pin_ = [l0 for bk, w, l0, q in ((g.get("views") or {}).get(kind) or []) if bk == SHARP and l0 is not None]
        off_main = abs(line - pin_[0]) if pin_ else None
    return (off_main is not None and off_main >= FAR_EX["pts"]) or (pp is not None and pp < FAR_EX["min_p"])


def pull_far_alerts(seen):
    """Delete today's far-alternate alerts you haven't bet; they stay logged as tests."""
    n = 0
    for x in list(seen.values()):
        if (not x.get("alerted") or x.get("superseded") or x.get("taken") is True or not x.get("msg_id")
                or x.get("kind") == "future"
                or not far_ex(x.get("book"), x.get("kind"), x.get("line"), x.get("price_prob"), off_main=x.get("off_main") or None)):
            continue
        try:
            bot("DELETE", f"/channels/{channel_id()}/messages/{x['msg_id']}")
            time.sleep(0.3)
        except Exception as e:  # noqa: BLE001
            if getattr(getattr(e, "response", None), "status_code", None) != 404:
                log(f"far-alt cleanup: delete failed ({type(e).__name__})")
                continue
        x.update(alerted=False, test=True, pulled_far=True, pulled_msg=x["msg_id"], msg_id=None)
        fs_set(f"scan_plays/{x['_id']}", {k: v for k, v in x.items() if k != "_id"})
        n += 1
    if n:
        log(f"far-alt cleanup: removed {n} unbet far-alternate alert(s) from Discord")


THIN_ALT = {"pts": 5.0, "books": 2}   # owner (Dec 5): 5+ pts off the main line alerts only if 2+ other sportsbooks price
# that exact number (Furman +2.5 at -400 had DraftKings alone behind its fair line). Logged as tests otherwise.


def thin_alt(g, kind, line, book):
    if kind == "h2h" or line is None or g is None:
        return False
    views_ = (g.get("views") or {}).get(kind) or []
    pin_ = [l0 for bk, w, l0, q in views_ if bk == SHARP and l0 is not None]
    if pin_:
        main = pin_[0]
    else:
        cnt = collections.Counter(l0 for bk, w, l0, q in views_ if l0 is not None)
        if not cnt:
            return False
        main = cnt.most_common(1)[0][0]
    if abs(line - main) < THIN_ALT["pts"]:
        return False
    exact = {bk for bk, w, l0, q in views_ if l0 is not None and abs(l0 - line) < 1e-9
             and bk != book and bk not in EXCHANGES}
    return len(exact) < THIN_ALT["books"]


POST_FLOOR_P = 0.15   # owner (Dec 5): betting floor -- under 15% (fair or price) is logged only, never posted
TEST_FLOOR_P = 0.30   # owner (Dec 5, kept for good Dec 6): only test-tier plays at a 30%+ chance (fair and price) are
# posted. Replay Dec 2-6: far alternates at 15-30% lost 11.5% (898 plays)
TEST_STAKE_USD = 10   # owner (Dec 14): "test can be higher" -- doubled with Kelly (was $5 from Dec 5)
TIER_MIN_SRC, TIER_PIN_GAP = 3, 0.02   # owner (Dec 5): 3 sources (Pinnacle check is the extra one)


def play_tier(g, kind, side, line, book, pv, ppw, nsrc, pp, dnb=False):
    """('solid' | 'test', reasons). Solid = 3+ sources behind the fair line and within 2 pts of Pinnacle's own number,
    and not a far / thin alternate. Anything else is a test: posted, labeled, $5 cap (owner, Dec 5)."""
    why = []
    if kind != "h2h" and line is not None and not dnb:
        views_ = (g.get("views") or {}).get(kind) or []
        pin_ = [l0 for bk, w, l0, q in views_ if bk == SHARP and l0 is not None]
        if pin_ and abs(line - pin_[0]) >= FAR_EX["pts"]:
            why.append(f"{abs(line - pin_[0]):g} pts off the main line")
        exact = {bk for bk, w, l0, q in views_ if l0 is not None and abs(l0 - line) < 1e-9
                 and bk != book and bk not in EXCHANGES}
        if thin_alt(g, kind, line, book):
            why.append(f"{len(exact)} other book{' prices' if len(exact) == 1 else 's price'} this number")
    if pp is not None and pp < FAR_EX["min_p"]:
        why.append(f"long shot ({pp:.0%})")
    if nsrc is not None and nsrc < TIER_MIN_SRC:
        why.append(f"fair from only {nsrc} source{'s' if nsrc != 1 else ''}")
    if ppw is None:
        why.append("Pinnacle doesn't price it")
    elif abs(pv - ppw) > TIER_PIN_GAP:
        why.append(f"{abs(pv - ppw) * 100:.0f} pts from Pinnacle")
    return ("test" if why else "solid"), why[:3]


def restore_pulled(seen, now):
    """Re-post alerts the far-alt cleanup took down that the current rule allows (Dec 5: the rule briefly covered
    every book). Only games that haven't started; the status line updates them from here as usual."""
    n = 0
    for x in list(seen.values()):
        if not x.get("pulled_far") or x.get("taken") is True or x.get("kind") == "future":
            continue
        if far_ex(x.get("book"), x.get("kind"), x.get("line"), x.get("price_prob"), off_main=x.get("off_main") or None):
            continue
        if datetime.fromisoformat(x["start"]) <= now + timedelta(minutes=START_BUFFER_MIN):
            continue
        body = x.get("msg_text") or alert_text(x, x)
        lk = x.get("link") if SHOW_LINKS else None
        try:
            mid = discord_send("♻️ *Re-posted (removed by mistake) -- check the price is still there.*\n" + body,
                               link=tuple(lk) if lk else None)
        except Exception as e:  # noqa: BLE001
            log(f"restore: re-post failed ({type(e).__name__})")
            continue
        if not mid:
            continue
        x.update(alerted=True, pulled_far=False, msg_id=mid, restored_at=now.isoformat(),
                 via="bot" if mid in BOT_MSGS else "webhook")
        x.pop("test", None)
        fs_set(f"scan_plays/{x['_id']}", {k: v for k, v in x.items() if k != "_id"})
        n += 1
    if n:
        log(f"restore: re-posted {n} alert(s) the far-alt cleanup had removed")


def _evaluate_all(sport, g, kind, side, line, book, odds, now, price_prob=None, allow_test=False):
    """The previous live rule, then (paper test, owner Nov 30: 'we rely too much on Pinnacle') a Pinnacle-light check:
    every book weighted 1x, Pinnacle included, and no Pinnacle-alone veto. Plays only that version finds are tests."""
    p = _evaluate(sport, g, kind, side, line, book, odds, now, price_prob, allow_test)
    if allow_test and kind in ("spread", "total", "tt_home", "tt_away") and side != "d":
        try:
            exv = [v[:4] for v in ((g.get("exviews") or {}).get(kind) or {}).values()
                   if (now - datetime.fromisoformat(v[4])).total_seconds() <= EXVIEW_MAX_MIN * 60]
            av = alt_variants(sport, kind, (g.get("views") or {}).get(kind) or [], line, side, book, exv)
        except Exception:  # noqa: BLE001
            av = {}
        if av:
            if p is not None:
                p["av"] = av
            else:   # a play only some weighting/method combination finds (2+ books): logged as its own test
                pay = payout(odds, book, sport)
                hits = {k: v for k, v in av.items() if v[1] >= 2 and AV_BAR <= v[0] * (pay + 1) - 1 <= MAX_EV}
                hrs = (datetime.fromisoformat(g["start"]) - now).total_seconds() / 3600
                if hits and hrs * 60 >= START_BUFFER_MIN and not (kind == "spread" and line == 0 and SPORTS[sport].get("three_way")):
                    k0 = "i_equal" if "i_equal" in hits else sorted(hits)[0]
                    pe = hits[k0][0]
                    ev = pe * (pay + 1) - 1
                    views = (g.get("views") or {}).get(kind) or []
                    pin = [l0 for bk, w, l0, q in views if bk == SHARP and l0 is not None]
                    stake = min(ev / pay * KELLY, MAX_STAKE)
                    return dict(sport=sport, kind=kind, side=side, line=line, book=book, odds=int(odds),
                                label=label(g, kind, side, line), p_fair=pe, fair_odds=american(pe), ev=round(ev, 4),
                                ev_pin=None, stake_pct=round(stake, 4), stake_usd=bet_size(stake * BANKROLL),
                                to_win=round(bet_size(stake * BANKROLL) * pay, 2), good_to=american(pe / (1 + AV_BAR)),
                                bar=AV_BAR, price_prob=round(price_prob if price_prob is not None else prob(odds), 4),
                                off_main=round(abs(line - pin[0]), 1) if (pin and line is not None) else 0.0,
                                pin_exact=any(abs(l0 - line) < 1e-9 for l0 in pin) if pin else None,
                                test=True, avar=True, av=av)
    if p is not None or not allow_test or side == "d":
        return p
    try:
        views = (g.get("views") or {}).get(kind)
        if not views:
            return None
        pe = _fair_w(sport, kind, views, line, side, book, lambda bk, w: 1.0)
        if pe is None:
            return None
        pay = payout(odds, book, sport)
        ev = pe * (pay + 1) - 1
        hrs = (datetime.fromisoformat(g["start"]) - now).total_seconds() / 3600
        if not (NOPIN_BAR <= ev <= MAX_EV) or hrs * 60 < START_BUFFER_MIN:
            return None
        if kind == "spread" and line == 0 and SPORTS[sport].get("three_way"):
            return None
        pin = [l0 for bk, w, l0, q in views if bk == SHARP and l0 is not None]
        stake = min(ev / pay * KELLY, MAX_STAKE)
        ppw = fair_side(sport, kind, views, line, side, only=SHARP)
        return dict(sport=sport, kind=kind, side=side, line=line, book=book, odds=int(odds), label=label(g, kind, side, line),
                    p_fair=round(pe, 4), fair_odds=american(pe), ev=round(ev, 4),
                    ev_pin=round(ppw * (pay + 1) - 1, 4) if ppw is not None else None,
                    stake_pct=round(stake, 4), stake_usd=bet_size(stake * BANKROLL), to_win=round(bet_size(stake * BANKROLL) * pay, 2),
                    good_to=american(pe / (1 + NOPIN_BAR)), bar=NOPIN_BAR,
                    price_prob=round(price_prob if price_prob is not None else prob(odds), 4),
                    off_main=round(abs(line - pin[0]), 1) if (pin and line is not None) else 0.0,
                    pin_exact=any(abs(l0 - line) < 1e-9 for l0 in pin) if (pin and line is not None) else None,
                    test=True, nopin=True)
    except Exception:  # noqa: BLE001 -- the test never blocks the scan
        return None


NOPIN_BAR = 0.02
AV_BAR = 0.02
AV_INTERP_GAP = 4.0     # a book's two priced numbers around the target may be at most this far apart to interpolate
AV_FORMULA_MAX = 3.0    # formula fallback: from a book's nearest priced number, at most this far
AV_WEIGHTS = {
    "pin3": lambda bk, w: w,                                                        # today's weights
    "equal": lambda bk, w: 1.0,
    "exch2": lambda bk, w: 2.0 if bk in EXCHANGES else 1.0,
    "nopin": lambda bk, w: 0.0 if bk == SHARP else 1.0,
    "books": lambda bk, w: 0.0 if (bk in EXCHANGES or bk in (SHARP, "circasports")) else 1.0,
    "sharp2": lambda bk, w: 2.0 if bk in (SHARP, "circasports", "novig", "betonlineag") else 1.0,
}


def alt_variants(sport, kind, views, line, side, without, exviews=None):
    """Fair chance for this side at `line` under every weighting x method, each with how many books it used:
    'x' = only books that price this exact number; 'i' = exact or interpolated between two numbers the book prices;
    'f' = 'i' plus the formula from the book's nearest priced number. {name: [p, n_books]}"""
    if line is None or side not in ("a", "b"):
        return {}
    lad = {}
    for bk, w, l0, q in list(views) + list(exviews or []):   # exchanges' own live ladders override their feed copy
        if bk == without or l0 is None or isinstance(q, list):
            continue
        lad.setdefault(bk, [w, {}])[1][l0] = q
    est = {"x": {}, "i": {}, "f": {}}
    for bk, (w, pts) in lad.items():
        if line in pts:
            for m in est:
                est[m][bk] = (w, pts[line])
            continue
        lo = [l0 for l0 in pts if l0 < line]
        hi = [l0 for l0 in pts if l0 > line]
        if lo and hi and min(hi) - max(lo) <= AV_INTERP_GAP:
            l1, l2 = max(lo), min(hi)
            z1 = N.inv_cdf(min(max(pts[l1], 1e-4), 1 - 1e-4))
            z2 = N.inv_cdf(min(max(pts[l2], 1e-4), 1 - 1e-4))
            q = N.cdf(z1 + (z2 - z1) * (line - l1) / (l2 - l1))
            est["i"][bk] = est["f"][bk] = (w, q)
            continue
        near = min(pts, key=lambda l0: abs(l0 - line))
        if abs(near - line) <= AV_FORMULA_MAX:
            est["f"][bk] = (w, mover(sport, kind, near, pts[near])(line))
    out = {}
    for m, by in est.items():
        for wn, wf in AV_WEIGHTS.items():
            use = [(wf(bk, w), q) for bk, (w, q) in by.items() if wf(bk, w) > 0]
            if not use:
                continue
            pa = sum(w * q for w, q in use) / sum(w for w, _ in use)
            out[f"{m}_{wn}"] = [round(pa if side == "a" else 1 - pa, 4), len(use)]
    return out


def _evaluate(sport, g, kind, side, line, book, odds, now, price_prob=None, allow_test=False):
    """A play dict if (book, odds) on this side clears the bar, else None. g = saved game (with views)."""
    views = (g.get("views") or {}).get(kind)
    if not views:
        return None
    pw = fair_side(sport, kind, views, line, side, without=book)
    ppw = fair_side(sport, kind, views, line, side, only=SHARP)
    if pw is None or ppw is None:
        return None
    pay = payout(odds, book, sport)
    ev, ev_pin = pw * pay - (1 - pw), ppw * pay - (1 - ppw)
    if kind == "spread" and line == 0 and SPORTS[sport].get("three_way"):   # draw no bet: a draw refunds the stake
        hv = (g.get("views") or {}).get("h2h") or []
        pd = fair_side(sport, "h2h", hv, None, "d") if hv else None
        pdp = fair_side(sport, "h2h", hv, None, "d", only=SHARP) if hv else None
        if pd is None or pdp is None:
            return None
        ev, ev_pin = ev * (1 - pd), ev_pin * (1 - pdp)
    hrs = (datetime.fromisoformat(g["start"]) - now).total_seconds() / 3600
    if hrs * 60 < START_BUFFER_MIN:
        return None
    bar = bar_for(book, hrs, sport)
    if pw < LONGSHOT_P:
        bar = max(bar, BAR_STRICT)
    pin = [l0 for bk, w, l0, q in views if bk == SHARP and l0 is not None]
    off_main = round(abs(line - pin[0]), 1) if (pin and line is not None) else 0.0
    if off_main >= FAR_ALT_PTS and not any(abs(l0 - line) < 1e-9 for l0 in pin):
        bar = max(bar, FAR_ALT_BAR)   # far alternate Pinnacle doesn't price itself: the fair line is a model estimate
    test = overcap = False
    if not (bar <= ev <= MAX_EV and ev_pin >= bar):
        if allow_test and MAX_EV < ev <= OVERCAP_MAX and ev_pin >= bar:
            test = overcap = True     # above the cap: usually stale or mismatched -- logged to prove it either way
        elif allow_test and sport in TEST_SPORTS and TEST_MIN <= ev < bar and ev_pin >= TEST_MIN:
            test = True               # sharp-market test: 1%+ vs consensus AND Pinnacle, under the bar
        else:
            return None
    kelly = ev / pay
    stake = min(kelly * KELLY, MAX_STAKE)
    to_win = bet_size(stake * BANKROLL) * pay
    # worst price that still clears the bar vs the consensus (fees ignored for the display number)
    good = american(pw / (1 + bar))
    return dict(sport=sport, kind=kind, side=side, line=line, book=book, odds=int(odds), label=label(g, kind, side, line),
                p_fair=round(pw, 4), fair_odds=american(pw), ev=round(ev, 4), ev_pin=round(ev_pin, 4),
                stake_pct=round(stake, 4), stake_usd=bet_size(stake * BANKROLL), to_win=round(to_win, 2), good_to=good, bar=bar,
                price_prob=round(price_prob if price_prob is not None else prob(odds), 4), off_main=off_main,
                pin_exact=any(abs(l0 - line) < 1e-9 for l0 in pin) if (pin and line is not None) else None,
                **({"test": True} if test else {}), **({"overcap": True} if overcap else {}))


def label(g, kind, side, line):
    if kind == "h2h" and side == "d":
        return "Draw (90 min)"
    if kind == "h2h":
        return f"{g['home'] if side == 'a' else g['away']} ML" + (" (90 min)" if g.get("three_way") else "")
    if kind in ("tt_home", "tt_away"):
        return f"{g['home'] if kind == 'tt_home' else g['away']} team total {'Over' if side == 'a' else 'Under'} {line:g}"
    if kind == "spread":
        if g.get("three_way") and line == 0:
            return f"{g['home'] if side == 'a' else g['away']} (draw no bet)"
        return f"{g['home']} {line:+g}" if side == "a" else f"{g['away']} {-line:+g}"
    return f"{'Over' if side == 'a' else 'Under'} {line:g}"


# ---------------- Firestore ----------------
def _val(v):
    if v is None: return {"nullValue": None}
    if isinstance(v, bool): return {"booleanValue": v}
    if isinstance(v, int): return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"nullValue": None} if not math.isfinite(v) else {"doubleValue": v}
    if isinstance(v, dict): return {"mapValue": {"fields": {str(k): _val(x) for k, x in v.items()}}}
    if isinstance(v, (list, tuple)): return {"arrayValue": {"values": [_val(x) for x in v]}}
    return {"stringValue": str(v)}


def _unval(v):
    if "mapValue" in v: return {k: _unval(x) for k, x in v["mapValue"].get("fields", {}).items()}
    if "arrayValue" in v: return [_unval(x) for x in v["arrayValue"].get("values", [])]
    if "integerValue" in v: return int(v["integerValue"])
    if "doubleValue" in v: return v["doubleValue"]
    if "booleanValue" in v: return v["booleanValue"]
    if "nullValue" in v: return None
    return v.get("stringValue", v.get("timestampValue"))


_TOKEN = [None, 0.0]


def token():
    if _TOKEN[0] is None or time.time() - _TOKEN[1] > 45 * 60:   # tokens last an hour; the watch loop runs longer
        from google.oauth2 import service_account
        from google.auth.transport.requests import Request
        info = json.loads(os.environ["FIREBASE_SERVICE_ACCOUNT"])
        creds = service_account.Credentials.from_service_account_info(info, scopes=["https://www.googleapis.com/auth/datastore"])
        creds.refresh(Request())
        _TOKEN[:] = [creds.token, time.time()]
    return _TOKEN[0]


def doc_url(path):
    return f"https://firestore.googleapis.com/v1/projects/{PROJECT}/databases/(default)/documents/{path}"


DRY_DIR = os.environ.get("SCAN_DRY_DIR", "/tmp/scan_dry")


def _dry_file(path):
    return os.path.join(DRY_DIR, path.replace("/", "__") + ".json")


DB_READS = [0]   # database reads this run (logged with each cycle)
DB_WRITES = [0]  # database writes this run
WRITE_WARN = {5000, 10000, 15000}   # owner (Dec 5): tell me if writes get too high


def fs_get(path):
    if DRY:
        f = _dry_file(path)
        return json.load(open(f)) if os.path.exists(f) else None
    DB_READS[0] += 1
    r = requests.get(doc_url(path), headers={"Authorization": f"Bearer {token()}"}, timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return {k: _unval(v) for k, v in r.json().get("fields", {}).items()}


# ---------- scanner memory: kept in the owner's PRIVATE repo between runs (no database reads to remember) ----------
STATE_FILE = os.environ.get("SCAN_STATE_FILE", "state/plays.json.gz")
STATE_MAX_AGE_H = 12          # an older memory file is ignored (fall back to reading the database)
STATE_KEEP_H = 30             # plays kept in memory: games that started in the last 30 h, and everything later
PLAYSTORE = {}                # play id -> doc, everything written or read this run
STATE_EXTRA = {}              # from the memory file: last credit count and fair lines (used if the database is down)
TOUCHED = set()               # plays written this run (copied to the odds archive at save time)
STATE_OK = [False]            # memory loaded (or seeded from the database) -- only then is it saved back


def _store(path, data, merge=False):
    if not path.startswith("scan_plays/"):
        return
    pid = path.split("/", 1)[1]
    TOUCHED.add(pid)
    d = {k: v for k, v in data.items() if k != "_id"}
    if merge and pid in PLAYSTORE:
        PLAYSTORE[pid].update(d)
    else:
        PLAYSTORE[pid] = d


FIXES_FILE = os.environ.get("SCAN_FIXES_FILE", "state/fixes.json")


def apply_fixes():
    """Owner's corrections to the bet record (private repo, branch scanner-fixes: fixes.json, a list of
    {"fix": id, "play": play id, "set": {...}, "unset": [...]}). Each applies once (the play remembers it); the
    database copy is updated too. Log: counts only."""
    try:
        fixes = json.load(open(FIXES_FILE)) if os.path.exists(FIXES_FILE) else []
    except Exception:  # noqa: BLE001
        return
    n = 0
    for f in fixes:
        doc = PLAYSTORE.get(f.get("play"))
        if doc is None or f.get("fix") in (doc.get("fixes") or []):
            continue
        doc.update(f.get("set") or {})
        for k in f.get("unset") or []:
            doc.pop(k, None)
        doc["fixes"] = (doc.get("fixes") or []) + [f["fix"]]
        doc["_upd"] = datetime.now(timezone.utc).isoformat()
        try:
            fs_set(f"scan_plays/{f['play']}", doc)
        except Exception:  # noqa: BLE001
            TOUCHED.add(f["play"])
        n += 1
    if fixes:
        log(f"bet record fixes: {n} applied, {len(fixes) - n} already done / not found")


def state_load(now=None):
    """Load the memory file. True if usable; then pick up only what changed in the database since it was saved."""
    if STATE_OK[0]:
        return True
    now = now or datetime.now(timezone.utc)
    try:
        import gzip
        if not os.path.exists(STATE_FILE):
            return False
        st = json.load(gzip.open(STATE_FILE, "rt"))
        saved = datetime.fromisoformat(st["saved_at"])
        if (now - saved).total_seconds() > STATE_MAX_AGE_H * 3600:
            log(f"scanner memory is {(now - saved).total_seconds() / 3600:.0f}h old: reading the database instead")
            return False
        PLAYSTORE.update(st["plays"])
        STATE_EXTRA.update({k: st[k] for k in ("credits", "fair") if k in st})
        try:
            newer = fs_recent("scan_plays", "_upd", (saved - timedelta(minutes=10)).isoformat())
        except Exception as e:  # noqa: BLE001 -- database read limit: memory alone is enough to run
            log(f"scanner memory: database unreadable ({type(e).__name__}), running on memory alone")
            newer = []
        for x in newer:
            PLAYSTORE[x["_id"]] = {k: v for k, v in x.items() if k != "_id"}
        STATE_OK[0] = True
        log(f"scanner memory: {len(st['plays'])} plays from the private repo + {len(newer)} changed since (database reads)")
        apply_fixes()
        return True
    except Exception as e:  # noqa: BLE001
        log(f"scanner memory unreadable ({type(e).__name__}): reading the database instead")
        return False


ARCHIVE_READ_DIR = os.environ.get("SCAN_ARCHIVE_READ", "oa")   # report runs: the private archive, checked out here


def _archive_rows(kind_glob, since_iso):
    import gzip, glob
    out = []
    day0 = since_iso[:10]
    for f in sorted(glob.glob(os.path.join(ARCHIVE_READ_DIR, "*", kind_glob))):
        if os.path.basename(os.path.dirname(f)) < (datetime.fromisoformat(since_iso) - timedelta(days=1)).strftime("%Y-%m-%d"):
            continue
        with gzip.open(f, "rt") as fh:
            for line in fh:
                try:
                    out += json.loads(line).get("data") or []
                except ValueError:
                    pass
    return out


def report_plays(since_iso):
    """Plays for a report: from the private archive when it covers the whole window (no database reads), else the
    database. Latest version of each play wins."""
    import glob
    days = sorted(os.path.basename(d) for d in glob.glob(os.path.join(ARCHIVE_READ_DIR, "2*")))
    if days and days[0] <= (datetime.fromisoformat(since_iso) - timedelta(days=1)).strftime("%Y-%m-%d"):
        best = {}
        for x in _archive_rows("plays_log_*.jsonl.gz", since_iso):
            k = x.get("_id")
            if k and (k not in best or (x.get("_upd") or "") >= (best[k].get("_upd") or "")):
                best[k] = x
        xs = [x for x in best.values() if (x.get("start") or "") >= since_iso]
        log(f"report: {len(xs)} plays from the private archive (no database reads)")
        return xs
    return fs_recent("scan_plays", "start", since_iso)


def report_moves(since_iso):
    import glob
    days = sorted(os.path.basename(d) for d in glob.glob(os.path.join(ARCHIVE_READ_DIR, "2*")))
    if days and days[0] <= since_iso[:10] and glob.glob(os.path.join(ARCHIVE_READ_DIR, "*", "*_moves_*.jsonl.gz")):
        return [x for x in _archive_rows("*_moves_*.jsonl.gz", since_iso) if (x.get("t") or "") >= since_iso]
    return fs_recent("scan_moves", "t", since_iso)


def plays_since(start_iso):
    """Plays whose game starts at/after start_iso: from memory when it's loaded, else one database read (which then
    seeds the memory)."""
    if state_load():
        return [dict(v, _id=k) for k, v in PLAYSTORE.items() if (v.get("start") or "") >= start_iso]
    xs = fs_recent("scan_plays", "start", start_iso)
    for x in xs:
        PLAYSTORE[x["_id"]] = {k: v for k, v in x.items() if k != "_id"}
    STATE_OK[0] = True
    return xs


def state_save(now=None):
    if not STATE_OK[0] or DRY:
        return
    now = now or datetime.now(timezone.utc)
    try:
        import gzip
        cut = (now - timedelta(hours=STATE_KEEP_H)).isoformat()
        keep = {k: v for k, v in PLAYSTORE.items() if (v.get("start") or "") >= cut}
        os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with gzip.open(tmp, "wt") as fh:
            json.dump({"saved_at": now.isoformat(), "plays": keep,
                       "credits": dict(LAST_CREDITS) or STATE_EXTRA.get("credits") or {},
                       "fair": {**(STATE_EXTRA.get("fair") or {}), **_clean(FAIR_CACHE)}},
                      fh, default=str, separators=(",", ":"))
        os.replace(tmp, STATE_FILE)
    except Exception as e:  # noqa: BLE001
        log(f"scanner memory save failed: {type(e).__name__}")
    if TOUCHED:   # the play log too (fair line, alert, close, CLV, result): latest version of every play changed
        archive("plays", "log", [dict(PLAYSTORE[k], _id=k) for k in sorted(TOUCHED) if k in PLAYSTORE], now)
        TOUCHED.clear()


def fs_update(path, fields):
    """Write only these fields (the rest of the document is left as is) -- safe from a stale copy."""
    DB_WRITES[0] += 1
    fields = dict(fields, _upd=datetime.now(timezone.utc).isoformat()) if path.startswith("scan_plays/") else fields
    _store(path, fields, merge=True)
    if DRY:
        old = json.load(open(_dry_file(path))) if os.path.exists(_dry_file(path)) else {}
        return fs_set(path, {**old, **fields})
    body = {"fields": {k: _val(v) for k, v in fields.items()}}
    params = [("updateMask.fieldPaths", k) for k in fields]
    for wait in (2, 5, 15, None):
        r = requests.patch(doc_url(path), headers={"Authorization": f"Bearer {token()}"}, params=params, json=body, timeout=30)
        if wait is None or (r.status_code != 429 and r.status_code < 500):
            break
        time.sleep(wait)
    r.raise_for_status()


def fs_set(path, data):
    if path.startswith("scan_plays/"):
        data = dict(data, _upd=datetime.now(timezone.utc).isoformat())
        _store(path, data)
        if (not data.get("alerted") and data.get("taken") is None and not data.get("msg_id")
                and STATE_OK[0] and not DRY):
            return   # logged-only find: kept in the memory file + private archive, not the database (Dec 5: writes)
    DB_WRITES[0] += 1
    if DB_WRITES[0] in WRITE_WARN:
        log(f"database writes this run: {DB_WRITES[0]} (free limit 20,000 a day)")
        try:
            discord_send(f"⚠️ Scanner database writes this run: {DB_WRITES[0]:,} (free limit 20,000/day).", buttons=False)
        except Exception:  # noqa: BLE001
            pass
    if DRY:
        os.makedirs(DRY_DIR, exist_ok=True)
        json.dump(data, open(_dry_file(path), "w"), default=str)
        return
    body = {"fields": {k: _val(v) for k, v in data.items()}}
    for wait in (2, 5, 15, None):
        r = requests.patch(doc_url(path), headers={"Authorization": f"Bearer {token()}"}, json=body, timeout=30)
        if wait is None or (r.status_code != 429 and r.status_code < 500):
            break
        time.sleep(wait)
    r.raise_for_status()


def fs_list(collection):
    if DRY:
        import glob
        pre = collection + "__"
        return [{"_id": os.path.basename(f)[len(pre):-5], **json.load(open(f))}
                for f in glob.glob(os.path.join(DRY_DIR, pre + "*.json"))]
    out, page = [], None
    while True:
        params = {"pageSize": 300, **({"pageToken": page} if page else {})}
        r = requests.get(doc_url(collection), headers={"Authorization": f"Bearer {token()}"}, params=params, timeout=30)
        r.raise_for_status()
        d = r.json()
        out += [{"_id": x["name"].rsplit("/", 1)[-1], **{k: _unval(v) for k, v in x.get("fields", {}).items()}}
                for x in d.get("documents", [])]
        page = d.get("nextPageToken")
        if not page:
            return out


def fs_recent(collection, field, since_iso):
    """Documents whose `field` (an ISO string) is >= since_iso -- keeps reads flat as the play log grows."""
    if DRY:
        return [d for d in fs_list(collection) if (d.get(field) or "") >= since_iso]
    q = {"structuredQuery": {"from": [{"collectionId": collection}],
                             "where": {"fieldFilter": {"field": {"fieldPath": field}, "op": "GREATER_THAN_OR_EQUAL",
                                                       "value": {"stringValue": since_iso}}}}}
    url = f"https://firestore.googleapis.com/v1/projects/{PROJECT}/databases/(default)/documents:runQuery"
    for wait in (5, 20, 60, None):   # Firestore pushing back: wait and retry instead of crashing
        r = requests.post(url, headers={"Authorization": f"Bearer {token()}"}, json=q, timeout=60)
        if wait is None or r.status_code not in (429, 500, 503):
            break
        time.sleep(wait)
    r.raise_for_status()
    DB_READS[0] += max(1, len(r.json()))
    return [{"_id": x["document"]["name"].rsplit("/", 1)[-1],
             **{k: _unval(v) for k, v in x["document"].get("fields", {}).items()}}
            for x in r.json() if "document" in x]


def play_id(p, event_id):
    line = "ml" if p["line"] is None else f"{p['line']:g}"
    return re.sub(r"[^A-Za-z0-9_.+-]", "_", f"{p['sport']}_{event_id}_{p['kind']}_{p['side']}_{line}_{p['book']}"
                  + (f"_vl{p['led_by'][:2]}" if p.get("vled") else "") + ("_npn" if p.get("nopin") else "") + ("_av" if p.get("avar") else ""))


# ---------------- credits ----------------
LAST_CREDITS = {}   # the latest credit count this run saw or saved (used when the database can't be read)


def credits_state(now):
    try:
        st = fs_get("scan_state/credits") or {}
    except Exception as e:  # noqa: BLE001 -- database read limit: keep going on the last known count
        st = dict(LAST_CREDITS) or dict(STATE_EXTRA.get("credits") or {})
        st.setdefault("used", ACCOUNT_USED[0]); st.setdefault("days", {})
        log(f"credits: database unreadable ({type(e).__name__}), using the last known count {st.get('used')}")
    month = (now - timedelta(days=PLAN_RESET_DAY - 1)).strftime("%Y-%m")   # billing month: the 2nd to the 1st
    if st.get("month") != month:
        st = dict(month=month, used=0, days={})
    return st


CLOSE_RESERVE = 150   # owner (Dec 7): credits a day past the normal share, only for closing lines, quick re-checks after a
                      # move and exchange-price confirmations (Sun + Mon the share ran out ~6 PM and the evening went dark)


BIG_HOT_SPORTS = {"nhl", "nba", "nfl", "ncaaf"}   # owner (Dec 19; CFB added: playoff, few games): hockey alerts came 6-11 min before puck drop -- the day's share
BIG_HOT_BIGGER = {"2026-12-26": 90, "2026-12-27": 90}   # owner (Dec 26): bigger pot on the weekend (skipping Mon-Wed)
BIG_HOT_DAILY = 55                       # ran out by 5:45 PM (college games) and every hot-window pull was blocked until the
                                         # closing line. Their hot-window pulls get their own pot once the day's share is gone
                                         # (~10-20 pulls; college sports unchanged -- owner: their timing is OK)


CFP_KICKOFFS = [datetime(2026, 12, 19, 17, 0, tzinfo=timezone.utc), datetime(2026, 12, 19, 20, 30, tzinfo=timezone.utc),
                datetime(2026, 12, 20, 0, 30, tzinfo=timezone.utc), datetime(2026, 12, 31, 0, 30, tzinfo=timezone.utc),
                datetime(2027, 1, 1, 17, 0, tzinfo=timezone.utc), datetime(2027, 1, 1, 21, 0, tzinfo=timezone.utc),
                datetime(2027, 1, 2, 1, 0, tzinfo=timezone.utc),   # owner (Dec 19): CFB uses the pot for playoff games only
                datetime(2026, 12, 26, 17, 0, tzinfo=timezone.utc), datetime(2026, 12, 26, 19, 0, tzinfo=timezone.utc),
                datetime(2026, 12, 26, 20, 30, tzinfo=timezone.utc), datetime(2026, 12, 26, 22, 30, tzinfo=timezone.utc),
                datetime(2026, 12, 27, 0, 30, tzinfo=timezone.utc)]   # owner (Dec 26): today's 5 bowls use the pot too
                # (first round Dec 19, quarterfinals Dec 30 / Jan 1 -- ESPN schedule); add semis / final when set


def cfp_window(now):
    """True within 2.5 h before a playoff kickoff (the regular bowls stay on the day's normal share)."""
    return any(timedelta(minutes=-5) <= k - now <= timedelta(hours=2.5) for k in CFP_KICKOFFS)


def big_hot_ok(st, now, sport, reason, cost):
    """A blocked hot-window pull for NHL / NBA / NFL / CFB may use the big sports' own daily pot (monthly cap still applies)."""
    if sport not in BIG_HOT_SPORTS or "hot window" not in (reason or "") or st["used"] + cost > CREDIT_CAP:
        return False
    if sport == "ncaaf" and not cfp_window(now):
        return False
    today = now.astimezone(ET).strftime("%Y-%m-%d")
    return (st.get("big") or {}).get(today, 0) + cost <= BIG_HOT_BIGGER.get(today, BIG_HOT_DAILY)


def can_spend(st, now, cost=3, urgent=False, reserve=False):
    """Monthly hard cap, and today's share of what's left (so one busy day can't eat the month)."""
    if st["used"] + cost > CREDIT_CAP:
        return False
    b = now - timedelta(days=PLAN_RESET_DAY - 1)
    nxt = (b.replace(day=28) + timedelta(days=4)).replace(day=1) + timedelta(days=PLAN_RESET_DAY - 1)
    days_left = max((nxt - now).days + 1, 1)   # today counts
    today = now.astimezone(ET).strftime("%Y-%m-%d")
    spent_today = st["days"].get(today, 0) - sum(((st.get("tests") or {}).get(today) or {}).values())
    allowance = (CREDIT_CAP - st["used"] + spent_today) / days_left
    if WEEKEND_WEIGHT != 1:   # owner (Dec 6): bets mostly on weekends -- a weekend day gets WEEKEND_WEIGHT x a weekday
        d0 = now.astimezone(ET).date()
        days = [d0 + timedelta(days=i) for i in range(days_left)]
        units = sum(WEEKEND_WEIGHT if d.weekday() >= 5 else 1 for d in days)
        allowance = (CREDIT_CAP - st["used"] + spent_today) / units * (WEEKEND_WEIGHT if d0.weekday() >= 5 else 1)
    if today in DAY_BUDGET:   # owner's call for a given day (still under the monthly cap above)
        allowance = DAY_BUDGET[today]
    # pace the day (Dec 3): the US evening slate is where most games are -- don't let morning / soccer pulls use it up
    # pace by the schedule (owner, Dec 5 -- Saturdays have noon games): credits are released as today's games
    # approach -- the share of today's games starting within the next 3 hours (or already started), min 20%
    # urgent (Dec 5: the noon slate got no pulls at all): games about to start, closing lines and alert confirmations
    # may use the whole day's allowance; baseline / morning / alt pulls still wait for the schedule share
    share = 1.0 if urgent else max(GAME_SHARE[0], 0.2) if GAME_SHARE[0] is not None else (
        0.35 if now.astimezone(ET).hour < 15 else 0.6 if now.astimezone(ET).hour < 19 else 1.0)
    return spent_today + cost <= max(allowance * share, 12) + (reserve or 0)


DAY_BUDGET = {"2026-12-05": 1500, "2026-12-06": 1500}   # owner: "use the credits" Sat Dec 5; Sun Dec 6 same ("get the value")
WEEKEND_WEIGHT = 3.0   # owner (Dec 6): weekends get 3x a weekday's share of what's left (Dec 7-31: ~940 vs ~310)
GAME_SHARE = [None]   # set each cycle by the watch loop from every sport's schedule


ACCOUNT_USED = [0]   # the Odds API's own count for the month (every key use), from its response headers


def note_used(r):
    try:
        ACCOUNT_USED[0] = max(ACCOUNT_USED[0], int(float(r.headers.get("x-requests-used") or 0)))
    except (TypeError, ValueError):
        pass


def charge(st, now, cost):
    st["used"] += cost
    st["used"] = max(st["used"], ACCOUNT_USED[0])   # the cap goes by the account's real total, not just ours
    today = now.astimezone(ET).strftime("%Y-%m-%d")
    st["days"] = {k: v for k, v in st["days"].items() if k >= (now - timedelta(days=10)).strftime("%Y-%m-%d")}
    st["days"][today] = st["days"].get(today, 0) + cost
    LAST_CREDITS.clear(); LAST_CREDITS.update(st)
    fs_set("scan_state/credits", st)


# ---------------- book scorecard ----------------
def book_tally(sport, events_q, now):
    """For every priced side in a pull: which book had the best price and how far each book was from fair (after
    fees). Accumulated per month / sport / book in Firestore -- answers 'which books are worth funding' for every
    sport, from data the pull already paid for."""
    tally = {}
    for g, q in events_q:
        for kind, rows in q.items():
            if not rows or not (g.get("views") or {}).get(kind):
                continue
            for line in {r["line"] for r in rows}:
                at = [r for r in rows if r["line"] == line and r["book"] != SHARP]
                for side in (("a", "b", "d") if at and "d" in at[0] else ("a", "b")):
                    pays = {r["book"]: payout(r[side], r["book"], sport) for r in at if side in r}
                    if not pays:
                        continue
                    best = max(pays.values())
                    for r in at:
                        if r["book"] not in pays:
                            continue
                        pw = fair_side(sport, kind, g["views"][kind], line, side, without=r["book"])
                        if pw is None:
                            continue
                        ev = pw * (1 + pays[r["book"]]) - 1
                        t = tally.setdefault(r["book"], [0, 0, 0, 0, 0.0])
                        t[0] += 1
                        t[1] += pays[r["book"]] >= best - 1e-9
                        t[2] += ev >= 0.02
                        t[3] += ev >= 0.03
                        t[4] += ev
    if not tally:
        return
    path = f"scan_state/books_{now.strftime('%Y-%m')}"
    doc = fs_get(path) or {}
    sp = doc.get(sport) or {}
    for bk, t in tally.items():
        old = sp.get(bk) or [0, 0, 0, 0, 0.0]
        sp[bk] = [old[i] + t[i] for i in range(5)]
    doc[sport] = sp
    fs_set(path, doc)


def cbb_book_report():
    """The CBB logger's graded plays (cbb_plays) by book: count, record, units, closing-line value. Totals only."""
    ps = [p for p in fs_list("cbb_plays") if p.get("result") in ("win", "loss", "push")]
    if not ps:
        return "no graded CBB logger plays"
    out = [f"CBB logger, {len(ps)} graded plays (every book listed, so one game/side can appear at several books)",
           "  book         plays    W-L      units   ROI    avg CLV  beat close"]
    by = {}
    for p in ps:
        by.setdefault(p["book"], []).append(p)
    for bk, xs in sorted(by.items(), key=lambda x: -len(x[1])):
        w = sum(p["result"] == "win" for p in xs); l = sum(p["result"] == "loss" for p in xs)
        u = sum(p.get("profit") or 0 for p in xs)
        c = [p["ev_close"] for p in xs if p.get("ev_close") is not None]
        clv = f"{sum(c) / len(c):+6.2%} {sum(x > 0 for x in c) / len(c):7.0%}" if c else "     -        -"
        out.append(f"  {BOOK_NAMES.get(bk, bk):11s} {len(xs):5d} {w:4d}-{l:<4d} {u:+7.1f} {u / len(xs):+6.1%}  {clv}")
    for kind in ("h2h", "spread", "total"):
        xs = [p for p in ps if p.get("kind") == kind]
        if xs:
            c = [p["ev_close"] for p in xs if p.get("ev_close") is not None]
            out.append(f"  market {kind:7s} {len(xs):4d} plays, {sum(p.get('profit') or 0 for p in xs):+.1f}u"
                       + (f", avg CLV {sum(c) / len(c):+.2%}" if c else ""))
    return "\n".join(out)


def book_report(now):
    """Plain-text scorecard (aggregates only -- safe for the public log)."""
    doc = fs_get(f"scan_state/books_{now.strftime('%Y-%m')}") or {}
    out = []
    for sport in SPORTS:
        sp = doc.get(sport)
        if not sp:
            continue
        out.append(f"{SPORTS[sport]['label']}: book / sides priced / best price / 2%+ value / 3%+ value / avg vs fair")
        for bk, t in sorted(sp.items(), key=lambda x: -x[1][1] / max(x[1][0], 1)):
            if t[0]:
                out.append(f"  {BOOK_NAMES.get(bk, bk):11s} {t[0]:6d} {t[1] / t[0]:6.0%} {t[2] / t[0]:6.1%} {t[3] / t[0]:6.1%} {t[4] / t[0]:+6.2%}")
    return "\n".join(out)


BOOK_Q, BOOK_Q_AT = {}, {}   # sport -> {(gid, kind, side, line, book): odds} from the last pull, and its time
_ACTIVE = [None, 0.0]        # Odds API sports list (free to read), refreshed every 6 hours


def odds_keys(sport, key):
    """The Odds API sport keys to pull. Tennis is listed per tournament ('tennis_atp_paris'): every active one."""
    pre = SPORTS[sport].get("odds_prefix")
    if not pre:
        return [SPORTS[sport]["odds"]]
    if _ACTIVE[0] is None or time.time() - _ACTIVE[1] > 6 * 3600:
        try:
            _ACTIVE[0] = [x["key"] for x in requests.get(f"{ODDS}", params=dict(apiKey=key), timeout=30).json() if x.get("active")]
            _ACTIVE[1] = time.time()
        except Exception as e:  # noqa: BLE001
            log(f"sports list: {type(e).__name__}")
            return []
    return [k for k in _ACTIVE[0] if k.startswith(pre)]


# ---------------- alternate lines (per game, Pinnacle's own alternates as the fair price) ----------------
ALT_SPORTS = {"nfl", "ncaaf", "nhl", "nba", "ncaab", "epl", "ucl", "mls"}
TT_SPORTS = {"nfl", "ncaaf", "nhl", "nba", "ncaab"}   # team totals (paper test): logged and graded, never posted
ALT_REFRESH_BY = {"ncaab": 60}                         # college basketball: many games -- every 60 min
ALT_WINDOW_BY = {}
# soccer extras (per game, near kickoff): spreads + alternate spreads / totals + draw no bet, half-goal lines (no
# pushes) and DNB only. Pinnacle prices all of them; Kalshi / Polymarket join the books (they list goal spreads).
SOCCER_ALT_BOOKS = ["pinnacle", "novig", "fanduel", "betrivers", "ballybet", "betmgm", "betonlineag", "williamhill_us",
                    "kalshi", "polymarket"]
SOCCER_ALT_WINDOW_H, SOCCER_ALT_REFRESH_MIN = 3, 60
ALT_FORCE_MIN = 30   # credit budget (Dec 2): a game's alternates are re-priced on demand at most every 30 min (was 10)
ALT_WINDOW_H = 2           # option A: alternate ladders only in the last 2 h before a start
ALT_REFRESH_MIN = 45       # option A: ~2-3 ladders per game in its last 2 h
ALT_Q, ALT_Q_AT = {}, {}   # sport -> {(gid, kind, side, line, book): odds} from alternate pulls (kept apart from BOOK_Q)


def alt_rows(event, three_way=False):
    """{'spread': [...], 'total': [...]} rows from alternate_spreads / alternate_totals (each line a row)."""
    home, away = event["home_team"], event["away_team"]
    out = {"spread": [], "total": [], "tt_home": [], "tt_away": []}
    for bm in event.get("bookmakers", []):
        for mk in bm.get("markets", []):
            if mk["key"] in ("team_totals", "alternate_team_totals"):   # Over/Under with the team in 'description'
                for kk, team in (("tt_home", home), ("tt_away", away)):
                    ov = {o["point"]: o["price"] for o in mk["outcomes"] if o.get("name") == "Over"
                          and o.get("description") == team and o.get("point") is not None}
                    un = {o["point"]: o["price"] for o in mk["outcomes"] if o.get("name") == "Under"
                          and o.get("description") == team and o.get("point") is not None}
                    have = {r_["line"] for r_ in out[kk] if r_["book"] == bm["key"]}
                    for L, pr in ov.items():
                        if L in un and L not in have:
                            out[kk].append(dict(book=bm["key"], line=L, a=pr, b=un[L]))
                continue
            if mk["key"] == "draw_no_bet" and three_way:   # soccer: a draw refunds = handicap 0
                o = {x["name"]: x["price"] for x in mk["outcomes"]}
                if home in o and away in o:
                    out["spread"].append(dict(book=bm["key"], line=0.0, a=o[home], b=o[away]))
            elif mk["key"] in ("alternate_spreads", "spreads"):
                hb = {o["point"]: o["price"] for o in mk["outcomes"] if o.get("name") == home and o.get("point") is not None}
                ab = {o["point"]: o["price"] for o in mk["outcomes"] if o.get("name") == away and o.get("point") is not None}
                for h, pr in hb.items():
                    if -h in ab:
                        out["spread"].append(dict(book=bm["key"], line=h, a=pr, b=ab[-h]))
            elif mk["key"] == "alternate_totals":
                ov = {o["point"]: o["price"] for o in mk["outcomes"] if o.get("name") == "Over" and o.get("point") is not None}
                un = {o["point"]: o["price"] for o in mk["outcomes"] if o.get("name") == "Under" and o.get("point") is not None}
                for L, pr in ov.items():
                    if L in un:
                        out["total"].append(dict(book=bm["key"], line=L, a=pr, b=un[L]))
    for k in out:
        out[k] = [r for r in out[k] if all(100 <= abs(float(r[x])) <= 1500 for x in ("a", "b"))]
        if three_way:   # soccer: half-goal lines (no push) and the 0 handicap (draw no bet) only; no quarter lines
            out[k] = [r for r in out[k] if (r["line"] * 2) % 2 == 1 or (k == "spread" and r["line"] == 0)]
        seen_ = set()   # one row per book and line ('spreads' and 'alternate_spreads' can both list it)
        out[k] = [r for r in out[k] if not ((r["book"], r["line"]) in seen_ or seen_.add((r["book"], r["line"])))]
    return out


ALT_VIEW_MAX_MIN = 30   # saved alternate prices older than this are dropped from the fair line (not reused for hours)


def _pin_main(g, kind):
    return next((v[2] for v in ((g.get("views") or {}).get(kind) or []) if v[0] == SHARP), None)


def merge_alt_views(S, now=None, alt_newer=False):
    """Put saved alternate-line views back into the games (a main pull replaces the game list). Fixed Nov 30 (owner
    spotted stale-vs-stale): saved alternates no longer overwrite a FRESHER main-pull price at the same number, are
    dropped once they're ALT_VIEW_MAX_MIN old, and are dropped (and the game re-priced) as soon as Pinnacle's main line
    has moved since they were pulled -- before, an hour-old Pinnacle alternate at the new main number replaced the
    fresh one right after every line move."""
    meta = S.get("alt_meta") or {}
    for gid, kinds in S.get("alt_views", {}).items():
        g = S["games"].get(gid)
        if not g:
            continue
        m = meta.get(gid) or {}
        if now is not None and m.get("at") and (now - datetime.fromisoformat(m["at"])).total_seconds() > ALT_VIEW_MAX_MIN * 60:
            continue
        if m.get("at"):
            g["alt_at"] = m["at"]
        for kind, vs in kinds.items():
            if not alt_newer and kind in (m.get("main") or {}) and _pin_main(g, kind) is not None \
                    and _pin_main(g, kind) != m["main"][kind]:
                S.setdefault("alt_force", set()).add(gid)   # Pinnacle moved since: these alternates are stale -- re-price
                continue
            cur = g.setdefault("views", {}).get(kind, [])
            if alt_newer:   # just pulled: the alternates are the newest prices
                new = {(v[0], v[2]) for v in vs}
                g["views"][kind] = [v for v in cur if (v[0], v[2]) not in new] + list(vs)
            else:           # a main pull is newer: its prices win at any number both have
                have = {(v[0], v[2]) for v in cur}
                g["views"][kind] = cur + [v for v in vs if (v[0], v[2]) not in have]


ALT_PULL_BOOKS = [("hardrockbet" if b == "novig" else b) for b in BOOKS if b != "espnbet"] + ["draftkings"]   # DK's ladder as a fair-line input (10 books = same cost)
ALT_COVER = {}   # (sport, kind, book) -> [pulls with a ladder, numbers priced]


def alt_coverage(sport, rows):
    for kind, rs in rows.items():
        per = {}
        for r in rs:
            per[r["book"]] = per.get(r["book"], 0) + 1
        for bk, n in per.items():
            a = ALT_COVER.setdefault((sport, kind, bk), [0, 0])
            a[0] += 1; a[1] += n


def alt_coverage_log(sport):
    for kind in ("spread", "total", "tt_home", "tt_away"):
        bits = [f"{bk} {a[1] / a[0]:.0f}/game" for (sp, k, bk), a in sorted(ALT_COVER.items()) if sp == sport and k == kind]
        if bits:
            log(f"[{sport}] alt ladders {kind} (numbers per game): " + ", ".join(bits))


ALT_CHECK = {}   # (sport, kind, distance bucket) -> [n, sum |err|, sum err]; formula vs Pinnacle's own alternate prices
ALT_SD_FIT = {}  # (sport, kind) -> [fitted sd per game]


def alt_formula_check(sport, g, rows):
    """How well the formula (main line + normal curve, fixed sd) predicts Pinnacle's real alternate prices -- free,
    from the alternate pull we already paid for. Also fits the sd each game's ladder actually implies."""
    for kind in ("spread", "total"):
        main = [v for v in ((g.get("views") or {}).get(kind) or []) if v[0] == SHARP]
        alts = [(r["line"], devig(prob(r["a"]), prob(r["b"]))) for r in rows.get(kind, []) if r["book"] == SHARP]
        if not main or not alts:
            continue
        l0, q0 = main[0][2], main[0][3]
        fn = mover(sport, kind, l0, q0)
        pts = [(l, q) for l, q in alts if abs(l - l0) > 1e-9]
        for l, q in pts:
            d = abs(l - l0)
            b = "0.5-1" if d <= 1 else "1.5-2.5" if d <= 2.5 else "3-5" if d <= 5 else "5+"
            e = fn(l) - q
            a = ALT_CHECK.setdefault((sport, kind, b), [0, 0.0, 0.0])
            a[0] += 1; a[1] += abs(e); a[2] += e
        if len(pts) >= 3:   # the sd this game's ladder implies (grid search)
            sd0 = SPORTS[sport]["sd"][kind]
            best = None
            for k in range(50, 201, 5):
                sd = sd0 * k / 100
                z = N.inv_cdf(min(max(q0, 1e-4), 1 - 1e-4))
                if kind == "spread":
                    mu = sd * z - l0
                    f = lambda new: N.cdf((mu + new) / sd)
                else:
                    mu = l0 + sd * z
                    f = lambda new: 1 - N.cdf((new - mu) / sd)
                err = sum((f(l) - q) ** 2 for l, q in pts)
                if best is None or err < best[0]:
                    best = (err, sd)
            ALT_SD_FIT.setdefault((sport, kind), []).append(round(best[1], 2))


LADDER_SD = {}   # (sport, kind, book) -> [sd fitted to that book's own ladder, per game]


def ladder_sd_fit(sport, rows):
    """For every book with 3+ numbers: the bell-curve width that best fits its own ladder (anchored on its number
    nearest 50%) -- tests the fixed widths the formula assumes, team totals included."""
    for kind, rs in rows.items():
        sd0 = SPORTS[sport]["sd"].get(kind)
        if not sd0:
            continue
        per = {}
        for r in rs:
            per.setdefault(r["book"], []).append((r["line"], devig(prob(r["a"]), prob(r["b"]))))
        for bk, pts in per.items():
            if len(pts) < 3:
                continue
            l0, q0 = min(pts, key=lambda t: abs(t[1] - 0.5))
            others = [(l, q) for l, q in pts if l != l0]
            best = None
            for k in range(40, 251, 5):
                sd = sd0 * k / 100
                z = N.inv_cdf(min(max(q0, 1e-4), 1 - 1e-4))
                if kind == "spread":
                    mu = sd * z - l0
                    err = sum((N.cdf((mu + l) / sd) - q) ** 2 for l, q in others)
                else:
                    mu = l0 + sd * z
                    err = sum((1 - N.cdf((l - mu) / sd) - q) ** 2 for l, q in others)
                if best is None or err < best[0]:
                    best = (err, sd)
            LADDER_SD.setdefault((sport, kind, bk), []).append(round(best[1], 2))


def alt_check_log(sport):
    for kind in ("spread", "total", "tt_home", "tt_away"):
        bits = []
        for (sp, k, bk), xs in sorted(LADDER_SD.items()):
            if sp == sport and k == kind and xs:
                ys = sorted(xs)
                bits.append(f"{bk} {ys[len(ys) // 2]:g} (n{len(ys)})")
        if bits:
            log(f"[{sport}] ladder width {kind} (formula uses {SPORTS[sport]['sd'].get(kind)}): " + ", ".join(bits))
    for kind in ("spread", "total"):
        parts = []
        for b in ("0.5-1", "1.5-2.5", "3-5", "5+"):
            a = ALT_CHECK.get((sport, kind, b))
            if a and a[0]:
                parts.append(f"{b} pts: n{a[0]} off by {a[1] / a[0]:.1%} avg (bias {a[2] / a[0]:+.1%})")
        fits = sorted(ALT_SD_FIT.get((sport, kind), []))
        if parts:
            fit = f"; ladder sd median {fits[len(fits) // 2]:g} vs formula {SPORTS[sport]['sd'][kind]:g} ({len(fits)} games)" if fits else ""
            log(f"[{sport}] alt formula check {kind}: " + " | ".join(parts) + fit)


def pull_alts(sport, S, now, st):
    """Alternate spreads / totals for games starting soon: their views join the fair line (Pinnacle prices each of
    its alternates itself -- no half-point estimate), and every book's alternate at those numbers is checked."""
    key = os.environ.get("ODDS_API_KEY")
    okey = SPORTS[sport].get("odds")
    if not key or not okey or sport not in ALT_SPORTS:
        return []
    S.setdefault("alt_at", {})
    S.setdefault("alt_views", {})
    plays, cost, n = [], 0, 0
    for gid, g in list(S["games"].items()):
        st_ = datetime.fromisoformat(g["start"])
        soc = bool(SPORTS[sport].get("three_way"))
        if not (now < st_ < now + timedelta(hours=ALT_WINDOW_H)):
            continue
        last = S["alt_at"].get(gid)
        since = (now - datetime.fromisoformat(last)).total_seconds() / 60 if last else 1e9
        closing = gid in S.get("alt_close", set()) and since >= CLOSE_ALT_GAP_MIN
        mv_at = (S.get("alt_move") or {}).get(gid)   # a move in the last few minutes (older ones are dropped)
        moved_ = bool(mv_at) and since >= MOVE_ALT_GAP_MIN and test_day(now) \
            and (now - datetime.fromisoformat(mv_at)).total_seconds() <= STEAM_TAG_MIN * 60
        bucket = "altclose" if closing else "movealt" if moved_ else None
        if bucket and not test_ok(st, now, bucket, 4):
            bucket = None   # that test's credits for today are used up: normal rules below
        if bucket:
            pass
        elif gid in S.get("alt_force", set()):   # a price looked like value / Pinnacle moved: re-price now, but at most every ALT_FORCE_MIN per game
            if last and (now - datetime.fromisoformat(last)).total_seconds() < ALT_FORCE_MIN * 60:
                continue
        elif not (now < st_ < now + timedelta(hours=SOCCER_ALT_WINDOW_H if soc else ALT_WINDOW_BY.get(sport, ALT_WINDOW_H))):
            continue
        elif last and (now - datetime.fromisoformat(last)).total_seconds() < (SOCCER_ALT_REFRESH_MIN if soc else ALT_REFRESH_BY.get(sport, ALT_REFRESH_MIN)) * 60:
            continue
        S.get("alt_force", set()).discard(gid)
        (S.get("alt_move") or {}).pop(gid, None)
        if not bucket and not can_spend(st, now, 4):
            continue
        r = requests.get(f"{ODDS}/{g.get('okey') or okey}/events/{gid}/odds", timeout=30, params=dict(
            apiKey=key, bookmakers=",".join(SOCCER_ALT_BOOKS if soc else ALT_PULL_BOOKS), oddsFormat="american",
            markets="spreads,alternate_spreads,alternate_totals,draw_no_bet" if soc else
            "alternate_spreads,alternate_totals" + (",team_totals,alternate_team_totals" if sport in TT_SPORTS else "")))
        S["alt_at"][gid] = now.isoformat()
        note_used(r)
        if r.status_code != 200:
            continue
        c = int(r.headers.get("x-requests-last") or 2)
        cost += c
        if bucket:
            test_charge(st, now, bucket, c)
            if bucket == "altclose":
                S.setdefault("alt_closed", set()).add(gid)
                S.get("alt_close", set()).discard(gid)
        else:
            charge(st, now, c)
        archive(sport, "alt", r.json(), now)
        rows = alt_rows(r.json(), three_way=soc)
        if not any(x["book"] == SHARP for v in rows.values() for x in v) and soc:
            continue          # soccer: no Pinnacle alternates, nothing to price against (US sports: other ladders still count)
        if not any(len([x for x in v]) for v in rows.values()):
            continue
        alt_coverage(sport, rows)
        if not soc:
            try:
                ladder_sd_fit(sport, rows)
                alt_formula_check(sport, g, rows)
            except Exception:  # noqa: BLE001
                pass
        n += 1
        S["alt_views"][gid] = {k: fair_views(sport, k, v) for k, v in rows.items() if v}
        for k_, rs in rows.items():
            have = {(r_[0], r_[1]) for r_ in (g.setdefault("raw", {}).get(k_) or [])}
            g["raw"][k_] = (g["raw"].get(k_) or []) + [[r_["book"], r_["line"], r_["a"], r_["b"]] for r_ in rs
                                                        if (r_["book"], r_["line"]) not in have]
        S.setdefault("alt_meta", {})[gid] = {"at": now.isoformat(),
                                             "main": {k: _pin_main(g, k) for k in ("spread", "total") if _pin_main(g, k) is not None}}
        merge_alt_views({"games": {gid: g}, "alt_views": {gid: S["alt_views"][gid]}}, alt_newer=True)
        aq = ALT_Q.setdefault(sport, {})
        for k_ in [k_ for k_ in aq if k_[0] == gid]:
            del aq[k_]
        ALT_Q_AT[(sport, gid)] = now
        for kind, rs in rows.items():
            for row in rs:
                if row["book"] not in BET_BOOKS:
                    continue
                for side in ("a", "b"):
                    aq[(gid, kind, side, row["line"], row["book"])] = int(row[side])
                    p = evaluate(sport, g, kind, side, row["line"], row["book"], row[side], now, allow_test=True)
                    if p and kind.startswith("tt_"):
                        p["test"] = p["tt"] = True   # team totals: paper test only, never posted
                    if p and bucket == "movealt":
                        p["after_move"] = True   # test day: found by re-pricing alternates right after a move
                    if p:
                        plays.append((gid, g, p, None))
    if n:
        log(f"[{sport}] alternate lines: {n} game(s), {cost} credits, {len(plays)} play(s)")
        alt_check_log(sport)
        alt_coverage_log(sport)
    return plays


BET_STATE = os.environ.get("BET_STATE", "md")   # the owner's state, for books whose links name it
LINKS, EVENT_LINKS = {}, {}   # (gid, kind, side, line, book) -> bet-slip link; (gid, book) -> game page link


def record_links(events):
    """Bet-slip / game-page links from a pull (includeLinks), for the 'Open at' button on alerts."""
    for e in events:
        home, gid = e.get("home_team"), e.get("id")
        for b in e.get("bookmakers", []):
            if b.get("link"):
                EVENT_LINKS[(gid, b["key"])] = b["link"]
            for m in b.get("markets", []):
                kind = {"h2h": "h2h", "spreads": "spread", "totals": "total"}.get(m["key"])
                if not kind:
                    continue
                for o in m.get("outcomes", []):
                    if not o.get("link"):
                        continue
                    if kind == "total":
                        side = "a" if o.get("name") == "Over" else "b" if o.get("name") == "Under" else None
                    else:
                        side = "a" if o.get("name") == home else "d" if o.get("name") == "Draw" else "b"
                    if side is None:
                        continue
                    line = None if kind == "h2h" else (o.get("point") if side == "a" or kind == "total" else -o.get("point", 0))
                    LINKS[(gid, kind, side, line, b["key"])] = o["link"]


SHOW_LINKS = False   # owner: the 'Open at' buttons cost more time than they saved -- off


def play_link(gid, p):
    """(label, url) for the book's bet slip (or game page) for this play, if the feed gave one."""
    if not SHOW_LINKS:
        return None
    bk = p.get("book")
    if bk == "kalshi":
        u = KALSHI_LINKS.get((gid, p.get("kind"), p.get("side"), p.get("line")))
        return (f"Open at Kalshi", u) if u else None
    u = LINKS.get((gid, p.get("kind"), p.get("side"), p.get("line"), bk)) or EVENT_LINKS.get((gid, bk))
    if u and "{" in u:   # state-based books: the feed leaves a {state} placeholder in the address
        u = u.replace("{state}", BET_STATE)
        if "{" in u:
            u = None
    if (not u or not str(u).startswith("https://") or len(u) > 512) and bk != "kalshi":
        u = EVENT_LINKS.get((gid, bk))   # Discord link buttons take at most 512 characters: fall back to the game page
    if not u or not str(u).startswith("https://") or len(u) > 512:
        return None
    return (f"Open at {BOOK_NAMES.get(bk, bk)}", u)


def link_probe(sport, events):
    """Counts (never the links) of bet-slip links per book, to see which books can open a bet straight from an alert."""
    seen = {}
    for e in events:
        for b in e.get("bookmakers", []):
            n = seen.setdefault(b["key"], [0, 0, 0])
            n[0] += bool(b.get("link"))
            for m in b.get("markets", []):
                for o in m.get("outcomes", []):
                    n[1] += 1
                    n[2] += bool(o.get("link"))
    if seen:
        log(f"[{sport}] links: " + ", ".join(f"{k} event {v[0]} slip {v[2]}/{v[1]}" for k, v in sorted(seen.items())))


# ---------------- paid pull ----------------
def pull(sport, now, st, reason, markets=None):
    """One Odds API pull for a sport: saves fair views for every game in the next HOURS_AHEAD, returns
    (games, plays from the books in the pull). markets = only these (a quick pull: 1 credit per market)."""
    key = os.environ.get("ODDS_API_KEY")
    if not key:
        log(f"[{sport}] no ODDS_API_KEY -- skipping pull")
        return None, []
    urgent = any(w in (reason or "") for w in ("hot window", "closing line", "to confirm"))
    # the reserve: closing lines may use all of it; quick re-checks and confirmations stop 50 short, so closes always fit
    reserve = CLOSE_RESERVE if "closing line" in (reason or "") else \
        CLOSE_RESERVE - 50 if any(w in (reason or "") for w in ("quick:", "to confirm")) else 0
    est = len(markets.split(",")) if markets else 3
    big_pot = False
    if not can_spend(st, now, est, urgent=urgent, reserve=reserve):
        big_pot = big_hot_ok(st, now, sport, reason, est)
        if not big_pot:
            log(f"[{sport}] credit budget reached (month {st['used']}/{CREDIT_CAP}) -- no pull ({reason})")
            return None, []
    params = dict(apiKey=key, bookmakers=",".join(books_for(sport)), markets=markets or SPORTS[sport].get("markets", "h2h,spreads,totals"),
                  oddsFormat="american", includeLinks="true",
                  commenceTimeFrom=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                  commenceTimeTo=(now + timedelta(hours=HOURS_AHEAD)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    okeys = odds_keys(sport, key)
    if not okeys:
        return {}, []            # e.g. no tennis tournament on right now
    events, cost = [], 0
    for ok in okeys:
        r = requests.get(f"{ODDS}/{ok}/odds", params=params, timeout=60)
        note_used(r)
        if r.status_code in (404, 422):
            continue
        r.raise_for_status()
        c = int(r.headers.get("x-requests-last") or 0)
        cost += c
        evs = r.json()
        archive(sport, "main", evs, now)
        for e in evs:
            e["_okey"] = ok
        events += evs
    charge(st, now, cost)
    if big_pot:   # paid from the big sports' own pot (still counted in the day's total above)
        today = now.astimezone(ET).strftime("%Y-%m-%d")
        st["big"] = {today: (st.get("big") or {}).get(today, 0) + cost}
        fs_set("scan_state/credits", st)
        log(f"[{sport}] hot-window pull paid from the big-sports pot ({st['big'][today]}/{BIG_HOT_BIGGER.get(today, BIG_HOT_DAILY)} today)")
    link_probe(sport, events)
    record_links(events)
    games, plays, for_tally = {}, [], []
    try:
        pxr = px_rows(sport, events) if "prophetx" not in BOOKS else {}
    except Exception as e:  # noqa: BLE001 -- ProphetX down never stops a pull
        log(f"[{sport}] prophetx rows: {type(e).__name__}: {str(e)[:80]}")
        pxr = {}
    bq = BOOK_Q.setdefault(sport, {})
    if markets:   # quick pull: only the pulled markets' prices are replaced
        pk = {{"h2h": "h2h", "spreads": "spread", "totals": "total"}[m] for m in markets.split(",")}
        for k_ in [k_ for k_ in bq if k_[1] in pk]:
            del bq[k_]
    else:
        bq.clear()
    BOOK_Q_AT[sport] = now
    for ev in events:
        three = bool(SPORTS[sport].get("three_way"))
        q = quotes(ev, three)
        for k_, rws in (pxr.get(ev["id"]) or {}).items():
            q.setdefault(k_, []).extend(rws)
        if not any(r_["book"] == SHARP for rows in q.values() for r_ in rows):
            continue
        upd = {}
        for bm in ev.get("bookmakers", []):
            for mk in bm.get("markets", []):
                k_ = {"h2h": "h2h", "spreads": "spread", "totals": "total"}.get(mk["key"])
                if k_ and (mk.get("last_update") or bm.get("last_update")):
                    upd.setdefault(k_, {})[bm["key"]] = mk.get("last_update") or bm.get("last_update")
        g = dict(home=ev["home_team"], away=ev["away_team"], start=ev["commence_time"].replace("Z", "+00:00"),
                 at=now.isoformat(), views={k: fair_views(sport, k, rows) for k, rows in q.items() if rows},
                 okey=ev.get("_okey"), upd=upd, **({"three_way": True} if three else {}))
        g["raw"] = {k: [[r_["book"], r_["line"], r_["a"], r_["b"]] for r_ in rows if "d" not in r_] for k, rows in q.items() if rows}
        for k_, bks in upd.items():   # how old each book's price was when we pulled it (feed freshness, per book)
            for bk, t_ in bks.items():
                try:
                    FEED_AGE.setdefault((sport, bk), []).append(
                        max(0.0, (now - datetime.fromisoformat(t_.replace("Z", "+00:00"))).total_seconds() / 60))
                except (ValueError, AttributeError):
                    pass
        if three:
            dnb_views(g)
        games[ev["id"]] = g
        for_tally.append((g, q))
        for kind, rows in q.items():
            for row in rows:
                if row["book"] in BET_BOOKS:
                    for side in sides_of(row):
                        bq[(ev["id"], kind, side, row["line"], row["book"])] = int(row[side])
        for kind, rows in q.items():
            for row in rows:
                if row["book"] not in BET_BOOKS:
                    continue
                for side in sides_of(row):
                    p = evaluate(sport, g, kind, side, row["line"], row["book"], row[side], now, allow_test=True)
                    if p:
                        plays.append((ev["id"], g, p, None))
    feed_age_log(sport)
    try:
        book_tally(sport, for_tally, now)
    except Exception as e:  # noqa: BLE001 -- the scorecard never blocks alerts
        log(f"[{sport}] book tally: {type(e).__name__}")
    log(f"[{sport}] pull ({reason}): {len(games)} games, {cost} credits (month {st['used']}/{CREDIT_CAP})")
    return games, plays


# ---------------- free exchange feeds ----------------
def _get(url, params=None):
    for i in range(3):
        try:
            r = requests.get(url, params=params, headers=UA, timeout=25)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 * (i + 1)); continue
            r.raise_for_status()
            return r.json()
        except requests.RequestException:
            if i == 2:
                raise
            time.sleep(2 * (i + 1))
    return None


def norm(name):
    n = (name or "").lower().replace("&", "and").replace("'", "").replace("é", "e")
    n = re.sub(r"\bstate\b", "st", n)
    n = re.sub(r"\bsaint\b", "st", n)
    return re.sub(r"[^a-z0-9]", "", n)


def name_hits(name, full):
    n, f = norm(name), norm(full)
    return bool(n) and len(n) >= 3 and (f.startswith(n) or f.endswith(n) or (len(f) >= 5 and n.startswith(f)))


_MATCH = {}


def find_game(games, t1, t2, day=None, start=None):
    """(gid, game, t1_is_home) for two exchange team names, if exactly one saved game has both teams.
    Remembered per game list, so each venue's games are fuzzy-matched once, not every cycle."""
    key = (frozenset(games), norm(t1), norm(t2), day, start.strftime("%Y%m%d%H") if start else None)
    if key not in _MATCH:
        if len(_MATCH) > 50000:
            _MATCH.clear()
        hit = _find_game(games, t1, t2, day, start)
        _MATCH[key] = (hit[0], hit[2]) if hit else None
    m = _MATCH[key]
    # only the game id and side are remembered: the game itself (fair line) always comes from the current list
    return (m[0], games[m[0]], m[1]) if m and m[0] in games else None


def _find_game(games, t1, t2, day=None, start=None):
    hits = []
    for gid, g in games.items():
        if day and datetime.fromisoformat(g["start"]).astimezone(ET).strftime("%Y-%m-%d") != day:
            continue
        if start and abs((datetime.fromisoformat(g["start"]) - start).total_seconds()) > 6 * 3600:
            continue
        h1, a1 = name_hits(t1, g["home"]), name_hits(t1, g["away"])
        h2, a2 = name_hits(t2, g["home"]), name_hits(t2, g["away"])
        if h1 and not a1 and a2 and not h2:
            hits.append((gid, g, True))
        elif a1 and not h1 and h2 and not a2:
            hits.append((gid, g, False))
    return hits[0] if len(hits) == 1 else None


def ex_quote(gid, g, kind, side, line, book, prob_, size_usd, start=None):
    """start = the venue's own start time, when it lists one (a game moved earlier still counts as started)."""
    return dict(gid=gid, g=g, kind=kind, side=side, line=line, book=book, odds=american(prob_), prob=prob_, size=size_usd,
                start=start)


def novig_quotes(sport, games, ml_only=False):
    lg = SPORTS[sport]["novig"]
    ev_names = {}
    for e in (_get(f"{NOVIG}/catalog/events", dict(league=lg)) or {}).get("items", []):
        mt = re.match(r"(.+?)\s+@\s+(.+?)(?:\s+(?:Qualification|Round of \d+|Round \d+|Quarterfinals?|Semifinals?|"
                      r"Finals?|R\d+))?$", e.get("description") or "")
        if mt:
            ev_names[e["eventId"]] = (mt.group(1), mt.group(2))   # (away, home)
    markets = []
    for mtype in (("MONEY", "TOTAL") if ml_only else ("MONEY", "SPREAD", "TOTAL")):   # TOTAL names home/away
        after = None
        for _ in range(10):
            d = _get(f"{NOVIG}/catalog/markets", dict(league=lg, marketType=mtype, **({"after": after} if after else {})))
            markets += [m for m in d.get("items", []) if m.get("status") == "OPEN" and len(m.get("outcomes", [])) == 2]
            after = d.get("next")
            if not after:
                break
    # abbreviation -> side, from TOTAL descriptions 'DAL @ UTA t219.5'
    abbr = {}
    for m in markets:
        mt = re.match(r"(\S+)\s+@\s+(\S+)\s+t", m.get("description") or "")
        if m["marketType"] == "TOTAL" and mt:
            abbr[m["eventId"]] = {mt.group(1): "away", mt.group(2): "home"}
    out = []
    for m in markets:
        if m["eventId"] not in ev_names:
            continue
        away, home = ev_names[m["eventId"]]
        hit = find_game(games, home, away, start=datetime.fromtimestamp(m["startsTs"] / 1000, tz=timezone.utc))
        if not hit:
            continue
        gid, g, ok = hit
        if not ok:
            continue
        m_start = datetime.fromtimestamp(m["startsTs"] / 1000, tz=timezone.utc)
        o1, o2 = m["outcomes"]
        for me, other in ((o1, o2), (o2, o1)):
            bid = other.get("bid") or {}
            if not bid.get("price"):
                continue
            p = 1 - float(bid["price"])          # buy this outcome = sell the other at its best bid
            size = None   # unknown: Novig's bid qty units aren't documented (Dec 5: 0 was read as $0 and blocked every alert)
            name = me.get("name") or ""
            if m["marketType"] == "TOTAL":
                t = re.match(r"(Over|Under)\s+([\d.]+)", name)
                if not t:
                    continue
                out.append(ex_quote(gid, g, "total", "a" if t.group(1) == "Over" else "b", float(t.group(2)), "novig", p, size, m_start))
                continue
            team = re.match(r"(\S+)(?:\s+([+-][\d.]+))?$", name)
            side = abbr.get(m["eventId"], {}).get(team.group(1)) if team else None
            if not side and m["marketType"] == "MONEY":   # tennis 'A. Campos': match on the last name
                last = name.split()[-1] if name.split() else ""
                hh, aa = name_hits(last, g["home"]), name_hits(last, g["away"])
                side = "home" if hh and not aa else "away" if aa and not hh else None
            if not side:
                continue
            s = "a" if side == "home" else "b"
            if m["marketType"] == "MONEY":
                out.append(ex_quote(gid, g, "h2h", s, None, "novig", p, size, m_start))
            elif team.group(2):
                h = float(team.group(2))
                out.append(ex_quote(gid, g, "spread", s, h if s == "a" else -h, "novig", p, size, m_start))
    return out


def kalshi_markets(series):
    ms, cursor = [], None
    for _ in range(30):
        now_ts = int(time.time())
        d = _get(f"{KALSHI}/markets", dict(series_ticker=series, status="open", limit=1000, min_close_ts=now_ts,
                                           max_close_ts=now_ts + int(3.5 * 86400), **({"cursor": cursor} if cursor else {})))
        ms += d.get("markets", [])
        cursor = d.get("cursor")
        if not cursor or not d.get("markets"):
            break
        time.sleep(0.2)
    return ms


def kalshi_date(event_ticker):
    t = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", event_ticker or "")
    return datetime.strptime("".join(t.groups()), "%y%b%d").strftime("%Y-%m-%d") if t else None


SPORT_WORDS = {"pro", "professional", "basketball", "football", "hockey", "men's", "mens", "college", "nhl", "nfl",
               "soccer", "epl", "english", "premier", "league", "uefa", "champions", "laliga", "la", "liga", "serie",
               "bundesliga", "ligue", "1", "mls", "major", "tennis", "atp", "wta", "women's", "singles",
               "nba", "ncaa", "regular", "season"}


def _rules_teams(m):
    """'If Utah wins the Denver vs Utah Pro Basketball game originally scheduled ...' -> ('Denver', 'Utah')."""
    t = re.search(r"\bthe ((?:(?!\bthe\b).)+?) (?:vs\.?|at|@) (.+?) (?:game|match)\b", m.get("rules_primary") or "")
    if not t:
        return None
    b = t.group(2).split()
    while b and b[-1].lower() in SPORT_WORDS:
        b.pop()
    return (t.group(1), " ".join(b)) if b else None


KALSHI_LINKS, _KSLUG = {}, {}   # (gid, kind, side, line) -> kalshi.com market page; series -> url slug


def kalshi_link(series, event_ticker):
    """kalshi.com/markets/<series>/<series title slug>/<event> -- the game's page with its markets."""
    if series not in _KSLUG:
        try:
            t = ((_get(f"{KALSHI}/series/{series}") or {}).get("series") or {}).get("title") or ""
        except Exception:  # noqa: BLE001
            t = ""
        _KSLUG[series] = re.sub(r"[^a-z0-9]+", "-", t.lower().replace("'", "")).strip("-") or "game"
    return f"https://kalshi.com/markets/{series.lower()}/{_KSLUG[series]}/{event_ticker.lower()}"


def kalshi_quotes(sport, games, ml_only=False):
    out = []

    def tag(m_, n0_, series_):
        if m_ is None or len(out) <= n0_ or not m_.get("event_ticker"):
            return
        u = kalshi_link(series_, m_["event_ticker"])
        for q in out[n0_:]:
            KALSHI_LINKS[(q["gid"], q["kind"], q["side"], q["line"])] = u

    for kind, series in SPORTS[sport]["kalshi"].items():
        if ml_only and kind != "h2h":
            continue
        if kind == "spread" and "spreads" not in SPORTS[sport].get("markets", "spreads") and not SPORTS[sport].get("three_way"):
            continue
        try:
            ms = kalshi_markets(series)
        except Exception as e:  # noqa: BLE001
            log(f"[{sport}] kalshi {series}: {e}")
            continue
        prev_m, n0 = None, len(out)
        for m in ms:
            tag(prev_m, n0, series)
            prev_m, n0 = m, len(out)
            teams = _rules_teams(m)
            if not teams:
                continue
            hit = find_game(games, teams[0], teams[1], day=kalshi_date(m["event_ticker"]))
            if not hit:
                continue
            gid, g, first_is_home = hit
            ya, na = float(m.get("yes_ask_dollars") or 0), float(m.get("no_ask_dollars") or 0)
            ys, ns = float(m.get("yes_ask_size_fp") or 0) * ya, float(m.get("no_ask_size_fp") or m.get("yes_bid_size_fp") or 0) * na
            title = m.get("title") or ""
            if kind == "h2h":
                who = m.get("yes_sub_title") or ""
                if who.strip().lower() in ("tie", "draw"):
                    if SPORTS[sport].get("three_way") and 0 < ya < 1:
                        out.append(ex_quote(gid, g, "h2h", "d", None, "kalshi", ya, ys))
                    continue
                is_home = name_hits(who, g["home"]) and not name_hits(who, g["away"])
                is_away = name_hits(who, g["away"]) and not name_hits(who, g["home"])
                if is_home == is_away:
                    continue
                if 0 < ya < 1:
                    out.append(ex_quote(gid, g, "h2h", "a" if is_home else "b", None, "kalshi", ya, ys))
            elif kind == "spread":
                t = re.match(r"^(.*?) wins by (?:over|more than) ([\d.]+)", title)
                if not t:
                    continue
                who, n = t.group(1), float(t.group(2))
                is_home = name_hits(who, g["home"]) and not name_hits(who, g["away"])
                is_away = name_hits(who, g["away"]) and not name_hits(who, g["home"])
                if is_home == is_away:
                    continue
                yes = ("a", -n) if is_home else ("b", n)     # (side, home handicap): team -n
                no = ("b", -n) if is_home else ("a", n)      # other team +n
                for (s, h), ask, size in ((yes, ya, ys), (no, na, ns)):
                    if 0 < ask < 1:
                        out.append(ex_quote(gid, g, "spread", s, h, "kalshi", ask, size))
            else:
                n = m.get("floor_strike")
                if n is None or "over" not in title.lower():
                    continue
                for s, ask, size in (("a", ya, ys), ("b", na, ns)):
                    if 0 < ask < 1:
                        out.append(ex_quote(gid, g, "total", s, float(n), "kalshi", ask, size))
        tag(prev_m, n0, series)
    return out


_GSPORTS = [None]


def poly_quotes(sport, games, ml_only=False):
    if _GSPORTS[0] is None:
        _GSPORTS[0] = _get(f"{GAMMA}/sports") or []
    sports = _GSPORTS[0]
    out = []
    now = datetime.now(timezone.utc)
    for code in SPORTS[sport]["poly"]:
        sp = next((s for s in sports if s.get("sport") == code), None)
        if not sp:
            continue
        evs = _get(f"{GAMMA}/events", dict(series_id=sp["series"], closed="false", limit=300,
                                           end_date_min=now.strftime("%Y-%m-%dT%H:%M:%SZ"))) or []
        for ev in evs:
            for m in ev.get("markets", []):
                typ = m.get("sportsMarketType")
                if typ not in (("moneyline",) if ml_only else ("moneyline", "spreads", "totals")) or not m.get("acceptingOrders", True):
                    continue
                try:
                    outs = json.loads(m["outcomes"]) if isinstance(m.get("outcomes"), str) else m.get("outcomes") or []
                    start = datetime.fromisoformat((m.get("gameStartTime") or "").replace(" ", "T").replace("+00", "+00:00"))
                except (ValueError, KeyError):
                    continue
                if len(outs) != 2 or not now < start < now + timedelta(hours=HOURS_AHEAD):
                    continue
                ask, bid = m.get("bestAsk"), m.get("bestBid")
                if not ask or not bid:
                    continue
                p0, p1 = float(ask), 1 - float(bid)        # buy outcome 0 at its ask; outcome 1 = 1 - outcome 0's bid
                size = None   # unknown: Gamma's liquidity is the whole book, not what's at the best ask (Dec 5: 0 was read as $0)
                title = ev.get("title") or ""
                if ": " in title and " vs" in title.split(": ", 1)[1]:
                    title = title.split(": ", 1)[1]      # 'Playford: Sweeny vs Delaney' (tennis tournament prefix)
                teams = re.match(r"(.+?) vs\.? (.+?)(?::|$)", title)
                if not teams:
                    continue
                hit = find_game(games, teams.group(1), teams.group(2), start=start)
                if not hit:
                    continue
                gid, g, first_is_home = hit
                if typ == "moneyline" and [o.lower() for o in outs] == ["yes", "no"]:
                    # soccer: one Yes/No market per outcome ('Will Brentford win?', '... end in a draw?')
                    git = (m.get("groupItemTitle") or m.get("question") or "")
                    if git.lower().startswith("draw") or "draw" in (m.get("question") or "").lower():
                        side = "d"
                    else:
                        h, a = name_hits(git, g["home"]), name_hits(git, g["away"])
                        side = "a" if h and not a else "b" if a and not h else None
                    if side and (side != "d" or SPORTS[sport].get("three_way")):
                        out.append(ex_quote(gid, g, "h2h", side, None, "polymarket", p0, size, start))
                    continue
                if typ == "totals":
                    line = m.get("line")
                    if line is None or outs[0].lower() != "over":
                        continue
                    for s, p in (("a", p0), ("b", p1)):
                        out.append(ex_quote(gid, g, "total", s, float(line), "polymarket", p, size, start))
                    continue
                sides = []
                for o in outs:
                    h, a = name_hits(o, g["home"]), name_hits(o, g["away"])
                    sides.append("a" if h and not a else "b" if a and not h else None)
                if None in sides or sides[0] == sides[1]:
                    continue
                if typ == "moneyline":
                    for s, p in zip(sides, (p0, p1)):
                        out.append(ex_quote(gid, g, "h2h", s, None, "polymarket", p, size, start))
                else:   # 'Spread: Spurs (-15.5)': line belongs to outcome 0
                    line = m.get("line")
                    if line is None:
                        continue
                    l0 = float(line)
                    home_h = l0 if sides[0] == "a" else -l0
                    for s, p in zip(sides, (p0, p1)):
                        out.append(ex_quote(gid, g, "spread", s, home_h, "polymarket", p, size, start))
    return out


HEALTH = {"exchange_disagree": {}}


def note_disagreements(sport, quotes_):
    by = {}
    for x in quotes_:
        if 0.1 < x["prob"] < 0.9:
            by.setdefault((x["gid"], x["kind"], x["line"], x["side"]), {})[x["book"]] = x["prob"]
    n = sum(1 for v in by.values() if len(v) >= 2 and max(v.values()) - min(v.values()) > 0.15)
    if n:
        d = HEALTH["exchange_disagree"]
        d[SPORTS[sport]["label"]] = max(d.get(SPORTS[sport]["label"], 0), n)


# ---------------- ProphetX Trading API (your own key pair; read-only use: tournaments, events, markets) ----------------
PX = "https://cash.api.prophetx.co/partner"
PX_TOK = {}


def px_token():
    """Bearer token: one login per run, refreshed before its 10-minute expiry (each login opens a session slot)."""
    ak, sk = os.environ.get("PROPHETX_ACCESS_KEY"), os.environ.get("PROPHETX_SECRET_KEY")
    if not (ak and sk):
        return None
    now = time.time()
    if PX_TOK.get("access") and now < PX_TOK["exp"]:
        return PX_TOK["access"]
    d = None
    if PX_TOK.get("refresh"):
        r = requests.post(f"{PX}/auth/refresh", json={"refresh_token": PX_TOK["refresh"]}, timeout=20)
        if r.ok:
            d = (r.json() or {}).get("data")
    if not d:
        r = requests.post(f"{PX}/auth/login", json={"access_key": ak, "secret_key": sk}, timeout=20)
        r.raise_for_status()
        d = (r.json() or {}).get("data")
    PX_TOK.update(access=d["access_token"], refresh=d.get("refresh_token") or PX_TOK.get("refresh"), exp=now + 8 * 60)
    return PX_TOK["access"]


def px_get(path, params=None):
    tok = px_token()
    if not tok:
        return None
    for attempt in range(3):   # 1 request/second per endpoint on the default tier
        gap = time.time() - PX_TOK.get("last", 0)
        if gap < 1.2:
            time.sleep(1.2 - gap)
        PX_TOK["last"] = time.time()
        r = requests.get(f"{PX}{path}", params=params, timeout=20,
                         headers={"Authorization": f"Bearer {tok}", "Accept-Encoding": "gzip"})
        if r.status_code != 429:
            break
        time.sleep(2 + 2 * attempt)
    r.raise_for_status()
    return (r.json() or {}).get("data")


PX_LEAGUE = {"nba": "NBA", "ncaab": "College Basketball", "nhl": "NHL", "nfl": "NFL", "ncaaf": "College Football",
             "epl": "Premier League", "ucl": "UEFA Champions League", "mls": "Major League Soccer", "ligue1": "Ligue 1",
             "uel": "UEFA Europa League", "uecl": "UEFA Conference League"}
PX_EVENTS = {}


def px_events():
    """Every listed ProphetX event, re-read at most every 5 minutes (one call covers all sports)."""
    if time.time() - PX_EVENTS.get("at", 0) > 300:
        PX_EVENTS.update(at=time.time(), evs=(px_get("/mm/get_sport_events") or {}).get("sport_events") or [])
    return PX_EVENTS["evs"]


def px_quotes(sport, games, ml_only=False):
    """ProphetX game lines from your own Trading API key: the best price to buy each side (top of its ladder)."""
    lg = PX_LEAGUE.get(sport)
    if not lg or not games or not os.environ.get("PROPHETX_ACCESS_KEY"):
        return []
    mine = {}
    for e in px_events():
        if e.get("tournament_name") != lg or e.get("status") not in ("not_started", None):
            continue
        cs = {c.get("side"): c.get("name") for c in e.get("competitors") or []}
        if not (cs.get("home") and cs.get("away")):
            continue
        st = datetime.fromisoformat(e["scheduled"].replace("Z", "+00:00")) if e.get("scheduled") else None
        hit = find_game(games, cs["home"], cs["away"], start=st)
        if hit and hit[2]:
            mine[str(e["event_id"])] = (hit[0], hit[1], cs, st)
    out = []
    ids = list(mine)
    for i in range(0, len(ids), 60):
        d = px_get("/v4/mm/get_multiple_markets", {"event_ids": ",".join(ids[i:i + 60])}) or {}
        if isinstance(d, list):   # documented quirk: sometimes a flat list of markets
            grouped = {}
            for m in d:
                grouped.setdefault(str(m.get("event_id")), []).append(m)
            d = grouped
        for eid, ms in d.items():
            if eid not in mine:
                continue
            gid, g, cs, st = mine[eid]
            for m in ms or []:
                sub = m.get("sub_type")
                three = bool(SPORTS[sport].get("three_way"))
                if three and sub == "moneyline_3_way":   # soccer 90-minute result: 'X to Win (90 Min)' / 'Draw (90 Min)', YES = that outcome
                    nm = re.sub(r"\s*\(90 Min\)$", "", (m.get("name") or "").strip(), flags=re.I)
                    who = re.sub(r"\s+to Win$", "", nm, flags=re.I)
                    side = "d" if norm(who) == "draw" else "a" if norm(who) == norm(cs["home"]) else \
                        "b" if norm(who) == norm(cs["away"]) else None
                    for sd in (m.get("selections") or []) if side else []:
                        sd = sd if isinstance(sd, list) else [sd]
                        top = next((x for x in sd if x.get("price") is not None), None)
                        if top and (top.get("name") or "").strip().upper() == "YES":
                            out.append(ex_quote(gid, g, "h2h", side, None, "prophetx", prob(top["price"]),
                                                float(top.get("quantity") or 0) or 0.01, st))
                    continue
                if three and sub == "moneyline":   # soccer '2 Way' moneyline = draw no bet (a draw refunds): handicap 0
                    for sd in m.get("selections") or []:
                        sd = sd if isinstance(sd, list) else [sd]
                        top = next((x for x in sd if x.get("price") is not None), None)
                        if not top:
                            continue
                        nm = (top.get("name") or "").strip()
                        side = "a" if norm(nm) == norm(cs["home"]) else "b" if norm(nm) == norm(cs["away"]) else None
                        if side:
                            out.append(ex_quote(gid, g, "spread", side, 0.0, "prophetx", prob(top["price"]),
                                                float(top.get("quantity") or 0) or 0.01, st))
                    continue
                if sub not in ("moneyline", "spread", "total") or (ml_only and sub != "moneyline"):
                    continue
                groups = [m] if sub == "moneyline" else (m.get("market_strikes") or [])
                for grp in groups:
                    for sd in grp.get("selections") or []:
                        sd = sd if isinstance(sd, list) else [sd]
                        top = next((x for x in sd if x.get("price") is not None), None)
                        if not top:
                            continue
                        p_ = prob(top["price"])
                        qty = float(top.get("quantity") or 0)   # what's on offer at that price (USD)
                        name = (top.get("name") or "").strip()
                        if sub == "total":
                            t = re.match(r"(over|under)\s+([\d.]+)", name, re.I)
                            if t:
                                out.append(ex_quote(gid, g, "total", "a" if t.group(1).lower() == "over" else "b",
                                                    float(t.group(2)), "prophetx", p_, qty or 0.01, st))
                            continue
                        team = re.sub(r"\s+[+-]?[\d.]+$", "", name) if sub == "spread" else name
                        side = "a" if norm(team) == norm(cs["home"]) else "b" if norm(team) == norm(cs["away"]) else None
                        if not side:
                            continue
                        if sub == "moneyline":
                            out.append(ex_quote(gid, g, "h2h", side, None, "prophetx", p_, qty or 0.01, st))
                        elif top.get("strike") is not None:
                            h = float(top["strike"])
                            out.append(ex_quote(gid, g, "spread", side, h if side == "a" else -h, "prophetx", p_, qty or 0.01, st))
    return out


def px_rows(sport, events):
    """ProphetX rows for a paid pull's events, in quotes() format, so it still counts in the fair line without
    taking a paid bookmaker slot."""
    games = {ev["id"]: dict(home=ev["home_team"], away=ev["away_team"], start=ev["commence_time"].replace("Z", "+00:00"))
             for ev in events}
    by = {}
    for x in px_quotes(sport, games):
        by.setdefault((x["gid"], x["kind"], x["line"]), {})[x["side"]] = x["odds"]
    rows = {}
    for (gid, kind, line), sides in by.items():
        if "d" in sides:   # soccer 3-way
            if "a" in sides and "b" in sides and 0.97 < sum(prob(v) for v in sides.values()) < 1.2:
                rows.setdefault(gid, {}).setdefault(kind, []).append(dict(book="prophetx", line=line, a=sides["a"], b=sides["b"], d=sides["d"]))
            continue
        if "a" in sides and "b" in sides and 0.97 < prob(sides["a"]) + prob(sides["b"]) < 1.15:
            rows.setdefault(gid, {}).setdefault(kind, []).append(dict(book="prophetx", line=line, a=sides["a"], b=sides["b"]))
    return rows


def px_probe():
    """Counts and names only (this log is public): can we log in, which tournaments, what a market looks like."""
    if not os.environ.get("PROPHETX_ACCESS_KEY"):
        return print("PROPHETX_ACCESS_KEY / PROPHETX_SECRET_KEY secrets not set")
    try:
        px_token()
    except Exception as e:  # noqa: BLE001
        return print(f"login failed: {type(e).__name__}: {str(e)[:150]}")
    print("login ok")
    now = datetime.now(timezone.utc)
    for sp in PX_LEAGUE:   # the live feed against the scanner's own saved games: matches and how many clear the bar
        g_ = fair_doc(sp).get("games") or {}
        g_ = {k: v for k, v in g_.items() if datetime.fromisoformat(v["start"]) > now}
        try:
            q_ = px_quotes(sp, g_)
        except Exception as e:  # noqa: BLE001
            print(f"[{sp}] feed error: {type(e).__name__}: {str(e)[:100]}")
            continue
        oks = [x for x in q_ if evaluate(sp, x["g"], x["kind"], x["side"], x["line"], x["book"], x["odds"], now, x["prob"])]
        n_ok = f"{len(oks)} ({sum(x['size'] >= MIN_SIZE_USD for x in oks)} with ${MIN_SIZE_USD}+ on offer; sizes {sorted(round(x['size']) for x in oks)})"
        print(f"[{sp}] upcoming games {len(g_)}, matched {len({x['gid'] for x in q_})}, prices {len(q_)} "
              f"(ML {sum(x['kind'] == 'h2h' for x in q_)}, spread {sum(x['kind'] == 'spread' for x in q_)}, "
              f"total {sum(x['kind'] == 'total' for x in q_)}), clearing the bar now {n_ok}")
    # soccer: which market types an upcoming EPL / Champions League match carries, and how its moneyline is shaped
    socc = [e for e in px_events() if e.get("tournament_name") in ("Premier League", "UEFA Champions League", "Major League Soccer")
            and e.get("status") == "not_started" and e.get("competitors")]
    print(f"soccer events upcoming: {len(socc)}")
    if socc:
        e = socc[0]
        ms = px_get("/v4/mm/get_markets", {"event_id": e["event_id"]}) or []
        if isinstance(ms, dict):
            ms = ms.get("markets") or list(ms.values())
        print("  sample:", e.get("name"), "|", e.get("tournament_name"))
        subs = {}
        for m in ms:
            if isinstance(m, dict):
                subs[(m.get("type"), m.get("sub_type"), m.get("name"))] = m
        for (t, st_, nm), m in sorted(subs.items(), key=lambda kv: str(kv[0]))[:40]:
            sel = m.get("selections") or []
            names = [(sd[0] if isinstance(sd, list) and sd else sd).get("name") for sd in sel if sd] if sel else \
                [f"{len(m.get('market_strikes') or [])} strikes"]
            print(f"   {t} / {st_} / {nm}: {names[:4]}")
    if os.environ.get("PX_PROBE_FULL") != "1":
        return
    ts = (px_get("/mm/get_tournaments") or {}).get("tournaments") or []
    print(f"tournaments: {len(ts)}")
    for t in ts:
        if (t.get("sport") or {}).get("name") in ("Basketball", "Ice Hockey", "American Football") or \
                re.search(r"Champions|Premier|MLS", t.get("name") or ""):
            print(f"  {t.get('id')}  {t.get('name')}  ({(t.get('sport') or {}).get('name')})")
    for tid, lab in ((132, "NBA"),):
        evs = (px_get("/mm/get_sport_events", {"tournament_id": tid}) or {}).get("sport_events") or []
        print(f"{lab} events: {len(evs)}")
        for e in [e for e in evs if e.get("status") != "live"][:4]:
            print(f"  {e.get('event_id')} | {e.get('name')} | {e.get('type')}/{e.get('sub_type')} | {e.get('scheduled')} | "
                  f"{e.get('status')} | {[(c.get('name'), c.get('side')) for c in e.get('competitors') or []]}")
    allev = (px_get("/mm/get_sport_events") or {}).get("sport_events") or []
    print(f"all events (no filter): {len(allev)}")
    by = {}
    for e in allev:
        by[e.get("tournament_name")] = by.get(e.get("tournament_name"), 0) + 1
    print("  by tournament:", sorted(by.items(), key=lambda kv: -kv[1])[:25])
    games = [e for e in allev if e.get("competitors") and e.get("status") != "live"
             and re.search(r"NBA|NCAA|NHL|NFL", e.get("tournament_name") or "")]
    if not games:
        return
    e = games[0]
    print("  sample game:", e.get("name"), "|", e.get("tournament_name"), "|", e.get("scheduled"),
          [(c.get("name"), c.get("side")) for c in e.get("competitors") or []])
    ms = px_get("/v4/mm/get_markets", {"event_id": e["event_id"]}) or []
    if isinstance(ms, dict):
        ms = ms.get("markets") or list(ms.values())
    print(f"  markets: {len(ms)}; types: {sorted({str(m.get('type')) for m in ms if isinstance(m, dict)})}")
    imp = lambda o: 100 / (o + 100) if o > 0 else -o / (-o + 100)
    def ladder_info(side):
        ps = [x.get("price") for x in side if x.get("price") is not None]
        if not ps:
            return "empty"
        mono = "best-first" if all(imp(ps[i]) <= imp(ps[i + 1]) for i in range(len(ps) - 1)) else \
            "worst-first" if all(imp(ps[i]) >= imp(ps[i + 1]) for i in range(len(ps) - 1)) else "unordered"
        return f"{len(ps)} levels, {mono}"
    for m in [m for m in ms if isinstance(m, dict) and m.get("sub_type") in ("moneyline", "spread", "total")]:
        print(f"   {m.get('sub_type')}: keys {sorted(m.keys())}")
        if m.get("selections"):
            sides = [sd if isinstance(sd, list) else [sd] for sd in m["selections"]]
            print("     sides:", [(sd[0].get("name"), ladder_info(sd)) for sd in sides if sd])
            best = [min((imp(x["price"]) for x in sd if x.get("price") is not None), default=None) for sd in sides]
            if all(b_ is not None for b_ in best):
                print(f"     best prices both sides imply {sum(best):.1%} (100-105% = the price you can take)")
            print("     display_price/value sample types:", type(sides[0][0].get("display_price")).__name__, type(sides[0][0].get("value")).__name__)
        for ms_ in (m.get("market_strikes") or [])[:3]:
            print("     strike keys:", sorted(ms_.keys()) if isinstance(ms_, dict) else type(ms_).__name__)
            if isinstance(ms_, dict):
                sel = ms_.get("selections") or []
                sides = [sd if isinstance(sd, list) else [sd] for sd in sel]
                print("      ", ms_.get("strike") if "strike" in ms_ else ms_.get("line"), [(sd[0].get("name"), sd[0].get("strike"), ladder_info(sd)) for sd in sides if sd])
                best = [min((imp(x["price"]) for x in sd if x.get("price") is not None), default=None) for sd in sides]
                if len(best) == 2 and all(b_ is not None for b_ in best):
                    print(f"       both sides imply {sum(best):.1%}")
        print(f"     market_strikes: {len(m.get('market_strikes') or [])}")


def exchange_quotes(sport, games, ml_only=False):
    """Pregame prices only: games past (or within minutes of) their start are dropped, by our start time or the venue's."""
    cut = datetime.now(timezone.utc) + timedelta(minutes=START_BUFFER_MIN)
    games = {k: g for k, g in games.items() if datetime.fromisoformat(g["start"]) > cut}
    res = []
    for name, fn in (("novig", novig_quotes), ("kalshi", kalshi_quotes), ("polymarket", poly_quotes), ("prophetx", px_quotes)):
        try:
            res += fn(sport, games, ml_only)
        except Exception as e:  # noqa: BLE001 -- one venue down never stops the scan
            log(f"[{sport}] {name}: {type(e).__name__}: {str(e)[:120]}")
    res = [q for q in res if not q.get("start") or q["start"] > cut]
    if ml_only:
        res = [q for q in res if q["kind"] == "h2h"]
    allowed = {{"h2h": "h2h", "spreads": "spread", "totals": "total"}[m] for m in SPORTS[sport].get("markets", "h2h,spreads,totals").split(",")}
    return [q for q in res if q["kind"] in allowed]   # only the markets this sport prices


EXVIEW_MAX_MIN = 10
ARCHIVE_DIR = os.environ.get("SCAN_ARCHIVE_DIR", "archive")   # every pull, kept for backtests (pushed to a PRIVATE repo)
ARCHIVE_EX_EVERY_MIN = 2      # every full scan cycle (~3 min): free, just storage
_ARCH_EX_AT = {}


def archive(sport, kind, payload, now=None):
    """Append one raw pull to archive/<date>/<sport>_<kind>_<run>.jsonl.gz. Never fatal. The workflow pushes the folder
    to the owner's private odds-archive repo (paid odds never go in this public repo)."""
    if DRY or not ARCHIVE_DIR:
        return
    try:
        import gzip
        now = now or datetime.now(timezone.utc)
        d = os.path.join(ARCHIVE_DIR, now.strftime("%Y-%m-%d"))
        os.makedirs(d, exist_ok=True)
        run = os.environ.get("GITHUB_RUN_ID", "local")
        with gzip.open(os.path.join(d, f"{sport}_{kind}_{run}.jsonl.gz"), "at") as fh:
            fh.write(json.dumps({"t": now.isoformat(), "sport": sport, "kind": kind, "data": payload},
                                separators=(",", ":"), default=str) + "\n")
    except Exception:  # noqa: BLE001
        pass


def archive_exchanges(sport, quotes_, now):
    """Every ARCHIVE_EX_EVERY_MIN minutes: every exchange price the scanner saw (venue, game, market, side, line,
    price, size at price, venue start time)."""
    if (now - _ARCH_EX_AT.get(sport, now - timedelta(days=1))).total_seconds() < ARCHIVE_EX_EVERY_MIN * 60:
        return
    _ARCH_EX_AT[sport] = now
    archive(sport, "exchange", [[x["book"], x["gid"], x["g"].get("home"), x["g"].get("away"), x["g"].get("start"),
                                 x["kind"], x["side"], x["line"], round(x["prob"], 5), x.get("size"), x.get("start")]
                                for x in quotes_], now)
FEED_AGE = {}   # (sport, book) -> minutes old at pull time
FEED_AGE_LOGGED = {}


def feed_age_log(sport):
    """Once an hour per sport: the median age of each book's prices when we pulled them (who is stale in the feed)."""
    t = time.time()
    if t - FEED_AGE_LOGGED.get(sport, 0) < 3600:
        return
    FEED_AGE_LOGGED[sport] = t
    bits = []
    for (sp, bk), xs in sorted(FEED_AGE.items()):
        if sp == sport and xs:
            ys = sorted(xs[-2000:])
            bits.append(f"{bk} {ys[len(ys) // 2]:.1f}m (90%: {ys[int(len(ys) * 0.9)]:.0f}m)")
    if bits:
        log(f"[{sport}] feed price age at pull, median: " + ", ".join(bits))


def _devig_all(ia, ib):
    """P(side A) under four standard ways of removing the book's margin."""
    out = {"power": devig(ia, ib), "mult": ia / (ia + ib), "add": min(max(ia - (ia + ib - 1) / 2, 0.001), 0.999)}
    sm = ia + ib
    lo, hi = 0.0, 0.4   # Shin: margin explained by informed money
    for _ in range(40):
        z = (lo + hi) / 2
        ps = [((z * z + 4 * (1 - z) * x * x / sm) ** 0.5 - z) / (2 * (1 - z)) for x in (ia, ib)]
        if sum(ps) > 1:
            lo = z
        else:
            hi = z
    out["shin"] = ((z * z + 4 * (1 - z) * ia * ia / sm) ** 0.5 - z) / (2 * (1 - z))
    return out


def solo_fairs(sport, g, kind, side, line, without=None, now=None):
    """Each book / exchange ON ITS OWN as the fair line at this number (its exact price, else moved from its nearest
    number within the sport's usual range) -- the 'is one book the sharpest?' test. {book: p}"""
    views = list((g.get("views") or {}).get(kind) or [])
    if now is not None:
        views += [v[:4] for v in ((g.get("exviews") or {}).get(kind) or {}).values()
                  if (now - datetime.fromisoformat(v[4])).total_seconds() <= EXVIEW_MAX_MIN * 60]
    out = {}
    for bk in {v[0] for v in views}:
        if bk == without:
            continue
        try:
            q = fair_side(sport, kind, [v for v in views if v[0] == bk], line, side, only=bk)
        except Exception:  # noqa: BLE001
            q = None
        if q is not None:
            out[bk] = round(q, 4)
    return out


def devig_variants(sport, g, kind, side, line, book):
    """Consensus at this exact number (today's weights, the book being checked left out) under each devig method."""
    rows = [r for r in ((g.get("raw") or {}).get(kind) or []) if r[0] != book and r[1] == line]
    if len(rows) < 2:
        return {}
    acc = {}
    for bk, l_, a_, b_ in rows:
        w = CIRCA_W.get(sport, 1.0) if bk == "circasports" else WEIGHTS.get(bk, 1.0)
        for m, q in _devig_all(prob(a_), prob(b_)).items():
            acc.setdefault(m, []).append((w, q))
    return {m: [round((lambda pa: pa if side == "a" else 1 - pa)(sum(w * q for w, q in v) / sum(w for w, _ in v)), 4), len(v)]
            for m, v in acc.items()}


def exchange_views(games, quotes_, now):
    """Novig / Kalshi / Polymarket / ProphetX two-sided prices (every line they list, alternates included) as
    fair-line inputs for the weighting tests only -- the live rule is unchanged. Each venue's mid = a / (a + b)."""
    by = {}
    for x in quotes_:
        if x["side"] in ("a", "b") and x["kind"] != "h2h":
            by.setdefault((x["gid"], x["book"], x["kind"], x["line"]), {})[x["side"]] = x["prob"]
    t = now.isoformat()
    for (gid, bk, kind, line), v in by.items():
        g = games.get(gid)
        if not g or "a" not in v or "b" not in v or not 0.8 < v["a"] + v["b"] < 1.25:
            continue
        ev_ = g.setdefault("exviews", {}).setdefault(kind, {})
        ev_[f"{bk}|{line}"] = [bk, WEIGHTS.get(bk, 2.0), line, round(v["a"] / (v["a"] + v["b"]), 5), t]


def novig_live_views(sport, games, quotes_):
    """Novig's own live two-sided prices replace any Novig view in the fair line (US sports): every line it lists."""
    if SPORTS[sport].get("three_way"):
        return 0
    by = {}
    for x in quotes_:
        if x["book"] == "novig" and x["side"] in ("a", "b"):
            by.setdefault((x["gid"], x["kind"], x["line"]), {})[x["side"]] = x["prob"]
    n = 0
    for (gid, kind, line), v in by.items():
        g = games.get(gid)
        if not g or "a" not in v or "b" not in v or not 0.8 < v["a"] + v["b"] < 1.25:
            continue
        vs = g.setdefault("views", {}).setdefault(kind, [])
        vs[:] = [x for x in vs if not (x[0] == "novig" and x[2] == line)] + [["novig", WEIGHTS["novig"], line,
                                                                              round(v["a"] / (v["a"] + v["b"]), 5)]]
        n += 1
    return n


ARB_LOG = {}            # (sport, gid, kind, sides/lines, venues) -> first seen, last seen, best margin, size
ARB_STATS = {}          # sport -> counters for the hourly log line
ARB_LOGGED_AT = {}


def price_gaps(sport, quotes_, games, now):
    """Paper scan (owner: 'try them all'): prices that cross between venues after fees.
    arb    = both sides of the same market at different venues cost under 100% (a locked profit), and
    middle = two different numbers (spread / total) where both bets can win, at a small combined cost.
    Exchanges' live prices plus the sportsbooks' prices from the latest pull. Logged to the private archive with
    how long each lasted and how much money was available; the run log gets counts only."""
    if SPORTS[sport].get("three_way"):
        return      # soccer moneylines have a draw: home vs away alone is never an arb
    best = {}   # (gid, kind, line, side) -> (decimal after fees, venue, size)
    for x in quotes_:
        if x["side"] not in ("a", "b") or x["kind"] not in ("h2h", "spread", "total"):
            continue
        if x.get("size") is None or x["size"] < MIN_SIZE_USD:
            continue      # unknown / $0 / tiny on offer: not a price we know anyone can get (no phantom arbs)
        d_ = 1 + payout(x["odds"], x["book"], sport)
        k = (x["gid"], x["kind"], x["line"], x["side"])
        if k not in best or d_ > best[k][0]:
            best[k] = (d_, x["book"], x.get("size"))
    bq_at = BOOK_Q_AT.get(sport)
    fresh_books = bool(bq_at) and (now - bq_at).total_seconds() <= 300   # an old sportsbook price makes a fake "arb"
    for (gid, kind, side, line, book), odds in ((BOOK_Q.get(sport) or {}).items() if fresh_books else []):
        if side not in ("a", "b") or kind not in ("h2h", "spread", "total") or book in LOG_ONLY_BOOKS:
            continue
        d_ = 1 + payout(odds, book, sport)
        k = (gid, kind, line, side)
        if k not in best or d_ > best[k][0]:
            best[k] = (d_, book, None)
    found = []
    by = {}
    for (gid, kind, line, side), v in best.items():
        by.setdefault((gid, kind), {}).setdefault(side, {})[line] = v
    for (gid, kind), sides in by.items():
        A, B = sides.get("a", {}), sides.get("b", {})
        for la, (da, va, sa) in A.items():
            for lb, (db, vb, sb) in B.items():
                if va == vb:
                    continue
                cost = 1 / da + 1 / db          # stake split so either side returns 1 unit
                if la == lb or kind == "h2h":
                    if cost < 0.999:
                        found.append(("arb", gid, kind, la, lb, va, vb, 1 - cost, sa, sb))
                else:
                    # spread: a = home at handicap la, b = away at handicap lb (home view): both win if la > lb
                    # total: a = over la, b = under lb: both win if la < lb
                    win = (la - lb) if kind == "spread" else (lb - la)
                    if win > 0 and cost < 1.02:
                        found.append(("middle", gid, kind, la, lb, va, vb, 1 - cost, sa, sb))
    st = ARB_STATS.setdefault(sport, {"arb": 0, "middle": 0, "arb_best": 0.0})
    live = set()
    for f in found:
        key = (sport,) + f[1:7]
        live.add(key)
        e = ARB_LOG.get(key)
        if e is None:
            g = games.get(f[1]) or {}
            ARB_LOG[key] = e = dict(type=f[0], sport=sport, gid=f[1], home=g.get("home"), away=g.get("away"),
                                    start=g.get("start"), kind=f[2], line_a=f[3], line_b=f[4], venue_a=f[5],
                                    venue_b=f[6], first=now.isoformat(), best=round(f[7], 4), size_a=f[8], size_b=f[9])
            st[f[0]] += 1
            if f[0] == "arb":
                st["arb_best"] = max(st["arb_best"], f[7])
        e["last"] = now.isoformat()
        e["best"] = max(e["best"], round(f[7], 4))
    for key in [k for k in ARB_LOG if k[0] == sport and k not in live]:   # gone: archive it with how long it lasted
        e = ARB_LOG.pop(key)
        e["lasted_min"] = round((datetime.fromisoformat(e["last"]) - datetime.fromisoformat(e["first"])).total_seconds() / 60, 1)
        archive(sport, "gaps", [e], now)
    if time.time() - ARB_LOGGED_AT.get(sport, 0) > 3600 and (st["arb"] or st["middle"]):
        ARB_LOGGED_AT[sport] = time.time()
        log(f"[{sport}] price gaps (paper): {st['arb']} arb(s) seen, best {st['arb_best']:.1%}; {st['middle']} cheap middle(s)")


def ml_mid(quotes_, gid):
    """Exchange consensus P(home) for a game from free moneyline quotes (average of each venue's two asks)."""
    by = {}
    for q in quotes_:
        if q["gid"] == gid and q["kind"] == "h2h":
            by.setdefault(q["book"], {})[q["side"]] = q["prob"]
    vals = [v["a"] / (v["a"] + v["b"]) for v in by.values() if "a" in v and "b" in v and 0.8 < v["a"] + v["b"] < 1.25]
    return sum(vals) / len(vals) if vals else None


# ---------------- alerts ----------------
EXCHANGES = {"novig", "kalshi", "polymarket", "prophetx"}


def webhook():
    return os.environ.get("SCAN_DISCORD_WEBHOOK_URL") or os.environ.get("DISCORD_WEBHOOK_URL")


BUTTONS = [{"type": 1, "components": [
    {"type": 2, "style": 3, "label": "Bet it", "custom_id": "bet"},
    {"type": 2, "style": 2, "label": "Line moved", "custom_id": "moved"},
    {"type": 2, "style": 2, "label": "Pass", "custom_id": "pass"},
    {"type": 2, "style": 2, "label": "No funds", "custom_id": "nofunds"}]}]
BOT_MSGS = set()          # alert messages the bot posted (it edits those; the webhook edits its own)
BOT_CAN_POST = [True]


def discord_send(text, edit_id=None, buttons=True, ch=None, link=None):
    if is_paper():   # silent: behave as if posted, so plays are logged and tracked exactly as alerts would be
        return edit_id or f"paper-{abs(hash(text)) % 10**10}"
    return _discord_send(text, edit_id, buttons, ch, link)


def _discord_send(text, edit_id=None, buttons=True, ch=None, link=None):
    """Post one alert (returns its message id), or edit an earlier one in place (no new notification).
    With the bot: posted by the bot with Bet it / Pass buttons. Without it (or no Send Messages permission): webhook."""
    if DRY:
        print("   [edit]" if edit_id else "   [alert]", text.replace("\n", " | "))
        return edit_id or f"dry-{abs(hash(text)) % 10**8}"
    if not POST or not webhook():   # public log: never print prices
        log("alert not posted (posting off or no webhook)")
        return None
    try:
        if bot_on() and (edit_id in BOT_MSGS if edit_id else BOT_CAN_POST[0]):
            if edit_id:
                bot("PATCH", f"/channels/{ch or channel_id()}/messages/{edit_id}", json={"content": text})
                time.sleep(0.3)
                return edit_id
            try:
                comps = BUTTONS + ([{"type": 1, "components": [{"type": 2, "style": 5, "label": link[0][:80],
                                                                  "url": link[1]}]}] if link else [])
                try:
                    m = bot("POST", f"/channels/{channel_id()}/messages",
                            json={"content": text, **({"components": comps} if buttons else {})})
                except requests.HTTPError as e:
                    if not (link and buttons and e.response.status_code == 400):
                        raise
                    why = re.sub(r"https?://\S+", "<url>", (e.response.text or ""))[:200]
                    log(f"link button rejected ({BOOK_NAMES.get(link[0][8:], link[0][8:])}, {len(link[1])} chars): "
                        f"{why} -- posted without it")
                    m = bot("POST", f"/channels/{channel_id()}/messages", json={"content": text, "components": BUTTONS})
                if buttons:
                    BOT_MSGS.add(m["id"])
                time.sleep(0.3)
                return m["id"]
            except requests.HTTPError as e:
                if e.response.status_code != 403:
                    raise
                BOT_CAN_POST[0] = False
                log("bot can't send messages in the alert channel (give it Send Messages) -- using the webhook")
        url = webhook()
        if edit_id:
            r = requests.patch(f"{url}/messages/{edit_id}", json={"content": text}, timeout=20)
        else:
            r = requests.post(url, params={"wait": "true"}, json={"content": text}, timeout=20)
        time.sleep(0.6)   # webhooks allow ~5 messages per 2 seconds
        r.raise_for_status()
        return r.json().get("id") if not edit_id else edit_id
    except Exception as e:  # noqa: BLE001 -- a Discord hiccup never stops the scan
        log(f"discord {'edit' if edit_id else 'post'} failed: {type(e).__name__} {getattr(e, 'response', None) and e.response.status_code}")
        return None


BOT = os.environ.get("DISCORD_BOT_TOKEN", "")
DAPI = "https://discord.com/api/v10"
TAKE, PASS = "\u2705", "\u274c"     # ✅ ❌
_CHANNEL = [None]


def channel_id():
    """The alert channel, from the webhook itself (no extra setting needed)."""
    if _CHANNEL[0] is None and webhook() and not DRY:
        try:
            _CHANNEL[0] = requests.get(webhook(), timeout=20).json().get("channel_id") or ""
        except Exception:  # noqa: BLE001
            _CHANNEL[0] = ""
    return _CHANNEL[0]


_FUTCH = [None]


def msg_channel(x):
    """Which channel an alert lives in: futures alerts are in #futures, everything else in #value-plays."""
    if x.get("kind") != "future":
        return None
    if x.get("ch"):
        return x["ch"]
    if _FUTCH[0] is None:
        _FUTCH[0] = ""
        try:
            gid = bot("GET", f"/channels/{channel_id()}")["guild_id"]
            chans = bot("GET", f"/guilds/{gid}/channels") or []
            _FUTCH[0] = next((c["id"] for c in chans if "future" in (c.get("name") or "").lower() and c.get("type") == 0), "")
        except Exception:  # noqa: BLE001
            pass
    return _FUTCH[0] or None


_TROPHY = [None]


def report_send(text):
    if is_paper():
        return None
    """Reports (morning report, nightly wrap-up, bets by book) go to the 'trophy room' thread under #value-plays, so
    they don't get lost between alerts; the channel itself if the thread can't be found."""
    if DRY or not bot_on():
        return discord_send(text, buttons=False)
    if _TROPHY[0] is None:
        _TROPHY[0] = ""
        try:
            ch = channel_id()
            gid = bot("GET", f"/channels/{ch}")["guild_id"]
            ths = (bot("GET", f"/guilds/{gid}/threads/active") or {}).get("threads", [])
            ths += (bot("GET", f"/channels/{ch}/threads/archived/public") or {}).get("threads", [])
            _TROPHY[0] = next((t["id"] for t in ths if "trophy" in (t.get("name") or "").lower()), "")
        except Exception as e:  # noqa: BLE001
            log(f"trophy room lookup failed: {type(e).__name__}")
    if not _TROPHY[0]:
        return discord_send(text, buttons=False)
    try:
        return bot("POST", f"/channels/{_TROPHY[0]}/messages", json={"content": text[:1990]})["id"]
    except Exception as e:  # noqa: BLE001
        log(f"trophy room post failed ({type(e).__name__}) -- posting in the channel")
        return discord_send(text, buttons=False)


def bot_on():
    return bool(BOT) and POST and not DRY and bool(channel_id())


def bot(method, path, **kw):
    if is_paper() and method != "GET":   # silent: no posts, edits, reactions or deletes
        return {"id": f"paper-{abs(hash(path + str(kw.get('json'))[:200])) % 10**10}"}
    return _bot(method, path, **kw)


def _bot(method, path, **kw):
    r = requests.request(method, f"{DAPI}{path}", headers={"Authorization": f"Bot {BOT}"}, timeout=20, **kw)
    if r.status_code == 429:
        time.sleep(float(r.json().get("retry_after", 1)) + 0.2)
        r = requests.request(method, f"{DAPI}{path}", headers={"Authorization": f"Bot {BOT}"}, timeout=20, **kw)
    r.raise_for_status()
    return r.json() if r.content else None


def add_buttons(mid):
    """✅ / ❌ under a new alert, so marking a bet is one tap."""
    if not (mid and bot_on()) or mid in BOT_MSGS:   # bot messages have buttons instead
        return
    for e in (TAKE, PASS):
        try:
            bot("PUT", f"/channels/{channel_id()}/messages/{mid}/reactions/{requests.utils.quote(e)}/@me")
            time.sleep(0.3)
        except Exception as ex:  # noqa: BLE001
            log(f"reaction add failed: {type(ex).__name__}")
            return


def parse_reply(text):
    """What you actually bet, from a reply to an alert: '10 @ 46.5' ($10 at 46.5¢), '$25 -110', '$10', '12 at 52c'.
    -> (stake or None, American odds or None, contract price 0-1 or None)."""
    t = (text or "").lower().replace(",", "")
    odds = price = None
    m = re.search(r"(?<![\d.$])([+-]\d{3,5})(?![\d.])", t)
    if m:
        odds = int(m.group(1))
        t = t[:m.start()] + " " + t[m.end():]
    else:
        m = (re.search(r"(?:@|\bat\b)\s*(\d{1,2}(?:\.\d+)?)\s*(?:¢|c\b|cents?\b)?", t)
             or re.search(r"(\d{1,2}(?:\.\d+)?)\s*(?:¢|c\b|cents?\b)", t))
        if m:
            price = float(m.group(1)) / 100
            odds = american(price) if 0 < price < 1 else None
            t = t[:m.start()] + " " + t[m.end():]
    m = re.search(r"\$\s*(\d+(?:\.\d+)?)", t) or re.search(r"(?<![\d.])(\d+(?:\.\d+)?)", t)
    stake = float(m.group(1)) if m else None
    return stake, odds, price


BOOK_ALIASES = {"dk": "draftkings", "draft kings": "draftkings", "fd": "fanduel", "mgm": "betmgm", "caesars": "williamhill_us",
                "czr": "williamhill_us", "score": "espnbet", "thescore": "espnbet", "espn": "espnbet", "bally": "ballybet",
                "rivers": "betrivers", "betonline": "betonlineag", "bol": "betonlineag", "px": "prophetx", "prophet": "prophetx",
                "poly": "polymarket"}


BOOK_MENU = ["novig", "prophetx", "kalshi", "polymarket", "fanduel", "betmgm", "williamhill_us", "betrivers", "ballybet",
             "espnbet", "betonlineag", "draftkings"]   # exchanges first


def modal_values(comps):
    """custom_id -> submitted value, for old (action row) and new (label) modal components; a dropdown gives its pick."""
    out = {}
    for c in comps or []:
        inner = c.get("component") or ((c.get("components") or [None])[0]) or {}
        if inner.get("custom_id"):
            v = inner.get("values")
            out[inner["custom_id"]] = (v[0] if v else "") if isinstance(v, list) else (inner.get("value") or "")
    return out


def match_book(text):
    if (text or "").strip() in BOOK_NAMES:   # a dropdown pick is already a book key
        return text.strip()
    t = re.sub(r"[^a-z ]", "", (text or "").lower()).strip()
    if not t:
        return None
    if t in BOOK_ALIASES:
        return BOOK_ALIASES[t]
    for k, v in BOOK_NAMES.items():
        if t == k or t == re.sub(r"[^a-z ]", "", v.lower()).strip() or t.replace(" ", "") == re.sub(r"[^a-z]", "", v.lower()):
            return k
    hits = [k for k, v in BOOK_NAMES.items() if t.replace(" ", "") in re.sub(r"[^a-z]", "", v.lower())]
    return hits[0] if len(hits) == 1 else None


def taps_from_text(content, x):
    """Read the tap line the scanner wrote on an alert ('✅ You bet $10 at 45.5¢ (+120)', '❌ Missed -- line moved',
    '❌ Passed') back into record fields."""
    m = re.search(r"✅ \*\*You bet\*\* \$([\d.]+)(?: on [^@]*?)? at (?:([\d.]+)¢ \(([+-]\d+)\)|([+-]\d+) \()", content)
    if m:
        stake = float(m.group(1))
        odds = int(m.group(3) or m.group(4))
        pr = float(m.group(2)) / 100 if m.group(2) else None
        bk = re.search(r"✅ \*\*You bet\*\*[^\n]*? @ ([^\n(]+?)\s*$", content, re.M)
        tb = match_book(bk.group(1)) if bk else None
        return dict(taken=True, stake_taken=stake, taken_odds=odds, taken_price=pr, status_final=True, restored=True,
                    **({"taken_book": tb} if tb and tb != x.get("book") else {}))
    if "❌ **Missed -- line moved**" in content:
        return dict(taken=False, pass_reason="line moved", status_final=True, restored=True)
    if "💸 **No funds**" in content:
        return dict(taken=False, pass_reason="no funds", status_final=True, restored=True)
    if "❌ **Passed**" in content:
        return dict(taken=False, pass_reason="didn't want it", status_final=True, restored=True)
    return None


def read_reactions(seen, now):
    """Mark alerts taken (✅) or passed (❌) from the owner's reactions; a reply like '$20' sets the stake taken."""
    if not bot_on():
        return 0
    live = {}
    for x in seen.values():
        if x.get("alerted") and not x.get("superseded") and x.get("msg_id"):
            live[x["msg_id"]] = x
    if not live:
        return 0
    oldest = min(x.get("alerted_at") or "" for x in live.values())
    msgs, before = [], None
    for _ in range(5):
        try:
            page = bot("GET", f"/channels/{channel_id()}/messages", params=dict(limit=100, **({"before": before} if before else {})))
        except Exception as ex:  # noqa: BLE001
            log(f"reaction read failed: {type(ex).__name__}")
            return 0
        msgs += page or []
        if not page or len(page) < 100 or (page[-1].get("timestamp") or "") < oldest:
            break
        before = page[-1]["id"]
    changed = 0
    stakes = {}
    for m in sorted(msgs, key=lambda m: m.get("timestamp") or ""):   # replies: '10 @ 46.5', '$25 -110', '$10'
        ref = (m.get("message_reference") or {}).get("message_id")
        if ref in live and not (m.get("author") or {}).get("bot"):
            got = parse_reply(m.get("content"))
            if got[0] is not None or got[1] is not None:
                stakes[ref] = got           # the latest reply wins
    for m in msgs:
        x = live.get(m["id"])
        if not x:
            continue
        if m["id"] in BOT_MSGS or x.get("via") == "bot":
            # button alerts: the message itself shows what you tapped -- restore the record from it if it was lost
            if x.get("taken") is None:
                got = taps_from_text(m.get("content") or "", x)
                if got:
                    x.update(got)
                    fs_set(f"scan_plays/{x.get('_id') or play_id(x, x['event_id'])}", {k: v for k, v in x.items() if k != "_id"})
                    changed += 1
            continue
        if x.get("tapped_at"):
            continue   # never let reactions override a button tap
        mine = {r["emoji"].get("name"): r["count"] - (1 if r.get("me") else 0) for r in m.get("reactions") or []}
        taken = True if mine.get(TAKE, 0) > 0 else False if mine.get(PASS, 0) > 0 else None
        stake, odds_t, price_t = stakes.get(m["id"], (None, None, None))
        if (taken != x.get("taken") or (stake is not None and stake != x.get("stake_taken"))
                or (odds_t is not None and odds_t != x.get("taken_odds"))):
            x["taken"] = taken
            if stake is not None or odds_t is not None:
                x["taken"] = True if taken is None else taken   # a reply means you bet it
            if stake is not None:
                x["stake_taken"] = stake
            if odds_t is not None:
                x["taken_odds"], x["taken_price"] = odds_t, price_t
            fs_set(f"scan_plays/{x.get('_id') or play_id(x, x['event_id'])}", {k: v for k, v in x.items() if k != "_id"})
            changed += 1
    return changed


# ---- Bet it / Pass buttons: the bot listens on Discord's gateway while the scan runs ----
TAPS = queue.Queue()      # (message id, 'bet' | 'pass', stake, odds, contract price) for the main loop
MSG_DOC = {}              # message id -> its live play (refreshed by the main loop every cycle)


def parse_price(v):
    """'46.5' / '46.5c' / '.465' -> cents; '-110' / '+115' / '115' -> American. -> (American odds, price 0-1 or None)."""
    t = (v or "").strip().lower().replace("¢", "").replace("c", "").replace(" ", "")
    if re.fullmatch(r"[+-]\d{3,5}", t):
        return int(t), None
    x = float(t)
    if 0 < x < 1:
        return american(x), x
    if 1 <= x < 100:
        return american(x / 100), x / 100
    if abs(x) >= 100:
        return int(x), None
    raise ValueError(v)


def _line_str(x):
    """The alert's line as you'd read it on the bet: '+3.5' for your side of a spread, '144.5' for a total."""
    if x.get("line") is None:
        return ""
    if x["kind"] == "total":
        return f"{x['line']:g}"
    return f"{(x['line'] if x['side'] == 'a' else -x['line']):+g}"


def _default_price(x):
    if x.get("odds") is None:
        return ""
    if x["book"] in EXCHANGES:
        return _pct(x.get("price_prob") or prob(x["odds"]))
    return f"{x['odds']:+d}"


def _answer(it):
    reply = lambda body: requests.post(f"{DAPI}/interactions/{it['id']}/{it['token']}/callback", json=body, timeout=10)
    note = lambda msg: reply({"type": 4, "data": {"content": msg, "flags": 64}})   # only you see it
    try:
        if it["type"] == 3:   # button
            mid = it["message"]["id"]
            x = MSG_DOC.get(mid) or {"book": "", "odds": None, "kind": "", "stake_usd": ""}
            if it["data"]["custom_id"] == "pass":
                TAPS.put((mid, "pass", None, None, None))
                return note("Passed ❌")
            if it["data"]["custom_id"] == "nofunds":
                TAPS.put((mid, "nofunds", None, None, None))
                return note("Noted: no funds at that book 💸 (tracked separately)")
            if it["data"]["custom_id"] == "cashout":
                return reply({"type": 9, "data": {"custom_id": f"cashout:{mid}", "title": "Cash-out offer", "components": [
                    {"type": 1, "components": [{"type": 4, "custom_id": "offer", "style": 1, "required": True,
                                                "max_length": 10, "label": "What the book offers you ($)",
                                                "placeholder": "e.g. 42.50"}]}]}})
            if it["data"]["custom_id"] == "moved":
                x_ = MSG_DOC.get(mid) or {}
                comps = [{"type": 1, "components": [{"type": 4, "custom_id": "price", "style": 1, "required": False,
                                                     "max_length": 10, "label": "Best price now (optional)",
                                                     "placeholder": "-257 or 52.5"}]}]
                if x_.get("line") is not None:   # spreads / totals: the number may have moved instead of the price
                    comps.append({"type": 1, "components": [{"type": 4, "custom_id": "line", "style": 1, "required": False,
                                                             "max_length": 8, "label": "Line now (blank = same as alert)",
                                                             "placeholder": _line_str(x_)}]})
                return reply({"type": 9, "data": {"custom_id": f"moved:{mid}", "title": "Line moved", "components": comps}})
            stake = x.get("stake_taken") or x.get("stake_usd") or ""
            # Label components (Discord modal v2) allow a book dropdown; if Discord refuses, fall back to the text box below
            here = x.get("book") or ""
            r_ = reply({"type": 9, "data": {"custom_id": f"bet:{mid}", "title": "Log your bet", "components": [
                {"type": 18, "label": "Amount ($)", "component": {
                    "type": 4, "custom_id": "amount", "style": 1, "required": True, "max_length": 10,
                    "value": f"{stake:g}" if stake != "" else ""}},
                {"type": 18, "label": "Price you got", "description": "Cents for exchanges (46.5), odds for sportsbooks (-115)",
                 "component": {"type": 4, "custom_id": "price", "style": 1, "required": True, "max_length": 10,
                               "value": _default_price(x)}},
                {"type": 18, "label": "Book", "component": {
                    "type": 3, "custom_id": "book", "required": True, "min_values": 1, "max_values": 1,
                    "options": [{"label": BOOK_NAMES.get(b, b), "value": b, **({"default": True} if b == here else {})}
                                for b in BOOK_MENU]}}]}})
            if getattr(r_, "ok", True):
                return r_
            log(f"book dropdown refused ({getattr(r_, 'status_code', '?')}): falling back to a text box")
            return reply({"type": 9, "data": {"custom_id": f"bet:{mid}", "title": "Log your bet"[:45], "components": [
                {"type": 1, "components": [{"type": 4, "custom_id": "amount", "label": "Amount ($)", "style": 1,
                                            "value": f"{stake:g}" if stake != "" else "", "required": True, "max_length": 10}]},
                {"type": 1, "components": [{"type": 4, "custom_id": "price", "style": 1, "required": True, "max_length": 10,
                                            "label": ("Price in cents (e.g. 46.5)" if x["book"] in EXCHANGES
                                                      else "Odds (e.g. -115)"), "value": _default_price(x)}]},
                {"type": 1, "components": [{"type": 4, "custom_id": "book", "style": 1, "required": False, "max_length": 20,
                                            "label": "Book, if not the alert's (blank = same)",
                                            "placeholder": BOOK_NAMES.get(x["book"], x["book"])[:100] or "same"}]}]}})
        if it["type"] == 5 and it["data"]["custom_id"].startswith("cashout:"):
            return note(cashout_answer(it["data"]["custom_id"].split(":", 1)[1], modal_values(it["data"]["components"])))
        if it["type"] == 5 and it["data"]["custom_id"].startswith("moved:"):
            mid = it["data"]["custom_id"].split(":", 1)[1]
            vals = {c["components"][0]["custom_id"]: c["components"][0].get("value", "").strip()
                    for c in it["data"]["components"]}
            odds = pr = line_now = None
            try:
                if vals.get("price"):
                    odds, pr = parse_price(vals["price"])
                if vals.get("line"):
                    line_now = float(vals["line"].replace(" ", ""))
            except ValueError:
                return note("Couldn't read that -- price like -110 or 52.5, line like 145.5 or +3.5. Tap Line moved again "
                            "(blank boxes are fine).")
            TAPS.put((mid, "moved", line_now, odds, pr))   # (the stake slot carries the new line for 'moved')
            x = MSG_DOC.get(mid) or {"book": ""}
            bits = ([f"line now {line_now:g}"] if line_now is not None else []) + \
                   ([f"price now {price_str(odds, x['book'], pr)}"] if odds is not None else [])
            return note("Noted: missed, line moved" + (f" ({', '.join(bits)})" if bits else ""))
        if it["type"] == 5:   # form submitted
            mid = it["data"]["custom_id"].split(":", 1)[1]
            vals = modal_values(it["data"]["components"])
            try:
                stake = float(vals["amount"].replace("$", "").strip())
                odds, pr = parse_price(vals["price"])
            except (ValueError, KeyError):
                return note("Couldn't read that -- amount like 10, price like 46.5 (cents) or -110 (odds). Tap Bet it again.")
            x = MSG_DOC.get(mid) or {"book": "", "odds": odds}
            bk = None
            if (vals.get("book") or "").strip():
                bk = match_book(vals["book"])
                if not bk:
                    return note(f"Didn't recognize the book '{vals['book'].strip()}' -- try e.g. Kalshi, FanDuel, BetMGM. "
                                "Tap Bet it again.")
            bk = bk if bk and bk != x.get("book") else None
            TAPS.put((mid, "bet", stake, odds, pr, time.time(), bk))
            shown = bk or x["book"]
            return note(f"Logged ✅ ${stake:g} at {price_str(odds, shown, pr)}" + (f" @ {BOOK_NAMES.get(bk, bk)}" if bk else ""))
    except Exception as e:  # noqa: BLE001
        log(f"button answer failed: {type(e).__name__}")


def cashout_answer(mid, vals):
    """A futures cash-out offer vs what holding is worth at the board's latest fair line (owner, Dec 6)."""
    try:
        offer = float((vals.get("offer") or "").replace("$", "").replace(",", "").strip())
    except ValueError:
        return "Couldn't read that -- dollars like 42.50. Tap Cash-out offer again."
    x = MSG_DOC.get(mid) or {}
    try:
        x = (fs_get(f"scan_plays/{x['_id']}") or x) if x.get("_id") else x   # the board's latest numbers
    except Exception:  # noqa: BLE001
        pass
    hold, win, fair = x.get("hold_usd"), x.get("win_usd"), x.get("fair_now") or x.get("p_fair")
    if hold is None:
        return ("No hold value on this bet yet -- it shows up after the next daily futures board. "
                f"Rule of thumb: take a cash-out only above {fair:.1%} × what it pays." if fair else
                "No hold value on this bet yet -- it shows up after the next daily futures board.")
    d = offer - hold
    if d >= 0:
        return (f"✅ **Take it** -- ${offer:,.2f} is ${d:,.2f} more than holding is worth (${hold:,.2f} = "
                f"{fair:.1%} fair × ${win:,.2f}). The book's offer is ahead of the market.")
    return (f"❌ **Hold** -- ${offer:,.2f} is ${-d:,.2f} under what the bet is worth (${hold:,.2f} = {fair:.1%} fair × "
            f"${win:,.2f}). Cashing out gives the book that ${-d:,.2f}" +
            (" -- unless the swing is too big for your bankroll; then a Kalshi 'No' hedge is usually cheaper."
             if (win or 0) >= 0.10 * BANKROLL else "."))


GW = [None]            # the live gateway socket (for the bot's status line)
PRESENCE = ["Starting up"]


def set_presence(text):
    """The bot's Discord status: online + 'Watching <text>' while the scanner runs (offline = scanner down)."""
    PRESENCE[0] = text
    ws = GW[0]
    if not ws:
        return
    try:
        ws.send(json.dumps({"op": 3, "d": {"since": None, "status": "online", "afk": False,
                                           "activities": [{"name": text[:120], "type": 3}]}}))
    except Exception:  # noqa: BLE001
        pass


def heartbeat(mode, extra=None):
    """scan_state/heartbeat: when the scanner last finished a check (read by the watchdog)."""
    try:
        fs_set("scan_state/heartbeat", {"at": datetime.now(timezone.utc).isoformat(), "mode": mode, **(extra or {})})
    except Exception:  # noqa: BLE001
        pass


def gateway():
    """Discord gateway connection (thread): receives button taps and form submits. Reconnects on drops."""
    import websocket   # websocket-client
    while True:
        ws, alive = None, [True]
        try:
            ws = websocket.create_connection("wss://gateway.discord.gg/?v=10&encoding=json", timeout=60)
            hb = json.loads(ws.recv())["d"]["heartbeat_interval"] / 1000
            seq = [None]

            def beat():
                while alive[0]:
                    time.sleep(hb)
                    if alive[0]:
                        ws.send(json.dumps({"op": 1, "d": seq[0]}))
            threading.Thread(target=beat, daemon=True).start()
            ws.send(json.dumps({"op": 2, "d": {"token": BOT, "intents": 0,
                                               "properties": {"os": "linux", "browser": "scan", "device": "scan"}}}))
            ws.settimeout(hb * 2 + 5)
            while True:
                msg = json.loads(ws.recv())
                if msg.get("s") is not None:
                    seq[0] = msg["s"]
                if msg["op"] == 0 and msg.get("t") == "READY":
                    log("gateway: listening for Bet it / Pass taps")
                    GW[0] = ws
                    set_presence(PRESENCE[0])
                if msg["op"] == 0 and msg.get("t") == "INTERACTION_CREATE":
                    threading.Thread(target=_answer, args=(msg["d"],), daemon=True).start()
                elif msg["op"] == 1:
                    ws.send(json.dumps({"op": 1, "d": seq[0]}))
                elif msg["op"] in (7, 9):   # reconnect / invalid session
                    break
        except Exception as e:  # noqa: BLE001
            log(f"gateway: {type(e).__name__} -- reconnecting")
        finally:
            alive[0] = False
            GW[0] = None
            try:
                ws and ws.close()
            except Exception:  # noqa: BLE001
                pass
        time.sleep(5)


def apply_taps(seen):
    """Main loop: record button taps / forms on the play, and show it on the alert."""
    n, later = 0, []
    while True:
        try:
            item = TAPS.get_nowait()
        except queue.Empty:
            break
        mid, what, stake, odds, pr = item[:5]
        tapped = item[5] if len(item) > 5 else time.time()
        tbk = item[6] if len(item) > 6 else None
        x = MSG_DOC.get(mid)
        if not x:   # the scan doesn't know this alert yet (e.g. just restarted): keep the tap and retry for 30 min
            if time.time() - tapped < 1800:
                later.append((mid, what, stake, odds, pr, tapped, tbk))
            continue
        if what == "pass":
            x.update(taken=False, pass_reason="didn't want it")
            line = "❌ **Passed**"
        elif what == "nofunds":
            x.update(taken=False, pass_reason="no funds")
            nt = datetime.now(ET).replace(hour=7, minute=0, second=0, microsecond=0) + timedelta(days=1)
            NOFUNDS[x["book"]] = nt.astimezone(timezone.utc).isoformat()
            save_nofunds()
            line = (f"💸 **No funds** at {BOOK_NAMES.get(x['book'], x['book'])} -- its alerts are paused until 7 AM "
                    f"tomorrow (other books still alert; log a bet there to turn it back on)")
        elif what == "moved":
            line_now = stake   # for 'moved' the stake slot carries the line you saw (or None = same as the alert)
            x.update(taken=False, pass_reason="line moved", moved_odds=odds, moved_price=pr, moved_line_seen=line_now,
                     moved_at=datetime.now(timezone.utc).isoformat())
            bits = []
            if line_now is not None:
                bits.append(("Over " if x["side"] == "a" else "Under ") + f"{line_now:g}" if x["kind"] == "total" else f"{line_now:+g}")
            if odds is not None:
                bits.append(price_str(odds, x["book"], pr))
            line = "❌ **Missed -- line moved**" + (f" (now {' '.join(bits)})" if bits else "")
        else:
            x.update(taken=True, stake_taken=stake, taken_odds=odds, taken_price=pr, taken_book=tbk)
            if NOFUNDS.pop(tbk or x["book"], None):   # you bet there again: it has money -- alerts back on
                save_nofunds()
            line = f"✅ **You bet** ${stake:g} at {price_str(odds, tbk or x['book'], pr)}" + \
                (f" @ {BOOK_NAMES.get(tbk, tbk)}" if tbk else "")
            if x.get("kind") == "future":   # futures: every tap is another bet on the same pick, each kept
                bets = list(x.get("bets") or []) + [dict(stake=stake, odds=odds, price=pr, book=tbk or x["book"],
                                                         at=datetime.now(timezone.utc).isoformat())]
                x.update(bets=bets, stake_taken=round(sum(b["stake"] for b in bets), 2))
                if len(bets) > 1:
                    line += f" · {len(bets)} bets on this, ${x['stake_taken']:g} total"
        x.update(status_line=line, status_final=True, tapped_at=datetime.now(timezone.utc).isoformat())
        discord_send((x.get("msg_text") or alert_text(x, x)) + "\n" + line, edit_id=mid, ch=msg_channel(x))
        fs_set(f"scan_plays/{x.get('_id') or play_id(x, x['event_id'])}", {k: v for k, v in x.items() if k != "_id"})
        n += 1
    for it_ in later:
        TAPS.put(it_)
    return n


def open_exposure(seen, now):
    """Dollars in bets not yet settled. With reactions: ✅ bets plus alerts under an hour old with no answer yet.
    Without: every alert counts (the scanner can't know which ones you took)."""
    tot = 0.0
    for x in seen.values():
        if not x.get("alerted") or x.get("superseded") or x.get("result") or x.get("taken") is False:
            continue
        if datetime.fromisoformat(x["start"]) < now - timedelta(hours=4):
            continue
        if bot_on() and x.get("taken") is None:
            if (now - datetime.fromisoformat(x.get("alerted_at") or now.isoformat())).total_seconds() > 3600:
                continue
        tot += x.get("stake_taken") or x.get("stake_usd") or 0
    return tot


BOOK_NAMES = {"circasports": "Circa", "draftkings": "DraftKings", "novig": "Novig", "prophetx": "ProphetX", "kalshi": "Kalshi", "polymarket": "Polymarket",
              "fanduel": "FanDuel", "betrivers": "BetRivers", "ballybet": "Bally Bet", "betmgm": "BetMGM",
              "betonlineag": "BetOnline", "espnbet": "theScore Bet",
              "williamhill_us": "Caesars"}


def _pct(p):
    return f"{p * 100:.1f}".rstrip("0").rstrip(".")


def price_str(odds, book, p=None):
    """Exchanges: '46¢ (+117)'; sportsbooks: '+117 (46.1%)'. p = the exchange's own contract price if known."""
    p = prob(odds) if p is None else p
    return f"{_pct(p)}¢ ({odds:+d})" if book in EXCHANGES else f"{odds:+d} ({_pct(p)}%)"


def fast_edge(p):
    """Owner (Dec 12): alerts whose price usually vanishes fast get a 'bet now' tag. Dec 4-11 archive, alerted exchange
    prices still there 10 min later: all 78%, ProphetX EV 6%+ 53%, NBA 47%, moneylines 56%."""
    return p.get("book") in EXCHANGES and ((p["book"] == "prophetx" and p.get("ev", 0) >= 0.06)
                                           or p.get("sport") == "nba" or p.get("kind") == "h2h")


def alert_text(p, g, first=None):
    """first = the play doc that was originally posted, when this is an in-place update."""
    t = datetime.fromisoformat(g["start"]).astimezone(ET).strftime("%a %-I:%M %p")
    bk = BOOK_NAMES.get(p["book"], p["book"])
    good = ""
    if p.get("good_to") is not None:
        good = f" · good to {price_str(p['good_to'], p['book'])}"
    size = (f" · ${p['size_usd']:,} avail" if p.get("size_usd")
            else " · size unknown -- check depth" if p.get("book") in ("novig", "polymarket") else "")
    at_ = " vs " if SPORTS[p["sport"]].get("odds_prefix") else " @ "   # tennis has no home side
    small = " · 🔹 small edge" if p.get("ev", 1) < BAR else ""
    tier = ""
    if p.get("tier") == "solid":
        tier = "🟢 **Solid**\n"
    elif p.get("tier") == "test":
        tier = f"🧪 **Test -- ${TEST_STAKE_USD} max** · " + "; ".join(p.get("tier_why") or []) + "\n"
    if p.get("alt_pilot"):
        tier += (f"🧪 **Pilot** -- not Pinnacle's main number ({p.get('off_main') or 0:g} pts off; may be this book's "
                 f"main line), 1-week trial\n")
    if fast_edge(p):
        tier += "⚡ **Bet now** -- about half of prices like this are gone within 10 min\n"
    txt = (tier + f"🔎 **{SPORTS[p['sport']]['label']}** {g['away']}{at_}{g['home']} · {t} ET{small}\n"
           f"**{p['label']} · {price_str(p['odds'], p['book'], p.get('price_prob'))} @ {bk}**\n"
           f"Fair {_pct(p['p_fair'])}% ({p['fair_odds']:+d}) · EV {p['ev']:+.1%} · bet ${p['stake_usd']:g} to win ${p.get('to_win') or p['stake_usd'] * payout(p['odds'], p['book'], p['sport']):,.0f}"
           + (f" ({p['stake_why']})" if p.get("stake_why") else "") + f"{good}{size}")
    if p.get("tier"):
        rc = [f"Fair from {p['v0_sources']} source{'s' if p.get('v0_sources') != 1 else ''}"] if p.get("v0_sources") else []
        rc.append(f"Pinnacle {_pct(p['pin_p'])}%" if p.get("pin_p") is not None else "Pinnacle: none")
        rc.append(f"ours {_pct(p['p_fair'])}%")
        txt += "\n-# " + " · ".join(rc)
    if p.get("sport") == "nhl":
        try:
            gl = goalie_line(g)
            if gl:
                txt += f"\n{gl}"
        except Exception:  # noqa: BLE001
            pass
    if p["book"] not in EXCHANGES:   # sportsbook prices come from the last pull: say how old
        u = ((g.get("upd") or {}).get(p["kind"]) or {}).get(p["book"]) or g.get("at")
        try:
            ut = datetime.fromisoformat(str(u).replace("Z", "+00:00"))
            mins = int((datetime.now(timezone.utc) - ut).total_seconds() // 60)
            txt += f"\n-# {bk} price as of {ut.astimezone(ET).strftime('%-I:%M %p')}" + (f" ({mins} min ago)" if mins >= 2 else "")
        except (TypeError, ValueError):
            pass
    if first:
        was = price_str(first["odds"], first["book"], first.get("price_prob"))
        wbk = BOOK_NAMES.get(first["book"], first["book"])
        wl = "" if first["line"] == p["line"] else f" {first['label']}"
        at = datetime.now(ET).strftime("%-I:%M %p")
        txt = f"🔄 **Better number at {at}** -- first posted{wl} at {was} @ {wbk}\n" + txt
    return txt


def region(p):
    """Where a play wins, as (axis, direction, threshold): margin = home minus away, total = combined score.
    home ML: margin > 0; home spread h: margin > -h; away mirrors with '<'; over L: total > L; under: total < L."""
    if p["kind"] == "total":
        return ("total", ">" if p["side"] == "a" else "<", p["line"])
    if p["kind"] == "h2h" and (p["side"] == "d" or SPORTS.get(p.get("sport"), {}).get("three_way")):
        return None   # home / away / draw: three separate outcomes, each priced on its own
    t = 0.0 if p["kind"] == "h2h" else -p["line"]
    return ("margin", ">" if p["side"] == "a" else "<", t)


def _bounds(axis, lo, hi, g):
    """Words for the open interval lo < x < hi."""
    if axis == "total":
        return f"the total lands between {lo:g} and {hi:g}"
    if lo >= 0:
        return (f"{g['home']} wins by less than {hi:g}" if lo == 0
                else f"{g['home']} wins by more than {lo:g} but less than {hi:g}")
    if hi <= 0:
        return (f"{g['away']} wins by less than {-lo:g}" if hi == 0
                else f"{g['away']} wins by more than {-hi:g} but less than {-lo:g}")
    return f"{g['away']} wins by less than {-lo:g} or {g['home']} wins by less than {hi:g}"


def _odds_held(x):
    return x.get("taken_odds") or x.get("odds_alerted") or x["odds"]


def _book_held(x):
    """Where the bet actually is: the book you picked when logging it, else the alert's."""
    return x.get("taken_book") or x["book"]


def middle_math(over, under, axis, lo, hi):
    """(hit chance or None, break-even chance) for holding both sides. Break-even = the pair's combined implied
    chance minus 1 (what the vig costs when only one side wins). Hit chance: scores are whole numbers, each one
    strictly between the lines counted from the sport's normal spread/total SD centered on the middle."""
    d_o = 1 + payout(_odds_held(over), _book_held(over), over["sport"])
    d_u = 1 + payout(_odds_held(under), _book_held(under), under["sport"])
    be = max(0.0, 1 / d_o + 1 / d_u - 1)
    sd = (SPORTS.get(over["sport"], {}).get("sd") or {}).get("total" if axis == "total" else "spread")
    if not sd:
        return None, be
    mu = (lo + hi) / 2
    ks = [k for k in range(math.floor(lo) + 1, math.ceil(hi)) if not (axis == "margin" and k == 0)]
    return sum(N.pdf((k - mu) / sd) / sd for k in ks), be


def middle_words(text, mm, lock=None):
    hit, be = mm   # verdict only; the numbers stay out of the alert
    if be <= 0:
        how = (f" Bet **${lock[0]:,.0f}-${lock[1]:,.0f}** here and the pair can't lose either way; more than that and "
               f"you're risking a little if only the other side wins." if lock and lock[0] <= lock[1] else
               " Size both sides so either one winning covers the other.")
        return f"🔥 **Middle -- TAKE IT** (free at these prices). {text[0].upper() + text[1:]}.{how}"
    if hit is not None and hit >= be:
        return f"🎯 **Middle -- TAKE IT** (good middle). {text[0].upper() + text[1:]}."
    return f"🎯 **Middle -- TAKE IT** (good bet on its own; the middle is a bonus). {text[0].upper() + text[1:]}."


def relation(p, q, g):
    """p and q on opposite sides of the same game: ('middle' | 'arb' | 'conflict', text) or None if not opposed."""
    if region(p) is None or region(q) is None:
        return None
    ax1, d1, t1 = region(p)
    ax2, d2, t2 = region(q)
    if ax1 != ax2 or d1 == d2:
        return None
    over, under = (p, q) if d1 == ">" else (q, p)
    lo, hi = region(over)[2], region(under)[2]
    if lo < hi:
        return "middle", (f"both win if {_bounds(ax1, lo, hi, g)}", middle_math(over, under, ax1, lo, hi))
    if lo == hi:
        d_o = 1 + payout(_odds_held(over) if over.get("taken") else over["odds"],
                         _book_held(over) if over.get("taken") else over["book"], over["sport"])
        d_u = 1 + payout(_odds_held(under) if under.get("taken") else under["odds"],
                         _book_held(under) if under.get("taken") else under["book"], under["sport"])
        if 1 / d_o + 1 / d_u < 1:
            k = 100 / (1 / d_o + 1 / d_u)   # total return per $100 split across both
            return "arb", (f"bet ${k / d_o:,.0f} on {over['label']} and ${k / d_u:,.0f} on {under['label']} "
                           f"(per $100 total) and you get ${k:,.0f} back either way")
        return "conflict", "exact opposites"
    return "conflict", f"both lose if {_bounds(ax1, hi, lo, g)}"


def _note_for(kind, text, other, better):
    bk = BOOK_NAMES.get(other["book"], other["book"])
    ref = f"{other['label']} {price_str(other.get('odds_alerted') or other['odds'], other['book'], other.get('price_prob'))} @ {bk} (EV {other['ev']:+.1%})"
    if kind == "middle":
        return middle_words(f"with {ref}, {text[0]}", text[1])
    if kind == "arb":
        return f"💰 **Arb** with {ref}: {text}"
    return (f"⚠️ **Opposite side** of {ref}: {text}. "
            + ("This one is the better value -- if you haven't bet the other, take this one only."
               if better else "The other one is the better value -- take only one."))


LOCK_MIN = float(os.environ.get("LOCK_MIN", "2"))
OTHER_SIDE_MARGIN = 0.015     # the other side of a bet you hold is sent only if its EV beats that bet's by 1.5+ points
OTHER_SIDE_GAP_MIN_EV = 0.03  # ... and, when both can lose (a gap between the lines), it's at least 3% itself   # lock-in alerts only when the guaranteed profit is at least this


def lock_profit(o, p):
    """Guaranteed profit if you add p (matched payout) to the bet you hold on the other side, o."""
    held = o.get("stake_taken") or o.get("stake_usd") or 0
    d_o = 1 + payout(_odds_held(o), _book_held(o), o["sport"])
    d_p = 1 + payout(p["odds"], p["book"], p["sport"])
    if not held or d_p <= 1:
        return 0.0
    return held * d_o - held - held * d_o / d_p


def pair_stake(kind, text, o, p):
    """(stake, why) for a new play when you already hold the other side: the lock-in amount for an arb, and for a
    free middle the Kelly stake nudged into the no-loss range. None = keep the play's own stake."""
    held = o.get("stake_taken") or o.get("stake_usd") or 0
    if not held:
        return None
    d_o = 1 + payout(_odds_held(o), _book_held(o), o["sport"])
    d_p = 1 + payout(p["odds"], p["book"], p["sport"])
    if d_p <= 1:
        return None
    if kind == "arb":
        return round(held * d_o / d_p), "locks in a profit with your other bet"
    if kind == "middle" and text[1][1] <= 0:   # free middle
        lo, hi = held / (d_p - 1), held * (d_o - 1)
        if lo <= hi:
            return round(min(max(p["stake_usd"], lo), hi)), "the pair can't lose at this amount"
    if kind == "middle":   # owner's rule: always match -- same payout as the bet you hold, so the pair is about even
        x = round(held * d_o / d_p)
        a_only = held * (d_o - 1) - x          # your held bet wins, this one loses
        b_only = x * (d_p - 1) - held          # this one wins, the held one loses
        both = held * (d_o - 1) + x * (d_p - 1)
        sg = lambda v: f"{'+' if v >= 0 else '-'}${abs(v):,.2f}"
        return x, (f"matched payout -- {o['label']} only {sg(a_only)}, {p['label']} only {sg(b_only)}, "
                   f"both (middle) {sg(both)}")
    return None


def _middle_ints(p, o):
    """How many whole scores fall strictly inside the window where both bets win (margin or total)."""
    r1, r2 = region(p), region(o)
    if not r1 or not r2:
        return 99
    lo, hi = sorted((r1[2], r2[2]))
    return max(0, math.ceil(hi) - math.floor(lo) - 1)


def _taken_note(kind, text, o, p, g=None):
    """Note on a new play when the owner already bet the other side (o, marked ✅)."""
    hb = _book_held(o)
    bk = BOOK_NAMES.get(hb, hb)
    stake = o.get("stake_taken") or o.get("stake_usd") or 0
    ref = (f"${stake:,.2f}".replace(".00", "") + f" on {o['label']} "
           f"{price_str(_odds_held(o), hb, o.get('taken_price') or (o.get('price_prob') if not o.get('taken_odds') else None))} @ {bk}")
    if kind == "middle":
        d_o = 1 + payout(_odds_held(o), hb, o["sport"])
        d_p = 1 + payout(p["odds"], p["book"], p["sport"])
        # no loss when only one side wins: held side alone pays for this stake, and this side alone pays for the held one
        lock = (stake / (d_p - 1), stake * (d_o - 1)) if stake and d_p > 1 else None
        evs = f" (EV {o['ev']:+.1%} when alerted; this side {p['ev']:+.1%})" if o.get("ev") is not None else ""
        held_now = None
        if g is not None:
            try:
                held_now = _ev_now(o["sport"], g, o["kind"], o["side"], o["line"], hb, _odds_held(o))
            except Exception:  # noqa: BLE001
                held_now = None
        if _middle_ints(p, o) <= 1 and stake and d_p > 1:
            # a one-score window: the point is protecting the bet you hold, not the middle
            x = round(stake * d_o / d_p)
            a_only, b_only = stake * (d_o - 1) - x, x * (d_p - 1) - stake
            worst = min(a_only, b_only)
            hn = (f" -- worth **{held_now:+.1%}** now (was {o['ev']:+.1%} when alerted; the line moved against it)"
                  if held_now is not None and o.get("ev") is not None else
                  f" -- worth **{held_now:+.1%}** now" if held_now is not None else "")
            return (f"🛡️ **Protect your bet:** you have {ref}{hn}. Taking this side cuts your worst case from "
                    f"**-${stake:,.0f}** to about **{'-' if worst < 0 else '+'}${abs(worst):,.2f}**, and it's "
                    f"{p['ev']:+.1%} on its own. Small bonus: {text[0]}.")
        if held_now is not None:
            evs += f" (your bet is worth {held_now:+.1%} now)"
        return middle_words(f"you already bet {ref}{evs}; {text[0]}", text[1], lock)
    d_o = 1 + payout(_odds_held(o), hb, o["sport"])
    d_p = 1 + payout(p["odds"], p["book"], p["sport"])
    hedge = stake * d_o / d_p
    ref += f" (EV {o['ev']:+.1%} when alerted; this side {p['ev']:+.1%})" if o.get("ev") is not None else ""
    return (f"💰 **Lock it in:** you already bet {ref}. Bet ${hedge:,.0f} here and you get "
            f"${stake * d_o:,.2f} back either way ({'+' if stake * d_o - stake - hedge >= 0 else '-'}${abs(stake * d_o - stake - hedge):,.2f} locked).")


ALT_PILOT_FROM = datetime(2026, 12, 12, 5, 0, tzinfo=timezone.utc)   # owner (Dec 12): 1-week pilot
ALT_PILOT_TO = datetime(2026, 12, 14, 22, 50, tzinfo=timezone.utc)   # owner (Dec 14): paused early after a bad Bally alert (was 7 days); logged only
ALT_PILOT_MIN_P = 0.30


def alt_pilot(p, now):
    """Owner (Dec 12, "yes"): sportsbook alternate spreads / totals, logged as tests until now, are posted for one week.
    Dec 5-12 archive, found inside the 90-min window: sportsbook alts beat the close 75% (n=178, CLV +1.0%); at a
    30%+ chance 79% (+1.5%); exchange alts lost (-0.8%, 41%) and stay log-only. Same 3% bar, normal stakes; the
    usual window / stale-price / one-per-game-side rules still apply."""
    if not (ALT_PILOT_FROM <= now < ALT_PILOT_TO) or not p.get("test") or p.get("book") in EXCHANGES:
        return p
    if p.get("kind") not in ("spread", "total") or not p.get("off_main") or p.get("tt") or p.get("avar") \
            or p.get("nopin") or p.get("led_by") or p.get("below_test_floor") or p.get("overcap"):
        return p
    if not (BAR <= (p.get("ev") or 0) <= MAX_EV) or min(p.get("p_fair") or 0, p.get("price_prob") or 0) < ALT_PILOT_MIN_P:
        return p
    q = {k: v for k, v in p.items() if k not in ("test", "legacy", "tier", "tier_why")}
    q["alt_pilot"] = True
    return q


def record(found, seen, now):
    """Save new plays. A game/market/side is posted once; a better number later (same line 10+ cents better, or
    another line with 2%+ more EV) edits that same Discord message instead of posting again."""
    found = [(gid, g, alt_pilot(p, now), size) for gid, g, p, size in found]
    best = {}
    for gid, g, p, size in found:   # one play per game / market / side: the best EV across books and alt lines
        k = (p["sport"], gid, p["kind"], p["side"], bool(p.get("test")), str(p.get("led_by") or ""), bool(p.get("nopin")), bool(p.get("avar")),   # test plays never crowd out real ones,
             p["book"] in LOG_ONLY_BOOKS or book_paused(p["book"], now))     # nor do log-only / out-of-funds books
        if k not in best or p["ev"] > best[k][2]["ev"]:
            best[k] = (gid, g, p, size)
    backup = {}   # best play at a sportsbook (not Novig) per game/market/side, shown on Novig alerts
    for gid, g, p, size in found:
        if p["book"] in BACKUP_SKIP or p.get("test") or p.get("overcap"):
            continue
        k = (p["sport"], gid, p["kind"], p["side"])
        if k not in backup or p["ev"] > backup[k]["ev"]:
            backup[k] = p
    posted = 0
    for gid, g, p, size in sorted(best.values(), key=lambda b: -b[2]["ev"]):
        pid = play_id(p, gid)
        prev = seen.get(pid)
        fam = f"{p['sport']}_{gid}_{p['kind']}_{p['side']}"
        sib = sorted((x for x in seen.values() if x.get("alerted") and not x.get("superseded") and x.get("msg_id")
                      and f"{x['sport']}_{x['event_id']}_{x['kind']}_{x['side']}" == fam),
                     key=lambda x: x.get("alerted_at") or "")
        extra = {"size_usd": round(size)} if size else {}
        base = dict(**p, event_id=gid, home=g["home"], away=g["away"], start=g["start"], fair_at=g["at"], paper=is_paper(),
                    **({"okey": g["okey"]} if g.get("okey") else {}), **extra)
        try:
            base["fv"] = fair_variants(p["sport"], g, p["kind"], p["side"], p["line"], p["book"], now)
            base["bv"] = book_views(p["sport"], g, p["kind"], p["side"], p["line"])
            base["dv"] = devig_variants(p["sport"], g, p["kind"], p["side"], p["line"], p["book"])
            base["solo"] = solo_fairs(p["sport"], g, p["kind"], p["side"], p["line"], p["book"], now)
            bu = ((g.get("upd") or {}).get(p["kind"]) or {}).get(p["book"])
            if bu:   # how old this book's own price was in the feed when we found the play
                base["book_age_min"] = round((now - datetime.fromisoformat(bu.replace("Z", "+00:00"))).total_seconds() / 60, 1)
            if g.get("alt_at") and p.get("off_main"):
                base["alt_age_min"] = round((now - datetime.fromisoformat(g["alt_at"])).total_seconds() / 60, 1)
            pu = ((g.get("upd") or {}).get(p["kind"]) or {}).get(SHARP)
            if pu:   # how old Pinnacle's own price was when this play was found (stale-vs-stale test)
                base["pin_age_min"] = round((now - datetime.fromisoformat(pu.replace("Z", "+00:00"))).total_seconds() / 60, 1)
            if p["sport"] == "nhl":
                ge = goalies_for(g)
                if ge:   # for the review: CLV with confirmed vs unconfirmed starters
                    base["goalies"] = {k: ge.get(k) for k in ("home_goalie", "home_status", "away_goalie", "away_status")}
        except Exception:  # noqa: BLE001 -- the test never blocks an alert
            pass
        if p.get("test"):   # 1%-to-bar play in a sharp market: logged and graded, never posted
            if not prev:
                d_ = dict(base, found=now.isoformat(), alerted=False, shadow=True, test=True)
                fs_set(f"scan_plays/{pid}", d_)
                seen[pid] = d_
            continue
        hrs_out = (datetime.fromisoformat(g["start"]) - now).total_seconds() / 3600
        window = float(os.environ.get(f"SCAN_POST_WITHIN_{p['sport'].upper()}", post_window_h(now)))
        if hrs_out > window and not sib:   # too far out to trust yet: logged and graded (timing test)
            if not prev:
                d_ = dict(base, found=now.isoformat(), alerted=False, shadow=True, early=True)
                fs_set(f"scan_plays/{pid}", d_)
                seen[pid] = d_
            continue
        if (base.get("book_age_min") or 0) >= STALE_BOOK_MIN and p["book"] not in EXCHANGES and not sib:
            if not prev:   # stale price in the feed: likely already gone at the book -- logged, posted if a fresh pull keeps it
                d_ = dict(base, found=now.isoformat(), alerted=False, shadow=True, stale=True)
                fs_set(f"scan_plays/{pid}", d_)
                seen[pid] = d_
            continue
        try:
            if game_underway(p["sport"], g):
                continue      # ESPN says it has started: any price now is live -- never alert it
        except Exception:  # noqa: BLE001
            pass
        if not SPORTS[p["sport"]].get("alerts", True) or p["book"] in LOG_ONLY_BOOKS or book_paused(p["book"], now):   # log-only league / book: priced and graded, never posted
            if not prev:
                d_ = dict(base, found=now.isoformat(), alerted=False, shadow=True)
                fs_set(f"scan_plays/{pid}", d_)
                seen[pid] = d_
            continue
        # plays already posted in this game: other side (middle / arb / conflict) or the same team another way
        notes, edits, skip, rel_tags = [], [], False, []
        for o in [x for x in seen.values() if x.get("alerted") and not x.get("superseded") and x["event_id"] == gid
                  and x["sport"] == p["sport"] and x["kind"] in ("h2h", "spread", "total") and x.get("taken") is not False]:
            r1, r2 = region(p), region(o)
            if r1 is None or r2 is None:
                continue
            if o.get("taken"):   # you already bet o: only a middle or a lock is worth a message
                if r1[:2] == r2[:2] and (o["kind"], o["side"]) != (p["kind"], p["side"]):
                    skip = True          # same team another way: that's doubling up
                    break
                rel = relation(p, o, g)
                if rel and rel[0] == "arb" and lock_profit(o, p) < LOCK_MIN:
                    if p["ev"] < o["ev"] + OTHER_SIDE_MARGIN:
                        skip = True      # owner's rule: a lock-in worth under $2 isn't worth the fiddly second bet
                        break
                    # ...unless this side is now the better value: post it as its own bet at its own stake (no matching)
                    notes.append(f"↔️ **Other side of your bet** on {o['label']} -- this side is now the better value "
                                 f"(EV {p['ev']:+.1%} vs {o['ev']:+.1%} when you bet it). Treat it as its own bet at the "
                                 f"amount shown; no need to match amounts.")
                    rel_tags.append("better_other_side")
                    continue
                if rel and rel[0] == "middle" and _middle_ints(p, o) <= 1:
                    # one-score window = 'protect your bet': only worth it once the bet you hold has lost its value
                    try:
                        hn = _ev_now(o["sport"], g, o["kind"], o["side"], o["line"], _book_held(o), _odds_held(o))
                    except Exception:  # noqa: BLE001
                        hn = None
                    if hn is None or hn >= 0:
                        skip = True      # your bet still has value: nothing to protect
                        break
                if rel and rel[0] in ("middle", "arb"):
                    notes.append(_taken_note(rel[0], rel[1], o, p, g))
                    rel_tags.append(rel[0] + "_with_bet")
                    ps_ = pair_stake(rel[0], rel[1], o, p)
                    if ps_:   # the headline stake is the one that works with the bet you hold
                        pay_ = payout(p["odds"], p["book"], p["sport"])
                        for d_ in (base, extra):
                            d_.update(stake_usd=ps_[0], to_win=round(ps_[0] * pay_, 2), stake_why=ps_[1])
                elif (rel and rel[0] == "conflict" and p["ev"] >= o["ev"] + OTHER_SIDE_MARGIN
                      and p["ev"] >= OTHER_SIDE_GAP_MIN_EV):
                    # owner's rule: a better-value other side is still sent, as its own bet -- with the gap spelled out
                    notes.append(f"↔️ **Other side of your bet** on {o['label']} (EV {o['ev']:+.1%} when alerted; this side "
                                 f"{p['ev']:+.1%}): {rel[1]}. Each bet is +EV on its own, so this one is worth taking at the "
                                 f"amount shown.")
                    rel_tags.append("better_other_side")
                elif rel:
                    skip = True          # the other side of a bet you hold, with a both-lose gap: don't send
                    break
                continue
            if r1[:2] == r2[:2] and (o["kind"], o["side"]) != (p["kind"], p["side"]):
                # e.g. Nebraska ML and Nebraska -10.5: one bet on Nebraska, not two
                if p["ev"] <= o["ev"]:
                    skip = True
                    break
                rel_tags.append("same_side")
                notes.append(f"↪️ **Same side** as {o['label']} @ {BOOK_NAMES.get(o['book'], o['book'])} (EV {o['ev']:+.1%}) "
                             f"-- that's one bet on the same result; this is the better way. If you took that one, skip this.")
                edits.append((o, f"↪️ A better way to bet this side was posted: {p['label']} "
                                 f"{price_str(p['odds'], p['book'], p.get('price_prob'))} @ {BOOK_NAMES.get(p['book'], p['book'])} "
                                 f"(EV {p['ev']:+.1%}). Take only one."))
                continue
            rel = relation(p, o, g)
            if not rel:
                continue
            kind, text = rel
            if kind in ("middle", "arb"):
                continue   # owner (Dec 5): middles / arbs only with a bet you actually made -- each alert stands alone
            if kind == "conflict" and p["ev"] <= o["ev"]:
                skip = True   # the play already posted is the better value: don't post the weaker opposite
                break
            notes.append(_note_for(kind, text, o, better=True))
            rel_tags.append(kind)
            edits.append((o, _note_for(kind, text, {**p, **extra}, better=False) if kind == "conflict"
                          else _note_for(kind, text, {**p, **extra}, better=True)))
        if skip:
            if not prev:
                fs_set(f"scan_plays/{pid}", dict(base, found=now.isoformat(), alerted=False, conflict=True))
                seen[pid] = dict(base, found=now.isoformat(), alerted=False, conflict=True)
            continue
        bu = backup.get((p["sport"], gid, p["kind"], p["side"])) if p["book"] == "novig" else None
        if bu:
            notes.append(f"↪️ **Also at {BOOK_NAMES.get(bu['book'], bu['book'])}:** {bu['label']} "
                         f"{price_str(bu['odds'], bu['book'], bu.get('price_prob'))} (EV {bu['ev']:+.1%}) · bet ${bu['stake_usd']:g}")
        note = ("\n" + "\n".join(notes)) if notes else ""
        if EXPOSURE_CAP and not sib and p["ev"] < EXPOSURE_OVERRIDE_EV:
            exp = open_exposure(seen, now)
            if exp + p["stake_usd"] > EXPOSURE_CAP * BANKROLL:
                if not prev:
                    d_ = dict(base, found=now.isoformat(), alerted=False, skipped="exposure cap")
                    fs_set(f"scan_plays/{pid}", d_)
                    seen[pid] = d_
                continue
        fam_key = f"{p['sport']}_{gid}_{p['kind']}_{p['side']}"

        def tell_others():   # only once this play is really posted (or re-posted at a better number)
            for o, onote in edits:
                if not o.get("msg_id"):
                    continue
                first = seen.get(o.get("first_id")) if o.get("updated") else None
                o.setdefault("msg_base", o.get("msg_text") or alert_text(o, o, first=first))
                notes = dict(o.get("notes") or {})
                if notes.get(fam_key) == onote:
                    continue          # same note already there: no edit
                notes[fam_key] = onote    # one note per other play: a newer one replaces it
                o["notes"] = notes
                body = o["msg_base"] + "".join("\n" + n for n in notes.values())
                discord_send(body + status_suffix(o), edit_id=o["msg_id"])
                o["msg_text"] = body
                fs_set(f"scan_plays/{o.get('_id') or play_id(o, o['event_id'])}", {k: v for k, v in o.items() if k != "_id"})
        if not sib:
            tell_others()
            text = alert_text({**p, **extra}, g) + note
            lk = play_link(gid, p)
            mid = discord_send(text, link=lk)
            add_buttons(mid)
            doc = dict(base, found=prev["found"] if prev else now.isoformat(), alerted=bool(mid), odds_alerted=p["odds"],
                       alerted_at=now.isoformat(), msg_id=mid, first_id=pid, msg_text=text, msg_base=text,
                       via="bot" if mid in BOT_MSGS else "webhook", **({"rel": sorted(set(rel_tags))} if rel_tags else {}),
                       **({"link": list(lk)} if lk else {}))
            if is_paper() and mid:   # paper: logged as an alert that would have posted. Not marked as your bet --
                # Dec 7 Juice Reel check: auto-'taken' paper plays were counted in your record (32 on Dec 5)
                doc.update(paper_taken=True)
            fs_set(f"scan_plays/{pid}", doc)
            seen[pid] = doc
            if mid:
                MSG_DOC[mid] = doc   # buttons work on it right away, not after the cycle ends
            posted += 1
            continue
        last = sib[-1]
        if last.get("taken"):   # already bet: a better number later is just noise
            if not prev:
                d_ = dict(base, found=now.isoformat(), alerted=False, skipped="already bet")
                fs_set(f"scan_plays/{pid}", d_)
                seen[pid] = d_
            continue
        same_line = last["line"] == p["line"]
        better = (same_line and payout(p["odds"], "x", p["sport"]) * 100
                  >= payout(last.get("odds_alerted") or last["odds"], "x", p["sport"]) * 100 + REPOST_CENTS) \
            or (not same_line and p["ev"] >= last["ev"] + 0.02)
        if not better:
            if not prev:
                fs_set(f"scan_plays/{pid}", dict(base, found=now.isoformat(), alerted=False))
                seen[pid] = dict(base, found=now.isoformat(), alerted=False)
            continue
        tell_others()
        first = seen.get(last.get("first_id")) or last
        text = alert_text({**p, **extra}, g, first=first) + note
        mid = discord_send(text, edit_id=last.get("msg_id"))
        if mid is None and last.get("msg_id"):
            mid = last["msg_id"]
        # the older doc stays for the record but is graded as superseded; the bettor took one of them
        fs_set(f"scan_plays/{last['_id'] if last.get('_id') else play_id(last, last['event_id'])}",
               {**{k: v for k, v in last.items() if k != "_id"}, "superseded": True})
        last["superseded"] = True
        doc = dict(base, found=prev["found"] if prev else now.isoformat(), alerted=True, odds_alerted=p["odds"],
                   alerted_at=now.isoformat(), msg_id=mid, first_id=last.get("first_id") or pid, updated=True,
                   msg_text=text, msg_base=text, taken=last.get("taken"), stake_taken=last.get("stake_taken"),
                   via=last.get("via"), **({"rel": sorted(set(rel_tags))} if rel_tags else {}))
        fs_set(f"scan_plays/{pid}", doc)
        seen[pid] = doc
        if mid:
            MSG_DOC[mid] = doc
        posted += 1
    return posted


# ---------------- live status on posted alerts ----------------
FREE_FEED = {"novig", "kalshi", "polymarket", "prophetx"}


def status_suffix(x):
    return ("\n" + x["status_line"]) if x.get("status_line") else ""


def _ev_now(sport, g, kind, side, line, book, odds, pin_only=False):
    views = (g.get("views") or {}).get(kind)
    if pin_only:   # odds still priced at the alert's book; fair from Pinnacle alone
        pw = fair_side(sport, kind, views, line, side, only=SHARP) if views else None
        return None if pw is None else pw * (1 + payout(odds, book, sport)) - 1
    pw = fair_side(sport, kind, views, line, side, without=book) if views else None
    if pw is None:
        return None
    return pw * (1 + payout(odds, book, sport)) - 1


EST_MOVE = 7.0   # status checks only: how far (points) a sharp line may be moved to estimate a number it no longer prices


def _ev_est(sport, g, kind, side, line, book, odds):
    """Estimated EV at a number the sharp books have moved off: their current lines shifted to it with the
    score-distribution model. Rougher than an exact read (key numbers), so it's only shown, never alerted on."""
    views = (g.get("views") or {}).get(kind)
    pw = fair_side(sport, kind, views, line, side, without=book, mm=EST_MOVE) if views else None
    return None if pw is None else (pw * (1 + payout(odds, book, sport)) - 1, pw)


def best_elsewhere(sport, g, x, free, now):
    """When an alert's own book moves, the best price on the same side that still clears the bar at any other book
    you use (exchanges as of this check; sportsbooks as of their last pull), any line. -> (play, when) or None."""
    best = None
    srcs = [(k, v[0], v[1], "now") for k, v in free.items()]
    at = BOOK_Q_AT.get(sport)
    srcs += [(k, o, None, at.astimezone(ET).strftime("%-I:%M %p") if at else "") for k, o in BOOK_Q.get(sport, {}).items()]
    for (gid, kind, side, line, book), odds, pp, when in srcs:
        if (gid != x["event_id"] or kind != x["kind"] or side != x["side"] or book == x["book"]
                or book not in BET_BOOKS or book in LOG_ONLY_BOOKS or book_paused(book, now)):
            continue
        p = evaluate(sport, g, kind, side, line, book, odds, now, pp)
        if p and (best is None or p["ev"] > best[0]["ev"]):
            best = (dict(p, price_prob=pp), when)
    return best


BACKUP_SKIP = {"novig"} | LOG_ONLY_BOOKS   # backups come from any other book you use
MISSES = {}        # alert message id -> price checks in a row that couldn't find its price
MISS_CHECKS = 3


def live_status(sport, games, quotes_, seen, now, full):
    """Re-check every posted alert's own price (same book / line / side) and keep a status line on its message:
    🟢 still good · 🟡 price there, edge under the bar · 🔴 gone · ⏱️ game started. Records when each alert died."""
    free = {}
    for x in quotes_:
        k = (x["gid"], x["kind"], x["side"], x["line"], x["book"])
        if k not in free or payout(x["odds"], x["book"], sport) > payout(free[k][0], x["book"], sport):
            free[k] = (x["odds"], x.get("prob"))
    edits = 0
    feed_books = {k[4] for k in free}   # exchanges that answered this cycle (a feed that returned nothing proves nothing)
    feed_gk = {(k[0], k[1], k[4]) for k in free}   # (game, market, exchange) the feed actually listed this cycle
    for x in list(seen.values()):
        if (x.get("sport") != sport or not x.get("alerted") or x.get("superseded") or not x.get("msg_id")
                or x.get("status_final") or x.get("taken") is not None):   # bet or passed: leave it alone
            continue
        g = games.get(x["event_id"])
        if not g:
            continue
        key = (x["event_id"], x["kind"], x["side"], x["line"], x["book"])
        started = datetime.fromisoformat(x["start"]) <= now
        if x["book"] in FREE_FEED:
            if x["kind"] != "h2h" and not full and not started:
                continue            # spreads / totals are re-read every 3rd cycle
            cur = free.get(key)
            odds, pp = (cur if cur else (None, None))
            at, src = now, "live"
        else:
            odds, pp = BOOK_Q.get(sport, {}).get(key), None
            at, src = BOOK_Q_AT.get(sport), "pull"
            if odds is None and key in ALT_Q.get(sport, {}):   # an alternate line: priced by the alternate pull
                odds, at = ALT_Q[sport][key], ALT_Q_AT.get((sport, x["event_id"]), at)
        if at is None:
            continue
        hhmm = at.astimezone(ET).strftime("%-I:%M %p")
        bk = BOOK_NAMES.get(x["book"], x["book"])
        if started:
            state, line_ = "started", f"⏱️ **Game started** -- {'last seen ' + price_str(odds, x['book'], pp) if odds is not None else 'off the board'} @ {bk}"
        elif odds is None:
            # one missing read is often an API hiccup: only call it gone after MISS_CHECKS reads in a row miss it
            if x["book"] in FREE_FEED and (x["book"] not in feed_books
                                           or (x["event_id"], x["kind"], x["book"]) not in feed_gk):
                continue   # the feed listed nothing for this game/market this time: a feed gap, not the line coming down
            MISSES[x["msg_id"]] = MISSES.get(x["msg_id"], 0) + 1
            need = MISS_CHECKS if x["book"] in FREE_FEED else 2   # sportsbooks are only re-pulled every ~15 min
            if MISSES[x["msg_id"]] < need:
                continue
            state, line_ = "gone", f"🔴 **Gone** as of {hhmm} -- no longer offered at {bk} (missing from {need} checks in a row)"
        else:
            MISSES.pop(x["msg_id"], None)
            ev = _ev_now(sport, g, x["kind"], x["side"], x["line"], x["book"], odds)
            ok = evaluate(sport, g, x["kind"], x["side"], x["line"], x["book"], odds, now, pp)
            ps = price_str(odds, x["book"], pp)
            when = f"as of {hhmm}" if src == "live" else f"at the last {bk} check ({hhmm})"
            if ok:
                state, line_ = "good", f"🟢 **Still good** {when} · {ps} @ {bk} (EV {ok['ev']:+.1%})"
            elif ev is not None and ev > 0:
                bar_ = x.get("bar") or SPORT_BAR.get(sport, 0.02)
                evp = _ev_now(sport, g, x["kind"], x["side"], x["line"], x["book"], odds, pin_only=True)
                if ev >= bar_ and evp is not None and evp < bar_:   # the consensus still likes it; Pinnacle moved
                    state, line_ = "down", (f"🟡 **Value down** {when} -- still {ps} @ {bk}, but Pinnacle moved: "
                                            f"by Pinnacle alone the edge is now {evp:+.1%} (bar {bar_:.0%}). Your call.")
                else:
                    state, line_ = "down", (f"🟡 **Value down** {when} -- still {ps} @ {bk}, but the fair line moved: "
                                            f"edge now {ev:+.1%} (bar {bar_:.0%}). Your call.")
            elif ev is None:   # price still there, sharp books moved off this number: estimate it from their new line
                est = _ev_est(sport, g, x["kind"], x["side"], x["line"], x["book"], odds)
                bar_ = x.get("bar") or SPORT_BAR.get(sport, 0.02)
                if est is None:
                    state, line_ = "unpriced", (f"⚪ **Can't re-check** {when} -- still {ps} @ {bk}, but the sharp books "
                                                f"moved too far from this number to estimate it. Skip unless already bet.")
                else:
                    ev_e, pw_e = est
                    verdict = ("likely still good" if ev_e >= bar_ else "edge probably under the bar" if ev_e > 0
                               else "probably no value now")
                    state = "est_good" if ev_e >= bar_ else "est_down" if ev_e > 0 else "est_gone"
                    line_ = (f"⚪ **Estimated** {when} -- still {ps} @ {bk}; the sharp books moved off this number, so "
                             f"fair is estimated from their new line: ~{american(pw_e):+d}, value **~{ev_e:+.1%}** "
                             f"({verdict}). Rougher than a direct read.")
            else:
                state, line_ = "gone", f"🔴 **Gone** {when} -- no value left: now {ps} @ {bk}, value now {ev:+.1%}"
        alt_key = None
        if state not in ("good", "started"):   # dead / weaker at this book: is the same bet still good elsewhere?
            alt = best_elsewhere(sport, g, x, free, now)
            if alt:
                ap, aw = alt
                alt_key = f"{ap['book']}|{ap['line']}|{ap['odds']}"
                abk = BOOK_NAMES.get(ap["book"], ap["book"])
                line_ += (f"\n↪️ **Still good at {abk}:** {label(g, ap['kind'], ap['side'], ap['line'])} "
                          f"{price_str(ap['odds'], ap['book'], ap.get('price_prob'))} (EV {ap['ev']:+.1%}"
                          + (f", as of {aw}" if aw and aw != "now" else "") + ")")
        # Only what changes a decision is shown: 'Gone' when the price dies (removed if it comes back) and
        # 'Game started'. A still-good alert is left alone -- no edits every few minutes.
        prev_state = x.get("status") or "good"
        if state == prev_state and alt_key == x.get("alt_key"):
            continue
        x["alt_key"] = alt_key
        body = x.get("msg_text") or alert_text(x, x)
        if state == "good":
            line_ = ""
        x.update(status=state, status_line=line_, status_at=now.isoformat())
        if state in ("gone", "down") and not x.get("gone_at"):
            x["gone_at"] = now.isoformat()
        if state == "started":
            x["status_final"] = True
        discord_send(body + status_suffix(x), edit_id=x["msg_id"])
        edits += 1
        fs_set(f"scan_plays/{x.get('_id') or play_id(x, x['event_id'])}", {k: v for k, v in x.items() if k != "_id"})
    return edits


# ---------------- news: ESPN injury reports (free) ----------------
INJURY_FEED = {"nba": "basketball/nba", "nfl": "football/nfl", "nhl": "hockey/nhl"}
NEWS_PULL_GAP_MIN = 10     # news can pull sooner than the usual 15-minute gap


# ---------------- NHL starting goalies (free: DailyFaceoff + RotoWire, as in the NHL model) ----------------
GOALIES = {"at": 0, "data": []}   # [{home_team, away_team, home_goalie, away_goalie, home_status, away_status}]


def _g_status(raw):
    r = (raw or "").lower()
    return "confirmed" if "confirm" in r else "likely" if any(k in r for k in ("likely", "expected", "probable", "projected")) else "unconfirmed"


def goalie_report():
    """Starting goalies for today's NHL games, re-read at most every 4 minutes. DailyFaceoff first, RotoWire fills in."""
    if time.time() - GOALIES["at"] < 240:
        return GOALIES["data"]
    day = datetime.now(ET).strftime("%Y-%m-%d")
    out = []
    try:
        r = requests.get(f"https://www.dailyfaceoff.com/starting-goalies/{day}", timeout=20,
                         headers={"User-Agent": "Mozilla/5.0"})
        m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', r.text, re.S)
        for g in json.loads(m.group(1))["props"]["pageProps"]["data"]:
            out.append({f"{sd}_{k}": v for sd in ("home", "away") for k, v in (
                ("team", g.get(f"{sd}TeamName") or ""), ("goalie", g.get(f"{sd}GoalieName")),
                ("status", _g_status(g.get(f"{sd}NewsStrengthName"))))})
    except Exception:  # noqa: BLE001
        pass
    if not out:
        try:
            for g in requests.get("https://www.rotowire.com/hockey/tables/projected-goalies.php", params={"date": day},
                                  timeout=20, headers={"User-Agent": "Mozilla/5.0"}).json():
                out.append(dict(home_team=g.get("hometeamname") or g.get("hometeam") or "",
                                away_team=g.get("visitteamname") or g.get("visitteam") or "",
                                home_goalie=g.get("homePlayer"), away_goalie=g.get("visitPlayer"),
                                home_status=_g_status(g.get("homeStatus")), away_status=_g_status(g.get("visitStatus"))))
        except Exception:  # noqa: BLE001
            pass
    if out:
        GOALIES.update(at=time.time(), data=out)
    else:
        GOALIES["at"] = time.time() - 120   # both down: try again in 2 minutes
    return GOALIES["data"]


def goalies_for(g):
    """This game's goalie entry, matched on team names, or None."""
    for e in goalie_report():
        if (name_hits(e["home_team"], g["home"]) or name_hits(g["home"], e["home_team"])) and \
                (name_hits(e["away_team"], g["away"]) or name_hits(g["away"], e["away_team"])):
            return e
    return None


def goalie_line(g):
    e = goalies_for(g)
    if not e:
        return None
    mark = {"confirmed": " ✅", "likely": " (likely)", "unconfirmed": " (unconfirmed)"}
    return (f"🥅 {e.get('away_goalie') or '?'}{mark.get(e.get('away_status'), '')} vs "
            f"{e.get('home_goalie') or '?'}{mark.get(e.get('home_status'), '')}")


def goalie_changes(prev, upcoming):
    """Games in `upcoming` whose starters or confirmations changed since `prev` -> (new snapshot, [game ids])."""
    snap, changed = {}, []
    for gid, g in upcoming.items():
        e = goalies_for(g)
        if not e:
            continue
        k = (e.get("home_goalie"), e.get("home_status"), e.get("away_goalie"), e.get("away_status"))
        snap[gid] = k
        if prev is not None and gid in prev and prev[gid] != k:
            changed.append(gid)
    return snap, changed


def injury_snapshot(sport):
    """{team display name: {(player id, status), ...}} or None if the feed is down / not covered. Status changes only:
    ESPN re-stamps entries whenever a note is edited, which would be noise."""
    path = INJURY_FEED.get(sport)
    if not path:
        return None
    try:
        d = _get(f"https://site.api.espn.com/apis/site/v2/sports/{path}/injuries") or {}
    except Exception:  # noqa: BLE001
        return None
    return {t.get("displayName", ""): {(i.get("id"), i.get("status")) for i in t.get("injuries", [])}
            for t in d.get("injuries", [])}


def injury_news(prev, cur, upcoming):
    """Teams playing in the next 12 hours whose injury report changed since the last check."""
    if prev is None or cur is None:
        return []
    teams = []
    for team, entries in cur.items():
        if entries != prev.get(team, set()) and any(name_hits(team, g["home"]) or name_hits(team, g["away"])
                                                    or name_hits(g["home"], team) or name_hits(g["away"], team)
                                                    for g in upcoming.values()):
            teams.append(team)
    return teams


def parlay_pick(sport, book, boost, min_legs, min_dec, max_legs=4, count=1):
    """One whole-sport pull (~3 credits): every main line at `book` priced against the consensus fair line, then the
    best parlay (min_legs..max_legs legs, different games, total odds >= min_dec) with the parlay profit boost."""
    from itertools import combinations
    key = os.environ.get("ODDS_API_KEY")
    now = datetime.now(timezone.utc)
    st = credits_state(now)
    params = dict(apiKey=key, bookmakers=",".join(BOOKS), markets="h2h,spreads,totals", oddsFormat="american",
                  commenceTimeFrom=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                  commenceTimeTo=(now + timedelta(hours=14)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    sports_ = sport if isinstance(sport, list) else [sport]
    evs = []
    for sp_ in sports_:
        r = requests.get(f"{ODDS}/{SPORTS[sp_]['odds']}/odds", params=params, timeout=60)
        note_used(r)
        r.raise_for_status()
        charge(st, now, int(r.headers.get("x-requests-last") or 0))
        evs += [dict(e, _sp=sp_) for e in r.json()]
    legs = []
    for ev in evs:
        sport = ev["_sp"]
        home, away = ev["home_team"], ev["away_team"]
        t0 = datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00"))
        for kind, rows in quotes(ev).items():
            views = fair_views(sport, kind, [x for x in rows if x["book"] != book])
            for row in [x for x in rows if x["book"] == book]:
                for side in ("a", "b"):
                    p = fair_side(sport, kind, views, row["line"], side)
                    if p is None:
                        continue
                    d = 1 / prob(row[side])
                    if kind == "h2h":
                        name = f"{home if side == 'a' else away} ML"
                    elif kind == "spread":
                        name = f"{home if side == 'a' else away} {(row['line'] if side == 'a' else -row['line']):+g}"
                    else:
                        name = f"{'Over' if side == 'a' else 'Under'} {row['line']:g}"
                    legs.append(dict(name=name, game=f"{away} @ {home}", t0=t0, odds=int(row[side]), p=p, d=d, r=p * d))
    log(f"[{','.join(sports_)}] parlay pick: {len(legs)} {book} prices checked")
    legs.sort(key=lambda x: -x["r"])
    def am(dd):
        return f"+{round((dd - 1) * 100)}" if dd >= 2 else f"{round(-100 / (dd - 1))}"

    nb = BOOK_NAMES.get(book, book)
    out = [f"# 🔗 {nb} {round(boost * 100)}% {'/'.join(SPORTS[x]['label'] for x in sports_)} parlay boost -- "
           + ("best parlay" if count == 1 else f"{count} best parlays (no game in two of them)"),
           f"-# Every {nb} line priced against the sharp books' fair line; legs from different games, the "
           f"combination with the most EV after the boost. Pulled {now.astimezone(ET).strftime('%-I:%M %p ET')}."]
    used_games = set()
    for k in range(count):
        pool, seen = [], set(used_games)
        for x in legs:   # best leg per game
            if x["game"] not in seen:
                seen.add(x["game"])
                pool.append(x)
            if len(pool) >= 14:
                break
        best = None
        for n in range(min_legs, max_legs + 1):
            for combo in combinations(pool, n):
                dd = math.prod(x["d"] for x in combo)
                if dd < min_dec:
                    continue
                ev_ = math.prod(x["p"] for x in combo) * (1 + (dd - 1) * (1 + boost)) - 1
                if best is None or ev_ > best[0]:
                    best = (ev_, combo, dd)
        if not best:
            out += ["", "-# Not enough games left for another parlay."]
            break
        ev_, combo, dd = best
        used_games |= {x["game"] for x in combo}
        out += ["", f"### Parlay {k + 1}" if count > 1 else "### Parlay"]
        for x in sorted(combo, key=lambda x: x["t0"]):
            out.append(f"• **{x['name']}** · {x['game']} ({x['t0'].astimezone(ET).strftime('%-I:%M %p')}) — {nb} "
                       f"{x['odds']:+d} · fair {american(x['p']):+d}")
        out.append(f"Parlay **{am(dd)}** → boosted **{am(1 + (dd - 1) * (1 + boost))}** · **{ev_ * 100:+.0f}% EV**"
                   + (" ✅" if ev_ > 0 else " -- ❌ not worth it, skip"))
    msg = ""
    for ln in out:
        if len(msg) + len(ln) > 1900:
            report_send(msg)
            msg = ""
        msg += ("\n" if msg else "") + ln
    report_send(msg)
    return
    report_send("\n".join(out))


def boost_pick(sport, book, boost, min_odds, parlay_boost=None):
    """Fresh pull of every game line + alternate at `book` (and the sharp books for the fair line), each price ranked
    by EV with a profit boost. Posted to the trophy room; the log prints counts only."""
    key = os.environ.get("ODDS_API_KEY")
    okey = SPORTS[sport]["odds"]
    now = datetime.now(timezone.utc)
    st = credits_state(now)
    evs = requests.get(f"{ODDS}/{okey}/events", params=dict(apiKey=key), timeout=30).json()
    cands, used = [], 0
    for e in evs:
        t0 = datetime.fromisoformat(e["commence_time"].replace("Z", "+00:00"))
        if not (now < t0 < now + timedelta(hours=14)):
            continue
        r = requests.get(f"{ODDS}/{okey}/events/{e['id']}/odds", timeout=30, params=dict(
            apiKey=key, bookmakers=",".join(BOOKS), oddsFormat="american",
            markets="h2h,spreads,totals,alternate_spreads,alternate_totals"))
        note_used(r)
        if r.status_code != 200:
            continue
        c = int(r.headers.get("x-requests-last") or 0)
        used += c
        charge(st, now, c)
        ev = r.json()
        home, away = ev["home_team"], ev["away_team"]
        main, alts = quotes(ev), alt_rows(ev)
        for kind in ("h2h", "spread", "total"):
            for alt, rows in ((False, main.get(kind) or []), (True, alts.get(kind) or [])):
                others = [x for x in rows if x["book"] != book]
                views = fair_views(sport, kind, others)
                for row in [x for x in rows if x["book"] == book]:
                    for side in ("a", "b"):
                        o = float(row[side])
                        if o < min_odds:
                            continue
                        p = fair_side(sport, kind, views, row["line"], side)
                        src = "consensus"
                        if p is None:
                            p = fair_side(sport, kind, views, row["line"], side, only=SHARP)
                            src = "Pinnacle"
                        if p is None:
                            continue
                        d = 1 / prob(o)
                        bd = 1 + (d - 1) * (1 + boost)
                        if kind == "h2h":
                            name = f"{home if side == 'a' else away} ML"
                        elif kind == "spread":
                            name = f"{home if side == 'a' else away} {(row['line'] if side == 'a' else -row['line']):+g}"
                        else:
                            name = f"{'Over' if side == 'a' else 'Under'} {row['line']:g}"
                        cands.append(dict(name=name, game=f"{away} @ {home}", t0=t0, odds=int(o), boosted=bd, p=p, d=d,
                                          ev=p * bd - 1, alt=alt, src=src))
    log(f"[{sport}] boost pick: {len(cands)} {book} prices checked, {used} credits")
    if not cands:
        report_send(f"### ⚡ {BOOK_NAMES.get(book, book)} {round(boost * 100)}% boost -- no games left to check")
        return
    cands.sort(key=lambda x: -x["ev"])

    def am(dd):
        return f"+{round((dd - 1) * 100)}" if dd >= 2 else f"{round(-100 / (dd - 1))}"

    nb = BOOK_NAMES.get(book, book)
    out = [f"# ⚡ {nb} {round(boost * 100)}% profit boost -- best bets",
           f"-# Every {nb} line and alternate (odds {min_odds:+.0f} or longer) priced against the sharp books' fair "
           f"line, with the boost applied. Pulled {now.astimezone(ET).strftime('%-I:%M %p ET')} -- check the price "
           f"in the app still matches.", ""]
    b0 = cands[0]
    out += ["### 🏆 Pick",
            f"**{b0['name']}**{' (alternate line)' if b0['alt'] else ''} ({b0['game']}, {b0['t0'].astimezone(ET).strftime('%-I:%M %p')})",
            f"{nb} **{b0['odds']:+d}** → boosted **{am(b0['boosted'])}** · fair {american(b0['p']):+d} · "
            f"**{b0['ev'] * 100:+.0f}% EV** (~+${b0['ev'] * 10:.2f} on $10)", "", "### Next best"]
    seen = {b0["name"] + b0["game"]}
    for x in cands[1:]:
        if len(out) > 14 or x["name"] + x["game"] in seen:
            continue
        seen.add(x["name"] + x["game"])
        out.append(f"• {x['name']}{' (alt)' if x['alt'] else ''} · {x['game']} — {x['odds']:+d} → {am(x['boosted'])} · "
                   f"fair {american(x['p']):+d} · **{x['ev'] * 100:+.0f}%**")
    mains = [x for x in cands if not x["alt"]]
    if mains and mains[0] is not b0:
        m = mains[0]
        out += ["", f"-# Best main line (if you'd rather skip alternates): {m['name']} · {m['game']} {m['odds']:+d} → "
                    f"{am(m['boosted'])} · {m['ev'] * 100:+.0f}%"]
    if parlay_boost:   # best 2-leg parlay (different games) with the parlay boost token
        pool = sorted(cands, key=lambda x: -(x["p"] * x["d"]))[:40]
        best = None
        for i, x in enumerate(pool):
            for y in pool[i + 1:]:
                if x["game"] == y["game"]:
                    continue
                dd = x["d"] * y["d"]
                ev_ = x["p"] * y["p"] * (1 + (dd - 1) * (1 + parlay_boost)) - 1
                if best is None or ev_ > best[0]:
                    best = (ev_, x, y, dd)
        if best:
            ev_, x, y, dd = best
            out += ["", f"### 🔗 {round(parlay_boost * 100)}% parlay boost -- best 2-leg parlay"]
            for z in (x, y):
                out.append(f"• {z['name']}{' (alt)' if z['alt'] else ''} · {z['game']} — {z['odds']:+d} · fair "
                           f"{american(z['p']):+d}")
            out.append(f"Parlay **{am(dd)}** → boosted **{am(1 + (dd - 1) * (1 + parlay_boost))}** · "
                       f"**{ev_ * 100:+.0f}% EV**" + ("" if ev_ > 0 else " -- not worth it, skip the parlay token"))
        else:
            out += ["", "-# Parlay boost: needs games from two different matchups -- none left"]
    msg = ""
    for ln in out:
        if len(msg) + len(ln) > 1900:
            report_send(msg)
            msg = ""
        msg += ("\n" if msg else "") + ln
    report_send(msg)


def promo_board(sport):
    """Posts (to the trophy room) each upcoming game's main lines with the fair odds, and the worst price worth taking
    with a 30 / 50 / 100% profit boost, ranked by how much a boost is worth at that side. Uses the fair views the
    watch loop already saved -- no Odds API credits. Prints counts only (public repo)."""
    games, pulled = load_fair(sport)
    now = datetime.now(timezone.utc)
    rows, out = [], [f"# 🦃 Boost builder -- {SPORTS[sport]['label']}",
                     "-# fair = no-vig price from the sharp books. **Take it at** = the worst price that's still +EV "
                     "with a 10% / 25% / 50% boost. Any price at or better than it is a good use of the boost."]

    def dec_need(p, b):
        return 1 + (1 / p - 1) / (1 + b)

    def am(d):
        return f"+{round((d - 1) * 100)}" if d >= 2 else f"{round(-100 / (d - 1))}"

    for gid, g in sorted(games.items(), key=lambda kv: kv[1]["start"]):
        st_ = datetime.fromisoformat(g["start"])
        if not (now < st_ < now + timedelta(hours=14)):
            continue
        v = g.get("views") or {}
        sides = []
        if v.get("h2h"):
            pa = fair_side(sport, "h2h", v["h2h"], None, "a")
            if pa:
                sides += [(f"{g['home']} ML", pa), (f"{g['away']} ML", 1 - pa)]
        for kind in ("spread", "total"):
            vs = v.get(kind) or []
            ls = [l0 for bk, w, l0, q in vs if bk == SHARP] or sorted(l0 for bk, w, l0, q in vs)[len(vs) // 2:len(vs) // 2 + 1]
            if not ls:
                continue
            line = ls[0]
            pa = fair_side(sport, kind, vs, line, "a")
            if pa is None:
                continue
            if kind == "spread":
                sides += [(f"{g['home']} {line:+g}", pa), (f"{g['away']} {-line:+g}", 1 - pa)]
            else:
                sides += [(f"Over {line:g}", pa), (f"Under {line:g}", 1 - pa)]
        if not sides:
            continue
        out += ["", f"### {g['away']} @ {g['home']} · {st_.astimezone(ET).strftime('%-I:%M %p')} ET"]
        for name, p in sides:
            need = " / ".join(am(dec_need(p, b)) for b in (0.1, 0.25, 0.5))
            out.append(f"• {name} — fair **{american(p):+d}** · take it at **{need}**")
            rows.append((0.5 * (1 - p), name, p, g))
    if not rows:
        log(f"[{sport}] promo: no upcoming games with fair lines")
        return
    rows.sort(key=lambda r: -r[0])
    out += ["", "### 💡 Where a boost is worth the most",
            "-# A profit boost is worth more on longer odds (more profit to boost). Value shown is per $10 at the fair "
            "price with a 50% boost -- a typical book price is a bit worse than fair."]
    for val, name, p, g in rows[:5]:
        out.append(f"• {name} ({g['away']} @ {g['home']}) — fair {american(p):+d} · ~**+${val * 10:.2f}** per $10")
    out += ["", "-# Bet resets / no-sweat: use them on a longshot (+300 or longer) -- the refund is only worth something "
                "if you lose. Skip parlay boosts unless 100%: the parlay margin eats the boost.",
            "-# Fair lines saved " + (datetime.fromisoformat(pulled).astimezone(ET).strftime("%-I:%M %p ET") if pulled else "?")]
    msg = ""
    for ln in out:   # Discord caps a message at 2000 characters: split between lines
        if len(msg) + len(ln) > 1900:
            report_send(msg)
            msg = ""
        msg += ("\n" if msg else "") + ln
    report_send(msg)
    log(f"[{sport}] promo board posted: {len(rows)} sides")


# ---------------- watch loop ----------------
def fair_doc(sport):
    """scan_state/fair_<sport>, with games decoded (stored as one JSON string: Firestore indexes every field of a
    map, and a full college football slate went over its index-entry limit)."""
    d = fs_get(f"scan_state/fair_{sport}") or {}
    if d.get("games_json"):
        try:
            d["games"] = json.loads(d["games_json"])
        except ValueError:
            d["games"] = {}
    return d


FAIR_CACHE = {}   # sport -> {"games", "pulled"}: saved in the memory file too


def load_fair(sport):
    try:
        d = fair_doc(sport)
    except Exception as e:  # noqa: BLE001 -- database read limit: last saved lines from memory (or a fresh pull)
        d = (STATE_EXTRA.get("fair") or {}).get(sport) or {}
        log(f"[{sport}] fair lines: database unreadable ({type(e).__name__}), {len(d.get('games') or {})} game(s) from memory")
    FAIR_CACHE[sport] = {"games": d.get("games") or {}, "pulled": d.get("pulled")}
    return d.get("games") or {}, d.get("pulled")


def _clean(v):
    """NaN / infinity -> None (Firestore rejects them), recursively."""
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    return v


def save_fair(sport, games, pulled, mids):
    """Saves a sport's fair lines. A failed save is logged, never fatal: the loop keeps its lines in memory."""
    slim = {k: {kk: vv for kk, vv in g.items() if kk not in ("raw", "exviews")} for k, g in games.items()}
    FAIR_CACHE[sport] = {"games": slim, "pulled": pulled}
    doc = dict(games_json=json.dumps(_clean(slim), default=str, separators=(",", ":")), pulled=pulled,
               mids=json.dumps(_clean(mids), default=str))
    try:
        fs_set(f"scan_state/fair_{sport}", doc)
    except requests.HTTPError as e:
        size = len(json.dumps(doc, default=str))
        msg = re.sub(r"https?://\S+", "", (e.response.text or ""))[:160].replace("\n", " ")
        log(f"[{sport}] fair-line save failed ({e.response.status_code}, ~{size // 1024} KB): {msg}")
        if size > 900_000:   # over Firestore's 1 MB document limit: keep only games starting in the next 12 hours
            now_ = datetime.now(timezone.utc)
            small = {k: g for k, g in games.items()
                     if now_ - timedelta(hours=3) < datetime.fromisoformat(g["start"]) < now_ + timedelta(hours=12)}
            try:
                fs_set(f"scan_state/fair_{sport}", dict(games_json=json.dumps(_clean(small), default=str), pulled=pulled))
                log(f"[{sport}] saved the next-12-hours slice instead ({len(small)} of {len(games)} games)")
            except requests.HTTPError:
                pass


def close_lines(sport, games, plays, now, alt_pulled=()):
    """Closing line for every logged play in a game about to start: consensus and Pinnacle at the play's line. Re-taken
    from every newer pre-game pull until the start, so the last pre-game price is the close (pulls never include started
    games, so no live odds get in)."""
    n = 0
    for p in plays:
        if p.get("sport") != sport:
            continue
        g = games.get(p["event_id"])
        if not g or (datetime.fromisoformat(g["start"]) - now).total_seconds() > CLOSE_WINDOW_MIN * 60:
            continue
        if datetime.fromisoformat(g["start"]) <= now:
            continue
        alt_ = p["event_id"] in alt_pulled and p.get("kind") in ("spread", "total") and bool(p.get("off_main"))
        if not alt_ and p.get("p_close") is not None and p.get("close_pull") and g.get("at") and g["at"] <= p["close_pull"]:
            continue          # already closed from this pull (or a newer one)
        views = (g.get("views") or {}).get(p["kind"])
        if not views:
            continue
        pc = fair_side(sport, p["kind"], views, p["line"], p["side"])
        pp = fair_side(sport, p["kind"], views, p["line"], p["side"], only=SHARP)
        if pc is None:
            continue
        doc = {k: v for k, v in p.items() if k != "_id"}
        at_ = now.isoformat() if alt_ else g.get("at")   # an alternates pull just priced this number: that's the close
        doc.update(p_close=round(pc, 4), p_close_pin=round(pp, 4) if pp is not None else None, close_at=now.isoformat(),
                   close_pull=at_,
                   close_min_before=round((datetime.fromisoformat(g["start"]) - datetime.fromisoformat(at_)).total_seconds() / 60, 1))
        if alt_:
            doc["close_alt"] = True   # closed from an alternates pull inside the closing window
        try:   # every way of building the close, to test which one actually predicts results
            cv = fair_variants(sport, g, p["kind"], p["side"], p["line"], None, now)
            cv["exonly"] = _fair_w(sport, p["kind"], views, p["line"], p["side"], None,
                                   lambda bk, w: 1.0 if bk in EXCHANGES else 0.0)
            cv["booksonly"] = _fair_w(sport, p["kind"], views, p["line"], p["side"], None,
                                      lambda bk, w: 0.0 if bk in EXCHANGES or bk == SHARP else 1.0)
            doc["cv"] = {k: round(v, 4) for k, v in cv.items() if isinstance(v, (int, float))}
            doc["cv_solo"] = solo_fairs(sport, g, p["kind"], p["side"], p["line"], None, now)   # each book's own close
        except Exception:  # noqa: BLE001 -- the test never blocks the close
            pass
        fs_set(f"scan_plays/{p.get('_id') or play_id(p, p['event_id'])}", doc)
        p.update(doc)
        n += 1
    return n


def bot_check():
    """One line in the log saying whether ✅/❌ tracking works (and why not)."""
    if not BOT:
        return log("bot: no DISCORD_BOT_TOKEN -- alerts post without ✅/❌ buttons")
    if not channel_id():
        return log("bot: couldn't find the alert channel from the webhook")
    try:
        bot("GET", f"/channels/{channel_id()}/messages", params=dict(limit=1))
        log("bot: connected -- can read the alert channel; ✅/❌ tracking on")
    except requests.HTTPError as e:
        code = e.response.status_code
        why = {401: "the token is wrong (reset it and update the secret)",
               403: "it can't see the channel (add the bot to #value-plays with View Channel + Read Message History)",
               404: "the channel wasn't found"}.get(code, f"HTTP {code}")
        log(f"bot: not working -- {why}")
    except Exception as e:  # noqa: BLE001
        log(f"bot: check failed ({type(e).__name__})")


def refresh_msg_doc(seen, now):
    """Swapped in whole, so the gateway thread never sees a half-built map."""
    global MSG_DOC
    MSG_DOC = {x["msg_id"]: x for x in list(seen.values())
               if x.get("alerted") and not x.get("superseded") and x.get("msg_id")
               and datetime.fromisoformat(x["start"]) > now - timedelta(hours=6)}


WATCHDOG_STALE_MIN = 20


NOVIG_LED_MIN_EV = 0.02


MOVE_FOLLOW_MIN = 10   # did the other venues follow within this many minutes?
MOVES_SAVE_MAX = 2000  # saved moves per day per run (database write budget)
MOVE_GAP_MIN = 10      # one logged move per venue / market / line per this many minutes


def pin_fast(sport, S, now, st):
    """Testing day only: a Pinnacle-only pull (3 credits) about every 2 minutes for games starting within the hour, so
    Pinnacle's moves are timed to ~2 minutes instead of our 10-15 minute full pulls. Every pull is archived (kind
    'pinfast'); a no-vig move of PINFAST_MOVE+ on any line is archived (kind 'pinmove') and returns its game, which
    triggers the same quick sportsbook re-price an exchange move does. Its prices are not used in the fair line."""
    key = os.environ.get("ODDS_API_KEY")
    if not key or not test_day(now) or sport not in PINFAST_SPORTS or now.astimezone(ET).hour < PINFAST_FROM_H:
        return set()
    soon = [g for g in S["games"].values()
            if now + timedelta(minutes=START_BUFFER_MIN) < datetime.fromisoformat(g["start"]) <= now + timedelta(minutes=PINFAST_WITHIN_MIN)]
    last = S.get("pinfast_at")
    if not soon or (last and (now - datetime.fromisoformat(last)).total_seconds() < PINFAST_GAP_S):
        return set()
    mk = SPORTS[sport].get("markets", "h2h,spreads,totals")
    if not test_ok(st, now, "pinfast", len(mk.split(","))):
        return set()
    S["pinfast_at"] = now.isoformat()
    params = dict(apiKey=key, bookmakers=SHARP, markets=mk, oddsFormat="american",
                  commenceTimeFrom=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                  commenceTimeTo=(now + timedelta(minutes=PINFAST_WITHIN_MIN + 5)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    evs, cost = [], 0
    for ok in odds_keys(sport, key):
        r = requests.get(f"{ODDS}/{ok}/odds", params=params, timeout=30)
        note_used(r)
        if r.status_code != 200:
            continue
        cost += int(r.headers.get("x-requests-last") or 0)
        evs += r.json()
    if cost:
        test_charge(st, now, "pinfast", cost)
    archive(sport, "pinfast", evs, now)
    prev = S.setdefault("pinfast_prev", {})
    moved, out = set(), []
    for ev in evs:
        for kind, rows in quotes(ev).items():
            for row in rows:
                if row["book"] != SHARP:
                    continue
                pa = devig(prob(row["a"]), prob(row["b"]))
                k = (ev["id"], kind, row["line"])
                if k in prev and abs(pa - prev[k][0]) >= PINFAST_MOVE:
                    moved.add(ev["id"])
                    S.setdefault("moved_kinds", {}).setdefault(ev["id"], set()).add(kind)
                    out.append(dict(gid=ev["id"], kind=kind, line=row["line"], frm=round(prev[k][0], 4), to=round(pa, 4),
                                    t0=prev[k][1], t=now.isoformat(), start=ev["commence_time"]))
                prev[k] = (pa, now.isoformat())
    if out:
        archive(sport, "pinmove", out, now)
    log(f"[{sport}] Pinnacle fast pull (test): {len(evs)} games, {cost} credits, {len(out)} move(s)"
        f" (test today {((st.get('tests') or {}).get(now.astimezone(ET).strftime('%Y-%m-%d')) or {}).get('pinfast', 0)}/{TEST_CAPS['pinfast']})")
    return moved


KEEP_FLAGS = ("steam", "pin_move", "after_move", "news_min", "tt", "test")


def refresh_found(sport, S, found, now):
    """Owner (Dec 8): an alert posted, then said 'value down' a second later -- it was priced before this cycle's
    alternates pull and checked after it. Every find is re-priced on the game's current prices just before posting;
    one that no longer clears is dropped (it's found again next minute if it comes back)."""
    out = []
    for gid, g_, p_, sz in found:
        if p_.get("vled") or p_.get("avar") or str(p_.get("kind", "")).startswith("tt_"):
            out.append((gid, g_, p_, sz))
            continue
        g2 = S["games"].get(gid) or g_
        try:
            p2 = evaluate(sport, g2, p_["kind"], p_["side"], p_["line"], p_["book"], p_["odds"], now,
                          p_.get("price_prob") if p_["book"] in EXCHANGES else None, allow_test=True)
        except Exception:  # noqa: BLE001 -- never lose a find to the re-check itself
            out.append((gid, g_, p_, sz))
            continue
        if p2 is None:
            continue
        if p_.get("test"):
            p2["test"] = True
        for k in KEEP_FLAGS:
            if k in p_ and k not in p2:
                p2[k] = p_[k]
        out.append((gid, g2, p2, sz))
    return out


def venue_moves(sport, S, q, now):
    """Every exchange's two-sided mid per market / line, minute to minute. A move of STEAM_MOVE+ is logged with what
    every other venue and the fair line showed at that moment; 10 minutes later, which venues followed; at the close,
    whether the closing line went the same way. Returns the games that moved."""
    by = {}
    for x in q:
        if x["side"] in ("a", "b") and x["book"] in EXCHANGES:
            by.setdefault((x["book"], x["gid"], x["kind"], x["line"]), {})[x["side"]] = x["prob"]
    mids = {k: v["a"] / (v["a"] + v["b"]) for k, v in by.items() if "a" in v and "b" in v and 0.8 < v["a"] + v["b"] < 1.25}
    prev = S.setdefault("vmid", {})
    last = S.setdefault("vmove_at", {})
    pend = S.setdefault("moves", [])
    moved = set()
    for k, m in mids.items():
        if k in prev and abs(m - prev[k]) >= STEAM_MOVE:
            venue, gid, kind, line = k
            moved.add(gid)
            S.setdefault("moved_kinds", {}).setdefault(gid, set()).add(kind)
            S.setdefault("vled", {}).setdefault((gid, kind, line), {})[venue] = m
            t0 = last.get(k)
            if t0 and (now - datetime.fromisoformat(t0)).total_seconds() < MOVE_GAP_MIN * 60:
                continue
            last[k] = now.isoformat()
            g = S["games"].get(gid) or {}
            views = (g.get("views") or {}).get(kind) or []
            pend.append(dict(sport=sport, venue=venue, gid=gid, kind=kind, line=line, frm=round(prev[k], 4), to=round(m, 4),
                             t=now.isoformat(), start=g.get("start"), home=g.get("home"), away=g.get("away"),
                             cons=_r4(fair_side(sport, kind, views, line, "a", without=venue)) if views else None,
                             pin=_r4(fair_side(sport, kind, views, line, "a", only=SHARP)) if views else None,
                             snap={o[0]: round(v, 4) for o, v in mids.items() if o[1:] == k[1:] and o[0] != venue}))
    prev.update(mids)
    for ev in pend:   # 10 minutes on: which other venues moved the same way (0.5%+)?
        if "fol" not in ev and "snap" in ev and (now - datetime.fromisoformat(ev["t"])).total_seconds() >= MOVE_FOLLOW_MIN * 60:
            d = 1 if ev["to"] > ev["frm"] else -1
            ev["fol"] = {o: int((mids.get((o, ev["gid"], ev["kind"], ev["line"]), v) - v) * d >= 0.005)
                         for o, v in ev["snap"].items()}
    return moved


def _r4(x):
    return round(x, 4) if x is not None else None


def book_moves(sport, S, old_games, now):
    """At each paid pull: every sportsbook / Pinnacle price that moved 1.5%+ since the previous pull, with whether
    each exchange had already moved the same way in that window (who was first, at pull resolution)."""
    snap_prev = S.get("vmid_pull") or {}
    pend = S.setdefault("moves", [])
    for gid, g in S["games"].items():
        og = (old_games or {}).get(gid)
        if not og:
            continue
        for kind, vs in (g.get("views") or {}).items():
            old = {(v[0], v[2]): v[3] for v in ((og.get("views") or {}).get(kind) or []) if not isinstance(v[3], list)}
            for v in vs:
                bk, line, q_ = v[0], v[2], v[3]
                if bk in EXCHANGES or isinstance(q_, list) or (bk, line) not in old:
                    continue
                if abs(q_ - old[(bk, line)]) < STEAM_MOVE:
                    continue
                d = 1 if q_ > old[(bk, line)] else -1
                exb = {}
                for (o, g2, k2, l2), m in (S.get("vmid") or {}).items():
                    if g2 == gid and k2 == kind and l2 == line and (o, g2, k2, l2) in snap_prev:
                        exb[o] = int((m - snap_prev[(o, g2, k2, l2)]) * d >= 0.005)
                pend.append(dict(sport=sport, venue=bk, gid=gid, kind=kind, line=line, frm=round(old[(bk, line)], 4),
                                 to=round(q_, 4), t=now.isoformat(), start=g.get("start"), home=g.get("home"), away=g.get("away"),
                                 ex_before=exb, book_move=True))
    S["vmid_pull"] = dict(S.get("vmid") or {})


def resolve_moves(sport, S, now):
    """Games inside the closing window: each logged move gets the closing line at its number (consensus and equal
    weights) and is saved to scan_moves. Moves on games that started unresolved are dropped."""
    keep = []
    for ev in S.get("moves", []):
        if ev["sport"] != sport:
            keep.append(ev)
            continue
        st_ = ev.get("start")
        if not st_:
            continue
        mins = (datetime.fromisoformat(st_) - now).total_seconds() / 60
        if mins < 0:
            continue
        if mins > CLOSE_WINDOW_MIN:
            keep.append(ev)
            continue
        g = S["games"].get(ev["gid"]) or {}
        views = (g.get("views") or {}).get(ev["kind"]) or []
        if not views:
            continue
        ev["close"] = _r4(fair_side(sport, ev["kind"], views, ev["line"], "a"))
        ev["close_eq"] = _r4(_fair_w(sport, ev["kind"], views, ev["line"], "a", None, lambda bk, w: 1.0))
        # the yardstick for 'did this venue's move predict the close': every OTHER book and exchange, all 1x
        ev["close_neutral"] = _r4(_fair_w(sport, ev["kind"], views, ev["line"], "a", ev["venue"], lambda bk, w: 1.0))
        ev["close_at"] = now.isoformat()
        day = now.astimezone(ET).strftime("%Y-%m-%d")
        cnt = S.setdefault("moves_saved", {})
        if cnt.get(day, 0) >= MOVES_SAVE_MAX:   # database write budget
            continue
        cnt[day] = cnt.get(day, 0) + 1
        try:
            doc_ = {k: v for k, v in ev.items() if k != "snap"} | {"others": sorted(ev.get("snap", {}))}
            fs_set(f"scan_moves/{ev['sport']}_{ev['gid']}_{ev['kind']}_{ev['line']}_{ev['venue']}_{ev['t'][:16]}".replace(":", "-"), doc_)
            archive(sport, "moves", [doc_], now)
        except Exception:  # noqa: BLE001
            pass
    S["moves"] = keep


def venue_led(sport, S, steam, now):
    """After an exchange moves, every sportsbook price on that game vs that exchange's new two-sided mid (each venue
    that moved, separately). Logged as test plays only -- the test of 'is that venue ahead of the books'."""
    out = []
    led = S.get("vled") or {}   # (gid, kind, line) -> [(venue, new mid)]
    for (gid, kind, side, line, book), odds in (BOOK_Q.get(sport) or {}).items():
        if gid not in steam or book in EXCHANGES or side not in ("a", "b"):
            continue
        g = S["games"].get(gid)
        for venue, m in led.get((gid, kind, line), {}).items():
            p_ = _led_play(sport, g, gid, kind, side, line, book, odds, venue, m, now)
            if p_:
                out.append(p_)
    if out:
        log(f"[{sport}] venue-led: {len(out)} sportsbook price(s) behind an exchange move")
    S["vled"] = {}
    return out


def _led_play(sport, g, gid, kind, side, line, book, odds, venue, m, now):
    if True:
        if not g or m is None:
            return None
        hrs = (datetime.fromisoformat(g["start"]) - now).total_seconds() / 3600
        if hrs * 60 < START_BUFFER_MIN:
            return None
        pa = m if side == "a" else 1 - m
        pay = payout(odds, book, sport)
        ev = pa * (pay + 1) - 1
        if not NOVIG_LED_MIN_EV <= ev <= MAX_EV:
            return None
        views = (g.get("views") or {}).get(kind) or []
        pp = fair_side(sport, kind, views, line, side, only=SHARP) if views else None
        stake = min(ev / pay * KELLY, MAX_STAKE)
        return (gid, g, dict(sport=sport, kind=kind, side=side, line=line, book=book, odds=int(odds),
                                 label=label(g, kind, side, line), p_fair=round(pa, 4), fair_odds=american(pa),
                                 ev=round(ev, 4), ev_pin=round(pp * (pay + 1) - 1, 4) if pp is not None else None,
                                 stake_pct=round(stake, 4), stake_usd=bet_size(stake * BANKROLL),
                                 to_win=round(bet_size(stake * BANKROLL) * pay, 2), good_to=american(pa / (1 + NOVIG_LED_MIN_EV)),
                                 bar=NOVIG_LED_MIN_EV, price_prob=round(prob(odds), 4), off_main=0.0,
                                 test=True, vled=True, led_by=venue, steam=True), None)


def watchdog():
    """Checks the scanner's heartbeat. During active hours (7 AM weekends / 9 AM weekdays to midnight ET) a heartbeat
    older than 20 minutes = down: one 🚨 post in #value-plays, exit 3 so the workflow starts it again. When the
    heartbeat is fresh again: one ✅ post. Two database reads a run."""
    now = datetime.now(timezone.utc)
    et = now.astimezone(ET)
    start_h = 7 if et.weekday() >= 5 else 9
    active = (et.hour, et.minute) >= (start_h, 20) and (et.hour, et.minute) <= (23, 45)
    hb = fs_get("scan_state/heartbeat") or {}
    st = fs_get("scan_state/watchdog") or {}
    try:
        age = (now - datetime.fromisoformat(hb["at"])).total_seconds() / 60
    except (KeyError, TypeError, ValueError):
        age = 1e9
    down = active and age > WATCHDOG_STALE_MIN
    last = datetime.fromisoformat(hb["at"]).astimezone(ET).strftime("%-I:%M %p") if hb.get("at") else "?"
    if down and not st.get("down"):
        discord_send(f"🚨 **Scanner is down** -- last check {last} ET. Restarting it automatically; "
                     f"I'll post here when it's back.", buttons=False)
        fs_set("scan_state/watchdog", {"down": True, "since": now.isoformat()})
    elif not down and st.get("down") and age <= WATCHDOG_STALE_MIN:
        mins = int((now - datetime.fromisoformat(st["since"])).total_seconds() // 60) if st.get("since") else 0
        discord_send(f"✅ **Scanner is back** (last check {last} ET, down about {mins} min).", buttons=False)
        fs_set("scan_state/watchdog", {"down": False, "since": None})
    log(f"watchdog: active={active} heartbeat {age:.0f} min old -> {'DOWN' if down else 'ok'}")
    return 3 if down else 0


def listen(minutes):
    """Overnight: no prices pulled, just Bet it / Line moved / Pass taps on alerts (e.g. tomorrow's early games)."""
    if not bot_on():
        return time.sleep(minutes * 60)
    t_end = time.time() + minutes * 60
    now = datetime.now(timezone.utc)
    seen = {p["_id"]: p for p in plays_since((now - timedelta(hours=8)).isoformat())}
    BOT_MSGS.update(x["msg_id"] for x in seen.values() if x.get("via") == "bot" and x.get("msg_id"))
    refresh_msg_doc(seen, now)
    threading.Thread(target=gateway, daemon=True).start()
    log(f"listening for taps for {minutes:.0f} minutes ({len(MSG_DOC)} alerts open)")
    set_presence("overnight · taps only · alerts resume in the morning")
    heartbeat("listen")
    k = 0
    while time.time() < t_end:
        k += 1
        if k % 30 == 0:
            heartbeat("listen")
        time.sleep(min(20, max(0, t_end - time.time())))
        refresh_msg_doc(seen, datetime.now(timezone.utc))
        n = apply_taps(seen)
        if n:
            log(f"applied {n} tap(s)")
            state_save()
    state_save()


def watch(minutes, sports):
    global POST
    bot_check()
    bad = selftest()
    if bad:   # never post alerts off broken math
        log(f"SELF-TEST FAILED: {bad} -- alerts paused for this run")
        discord_send(f"🚨 **Scanner paused:** a math self-test failed ({', '.join(bad)}). No alerts until it's fixed.",
                     buttons=False)
        POST = False
    t_end = time.time() + minutes * 60
    load_nofunds()
    seen = {p["_id"]: p for p in plays_since((datetime.now(timezone.utc) - timedelta(hours=8)).isoformat())}
    BOT_MSGS.update(x["msg_id"] for x in seen.values() if x.get("via") == "bot" and x.get("msg_id"))
    refresh_msg_doc(seen, datetime.now(timezone.utc))
    if bot_on():
        try:
            restore_pulled(seen, datetime.now(timezone.utc))   # (far-alt deletes stopped: those are test-tier alerts now)
            refresh_msg_doc(seen, datetime.now(timezone.utc))
        except Exception as e:  # noqa: BLE001
            log(f"far-alt cleanup skipped: {type(e).__name__}")
        for x in list(seen.values()):   # futures taps logged before their edits could reach #futures
            if x.get("kind") == "future" and x.get("status_line") and x.get("msg_id") and not x.get("status_shown"):
                try:
                    discord_send((x.get("msg_text") or "") + "\n" + x["status_line"], edit_id=x["msg_id"], ch=msg_channel(x))
                    x["status_shown"] = True
                    fs_set(f"scan_plays/{x['_id']}", {k: v for k, v in x.items() if k != "_id"})
                except Exception:  # noqa: BLE001
                    pass
        threading.Thread(target=gateway, daemon=True).start()
        for mid, x in list(MSG_DOC.items()):   # give alerts you haven't answered the current buttons
            if mid in BOT_MSGS and x.get("taken") is None:
                try:
                    lk = x.get("link") if SHOW_LINKS else None
                    comps = BUTTONS + ([{"type": 1, "components": [{"type": 2, "style": 5, "label": lk[0][:80],
                                                                     "url": lk[1]}]}] if lk else [])
                    bot("PATCH", f"/channels/{channel_id()}/messages/{mid}", json={"components": comps})
                    time.sleep(0.3)
                except Exception:  # noqa: BLE001
                    pass
    state = {}
    for s in sports:
        games, pulled = load_fair(s)
        state[s] = dict(games=games, pulled=pulled, mids={}, inj=injury_snapshot(s))
    cycle = 0
    st = {}
    while time.time() < t_end:
        cycle += 1
        now = datetime.now(timezone.utc)
        if cycle == 1 or cycle % 30 == 0 or st.get("month") != (now - timedelta(days=PLAN_RESET_DAY - 1)).strftime("%Y-%m"):
            st = credits_state(now)   # the running count is kept here (and saved on every pull); re-read now and then
        n_alerts = n_quotes = n_edits = 0
        try:   # today's games (ET) across every sport: what share starts within 3 h (or has started)?
            today_ = now.astimezone(ET).date()
            starts = [datetime.fromisoformat(g["start"]) for s_ in sports for g in state[s_]["games"].values()
                      if datetime.fromisoformat(g["start"]).astimezone(ET).date() == today_]
            GAME_SHARE[0] = (sum(t_ <= now + timedelta(hours=3) for t_ in starts) / len(starts)) if starts else None
        except Exception:  # noqa: BLE001
            GAME_SHARE[0] = None
        for s in sports:
            S = state[s]
            S["games"] = {k: g for k, g in S["games"].items() if datetime.fromisoformat(g["start"]) > now - timedelta(hours=8)}
            upcoming = {k: g for k, g in S["games"].items() if now < datetime.fromisoformat(g["start"]) < now + timedelta(hours=12)}
            pulled = datetime.fromisoformat(S["pulled"]) if S["pulled"] else None
            age_min = (now - pulled).total_seconds() / 60 if pulled else 1e9
            reasons = []
            wkend = now.astimezone(ET).weekday() >= 5
            hot_h, hot_gap = (HOT_WINDOW_H_WEEKEND if wkend else HOT_WINDOW_H), hot_gap_min(now)
            hot_gap = fast_tip_gap(s, upcoming, now, hot_gap)
            soon = [k for k, g in upcoming.items()
                    if datetime.fromisoformat(g["start"]) < now + timedelta(hours=hot_h)]
            mw = MORNING_WINDOWS.get(s) if now < WINDOW_FROM else None   # owner (Dec 10): dropped from Dec 11
            et_h = now.astimezone(ET).hour
            if (age_min >= BASE_GAP_MIN and upcoming) or age_min >= 12 * 60:
                reasons.append("baseline")
            elif soon and age_min >= hot_gap:   # option A: the last 90 min before a start, every 15 min (weekends 2h / 10)
                reasons.append(f"hot window ({len(soon)} game(s) within {hot_h:g}h)")
            elif mw and mw[0] <= et_h < mw[1] and upcoming and age_min >= mw[2]:
                reasons.append(f"morning window {mw[0]}-{mw[1]} ET")
            elif not upcoming and age_min >= EMPTY_RETRY_MIN:   # an empty pull (or a new day): look again soon
                reasons.append("no games known -- checking again")
            open_plays = [p for p in seen.values() if p.get("sport") == s and (p.get("alerted") or p.get("shadow"))
                          and not p.get("superseded")
                          and p.get("p_close") is None
                          and now < datetime.fromisoformat(p["start"]) < now + timedelta(minutes=CLOSE_WINDOW_MIN)]
            held = [p for p in seen.values() if p.get("sport") == s and p.get("early") and not p.get("alerted")
                    and p.get("book") not in EXCHANGES
                    and now < datetime.fromisoformat(p["start"]) < now + timedelta(hours=post_window_h(now))
                    and pulled and pulled < datetime.fromisoformat(p["start"]) - timedelta(hours=post_window_h(now))]
            if held and age_min >= 3 and not reasons:
                reasons.append(f"early find to confirm ({len(held)} held)")   # once, as they come inside 4 hours
            if open_plays and age_min >= 8:
                reasons.append("closing line")
            late = [p for p in seen.values() if p.get("sport") == s and p.get("p_close") is not None and p.get("close_pull")
                    and now < datetime.fromisoformat(p["start"]) < now + timedelta(minutes=FINAL_CLOSE_MIN)
                    and (datetime.fromisoformat(p["start"]) - datetime.fromisoformat(p["close_pull"])).total_seconds() > FINAL_CLOSE_MIN * 60]
            if late and age_min >= 3 and "closing line" not in reasons:
                reasons.append("closing line")   # the close was taken early: once more, minutes before the start
            full = cycle % FULL_EVERY == 1
            q = exchange_quotes(s, S["games"], ml_only=not full) if upcoming else []
            if q and full:
                archive_exchanges(s, q, now)
            n_quotes += len(q)
            exchange_mids(S["games"], q, now)
            try:
                exchange_views(S["games"], q, now)
                novig_live_views(s, S["games"], q)
            except Exception:  # noqa: BLE001
                pass
            try:
                price_gaps(s, q, S["games"], now)
            except Exception as e:  # noqa: BLE001
                log(f"[{s}] price gaps: {type(e).__name__}: {str(e)[:80]}")
            note_disagreements(s, q)
            # line moves since the last pull
            moved = []
            for gid in upcoming:
                mid = ml_mid(q, gid)
                if mid is None:
                    continue
                base = S["mids"].setdefault(gid, mid)
                if abs(mid - base) >= MOVE_TRIGGER and datetime.fromisoformat(upcoming[gid]["start"]) < now + timedelta(hours=move_window_h(now)):
                    moved.append(gid)
            if moved:
                reasons.append(f"exchanges moved on {len(moved)} game(s)")
            # line moves at EVERY exchange (owner, Nov 30: no venue assumed sharpest or fastest -- the data decides)
            try:
                steam = venue_moves(s, S, q, now)
            except Exception as e:  # noqa: BLE001
                log(f"[{s}] venue moves: {type(e).__name__}: {str(e)[:80]}")
                steam = set()
            steam = {gid for gid in steam if gid in upcoming
                     and datetime.fromisoformat(upcoming[gid]["start"]) < now + timedelta(hours=move_window_h(now))}
            st_at = S.setdefault("steam_at", {})
            for gid in steam:
                st_at[gid] = now.isoformat()
            if steam:
                reasons.append(f"exchange line move on {len(steam)} game(s)")
            if s in SOCCER_X_SPORTS:
                try:
                    soccer_extras(s, S, now, st)
                except Exception as e:  # noqa: BLE001 -- the test never stops the scan
                    log(f"[{s}] soccer extras: {type(e).__name__}: {str(e)[:80]}")
            try:   # testing day: Pinnacle every ~2 min near game time; its moves trigger the same quick re-price
                pmv = pin_fast(s, S, now, st)
            except Exception as e:  # noqa: BLE001 -- the test never stops the scan
                log(f"[{s}] Pinnacle fast pull: {type(e).__name__}: {str(e)[:80]}")
                pmv = set()
            for gid in pmv:
                S.setdefault("pinmv_at", {})[gid] = now.isoformat()
            if pmv - steam:
                reasons.append(f"Pinnacle moved on {len(pmv - steam)} game(s) (fast test)")
            steam = steam | pmv
            if test_day(now) and s in ALT_SPORTS:   # testing day: re-price those games' alternates too (any book behind?)
                S.setdefault("alt_move", {}).update({gid: now.isoformat() for gid in steam})
            # alternate-line plays in a game about to start: one alternates pull in the closing window, so their close
            # (and Pinnacle's) is a real alternate price, not a 30+ minute old ladder or the formula
            if s in ALT_SPORTS and now < WINDOW_FROM:   # owner (Dec 10): closing-alternates pull dropped from Dec 11
                for p_ in seen.values():
                    if (p_.get("sport") == s and p_.get("kind") in ("spread", "total") and p_.get("off_main")
                            and p_.get("event_id") in S["games"] and not p_.get("close_alt")
                            and now < datetime.fromisoformat(p_["start"]) < now + timedelta(minutes=CLOSE_WINDOW_MIN)):
                        S.setdefault("alt_close", set()).add(p_["event_id"])
            cur = injury_snapshot(s)
            news = injury_news(S["inj"], cur, upcoming)
            if cur is not None and not news:
                S["inj"] = cur          # news stays pending until a pull has priced it
            if news:
                reasons.append(f"injury news ({len(news)} team(s))")
                archive(s, "news", [{"t": now.isoformat(), "type": "injury", "teams": sorted(news)}], now)
                for gid_, g_ in upcoming.items():
                    if any(name_hits(t_, g_["home"]) or name_hits(t_, g_["away"]) or name_hits(g_["home"], t_)
                           or name_hits(g_["away"], t_) for t_ in news):
                        S.setdefault("news_at", {})[gid_] = now.isoformat()
            if s == "nhl" and upcoming:
                try:
                    snap, gch = goalie_changes(S.get("goalies"), upcoming)
                    if gch:
                        reasons.append(f"goalie news ({len(gch)} game(s))")
                        archive(s, "news", [{"t": now.isoformat(), "type": "goalie",
                                             "games": sorted(str(x) for x in gch) if isinstance(gch, (list, set, tuple)) else str(gch)}], now)
                        for x_ in (gch if isinstance(gch, (list, set, tuple)) else []):
                            if isinstance(x_, str) and x_ in upcoming:
                                S.setdefault("news_at", {})[x_] = now.isoformat()
                        news = news or gch    # lets it pull after the shorter news gap
                    S["goalies"] = snap
                except Exception:  # noqa: BLE001
                    pass
            # exchange prices that clear the bar
            found, stale = [], []
            for x in q:
                if x["size"] is not None and x["size"] < MIN_SIZE_USD:
                    continue
                if x["book"] in CHOOSY and (x["size"] or 0) < CHOOSY[x["book"]]["min_size"]:
                    continue
                p = evaluate(s, x["g"], x["kind"], x["side"], x["line"], x["book"], x["odds"], now, x["prob"], allow_test=True)
                if not p:
                    continue
                if SPORTS[s].get("three_way") and x["kind"] in ("spread", "total") and s in ALT_SPORTS:
                    la = S.get("alt_at", {}).get(x["gid"])   # soccer spreads / totals: priced by the per-game pull
                    if la and (now - datetime.fromisoformat(la)).total_seconds() < STALE_FAIR_MIN * 60:
                        found.append((x["gid"], x["g"], p, x["size"]))
                    else:
                        S.setdefault("alt_force", set()).add(x["gid"])   # re-price that game now, alert next minute
                    continue
                if age_min < STALE_FAIR_MIN:
                    found.append((x["gid"], x["g"], p, x["size"]))
                else:   # confirm with a pull only if this price is new (or better than what's logged)
                    old = seen.get(play_id(p, x["gid"]))
                    near = datetime.fromisoformat(x["g"]["start"]) < now + timedelta(hours=move_window_h(now))
                    if near and (not old or payout(p["odds"], "x", s) > payout(old.get("odds_alerted") or old["odds"], "x", s) + 1e-9):
                        stale.append((x["gid"], x["g"], p, x["size"]))
            if stale:
                reasons.append(f"{len(stale)} exchange price(s) to confirm")
            log_only = now >= SWAP_FROM and not SPORTS[s].get("alerts", True)
            reasons = log_only_reasons(s, reasons, now)
            hot_due = now >= WINDOW_FROM and any(r.startswith("hot window") for r in reasons) and age_min >= hot_gap
            full_now = bool(reasons and (age_min >= MIN_PULL_GAP_MIN or "closing line" in reasons or hot_due
                                         or (news and age_min >= NEWS_PULL_GAP_MIN)
                                         or (steam and age_min >= STEAM_PULL_GAP_MIN)))
            qa = S.get("quick_at")
            if (not full_now and steam and not log_only and age_min >= QUICK_GAP_MIN
                    and (not qa or (now - datetime.fromisoformat(qa)).total_seconds() >= QUICK_GAP_MIN * 60)):
                kinds = set().union(*[(S.get("moved_kinds") or {}).get(g_, set()) for g_ in steam])
                allowed = SPORTS[s].get("markets", "h2h,spreads,totals").split(",")
                mk = ",".join(m for m in (MKT.get(k) for k in sorted(kinds)) if m in allowed)
                if mk:
                    S["quick_at"] = now.isoformat()
                    try:
                        qg, qplays = pull(s, now, st, f"quick: {mk} moved on {len(steam)} game(s)", markets=mk)
                    except Exception as e:  # noqa: BLE001
                        qg, qplays = None, []
                        log(f"[{s}] quick pull: {type(e).__name__}: {str(e)[:80]}")
                    if qg:
                        pk = {k for k, m_ in MKT.items() if m_ in mk.split(",")}
                        for gid_, g2 in qg.items():   # merge: only the re-pulled markets change
                            g1 = S["games"].get(gid_)
                            if g1 is None:
                                continue
                            for k in pk:
                                if k in (g2.get("views") or {}):
                                    g1.setdefault("views", {})[k] = g2["views"][k]
                                    g1.setdefault("upd", {})[k] = (g2.get("upd") or {}).get(k, {})
                                    g1.setdefault("raw", {})[k] = (g2.get("raw") or {}).get(k, [])
                            g1["at"] = g2.get("at") or g1.get("at")   # fresh prices: closes / fair age follow them
                        merge_alt_views(S, now)
                        found += [t for t in qplays if t[0] in S["games"]]
                        try:
                            found += venue_led(s, S, steam, now)
                        except Exception:  # noqa: BLE001
                            pass
                        close_lines(s, S["games"], list(seen.values()), now)
                    S["moved_kinds"] = {}
            if full_now:
                S["moved_kinds"] = {}
                old_games = S["games"]
                games, plays = pull(s, now, st, ", ".join(reasons))
                if games is not None:
                    S["games"], S["pulled"], S["mids"] = games, now.isoformat(), {}
                    merge_alt_views(S, now)
                    if cur is not None:
                        S["inj"] = cur
                    for gid in games:   # re-base the move detector on this pull
                        mid = ml_mid(q, gid)
                        if mid is not None:
                            S["mids"][gid] = mid
                    found = plays
                    # re-check the exchange prices against the fresh line
                    q = exchange_quotes(s, S["games"])
                    for x in q:
                        if x["size"] is not None and x["size"] < MIN_SIZE_USD:
                            continue
                        if x["book"] in CHOOSY and (x["size"] or 0) < CHOOSY[x["book"]]["min_size"]:
                            continue
                        p = evaluate(s, x["g"], x["kind"], x["side"], x["line"], x["book"], x["odds"], now, x["prob"], allow_test=True)
                        if p:
                            found.append((x["gid"], x["g"], p, x["size"]))
                    n_quotes += len(q)
                    close_lines(s, S["games"], list(seen.values()), now)
                    save_fair(s, S["games"], S["pulled"], S["mids"])
                    if steam:   # venue-led test: sportsbook prices vs the NEW price of whichever exchange just moved
                        try:
                            found += venue_led(s, S, steam, now)
                        except Exception as e:  # noqa: BLE001
                            log(f"[{s}] venue-led: {type(e).__name__}: {str(e)[:80]}")
                    try:   # sportsbook / Pinnacle moves since the last pull (who moved, and had the exchanges already?)
                        book_moves(s, S, old_games, now)
                        resolve_moves(s, S, now)
                    except Exception as e:  # noqa: BLE001
                        log(f"[{s}] move log: {type(e).__name__}: {str(e)[:80]}")
            if s in ALT_SPORTS and upcoming:
                try:
                    found += pull_alts(s, S, now, st)
                except Exception as e:  # noqa: BLE001 -- alternates never stop the scan
                    log(f"[{s}] alternate lines: {type(e).__name__}: {str(e)[:80]}")
                if S.get("alt_closed"):
                    try:
                        n_ = close_lines(s, S["games"], list(seen.values()), now, alt_pulled=S["alt_closed"])
                        log(f"[{s}] closing alternates: {len(S['alt_closed'])} game(s), {n_} close(s) taken")
                    except Exception as e:  # noqa: BLE001
                        log(f"[{s}] closing alternates: {type(e).__name__}: {str(e)[:80]}")
                    S["alt_closed"] = set()
            if found:   # tag plays near a Novig move: sportsbooks = chasing steam; exchanges = maybe betting into it
                for gid_, g_, p_, sz_ in found:
                    t_ = (S.get("steam_at") or {}).get(gid_)
                    if t_ and (now - datetime.fromisoformat(t_)).total_seconds() <= STEAM_TAG_MIN * 60:
                        p_["steam"] = True
                    pm_ = (S.get("pinmv_at") or {}).get(gid_)
                    if pm_ and (now - datetime.fromisoformat(pm_)).total_seconds() <= STEAM_TAG_MIN * 60:
                        p_["pin_move"] = True   # testing day: found within minutes of a Pinnacle move (fast pull)
                    n_ = (S.get("news_at") or {}).get(gid_)
                    if n_:   # minutes since injury / goalie news on this game
                        p_["news_min"] = round((now - datetime.fromisoformat(n_)).total_seconds() / 60, 1)
            if found:   # re-price against the newest fair line (an alternates pull this cycle can move it after the find)
                found = refresh_found(s, S, found, now)
            if found:
                apply_taps(seen)   # your latest taps (Bet it / Line moved / Pass) count before anything new is posted
                n_alerts += record(found, seen, now)
            try:
                n_edits += live_status(s, S["games"], q, seen, now, full or bool(reasons and S["pulled"] == now.isoformat()))
            except Exception as e:  # noqa: BLE001 -- status lines never stop the scan
                log(f"[{s}] live status: {type(e).__name__}: {str(e)[:80]}")
        try:   # ✅ / ❌ reactions on webhook-posted alerts (one Discord call a minute; needs DISCORD_BOT_TOKEN)
            read_reactions(seen, now)
        except Exception as e:  # noqa: BLE001
            log(f"reactions: {type(e).__name__}")
        refresh_msg_doc(seen, now)
        apply_taps(seen)
        et_ = now.astimezone(ET)
        slot = max([h for h in SWEAT_SLOTS if et_.hour >= h], default=None)
        if slot is not None and (et_.strftime("%Y-%m-%d"), slot) not in SWEAT_DONE:
            SWEAT_DONE.add((et_.strftime("%Y-%m-%d"), slot))
            try:
                sw = fs_get("scan_state/sweat") or {}
                if sw.get("key") != f"{et_.strftime('%Y-%m-%d')}_{slot}":
                    if post_sweat(list(seen.values()), now):
                        log("sweat guide posted")
                    fs_set("scan_state/sweat", {"key": f"{et_.strftime('%Y-%m-%d')}_{slot}", "at": now.isoformat()})
            except Exception as e:  # noqa: BLE001
                log(f"sweat guide failed: {type(e).__name__}")
        set_presence(f"prices · last check {datetime.now(ET).strftime('%-I:%M %p')}")
        if cycle % 4 == 1:
            heartbeat("watch", {"cycle": cycle})
        if cycle % 30 == 0:
            state_save()   # a cancelled run still leaves a recent memory behind
        log(f"cycle {cycle}: {n_quotes} exchange prices checked, {n_alerts} alert(s), {n_edits} status update(s); "
            f"credits {st['used']}/{CREDIT_CAP}; database reads this run {DB_READS[0]}, writes {DB_WRITES[0]}")
        time.sleep(max(0, min(CYCLE_S, t_end - time.time())))
    state_save()
    try:   # free (ESPN finals): tonight's finished games are graded before the run ends
        grade()
    except Exception as e:  # noqa: BLE001
        log(f"end-of-run grade failed: {type(e).__name__}")
    end = datetime.now(timezone.utc)
    try:
        fs_set("scan_state/health", {"day": end.astimezone(ET).strftime("%Y-%m-%d"), **HEALTH})
    except Exception:  # noqa: BLE001
        pass
    if end.astimezone(ET).hour >= 23 or end.astimezone(ET).hour < 5:   # the night's last run: post the wrap-up
        try:
            wday = (end - timedelta(hours=5)).astimezone(ET).strftime("%Y-%m-%d")
            txt = day_summary(end) if (fs_get("scan_state/wrapup") or {}).get("day") != wday else None
            if txt:
                report_send(txt)
                fs_set("scan_state/wrapup", {"day": wday, "at": end.isoformat()})
        except Exception as e:  # noqa: BLE001
            log(f"summary failed: {type(e).__name__}")


SWEAT_MIN_SWING = 5.0    # a game only makes the guide if best and worst case differ by at least this
SWEAT_SLOTS = (12, 18)   # ET hours: the sweat guide posts once after each (afternoon slate, evening slate)
SWEAT_DONE = set()


def _bet_pl(x, m, t):
    """Profit of one taken bet if the home team wins by m and the total is t (push = 0)."""
    stake = x.get("stake_taken") or 0
    win = stake * payout(_odds_held(x), _book_held(x), x["sport"])
    k, sd, L = x["kind"], x["side"], x.get("line")
    if k == "h2h":
        res = (m > 0) if sd == "a" else (m < 0) if sd == "b" else (m == 0)
        return win if res else -stake
    if k == "spread":
        v = m + L if sd == "a" else -(m + L)
    else:
        v = t - L if sd == "a" else L - t
    return win if v > 0 else -stake if v < 0 else 0.0


def _ranges(vals, best):
    """Contiguous runs of integers in vals whose value is (about) best -> [(lo, hi)], hi None = and up, lo None = and down."""
    ks = sorted(vals)
    hit = [k for k in ks if abs(vals[k] - best) < 0.01]
    out, start = [], None
    for i, k in enumerate(hit):
        if start is None:
            start = k
        if i == len(hit) - 1 or hit[i + 1] != k + 1:
            out.append((None if start == ks[0] else start, None if k == ks[-1] else k))
            start = None
    return out


def _margin_words(lo, hi, home, away):
    def side(a, b):   # home margin range a..b, all one sign
        if a is not None and a > 0:
            who, x, y = home, a, b
        else:
            who, x, y = away, (None if b is None else -b), (None if a is None else -a)
        if x == y and x is not None:
            return f"{who} by exactly {x}"
        if y is None:
            return f"{who} wins" if x == 1 else f"{who} by {x}+"
        return f"{who} by {x}-{y}" if x and x > 1 else f"{who} by {y} or less"
    if lo is not None and lo > 0 or hi is not None and hi < 0:
        return side(lo, hi)
    parts = []
    if lo is None or lo < 0:
        parts.append(f"{away} wins" if lo is None else side(lo, -1))
    if hi is None or hi > 0:
        parts.append(f"{home} by {hi} or less" if hi is not None else f"{home} wins")
    return " or ".join(parts)


def _total_words(lo, hi, u="points"):
    if lo is None and hi is None:
        return "any total"
    if lo is None:
        return f"{hi} or fewer {u}"
    if hi is None:
        return f"{lo}+ {u}"
    return f"exactly {lo} {u}" if lo == hi else f"{lo}-{hi} {u}"


JR_BOOKS = {"NoVig": "novig", "ProphetX": "prophetx", "BallyBet": "ballybet", "Caesars": "williamhill_us", "FanDuel": "fanduel",
            "BetOnline": "betonlineag", "Kalshi": "kalshi", "TheScoreBet": "espnbet", "BetRivers": "betrivers",
            "BetMGM": "betmgm", "Polymarket App": "polymarket"}
JR_KIND = {"Spread": "spread", "GameOu": "total", "Moneyline": "h2h"}
JR_LEAGUE = {"CBB": "ncaab", "NBA": "nba", "NHL": "nhl", "NFL": "nfl", "NCAA Football": "ncaaf"}


def _jr_dt(s_):
    s_ = s_.strip().replace(" ", "T")
    return datetime.fromisoformat(s_ + ":00" if re.search(r"[+-]\d\d$", s_) else s_)


def _toks(s_):
    return {w for w in re.split(r"[^a-z0-9]+", (s_ or "").lower()) if w and w not in ("state", "st", "the", "of")}


def jr_import():
    """Reads the newest juiceReelBets*.csv attached in the trophy room (private), matches each straight bet to the alert
    it came from and updates your record: unlogged bets added, wrong prices / stakes corrected. Bets that came from no
    alert are left out; exchange positions netted into one line (both sides of a market) are skipped. Log: counts only."""
    report_send("### 📥 Reading your Juice Reel export...")
    tid = _TROPHY[0]
    if not tid:
        log("jrimport: trophy room not found")
        return
    msgs = bot("GET", f"/channels/{tid}/messages", params={"limit": 50}) or []
    att = next((at_ for m in msgs for at_ in m.get("attachments", [])
                if at_.get("filename", "").lower().endswith(".csv") and "logged_bets" not in at_["filename"]), None)
    if not att:
        log(f"jrimport: {len(msgs)} messages read, {sum(len(m.get('attachments', [])) for m in msgs)} attachments, "
            f"{sum(1 for m in msgs if not m.get('author', {}).get('bot'))} from people")
        report_send("-# No Juice Reel CSV found in the last 50 messages here -- attach the export file and run it again.")
        log("jrimport: no file")
        return
    rows = list(csv.DictReader(io.StringIO(requests.get(att["url"], timeout=60).text)))
    jr = [r for r in rows if r.get("number_of_legs") == "1" and r.get("leg_type") in JR_KIND and r.get("event_start_date")
          and r.get("bet_result") in ("Won", "Lost", "Push", "Pending", "Open", "")]
    if not jr:
        report_send("-# That file had no straight game bets I could read.")
        return
    first = min(_jr_dt(r["event_start_date"]) for r in jr)
    plays = [x for x in fs_recent("scan_plays", "start", (first - timedelta(days=1)).isoformat())
             if x.get("alerted") and not x.get("superseded") and x.get("kind") in ("h2h", "spread", "total")]
    used, added, fixed, same, merged, nomatch, nomatch_usd = set(), 0, 0, 0, 0, 0, 0.0
    for r in jr:
        kind, sp = JR_KIND[r["leg_type"]], JR_LEAGUE.get(r["leg_league"])
        bk, st_ = JR_BOOKS.get(r["sportsbook"]), _jr_dt(r["event_start_date"])
        jo, risk = float(r["odds_american"]), float(r["risk_amount"])
        num = float(r["bet_on_spread_total_number"] or 0)
        cands = []
        for x in plays:
            if x["_id"] in used or x.get("sport") != sp or x["kind"] != kind:
                continue
            if abs((datetime.fromisoformat(x["start"]) - st_).total_seconds()) > 3 * 3600:
                continue
            if kind == "total":
                if ("a" if r["bet_on"].lower().startswith("over") else "b") != x["side"] or abs(num - x["line"]) > 0.01:
                    continue
            else:
                team = x["home"] if x["side"] == "a" else x["away"]
                if not (_toks(team) & _toks(r["bet_on"])):
                    continue
                if kind == "spread" and abs(num - (x["line"] if x["side"] == "a" else -x["line"])) > 0.01:
                    continue
            held = x.get("taken_odds") or x.get("odds_alerted") or x["odds"]
            d = abs(prob(held) - prob(jo))
            cands.append((0 if _book_held(x) == bk else 1, d, x))
        if not cands:
            nomatch += 1
            nomatch_usd += risk
            continue
        _, d, x = min(cands, key=lambda c: (c[0], c[1]))
        if d > 0.05:
            merged += 1          # 5+ cents off the alert / your logged price: e.g. both sides of a Novig market netted into one line
            continue
        used.add(x["_id"])
        price_ok = x.get("taken") and abs(prob(x.get("taken_odds") or x["odds"]) - prob(jo)) <= 0.004
        stake_ok = x.get("taken") and x.get("stake_taken") and abs(x["stake_taken"] - risk) <= 0.6
        if price_ok and stake_ok and _book_held(x) == bk:
            same += 1
            continue
        was = bool(x.get("taken"))
        x.update(taken=True, taken_odds=int(round(jo)), stake_taken=round(risk, 2), taken_book=bk or x["book"],
                 taken_price=round(prob(jo), 4) if bk in EXCHANGES else None, jr_import=datetime.now(timezone.utc).isoformat())
        x.pop("pass_reason", None)
        if x.get("result") in ("win", "loss", "push"):   # already graded: redo your-price numbers
            pay_t = payout(x["taken_odds"], x["taken_book"], x["sport"])
            x["pl_taken_usd"] = round({"win": pay_t, "loss": -1.0, "push": 0.0}[x["result"]] * risk, 2)
            if x.get("p_close") is not None:
                x["clv_taken"] = round(x["p_close"] * (1 + pay_t) - 1, 4)
        fs_set(f"scan_plays/{x['_id']}", {k: v for k, v in x.items() if k != "_id"})
        if was:
            fixed += 1
        else:
            added += 1
    report_send("\n".join([
        "### 📥 Juice Reel import done",
        f"• **{added}** bets you hadn't logged -- added from your export",
        f"• **{fixed}** logged bets corrected to your real price / stake / book",
        f"• **{same}** already matched exactly",
        f"• **{merged}** skipped: both sides of an exchange market shown as one line",
        f"• **{nomatch}** bets (${nomatch_usd:,.0f}) didn't come from an alert -- left out of the scanner's record",
        "-# Reports from here on use these numbers."]))
    log(f"jrimport: {len(jr)} rows, {added} added, {fixed} fixed, {same} same, {merged} merged, {nomatch} no alert")


HIST_MAX_CREDITS = int(os.environ.get("HIST_MAX_CREDITS", "3000"))


def close_backfill(since_day):
    """Closing lines from the Odds API's historical snapshots (the last one before each game's start, same 10 books),
    for every start time where you have a bet since `since_day` (ET). Every play in those games is re-closed: p_close,
    p_close_pin and the CLV fields. Counts and averages only in the log; a summary goes to the trophy room."""
    key = os.environ.get("ODDS_API_KEY")
    now = datetime.now(timezone.utc)
    since = datetime.fromisoformat(since_day).replace(tzinfo=ET)
    plays = [x for x in fs_recent("scan_plays", "start", since.astimezone(timezone.utc).isoformat())
             if x.get("kind") in ("h2h", "spread", "total") and datetime.fromisoformat(x["start"]) < now
             and x.get("p_close") is not None]
    slots = {}
    for x in plays:   # one snapshot per (sport feed, start time), markets = what's needed there
        k = (x.get("okey") or SPORTS[x["sport"]]["odds"], x["start"])
        slots.setdefault(k, {"sport": x["sport"], "kinds": set(), "plays": [], "mine": False})
        slots[k]["kinds"].add(x["kind"]); slots[k]["plays"].append(x)
        slots[k]["mine"] |= bool(x.get("taken"))
    todo = [(k, v) for k, v in slots.items() if v["mine"]]
    log(f"closefix: {len(plays)} plays, {len(slots)} start times, {len(todo)} with your bets")
    base = ODDS.rsplit("/sports", 1)[0]
    mk = {"h2h": "h2h", "spread": "spreads", "total": "totals"}
    spent, done, moved, d_all, d_mine, d_pin = 0, 0, 0, [], [], []
    for (okey, start), v in sorted(todo, key=lambda kv: kv[0][1]):
        if spent >= HIST_MAX_CREDITS:
            log(f"closefix: credit limit {HIST_MAX_CREDITS} reached -- stopping")
            break
        t = datetime.fromisoformat(start) - timedelta(minutes=1)
        r = requests.get(f"{base}/historical/sports/{okey}/odds", timeout=60, params=dict(
            apiKey=key, date=t.strftime("%Y-%m-%dT%H:%M:%SZ"), bookmakers=",".join(BOOKS),
            markets=",".join(sorted(mk[k_] for k_ in v["kinds"])), oddsFormat="american"))
        note_used(r)
        c = int(r.headers.get("x-requests-last") or 0)
        spent += c
        if not r.ok:
            log(f"closefix: snapshot failed ({r.status_code})")
            continue
        body = r.json() or {}
        evs = {e["id"]: e for e in (body.get("data") or [])}
        three = bool(SPORTS[v["sport"]].get("three_way"))
        for x in v["plays"]:
            e = evs.get(x["event_id"])
            if not e or datetime.fromisoformat(e["commence_time"].replace("Z", "+00:00")) <= datetime.fromisoformat(body.get("timestamp", start).replace("Z", "+00:00")):
                continue      # game missing, or already under way at the snapshot (live odds): skip
            rows = quotes(e, three).get(x["kind"]) or []
            views = fair_views(x["sport"], x["kind"], rows)
            pc = fair_side(x["sport"], x["kind"], views, x["line"], x["side"])
            pp = fair_side(x["sport"], x["kind"], views, x["line"], x["side"], only=SHARP)
            if pc is None:
                continue
            old_c = x.get("clv")
            pay = payout(x["odds"], x["book"], x["sport"])
            upd = dict(p_close_old=x.get("p_close"), p_close=round(pc, 4),
                       p_close_pin=round(pp, 4) if pp is not None else x.get("p_close_pin"),
                       close_at=body.get("timestamp"), close_src="historical")
            if x.get("result") in ("win", "loss", "push"):
                upd["clv"] = round(pc * (1 + pay) - 1, 4)
                if pp is not None:
                    upd["clv_pin"] = round(pp * (1 + pay) - 1, 4)
                if x.get("taken"):
                    pay_t = payout(x.get("taken_odds") or x["odds"], _book_held(x), x["sport"])
                    upd["clv_taken"] = round(pc * (1 + pay_t) - 1, 4)
            if abs(pc - (x.get("p_close") or pc)) > 0.0005:
                moved += 1
            d_all.append(pc - (x.get("p_close") or pc))
            if x.get("taken") and old_c is not None and "clv" in upd:
                d_mine.append(upd["clv"] - old_c)
            x.update(upd)
            fs_set(f"scan_plays/{x['_id']}", {k_: v_ for k_, v_ in x.items() if k_ != "_id"})
            done += 1
    avg = lambda xs: sum(xs) / len(xs) if xs else 0.0
    log(f"closefix: {done} plays re-closed ({moved} changed), credits {spent}, "
        f"avg close shift {avg(d_all) * 100:+.2f} pts, your bets' CLV change {avg(d_mine) * 100:+.2f} pts over {len(d_mine)}")
    report_send("\n".join([
        "### 🔁 Closing lines re-checked (true last pre-game price)",
        f"• **{done}** plays re-closed from snapshots 1 min before start ({moved} changed)",
        f"• Your bets: CLV changed by **{avg(d_mine) * 100:+.2f} pts** on average ({len(d_mine)} bets)",
        f"-# {spent} credits. CLV in reports now uses these closes."]))


def sweat_guide(plays, now, hours=6):
    """'What to watch': games with your logged bets starting in the next few hours (or under way), most money first,
    each with what to root for and the best / worst case. -> text or None."""
    games = {}
    for x in plays:
        if (not x.get("taken") or x.get("kind") not in ("h2h", "spread", "total") or x.get("result")
                or not x.get("stake_taken")):
            continue
        st_ = datetime.fromisoformat(x["start"])
        if not (now - timedelta(hours=2.5) < st_ < now + timedelta(hours=hours)):
            continue
        games.setdefault((x["sport"], x["event_id"]), []).append(x)
    if not games:
        return None
    rows = []
    for (sp, gid), xs in games.items():
        home, away = xs[0]["home"], xs[0]["away"]
        side_bets = [x for x in xs if x["kind"] != "total"]
        tot_bets = [x for x in xs if x["kind"] == "total"]
        lines = []
        best = worst = 0.0
        if side_bets:
            ms = range(-60, 61)
            f = {m: sum(_bet_pl(x, m, 0) for x in side_bets) for m in ms
                 if m != 0 or SPORTS.get(sp, {}).get("three_way")}
            hi_, lo_ = max(f.values()), min(f.values())
            best += hi_; worst += lo_
            if abs(hi_ - lo_) < 0.01:
                lines.append(f"Side: locked **{hi_:+.2f}**".replace("+", "+$").replace("-", "-$"))
            else:
                bw = " or ".join(_margin_words(a, b, home, away) for a, b in _ranges(f, hi_))
                ww = " or ".join(_margin_words(a, b, home, away) for a, b in _ranges(f, lo_))
                lines.append(f"Side: root for **{bw}** (+${hi_:,.2f}) · worst {ww} ({'-' if lo_ < 0 else '+'}${abs(lo_):,.2f})")
        if tot_bets:
            ls = [x["line"] for x in tot_bets]
            ts = range(int(min(ls)) - 40, int(max(ls)) + 41)
            gt = {t: sum(_bet_pl(x, 0, t) for x in tot_bets) for t in ts}
            hi_, lo_ = max(gt.values()), min(gt.values())
            best += hi_; worst += lo_
            if abs(hi_ - lo_) < 0.01:
                lines.append(f"Total: locked **{'+' if hi_ >= 0 else '-'}${abs(hi_):,.2f}**")
            else:
                u = "goals" if sp == "nhl" or SPORTS.get(sp, {}).get("three_way") else "points"
                bw = " or ".join(_total_words(a, b, u) for a, b in _ranges(gt, hi_))
                ww = " or ".join(_total_words(a, b, u) for a, b in _ranges(gt, lo_))
                lines.append(f"Total: root for **{bw}** (+${hi_:,.2f}) · worst {ww} ({'-' if lo_ < 0 else '+'}${abs(lo_):,.2f})")
        money = sum(x["stake_taken"] for x in xs)
        st_ = min(datetime.fromisoformat(x["start"]) for x in xs)
        rows.append((money, sp, home, away, st_, len(xs), best, worst, lines))
    calm = [r for r in rows if r[6] - r[7] < SWEAT_MIN_SWING]   # outcome barely matters: nothing to root for
    rows = [r for r in rows if r[6] - r[7] >= SWEAT_MIN_SWING]
    if not rows:
        return None
    rows.sort(key=lambda r: -r[0])
    out = ["# 👀 What to watch", "-# Games with your logged bets (Bet it), most money first: what to root for, best and "
           "worst case. Parlays and bets you didn't log aren't included."]
    for money, sp, home, away, st_, n, best, worst, lines in rows[:8]:
        when = "🔴 live" if st_ <= now else st_.astimezone(ET).strftime("%-I:%M %p")
        out += ["", f"### {SPORTS.get(sp, {}).get('label', sp)} · {away} @ {home} · {when}",
                f"${money:,.0f} on it · {n} bet{'s' if n > 1 else ''} · best **+${best:,.2f}** · worst "
                f"**{'-' if worst < 0 else '+'}${abs(worst):,.2f}**"] + [f"• {ln}" for ln in lines]
    if len(rows) > 8:
        out += ["", f"-# +{len(rows) - 8} more games with smaller bets."]
    if calm:
        out += ["", "-# Nothing riding on: " + ", ".join(
            f"{r[3]} @ {r[2]} ({'+' if r[7] >= 0 else '-'}${abs(r[7]):,.2f} to {'+' if r[6] >= 0 else '-'}${abs(r[6]):,.2f})"
            for r in calm)]
    return "\n".join(out)


def post_sweat(plays, now):
    txt = sweat_guide(plays, now)
    if not txt:
        return False
    msg = ""
    for ln in txt.split("\n"):
        if len(msg) + len(ln) > 1900:
            report_send(msg)
            msg = ""
        msg += ("\n" if msg else "") + ln
    report_send(msg)
    return True


def _band_lines(xs, bands):
    out = []
    for lo, hi, label in bands:
        ys = [p for p in xs if lo <= (p.get("ev") or 0) < hi]
        if not ys:
            continue
        w = sum(p["result"] == "win" for p in ys); l_ = sum(p["result"] == "loss" for p in ys)
        cl = [p["clv"] for p in ys if p.get("clv") is not None]
        out.append(f"`{label:<15s}` {len(ys):>3d} · {w}-{l_}"
                   + (f" · beat close {100 * sum(c > 0 for c in cl) / len(cl):.0f}% · CLV {sum(cl) / len(cl):+.1%}" if cl else ""))
    return out


PRICE_BANDS = [(0, 1 / 3 + 1e-9, "-300 or shorter"), (1 / 3 + 1e-9, 1.5, "-300 to +150"), (1.5, 1e9, "+150 or longer")]


def _price_lines(xs, mine=False):
    """Record / profit / CLV by price range (heavy favorites vs the middle vs underdogs)."""
    out = []
    for lo, hi, label in PRICE_BANDS:
        ys = [p for p in xs if lo <= payout((p.get("taken_odds") if mine else None) or p["odds"],
                                            (p.get("taken_book") if mine else None) or p["book"], p["sport"]) < hi]
        if not ys:
            continue
        res = (lambda p: p.get("result_taken") or p["result"]) if mine else (lambda p: p["result"])
        w = sum(res(p) == "win" for p in ys); l_ = sum(res(p) == "loss" for p in ys)
        usd = sum((p.get("pl_taken_usd") if mine else p.get("pl_usd")) or 0 for p in ys)
        cl = [c for c in ((p.get("clv_taken") if mine else p.get("clv")) for p in ys) if c is not None]
        out.append(f"`{label:<15s}` {len(ys):>3d} · {w}-{l_} · {usd:+,.0f}"
                   + (f" · beat close {100 * sum(c > 0 for c in cl) / len(cl):.0f}% · CLV {sum(cl) / len(cl):+.1%}" if cl else ""))
    return out


def morning_report(now):
    """Posted to Discord after the morning grade: your card (yesterday's logged bets with CLV, day + running totals)
    and the scorecard for every edge size, posted and logged."""
    yday = (now.astimezone(ET) - timedelta(days=1)).strftime("%Y-%m-%d")
    done = fs_get("scan_state/morning") or {}
    early = lambda iso: datetime.fromisoformat(iso).astimezone(ET).hour < 6
    if done.get("day") == yday and not (done.get("at") and early(done["at"])):   # post once a morning
        log(f"morning report for {yday} already posted")
        return
    h_et = now.astimezone(ET).hour
    if not 6 <= h_et < 12:   # mornings only: late-night grades miss West Coast finals; after noon is noise
        log(f"morning report for {yday} not posted (outside 6 AM - noon ET)")
        return
    allp = [p for p in fs_recent("scan_plays", "start", (now - timedelta(days=30)).isoformat())
            if not p.get("superseded") and p.get("result") in ("win", "loss", "push")]
    day_of = lambda p: datetime.fromisoformat(p["start"]).astimezone(ET).strftime("%Y-%m-%d")
    mine_all = [p for p in allp if p.get("taken")]
    mine_day = sorted((p for p in mine_all if day_of(p) == yday), key=lambda p: p["start"])

    def mine_totals(ps):
        res = lambda p: p.get("result_taken") or p["result"]
        w = sum(res(p) == "win" for p in ps); l_ = sum(res(p) == "loss" for p in ps)
        usd = sum(p.get("pl_taken_usd") or 0 for p in ps)
        ct = [p["clv_taken"] for p in ps if p.get("clv_taken") is not None]
        ex = [p.get("p_fair") for p in ps if res(p) in ("win", "loss") and p.get("p_fair")]
        exp = (f" · expected {sum(ex):.1f} wins from the fair line" if len(ex) == w + l_ and ex else "")
        return (f"{w}-{l_}, {usd:+,.0f}" + exp + (f" · beat the sharp close {sum(c > 0 for c in ct)}/{len(ct)} (avg {sum(ct) / len(ct):+.1%})"
                                                   if ct else ""))
    # totals only (your own tracker has the bet-by-bet list); the detailed breakdowns are on demand
    lines = ["\u200b", "# 📊 Morning report", f"-# {datetime.fromisoformat(yday).strftime('%A %b %-d')} · totals only", "",
             "### Your bets"]
    lines.append(f"**That day:** {mine_totals(mine_day)}" if mine_day else "**That day:** none graded")
    if mine_all:
        lines.append(f"**Since you started logging:** {mine_totals(mine_all)} over {len(mine_all)} bets")
    day_alerts = [p for p in allp if p.get("alerted") and day_of(p) == yday]
    if day_alerts:
        w = sum(p["result"] == "win" for p in day_alerts); l_ = sum(p["result"] == "loss" for p in day_alerts)
        cl = [p["clv"] for p in day_alerts if p.get("clv") is not None]
        lines += ["", "### All alerts"]
        lines.append(f"**That day:** {w}-{l_} · {sum(p.get('pl_usd') or 0 for p in day_alerts):+,.0f} at suggested stakes"
                     + (f" · beat the close {100 * sum(c > 0 for c in cl) / len(cl):.0f}% · CLV {sum(cl) / len(cl):+.1%}" if cl else ""))
    try:   # only problems are worth a line
        warn = [ln for ln in health_report(now) if ln.startswith(("🚨", "⚠️"))]
        lines += (["", "### ⚠️ Checks"] + warn) if warn else []
    except Exception as e:  # noqa: BLE001
        lines.append(f"🩺 checks could not run: {type(e).__name__}")
    lines += ["", "━━━━━━━━━━━━━━━━━━━━", "\u200b"]
    fs_set("scan_state/morning", {"day": yday, "at": now.isoformat()})
    # Discord caps a message at 2000 characters: split on lines
    chunk = ""
    for ln in lines + [None]:
        if ln is None or len(chunk) + len(ln) + 1 > 1900:
            if chunk.strip():
                report_send(chunk)
            chunk = ""
        if ln is not None:
            chunk += ln + "\n"


def day_summary(now):
    """Tonight's wrap-up for Discord: alerts, what you took, money still out, results so far, how long alerts lasted."""
    day = (now - timedelta(hours=5)).astimezone(ET).strftime("%Y-%m-%d")   # after midnight still counts as 'today'
    ps = [x for x in fs_recent("scan_plays", "start", (now - timedelta(days=2)).isoformat())
          if x.get("alerted") and not x.get("superseded")
          and datetime.fromisoformat(x.get("alerted_at") or x["start"]).astimezone(ET).strftime("%Y-%m-%d") == day]
    if not ps:
        return None
    by_sport = {}
    for x in ps:
        by_sport[SPORTS[x["sport"]]["label"]] = by_sport.get(SPORTS[x["sport"]]["label"], 0) + 1
    lines = ["\u200b", "# 📋 Nightly wrap-up", f"-# {datetime.fromisoformat(day).strftime('%A %b %-d')}", "",
             "### Today", f"**Alerts:** {len(ps)} (" + ", ".join(f"{k} {v}" for k, v in sorted(by_sport.items())) + ")"]
    if any(x.get("taken") is not None for x in ps):
        tk = [x for x in ps if x.get("taken")]
        mv = sum(x.get("taken") is False and x.get("pass_reason") == "line moved" for x in ps)
        nf = sum(x.get("taken") is False and x.get("pass_reason") == "no funds" for x in ps)
        lines.append(f"**You took** {len(tk)} (${sum(x.get('stake_taken') or x.get('stake_usd') or 0 for x in tk):,.0f}), "
                     f"passed {sum(x.get('taken') is False for x in ps) - mv - nf}, missed (line moved) {mv}, "
                     + (f"no funds {nf}, " if nf else "") +
                     f"no answer {sum(x.get('taken') is None for x in ps)}")
    pend = [x for x in ps if not x.get("result") and x.get("taken") is not False]
    if pend:
        lines.append(f"**Still open:** {len(pend)} bets, ${sum(x.get('stake_taken') or x.get('stake_usd') or 0 for x in pend):,.0f}")
    gr = [x for x in ps if x.get("result") in ("win", "loss", "push")]
    if gr:
        w = sum(x["result"] == "win" for x in gr); l_ = sum(x["result"] == "loss" for x in gr)
        usd = sum(x.get("pl_usd") or 0 for x in gr)
        cl = [x["clv"] for x in gr if x.get("clv") is not None]
        lines += ["", "### Results so far"]
        lines.append(f"**All alerts:** {w}-{l_}, {usd:+,.0f} at the suggested stakes"
                     + (f", beat the close {sum(c > 0 for c in cl)}/{len(cl)} (avg {sum(cl) / len(cl):+.1%})" if cl else ""))
        mine = [x for x in gr if x.get("taken")]
        if mine:
            ct = [x["clv_taken"] for x in mine if x.get("clv_taken") is not None]
            lines.append(f"**Your bets:** {sum(x['result'] == 'win' for x in mine)}-{sum(x['result'] == 'loss' for x in mine)}, "
                         f"{sum(x.get('pl_taken_usd') or 0 for x in mine):+,.0f} at your prices and stakes"
                         + (f", beat the sharp close {sum(c > 0 for c in ct)}/{len(ct)} (avg {sum(ct) / len(ct):+.1%})" if ct else ""))
    life = {}
    for x in ps:
        if x.get("gone_at") and x.get("alerted_at"):
            mins = (datetime.fromisoformat(x["gone_at"]) - datetime.fromisoformat(x["alerted_at"])).total_seconds() / 60
            life.setdefault(BOOK_NAMES.get(x["book"], x["book"]), []).append(mins)
    if life:
        lines += ["", "### How long alerts lasted (median)"]
        lines.append(", ".join(
            f"{b} {sorted(v)[len(v) // 2]:.0f} min" for b, v in sorted(life.items(), key=lambda kv: -len(kv[1]))))
    lines += ["", "━━━━━━━━━━━━━━━━━━━━", "\u200b"]
    return "\n".join(lines)


# ---------------- grading ----------------
ESPN = {"nfl": "football/nfl", "nba": "basketball/nba", "ncaab": "basketball/mens-college-basketball", "nhl": "hockey/nhl",
        "ncaaf": "football/college-football"}


ESPN_LIVE = {}   # sport -> (time read, [{home names, away names, state}])


def espn_states(sport):
    """Today's ESPN scoreboard: each game's state ('pre' / 'in' / 'post'), re-read at most once a minute (free)."""
    t, rows = ESPN_LIVE.get(sport, (0, []))
    if time.time() - t < 60 or SPORTS[sport].get("odds_prefix"):
        return rows
    params = dict(dates=datetime.now(ET).strftime("%Y%m%d"), limit=500)
    if sport == "ncaab":
        params["groups"] = 50
    if sport == "ncaaf":
        params["groups"] = 80
    try:
        d = _get(f"https://site.api.espn.com/apis/site/v2/sports/{SPORTS[sport].get('espn') or ESPN[sport]}/scoreboard",
                 params) or {}
    except Exception:  # noqa: BLE001
        d = {}
    rows = []
    for e in d.get("events", []):
        c = (e.get("competitions") or [{}])[0]
        teams = {t_["homeAway"]: t_ for t_ in c.get("competitors", [])}
        if set(teams) != {"home", "away"}:
            continue
        nm = lambda t_: [t_["team"].get(k) for k in ("displayName", "shortDisplayName", "location", "name") if t_["team"].get(k)]
        rows.append(dict(home=nm(teams["home"]), away=nm(teams["away"]),
                         state=(c.get("status", {}).get("type", {}) or {}).get("state")))
    ESPN_LIVE[sport] = (time.time(), rows)
    return rows


def game_underway(sport, g):
    """True if ESPN shows this game in progress or final (a feed's start time can be wrong)."""
    for r in espn_states(sport):
        if r["state"] in ("in", "post") and any(name_hits(n, g["home"]) or name_hits(g["home"], n) for n in r["home"]) \
                and any(name_hits(n, g["away"]) or name_hits(g["away"], n) for n in r["away"]):
            return True
    return False


def espn_finals(sport, day):
    if SPORTS[sport].get("odds_prefix"):
        return []   # tennis: graded from Odds API scores instead
    params = dict(dates=day.replace("-", ""), limit=500)
    if sport == "ncaab":
        params["groups"] = 50
    if sport == "ncaaf":
        params["groups"] = 80   # FBS
    d = _get(f"https://site.api.espn.com/apis/site/v2/sports/{SPORTS[sport].get('espn') or ESPN[sport]}/scoreboard", params) or {}
    out = []
    for e in d.get("events", []):
        c = (e.get("competitions") or [{}])[0]
        if not c.get("status", {}).get("type", {}).get("completed"):
            continue
        teams = {t["homeAway"]: t for t in c.get("competitors", [])}
        if set(teams) != {"home", "away"}:
            continue
        nm = lambda t: [t["team"].get(k) for k in ("displayName", "shortDisplayName", "location", "name") if t["team"].get(k)]
        out.append(dict(home=nm(teams["home"]), away=nm(teams["away"]),
                        hs=float(teams["home"].get("score") or 0), as_=float(teams["away"].get("score") or 0)))
    return out


def tennis_finals(okey):
    """Finished tennis matches for one tournament from the Odds API (scores endpoint, 2 credits)."""
    key = os.environ.get("ODDS_API_KEY")
    now = datetime.now(timezone.utc)
    st = credits_state(now)
    if not key or not can_spend(st, now, 2):
        return []
    r = requests.get(f"{ODDS}/{okey}/scores", params=dict(apiKey=key, daysFrom=3), timeout=30)
    note_used(r)
    if r.status_code in (404, 422):
        return []
    r.raise_for_status()
    charge(st, now, int(r.headers.get("x-requests-last") or 2))
    out = []
    for e in r.json():
        if not e.get("completed") or not e.get("scores"):
            continue
        sc = {x["name"]: float(x.get("score") or 0) for x in e["scores"]}
        out.append(dict(home=[e["home_team"]], away=[e["away_team"]], hs=sc.get(e["home_team"], 0), as_=sc.get(e["away_team"], 0)))
    return out


def grade_result(p, hs, as_):
    """win / loss / push for a play given the final home and away scores."""
    if p["kind"] == "h2h" and (p["side"] == "d" or SPORTS[p["sport"]].get("three_way")):
        m = hs - as_     # soccer: 90 minutes + stoppage; a draw loses both team bets
        return "win" if (m == 0) == (p["side"] == "d") and (p["side"] == "d" or (m > 0) == (p["side"] == "a")) else "loss"
    if p["kind"] in ("tt_home", "tt_away"):
        m = (hs if p["kind"] == "tt_home" else as_) - p["line"]
    elif p["kind"] == "h2h":
        m = hs - as_
    elif p["kind"] == "spread":
        m = hs - as_ + p["line"]
    else:
        m = hs + as_ - p["line"]
    return "push" if m == 0 else ("win" if (m > 0) == (p["side"] == "a") else "loss")


# ---------------- health checks ----------------
def _big_hot_test():
    now = datetime(2026, 12, 18, 23, 0, tzinfo=timezone.utc)
    st = {"used": 16700, "days": {"2026-12-18": 400}, "big": {"2026-12-18": 30}}
    return (big_hot_ok(st, now, "nhl", "hot window (3 game(s) within 1.5h)", 2) and not big_hot_ok(st, now, "ncaab", "hot window", 2)
            and not big_hot_ok(st, now, "nhl", "baseline", 2) and not big_hot_ok(st, now, "ncaaf", "hot window", 3)
            and big_hot_ok(st, datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc), "ncaaf", "hot window", 3)
            and not big_hot_ok(st, datetime(2026, 12, 23, 22, 0, tzinfo=timezone.utc), "ncaaf", "hot window", 3) and not big_hot_ok(dict(st, big={"2026-12-18": 54}), now, "nba", "hot window", 3))


def selftest():
    """Known answers the math must get right. Any failure stops alerts (returns the list of failures)."""
    bad = []

    def check(name, ok):
        if not ok:
            bad.append(name)
    check("big sports' hot-window pot (NHL/NBA/NFL + CFB playoff games only, 55/day)", _big_hot_test())
    check("devig -110/-110 = 50%", abs(devig(prob(-110), prob(-110)) - 0.5) < 1e-6)
    check("devig sums to 1", abs(devig(prob(-150), prob(130)) + devig(prob(130), prob(-150)) - 1) < 1e-6)
    check("power devig shades the longshot", devig(prob(950), prob(-1450)) < prob(950) / (prob(950) + prob(-1450)))
    check("3-way devig sums to 1", abs(sum(devig_n([prob(130), prob(215), prob(240)])) - 1) < 1e-6)
    check("payout +100 = 1.0", abs(payout(100, "fanduel", "nba") - 1.0) < 1e-9)
    check("payout -110 = 0.909", abs(payout(-110, "fanduel", "nba") - 100 / 110) < 1e-9)
    dnb = dict(sport="epl", kind="spread", side="b", line=0.0)
    check("soccer draw no bet: draw refunds, away win wins", grade_result(dnb, 1, 1) == "push" and grade_result(dnb, 0, 2) == "win"
          and grade_result(dnb, 2, 1) == "loss")
    check("Kalshi fee lowers payout", payout(100, "kalshi", "nba") < 1.0 and payout(100, "kalshi", "nba") > 0.93)
    _fc = FEE_CLOCK[0]
    FEE_CLOCK[0] = NOVIG_FEE_FROM - timedelta(minutes=1)
    check("Novig has no pregame fee before Dec 1", abs(payout(100, "novig", "nba") - 1.0) < 1e-9)
    FEE_CLOCK[0] = NOVIG_FEE_FROM
    check("Novig taker fee from Dec 1 (0.03 P(1-P))", abs(payout(100, "novig", "nba") - (1 / (0.5 + 0.03 * 0.25) - 1)) < 1e-9)
    FEE_CLOCK[0] = PX_FEE_FROM
    check("ProphetX taker fee from Dec 9 (0.025 P(1-P))", abs(payout(100, "prophetx", "nba") - (1 / (0.5 + 0.025 * 0.25) - 1)) < 1e-9)
    FEE_CLOCK[0] = PX_FEE_FROM - timedelta(minutes=1)
    _ap = dict(test=True, legacy=True, book="hardrockbet", kind="spread", off_main=2.0, ev=0.035, p_fair=0.55, price_prob=0.53)
    check("alt pilot: sportsbook alts 3%+ at 30%+ posted Dec 12-18 only; exchanges / long shots stay logged",
          alt_pilot(_ap, ALT_PILOT_FROM + timedelta(days=1)).get("alt_pilot") and not alt_pilot(_ap, ALT_PILOT_FROM + timedelta(days=1)).get("test")
          and alt_pilot(_ap, ALT_PILOT_TO).get("test") and alt_pilot(dict(_ap, book="novig"), ALT_PILOT_FROM).get("test")
          and alt_pilot(dict(_ap, price_prob=0.25), ALT_PILOT_FROM).get("test") and alt_pilot(dict(_ap, ev=0.025), ALT_PILOT_FROM).get("test")
          and alt_pilot(dict(_ap, off_main=0.0), ALT_PILOT_FROM).get("test"))
    check("bet-now tag: ProphetX 6%+, NBA, moneylines at exchanges only",
          fast_edge(dict(book="prophetx", ev=0.065, sport="ncaab", kind="spread")) and not fast_edge(dict(book="prophetx", ev=0.05, sport="ncaab", kind="spread"))
          and fast_edge(dict(book="novig", ev=0.03, sport="nba", kind="total")) and fast_edge(dict(book="kalshi", ev=0.03, sport="nhl", kind="h2h"))
          and not fast_edge(dict(book="fanduel", ev=0.08, sport="nba", kind="h2h")))
    check("hot window every 10 min from Dec 11 (15 / 10 before)", hot_gap_min(WINDOW_FROM + timedelta(hours=12)) == 10
          and hot_gap_min(WINDOW_FROM + timedelta(days=1, hours=12)) == 10 and hot_gap_min(WINDOW_FROM - timedelta(hours=12)) == HOT_GAP_MIN)
    check("90-min window from Fri Dec 11 (weekend 2h); 4h / 3h before", post_window_h(WINDOW_FROM - timedelta(minutes=1)) == POST_WITHIN_H
          and post_window_h(WINDOW_FROM + timedelta(hours=12)) == HOT_WINDOW_H and post_window_h(WINDOW_FROM + timedelta(days=1, hours=12)) == HOT_WINDOW_H_WEEKEND
          and move_window_h(WINDOW_FROM - timedelta(minutes=1)) == MOVE_WINDOW_H and move_window_h(WINDOW_FROM + timedelta(hours=12)) == HOT_WINDOW_H)
    check("ProphetX 2% of winnings before Dec 9", abs(payout(100, "prophetx", "nba") - 0.98) < 1e-9)
    import futures as _F   # Dec 14 audit: a Kalshi field where most names have no bid is never scaled UP to 100%
    _sel = lambda b, a: dict(bid=b, ask=a, mid=(b + a) / 2, spread=a - b, vol=1, ticker="t")
    _r1 = {r["name"]: r["fair"] for r in _F.price_market("artross", "nhl", {"A": _sel(0.87, 0.91), "B": _sel(0.02, 0.025)}, {})[0]}
    _r2 = {r["name"]: r["fair"] for r in _F.price_market("nhlpres", "nhl", {"A": _sel(0.46, 0.47), "B": _sel(0.40, 0.41), "C": _sel(0.20, 0.21)}, {})[0]}
    _r3 = {r["name"]: r["fair"] for r in _F.price_market("nhlpres", "nhl", {"A": _sel(0.46, 0.47), "B": _sel(0.14, 0.15)}, {})[0]}
    check("futures: partial Kalshi field not inflated; overround still removed",
          abs(_r1["A"] - 0.89) < 1e-6 and abs(sum(_r2.values()) - 1) < 1e-6 and abs(_r3["A"] - 0.465) < 1e-6)
    _ev = {"home_team": "H", "away_team": "A", "bookmakers": [
        {"key": k_, "markets": [{"key": "spreads", "outcomes": [{"name": "H", "point": pt, "price": -113}, {"name": "A", "point": -pt, "price": -109}]}]}
        for k_, pt in (("ballybet", -0.5), ("betrivers", 0.5), ("fanduel", 1.5), ("pinnacle", 1.5))]}
    check("Bally's sign-flipped +-0.5 spread (mirror of BetRivers) is dropped; BetRivers kept",
          [r["book"] for r in quotes(_ev)["spread"]] == ["betrivers", "fanduel", "pinnacle"])
    _sat = datetime(2026, 12, 12, 20, 0, tzinfo=timezone.utc); _mon = datetime(2026, 12, 14, 20, 0, tzinfo=timezone.utc)
    _g = lambda t, m: {"x": {"start": (t + timedelta(minutes=m)).isoformat()}}
    check("swap: weekend ncaab/nba 5-min gap within 45 min of tip only; soccer keeps baseline / closing line only",
          (fast_tip_gap("ncaab", _g(_sat, 30), _sat, 10) == (5 if "ncaab" in FAST_TIP_SPORTS else 10)) and fast_tip_gap("nba", _g(_sat, 60), _sat, 10) == 10
          and fast_tip_gap("nhl", _g(_sat, 30), _sat, 10) == 10 and fast_tip_gap("ncaab", _g(_mon, 30), _mon, 10) == 10
          and fast_tip_gap("ncaab", _g(SWAP_FROM - timedelta(hours=1), 30), SWAP_FROM - timedelta(hours=1), 10) == 10
          and log_only_reasons("epl", ["baseline", "hot window (2 game(s) within 2h)", "closing line", "exchange line move on 1 game(s)"], _sat)
          == ["baseline", "closing line"]
          and log_only_reasons("ncaab", ["hot window (1 game(s) within 2h)"], _sat) == ["hot window (1 game(s) within 2h)"])
    FEE_CLOCK[0] = _fc
    check("american(0.5) = -100/+100", abs(american(0.5)) == 100)
    check("price_str exchange cents", price_str(115, "novig", 0.465).startswith("46.5"))
    g = dict(views={"spread": [[b, w, -4.0, 0.5] for b, w in (("pinnacle", 3), ("fanduel", 1), ("betmgm", 1), ("betrivers", 1))]})
    pa = fair_side("ncaab", "spread", g["views"]["spread"], -4.0, "a")
    pb = fair_side("ncaab", "spread", g["views"]["spread"], -4.0, "b")
    check("fair at the market line = 50%", pa is not None and abs(pa - 0.5) < 1e-6 and abs(pa + pb - 1) < 1e-9)
    p5 = fair_side("ncaab", "spread", g["views"]["spread"], -5.0, "a")
    check("laying an extra point lowers the favorite's chance", p5 is not None and 0.42 < p5 < 0.5)
    t = lambda kind, side, line, hs, as_, sp="nba": grade_result(dict(sport=sp, kind=kind, side=side, line=line), hs, as_)
    check("home -3.5 wins by 4 = win", t("spread", "a", -3.5, 104, 100) == "win")
    check("away +3.5 loses by 4 = loss", t("spread", "b", -3.5, 104, 100) == "loss")
    check("home -4 wins by 4 = push", t("spread", "a", -4.0, 104, 100) == "push")
    check("over 200.5 at 201 = win", t("total", "a", 200.5, 101, 100) == "win")
    check("under 200.5 at 201 = loss", t("total", "b", 200.5, 101, 100) == "loss")
    check("away ML wins", t("h2h", "b", None, 99, 100) == "win")
    check("soccer draw: home ML loses", t("h2h", "a", None, 1, 1, "epl") == "loss")
    check("soccer draw: draw wins", t("h2h", "d", None, 1, 1, "epl") == "win")
    check("soccer: draw loses when home wins", t("h2h", "d", None, 2, 1, "epl") == "loss")
    return bad


def health_report(now):
    """Daily checks on real plays (last 2 days). Returns lines for the morning report; '' items mean all clear."""
    ps = [p for p in fs_recent("scan_plays", "start", (now - timedelta(days=2)).isoformat()) if not p.get("superseded")]
    out, warn = [], 0
    bad = selftest()
    out.append("🩺 **Checks**")
    out.append("✅ math self-test passed" if not bad else f"🚨 math self-test FAILED: {', '.join(bad)} -- alerts are paused")
    warn += bool(bad)
    al = [p for p in ps if p.get("alerted")]
    far = [p for p in al if (p.get("fv") or {}).get("pin") is not None and abs(p["p_fair"] - p["fv"]["pin"]) > 0.06]
    if far:
        warn += 1
        out.append(f"⚠️ {len(far)} alert(s) where our fair price was 6+ points from Pinnacle's -- e.g. "
                   + "; ".join(f"{SPORTS[p['sport']]['label']} {p['label']} ({p['p_fair']:.0%} vs {p['fv']['pin']:.0%})" for p in far[:3]))
    worse = [p for p in al if p.get("clv") is not None and p["clv"] < -0.08]
    if worse:
        warn += 1
        out.append(f"⚠️ {len(worse)} alert(s) closed 8%+ worse than our price (stale or wrong number?) -- e.g. "
                   + "; ".join(f"{SPORTS[p['sport']]['label']} {p['label']} @ {BOOK_NAMES.get(p['book'], p['book'])} ({p['clv']:+.0%})" for p in worse[:3]))
    mism = [p for p in ps if p.get("final_hs") is not None and p.get("result") in ("win", "loss", "push")
            and grade_result(p, p["final_hs"], p["final_as"]) != p["result"]]
    if mism:
        warn += 1
        out.append(f"🚨 {len(mism)} graded result(s) don't match the saved final score -- e.g. "
                   + "; ".join(f"{p['label']} ({p['result']})" for p in mism[:3]))
    nores = [p for p in ps if p.get("result") == "no result"]
    if nores:
        out.append(f"ℹ️ {len(nores)} play(s) couldn't be matched to a final score (not graded)")
    exd = (fs_get("scan_state/health") or {}).get("exchange_disagree") or {}
    if sum(exd.values()) > 0:
        out.append("ℹ️ exchange prices disagreeing by 15+ points (same side): " + ", ".join(f"{k} {v}" for k, v in exd.items() if v))
    recent = [p for p in fs_recent("scan_plays", "start", (now - timedelta(days=14)).isoformat())
              if p.get("alerted") and not p.get("superseded") and p.get("clv") is not None]
    for sport in SPORTS:
        xs = sorted((p for p in recent if p["sport"] == sport), key=lambda p: p["start"])[-50:]
        if len(xs) >= 20 and sum(p["clv"] for p in xs) / len(xs) < -0.005:
            warn += 1
            out.append(f"⚠️ {SPORTS[sport]['label']}: last {len(xs)} alerts are LOSING to the close on average "
                       f"({sum(p['clv'] for p in xs) / len(xs):+.1%}) -- worth a look before betting more of them")
    if warn == 0:
        out.append("✅ no pricing, matching or grading problems found")
    return out


def grade():
    now = datetime.now(timezone.utc)
    back = timedelta(days=4) if os.environ.get("SCAN_GRADE_FULL") else timedelta(hours=20)   # same day + last night
    plays = [p for p in plays_since((now - back).isoformat()) if not p.get("result")
             and p.get("kind") != "future"
             and datetime.fromisoformat(p["start"]) < now - timedelta(hours=float(os.environ.get("SCAN_GRADE_AFTER_H") or 4))]
    cache, done = {}, 0
    for p in plays:
        day = datetime.fromisoformat(p["start"]).astimezone(ET).strftime("%Y-%m-%d")
        key = ("okey", p.get("okey")) if SPORTS[p["sport"]].get("odds_prefix") else (p["sport"], day)
        if key not in cache:
            cache[key] = tennis_finals(p["okey"]) if key[0] == "okey" and p.get("okey") else espn_finals(*key) if key[0] != "okey" else []
        fin = [f for f in cache[key] if any(name_hits(n, p["home"]) or name_hits(p["home"], n) for n in f["home"])
               and any(name_hits(n, p["away"]) or name_hits(p["away"], n) for n in f["away"])]
        if len(fin) != 1:
            if datetime.fromisoformat(p["start"]) < now - timedelta(days=4):
                fs_update(f"scan_plays/{p['_id']}", {"result": "no result"})
            continue
        f = fin[0]
        if (p.get("alerted_at") or p.get("found") or "") >= p["start"]:
            fs_update(f"scan_plays/{p['_id']}", {"result": "void: posted after the start", "graded_at": now.isoformat()})
            continue
        res = grade_result(p, f["hs"], f["as_"])
        try:   # fees as of when the play was found / bet
            FEE_CLOCK[0] = datetime.fromisoformat(p.get("tapped_at") or p.get("alerted_at") or p.get("found"))
        except (TypeError, ValueError):
            FEE_CLOCK[0] = None
        pay = payout(p["odds"], p["book"], p["sport"])
        pl = {"win": pay, "loss": -1.0, "push": 0.0}[res]
        doc = {}
        if p.get("taken"):   # your bet at the price and stake you actually got
            pay_t = payout(p.get("taken_odds") or p["odds"], p.get("taken_book") or p["book"], p["sport"])
            doc["pl_taken_usd"] = round({"win": pay_t, "loss": -1.0, "push": 0.0}[res]
                                        * (p.get("stake_taken") or p.get("stake_usd") or 0), 2)
            if p.get("p_close") is not None:   # strict CLV at YOUR price: vs the sharp no-vig consensus at close
                doc["clv_taken"] = round(p["p_close"] * (1 + pay_t) - 1, 4)
        doc.update(result=res, pl_unit=round(pl, 4), pl_usd=round(pl * (p.get("stake_usd") or 0), 2),
                   clv=round(p["p_close"] * (1 + pay) - 1, 4) if p.get("p_close") is not None else None,
                   clv_pin=round(p["p_close_pin"] * (1 + pay) - 1, 4) if p.get("p_close_pin") is not None else None,
                   graded_at=now.isoformat(), final_hs=f["hs"], final_as=f["as_"])
        fs_update(f"scan_plays/{p['_id']}", doc)   # result fields only: never overwrites newer data with an old copy
        done += 1
    # (reports are on demand now -- 'timing', 'books', 'yday' modes -- so grading reads only what it grades)
    FEE_CLOCK[0] = None
    log(f"graded {done}")
    state_save(now)


def circa_backtest(day, max_credits):
    """Hourly historical snapshots (Circa + Pinnacle only) for one ET day's NBA / CBB plays. For each play: Circa's
    line just before the play was found -> fair chance with Circa alone, Pinnacle alone, the live blend without Circa,
    and the blend with Circa at 3x. Scored against Pinnacle's and the consensus close. Prints counts and CLV only."""
    key = os.environ.get("ODDS_API_KEY")
    d0 = datetime.fromisoformat(day + "T00:00:00").replace(tzinfo=ET)
    ps = [p for p in fs_recent("scan_plays", "start", (d0 - timedelta(hours=6)).astimezone(timezone.utc).isoformat())
          if p.get("sport") in ("nba", "ncaab") and p.get("found") and p.get("fv", {}).get("live") is not None
          and p.get("p_close") is not None and not p.get("superseded")
          and datetime.fromisoformat(p["found"]).astimezone(ET).strftime("%Y-%m-%d") == day
          and p["found"] < p["start"]]
    print(f"plays found on {day} (NBA/CBB) with a fair line and a close: {len(ps)}")
    snaps, spent = {}, 0
    for p in sorted(ps, key=lambda p: p["found"]):
        f = datetime.fromisoformat(p["found"]).astimezone(timezone.utc)
        hr = f.replace(minute=0, second=0, microsecond=0)   # the hourly snapshot at or before the find: no look-ahead
        k = (p["sport"], hr)
        if k in snaps:
            continue
        if spent >= max_credits:
            print(f"credit limit {max_credits} reached -- stopping pulls")
            break
        r = requests.get(f"{ODDS.rsplit('/sports', 1)[0]}/historical/sports/{SPORTS[p['sport']]['odds']}/odds", timeout=60, params=dict(
            apiKey=key, date=hr.strftime("%Y-%m-%dT%H:%M:%SZ"), bookmakers="circasports,pinnacle",
            markets="h2h,spreads,totals", oddsFormat="american"))
        c = int(r.headers.get("x-requests-last") or 0)
        spent += c
        if not snaps:
            print(f"first snapshot cost {c} credits (status {r.status_code})")
            if c > 60 or not r.ok:
                print("unexpected cost or error -- stopping:", r.text[:200].replace(key or "?", "***"))
                break
        snaps[k] = {e["id"]: e for e in ((r.json() or {}).get("data") or [])} if r.ok else {}
    print(f"snapshots {len(snaps)}, credits spent {spent}")
    W_REST = 12.0   # approx. total weight of the other books in the live blend (Pinnacle 3 + exchanges + sportsbooks)
    rows = []
    for p in ps:
        hr = datetime.fromisoformat(p["found"]).astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        ev = (snaps.get((p["sport"], hr)) or {}).get(p["event_id"])
        if not ev:
            continue
        q = quotes(ev).get(p["kind"]) or []
        vc = [r_ for r_ in fair_views(p["sport"], p["kind"], [x for x in q if x["book"] == "circasports"])]
        vp = [r_ for r_ in fair_views(p["sport"], p["kind"], [x for x in q if x["book"] == "pinnacle"])]
        pc = fair_side(p["sport"], p["kind"], vc, p["line"], p["side"], only="circasports") if vc else None
        if pc is None:
            continue
        pp = fair_side(p["sport"], p["kind"], vp, p["line"], p["side"], only="pinnacle") if vp else None
        live = p["fv"]["live"]
        rows.append(dict(p=p, circa=pc, pin_then=pp, nocirca=live, withcirca=(W_REST * live + 3 * pc) / (W_REST + 3)))
    print(f"plays with a Circa line at the time: {len(rows)}")
    if not rows:
        return
    pay = lambda p: payout(p["odds"], p["book"], p["sport"])
    print("method / avg miss vs Pinnacle close / 2%+ picks / beat Pinnacle close / CLV vs Pinnacle close / CLV vs consensus close")
    for m in ("withcirca", "nocirca", "circa", "pin_then"):
        ys = [x for x in rows if x[m] is not None and x["p"].get("p_close_pin") is not None]
        if not ys:
            continue
        miss = sum(abs(x[m] - x["p"]["p_close_pin"]) for x in ys) / len(ys)
        picks = [x for x in ys if x[m] * (1 + pay(x["p"])) - 1 >= 0.02]
        cp = [x["p"]["p_close_pin"] * (1 + pay(x["p"])) - 1 for x in picks]
        cc = [x["p"]["p_close"] * (1 + pay(x["p"])) - 1 for x in picks]
        print(f"  {m:10s} {len(ys):4d} plays  miss {miss * 100:4.2f} pts  picks {len(picks):4d}"
              + (f"  beat {sum(c > 0 for c in cp) / len(cp):4.0%}  CLV {sum(cp) / len(cp):+.2%}  vs consensus {sum(cc) / len(cc):+.2%}" if cp else ""))
    both = [x for x in rows if x["p"].get("p_close_pin") is not None]
    closer = sum(abs(x["withcirca"] - x["p"]["p_close_pin"]) < abs(x["nocirca"] - x["p"]["p_close_pin"]) for x in both)
    print(f"with Circa closer to the Pinnacle close on {closer}/{len(both)} plays")
    for sp in ("nba", "ncaab"):
        ys = [x for x in both if x["p"]["sport"] == sp]
        if ys:
            mw = sum(abs(x["withcirca"] - x["p"]["p_close_pin"]) for x in ys) / len(ys)
            mn = sum(abs(x["nocirca"] - x["p"]["p_close_pin"]) for x in ys) / len(ys)
            print(f"  {SPORTS[sp]['label']}: {len(ys)} plays, miss with Circa {mw * 100:.2f} pts vs without {mn * 100:.2f} pts")


SHARP_STUDY = {   # snapshot times (ET) for the Circa vs Pinnacle study -- last week's slates
    "nfl": ["2026-11-17 12:00", "2026-11-18 12:00", "2026-11-19 12:00", "2026-11-19 19:30", "2026-11-20 12:00",
            "2026-11-21 12:00", "2026-11-22 09:00", "2026-11-22 11:00", "2026-11-22 12:30", "2026-11-22 12:55",
            "2026-11-22 14:30", "2026-11-22 16:00", "2026-11-22 16:20", "2026-11-22 18:30", "2026-11-22 20:10",
            "2026-11-23 12:00", "2026-11-23 18:00", "2026-11-23 20:10"],
    "ncaaf": ["2026-11-17 12:00", "2026-11-18 12:00", "2026-11-19 12:00", "2026-11-20 12:00", "2026-11-21 08:00",
              "2026-11-21 10:00", "2026-11-21 11:55", "2026-11-21 13:30", "2026-11-21 15:25", "2026-11-21 17:00",
              "2026-11-21 19:25", "2026-11-21 21:00", "2026-11-21 22:25"],
}


def sharp_study(sport, max_credits):
    """Circa vs Pinnacle on one slate (no plays needed): at each snapshot, each book's no-vig chance for every game
    and market, priced at the game's closing line; scored against the close (last snapshot before kickoff) of
    the two books averaged. Plus who moved first when a spread or total changed. Counts and errors only."""
    key = os.environ.get("ODDS_API_KEY")
    base = ODDS.rsplit("/sports", 1)[0]
    snaps, spent = [], 0
    for t_et in SHARP_STUDY[sport]:
        t = datetime.fromisoformat(t_et).replace(tzinfo=ET).astimezone(timezone.utc)
        if spent >= max_credits:
            print("credit limit reached"); break
        r = requests.get(f"{base}/historical/sports/{SPORTS[sport]['odds']}/odds", timeout=60, params=dict(
            apiKey=key, date=t.strftime("%Y-%m-%dT%H:%M:%SZ"), bookmakers="circasports,pinnacle",
            markets="spreads,totals", oddsFormat="american"))
        c = int(r.headers.get("x-requests-last") or 0)
        spent += c
        if not snaps:
            print(f"first snapshot cost {c} credits (status {r.status_code})")
            if c > 40 or not r.ok:
                print("unexpected -- stopping"); return
        snaps.append((t, {e["id"]: e for e in ((r.json() or {}).get("data") or [])} if r.ok else {}))
    print(f"{SPORTS[sport]['label']}: {len(snaps)} snapshots, {spent} credits")
    # per game: timeline of (time, kind, book) -> [book, w, line, q] views
    games = {}
    for t, evs in snaps:
        for gid, ev in evs.items():
            start = datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00"))
            if t >= start:
                continue
            q = quotes(ev)
            for kind in ("spread", "total"):
                for bk in ("circasports", "pinnacle"):
                    v = fair_views(sport, kind, [x for x in q.get(kind, []) if x["book"] == bk])
                    if v:
                        games.setdefault(gid, {"start": start, "tl": []})["tl"].append((t, kind, bk, v))
    def at_line(v, line):   # a book's no-vig chance for side A, moved to `line` with the sport's normal spread
        bk_, w_, l0, q0 = min(v, key=lambda x: abs(x[2] - line))
        return mover(sport, kind, l0, q0)(line)
    rows, first = [], {"circasports": 0, "pinnacle": 0, "together": 0}
    for gid, g in games.items():
        for kind in ("spread", "total"):
            tl = sorted([x for x in g["tl"] if x[1] == kind], key=lambda x: x[0])
            last = {}
            for t, _, bk, v in tl:
                last[bk] = (t, v)
            if len(last) < 2 or any((g["start"] - last[b][0]).total_seconds() > 3 * 3600 for b in last):
                continue   # need both books' close within 3h of kickoff
            cl = last["pinnacle"][1][0][2]   # Pinnacle's closing line: the point everything is priced at
            close = sum(at_line(last[b][1], cl) for b in last) / 2
            for t, _, bk, v in tl:
                hrs = (g["start"] - t).total_seconds() / 3600
                if hrs < 0.5:
                    continue
                rows.append((bk, hrs, abs(at_line(v, cl) - close)))
            # who moved first: the first snapshot where each book's main line differs from its first line
            moved = {}
            for bk in ("circasports", "pinnacle"):
                seq = [(t, v[0][2]) for t, _, b, v in tl if b == bk]
                if seq:
                    t0 = next((t for t, l in seq if abs(l - seq[0][1]) >= 0.5), None)
                    if t0:
                        moved[bk] = t0
            if len(moved) == 2:
                d = (moved["circasports"] - moved["pinnacle"]).total_seconds()
                first["together" if d == 0 else "circasports" if d < 0 else "pinnacle"] += 1
    print("how far each book's line was from the close (avg of both closes), by hours before kickoff -- lower is sharper:")
    for lo, hi in ((24, 999), (6, 24), (1, 6), (0.5, 1)):
        cells = []
        for bk in ("circasports", "pinnacle"):
            ys = [e for b, h, e in rows if b == bk and lo <= h < hi]
            cells.append(f"{BOOK_NAMES.get(bk, 'Pinnacle')} {sum(ys) / len(ys) * 100:.2f} pts (n={len(ys)})" if ys else f"{bk} -")
        print(f"  {lo:>4}-{hi if hi < 999 else '+'}h: " + " | ".join(cells))
    print(f"line moves (0.5+ pts): Circa first {first['circasports']}, Pinnacle first {first['pinnacle']}, "
          f"same snapshot {first['together']}")


def circa_report(ps):
    """The Circa weight test per sport: live (Circa 3x) vs Circa 1x vs no Circa -- CLV of each one's 2%+ picks."""
    xs = [p for p in ps if (p.get("fv") or {}).get("nocirca") is not None and p.get("p_close_pin") is not None]
    out = ["  Circa weight test (2%+ picks under each method: count / beat Pinnacle close / CLV vs Pinnacle / vs consensus)"]
    for sp in sorted({p["sport"] for p in xs}):
        ys = [p for p in xs if p["sport"] == sp]
        bits = []
        for v, lab in (("circa3x", "3x"), ("circa1x", "1x"), ("nocirca", "none")):
            pk = [p for p in ys if v in p["fv"] and p["fv"][v] * (1 + payout(p["odds"], p["book"], p["sport"])) - 1 >= 0.02]
            cp = [p["p_close_pin"] * (1 + payout(p["odds"], p["book"], p["sport"])) - 1 for p in pk]
            cc = [p["p_close"] * (1 + payout(p["odds"], p["book"], p["sport"])) - 1 for p in pk if p.get("p_close") is not None]
            bits.append(f"{lab} {len(pk)}" + (f" {sum(c > 0 for c in cp) / len(cp):.0%} {sum(cp) / len(cp):+.2%}" if cp else "")
                        + (f"/{sum(cc) / len(cc):+.2%}" if cc else ""))
        out.append(f"  {SPORTS[sp]['label']:5s} {len(ys):4d} plays | " + " | ".join(bits))
    return out


def book_report(ps):
    """Sharpness by book and sport, from each book's own no-vig chance at alert time (logged per play): how far it was
    from Pinnacle's close and from the consensus close (lower = sharper), and Brier score vs the actual result."""
    xs = [p for p in ps if p.get("bv") and p.get("result") in ("win", "loss")]
    if len(xs) < 20:
        return [f"  book sharpness: {len(xs)} graded plays with per-book prices so far (logging started Nov 28)"]
    out = ["  book sharpness (per sport): book / plays / miss vs Pinnacle close / miss vs consensus close / Brier vs result"]
    for sp in SPORTS:
        ys = [p for p in xs if p.get("sport") == sp]
        if len(ys) < 20:
            continue
        rows = []
        for bk in sorted({b for p in ys for b in p["bv"]}):
            zs = [p for p in ys if bk in p["bv"]]
            if len(zs) < 15:
                continue
            mp = [abs(p["bv"][bk] - p["p_close_pin"]) for p in zs if p.get("p_close_pin") is not None]
            mc = [abs(p["bv"][bk] - p["p_close"]) for p in zs if p.get("p_close") is not None]
            br = sum((p["bv"][bk] - (p["result"] == "win")) ** 2 for p in zs) / len(zs)
            rows.append((sum(mp) / len(mp) if mp else 9, bk, len(zs), mp, mc, br))
        if rows:
            out.append(f"  {SPORTS[sp]['label']}")
            for m_, bk, n, mp, mc, br in sorted(rows):
                out.append(f"    {BOOK_NAMES.get(bk, bk):12s} {n:4d}  "
                           + (f"{sum(mp) / len(mp) * 100:5.2f} pts" if mp else "   -    ") + "  "
                           + (f"{sum(mc) / len(mc) * 100:5.2f} pts" if mc else "   -    ") + f"  {br:.4f}")
    return out


def fair_report(ps):
    """Which fair-line method best predicts Pinnacle's no-vig close, and whose 2%+ picks beat it most."""
    xs = [p for p in ps if p.get("fv") and p.get("p_close_pin") is not None]
    if len(xs) < 10:
        return [f"  fair-line test: {len(xs)} plays with variants + Pinnacle close so far"]
    out = ["  fair-line test (truth = Pinnacle no-vig close): method / plays / avg miss / 2%+ picks / beat close / CLV"
           " / CLV vs consensus close"]
    for v in ("live", "circa3x", "circa1x", "nocirca", "circa", "pin", "equal", "fresh", "exblend", "noex", "ex1x"):
        ys = [p for p in xs if v in p["fv"]]
        if not ys:
            continue
        miss = sum(abs(p["fv"][v] - p["p_close_pin"]) for p in ys) / len(ys)
        picks = [p for p in ys if p["fv"][v] * (1 + payout(p["odds"], p["book"], p["sport"])) - 1 >= 0.02]
        clv = [p["p_close_pin"] * (1 + payout(p["odds"], p["book"], p["sport"])) - 1 for p in picks]
        cc = [p["p_close"] * (1 + payout(p["odds"], p["book"], p["sport"])) - 1 for p in picks if p.get("p_close") is not None]
        out.append(f"  {v:8s} {len(ys):5d}  {miss * 100:5.2f} pts  {len(picks):4d}"
                   + (f"  {sum(c > 0 for c in clv) / len(clv):5.0%}  {sum(clv) / len(clv):+6.2%}" if clv else "")
                   + (f"  {sum(cc) / len(cc):+6.2%}" if cc else ""))
    return out


def timing_report(now, days=30):
    """CLV by how far before the start each play was found -- posted and log-only plays (totals only)."""
    ps = [p for p in fs_recent("scan_plays", "start", (now - timedelta(days=days)).isoformat())
          if p.get("clv") is not None and not p.get("superseded") and p.get("found")]
    if not ps:
        return "timing: no graded plays with a closing line yet"
    out = ["timing (last 30 days): hours before start found / plays / avg CLV / beat close / record"]
    for lo, hi in ((0, 1), (1, 3), (3, 6), (6, 12), (12, 24), (24, 999)):
        xs = [p for p in ps if lo <= (datetime.fromisoformat(p["start"]) - datetime.fromisoformat(p["found"])).total_seconds() / 3600 < hi]
        if xs:
            w = sum(p["result"] == "win" for p in xs); l_ = sum(p["result"] == "loss" for p in xs)
            out.append(f"  {lo:>2}-{hi:<3}h {len(xs):5d}  {sum(p['clv'] for p in xs) / len(xs):+6.2%}  "
                       f"{sum(p['clv'] > 0 for p in xs) / len(xs):5.0%}  {w}-{l_}")
    hrs = lambda p: (datetime.fromisoformat(p["start"]) - datetime.fromisoformat(p["found"])).total_seconds() / 3600
    for sport in SPORTS:   # by sport: under / over 6 and 12 hours (NHL moves late on goalies, NFL early in the week...)
        xs = [p for p in ps if p.get("sport") == sport]
        if len(xs) < 5:
            continue
        cells = []
        for lo, hi in ((0, 6), (6, 12), (12, 999)):
            ys = [p for p in xs if lo <= hrs(p) < hi]
            cells.append(f"{lo}-{hi if hi < 999 else '+'}h: {len(ys)} @ {sum(p['clv'] for p in ys) / len(ys):+.1%}" if ys else f"{lo}-{hi if hi < 999 else '+'}h: -")
        out.append(f"  {SPORTS[sport]['label']:10s} " + " | ".join(cells))
    graded = [p for p in fs_recent("scan_plays", "start", (now - timedelta(days=days)).isoformat())
              if p.get("result") in ("win", "loss", "push") and not p.get("superseded")]
    out += fair_report(graded) + circa_report(graded) + book_report(graded)
    # every edge size: posted alerts and logged tests (1-2% under the bar, 12-30% over the cap)
    out.append("  edge size: plays / avg CLV / beat close / record   (posted = alerts; logged = tests, never posted)")
    for lo, hi in ((0.01, 0.02), (0.02, 0.04), (0.04, 0.07), (0.07, 0.12), (0.12, 0.30)):
        for label, sub in (("posted", [p for p in ps if p.get("alerted")]), ("logged", [p for p in ps if p.get("test")])):
            xs = [p for p in sub if lo <= (p.get("ev") or 0) < hi]
            if xs:
                w = sum(p["result"] == "win" for p in xs); l_ = sum(p["result"] == "loss" for p in xs)
                out.append(f"  EV {lo:>4.0%}-{hi:<4.0%} {label:6s} {len(xs):4d}  {sum(p['clv'] for p in xs) / len(xs):+6.2%}  "
                           f"{sum(p['clv'] > 0 for p in xs) / len(xs):5.0%}  {w}-{l_}")
    # the sharp-market test: 1%-to-bar plays (logged only), by sport and EV band
    for sport in TEST_SPORTS:
        for lo, hi in ((0.01, 0.02), (0.02, 0.03), (0.03, 1)):
            xs = [p for p in ps if p.get("sport") == sport and lo <= (p.get("ev") or 0) < hi
                  and (p.get("test") or (lo >= 0.03 and p.get("alerted")))]
            if xs:
                w = sum(p["result"] == "win" for p in xs); l_ = sum(p["result"] == "loss" for p in xs)
                out.append(f"  test {SPORTS[sport]['label']:4s} EV {lo:.0%}-{hi if hi < 1 else 99:.0%} {len(xs):4d}  "
                           f"{sum(p['clv'] for p in xs) / len(xs):+6.2%}  {sum(p['clv'] > 0 for p in xs) / len(xs):5.0%}  {w}-{l_}")
    # main line vs alternate lines (points from Pinnacle's line when found)
    for lo, hi, name in ((0, 0.01, "main line"), (0.01, 1.01, "alt 0.5-1 pt"), (1.01, 3.01, "alt 1.5-3 pts"), (3.01, 99, "alt 3+ pts")):
        xs = [p for p in ps if p.get("kind") != "h2h" and lo <= (p.get("off_main") or 0) < hi and "off_main" in p]
        if xs:
            w = sum(p["result"] == "win" for p in xs); l_ = sum(p["result"] == "loss" for p in xs)
            out.append(f"  {name:14s} {len(xs):4d}  {sum(p['clv'] for p in xs) / len(xs):+6.2%}  "
                       f"{sum(p['clv'] > 0 for p in xs) / len(xs):5.0%}  {w}-{l_}")
    # per-sport posting windows can be set with SCAN_POST_WITHIN_<SPORT> once this says so
    for label, sub in (("posted", [p for p in ps if p.get("alerted")]), ("logged only", [p for p in ps if p.get("shadow")])):
        if sub:
            out.append(f"  {label:12s} {len(sub):5d}  {sum(p['clv'] for p in sub) / len(sub):+6.2%}  "
                       f"{sum(p['clv'] > 0 for p in sub) / len(sub):5.0%}")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["testalert", "movesreport", "gradenow", "paperreport", "deepdive", "variants", "calib", "teamprobe", "watchdog", "soccerprobe", "sharpprobe", "closefix", "whatif", "jrimport", "betfile", "sweat", "boostparlay", "scoreparlay", "parlaycheck", "mgmboost", "fdboost", "promo", "watch", "pull", "grade", "books", "cbbbooks", "taken", "cfbrecord", "timing", "day",
                                     "altprobe", "fields", "pxprobe", "mybooks", "listen", "yday", "whygone", "bookprobe", "circatest", "sharpstudy", "futprobe", "futhist", "futclv", "pullprobe", "futures"])
    ap.add_argument("sport", nargs="?", default="")
    ap.add_argument("--minutes", type=float, default=330)
    ap.add_argument("--sports", default=os.environ.get("SCAN_SPORTS") or ",".join(SPORTS))
    a = ap.parse_args()
    sports = [s for s in (a.sport or a.sports).split(",") if s in SPORTS]
    if a.mode == "grade":
        grade()
        try:
            morning_report(datetime.now(timezone.utc))
        except Exception as e:  # noqa: BLE001
            log(f"morning report failed: {type(e).__name__}: {str(e)[:100]}")
        return
    if a.mode == "yday":   # yesterday (ET) in one look -- counts, records, CLV; no dollar amounts (public log)
        now = datetime.now(timezone.utc)
        yd = (now.astimezone(ET) - timedelta(days=1)).strftime("%Y-%m-%d")
        ps = [x for x in fs_recent("scan_plays", "start", (now - timedelta(days=3)).isoformat())
              if not x.get("superseded") and datetime.fromisoformat(x["start"]).astimezone(ET).strftime("%Y-%m-%d") == yd]
        res = lambda x, mine: (x.get("result_taken") or x.get("result")) if mine else x.get("result")
        def line(lab, xs, mine=False):
            g_ = [x for x in xs if res(x, mine) in ("win", "loss", "push")]
            w = sum(res(x, mine) == "win" for x in g_); l_ = sum(res(x, mine) == "loss" for x in g_)
            ex = sum(x.get("p_fair") or 0 for x in g_ if res(x, mine) != "push")
            cv = [c for c in ((x.get("clv_taken") if mine else x.get("clv")) for x in g_) if c is not None]
            cp = [x["clv_pin"] for x in g_ if x.get("clv_pin") is not None] if not mine else []
            roi_d = [x for x in g_ if (x.get("stake_taken") or x.get("stake_usd"))]
            st_ = sum((x.get("stake_taken") if mine else x.get("stake_usd")) or 0 for x in roi_d)
            pl = sum(((x.get("pl_taken_usd") if mine else x.get("pl_usd")) or 0) for x in roi_d)
            print(f"{lab:22s} {len(xs):3d} plays, graded {len(g_)}: {w}-{l_} (fair line expected {ex:.1f} wins), "
                  f"ROI {pl / st_ if st_ else 0:+.1%}"
                  + (f", beat close {sum(c > 0 for c in cv)}/{len(cv)} avg CLV {sum(cv) / len(cv):+.2%}" if cv else ", no closes")
                  + (f", vs Pinnacle close {sum(cp) / len(cp):+.2%}" if cp else ""))
        print(f"day: {yd}")
        mine = [x for x in ps if x.get("taken")]
        line("your bets", mine, True)
        for k in ("h2h", "spread", "total"):
            line(f"  your {k}", [x for x in mine if x["kind"] == k], True)
        line("  your main line", [x for x in mine if not x.get("off_main")], True)
        line("  your off-main <3", [x for x in mine if 0 < (x.get("off_main") or 0) < 3], True)
        line("  your off-main 3+", [x for x in mine if (x.get("off_main") or 0) >= 3], True)
        post = [x for x in ps if x.get("alerted")]
        line("all alerts", post)
        for s_ in sorted({x["sport"] for x in post}):
            line(f"  alerts {SPORTS[s_]['label']}", [x for x in post if x["sport"] == s_])
        line("logged tests (1-2%)", [x for x in ps if x.get("test")])
        line("DraftKings (log-only)", [x for x in ps if x.get("book") == "draftkings"])
        return
    if a.mode == "listen":
        return listen(a.minutes)
    if a.mode == "mybooks":   # your logged bets by book -> Discord only (dollar amounts stay out of this public log)
        now = datetime.now(timezone.utc)
        ps = [x for x in fs_recent("scan_plays", "start", (now - timedelta(days=30)).isoformat())
              if x.get("taken") and not x.get("superseded")]
        lines = ["\u200b", "# 📒 Your bets by book", f"-# {datetime.now(ET).strftime('%A %b %-d')} · last 30 days · everything you tapped Bet it on", "",
                 "### By book"]
        tb = lambda x: x.get("taken_book") or x["book"]   # where you actually placed it
        for bk in sorted({tb(x) for x in ps}, key=lambda b: -sum(1 for x in ps if tb(x) == b)):
            xs = [x for x in ps if tb(x) == bk]
            done = [x for x in xs if (x.get("result_taken") or x.get("result")) in ("win", "loss", "push")]
            open_ = [x for x in xs if x not in done]
            res = lambda x: x.get("result_taken") or x.get("result")
            stake = lambda x: x.get("stake_taken") or x.get("stake_usd") or 0
            ct = [x["clv_taken"] for x in done if x.get("clv_taken") is not None]
            lines.append(f"• **{BOOK_NAMES.get(bk, bk)}:** {len(xs)} bets · settled {sum(res(x) == 'win' for x in done)}-"
                         f"{sum(res(x) == 'loss' for x in done)} · {sum(x.get('pl_taken_usd') or 0 for x in done):+,.2f} "
                         f"on ${sum(stake(x) for x in done):,.0f} staked · open {len(open_)} (${sum(stake(x) for x in open_):,.0f} riding)"
                         + (f" · beat the sharp close {sum(c > 0 for c in ct)}/{len(ct)} (avg {sum(ct) / len(ct):+.1%})" if ct else ""))
            st_ = sum(stake(x) for x in done)
            print(f"{BOOK_NAMES.get(bk, bk)}: {len(xs)} bets, settled {sum(res(x) == 'win' for x in done)}-"
                  f"{sum(res(x) == 'loss' for x in done)}, ROI {(sum(x.get('pl_taken_usd') or 0 for x in done) / st_ if st_ else 0):+.1%}, "
                  f"open {len(open_)} ({sum(stake(x) for x in open_) / max(1, st_ + sum(stake(x) for x in open_)):.0%} of money staked)"
                  + (f", beat close {sum(c > 0 for c in ct)}/{len(ct)} avg {sum(ct) / len(ct):+.1%}" if ct else ", no CLV yet"))
        done_all = [x for x in ps if (x.get("result_taken") or x.get("result")) in ("win", "loss")]
        def wl(xs):
            r_ = lambda x: x.get("result_taken") or x.get("result")
            ex_ = sum(x.get("p_fair") or 0 for x in xs)
            return f"{sum(r_(x) == 'win' for x in xs)}-{sum(r_(x) == 'loss' for x in xs)} (fair line expected {ex_:.1f} wins)"
        cuts = [("Moneylines", [x for x in done_all if x["kind"] == "h2h"]), ("Spreads", [x for x in done_all if x["kind"] == "spread"]),
                ("Totals", [x for x in done_all if x["kind"] == "total"]),
                ("Main line", [x for x in done_all if not x.get("off_main")]), ("Off the main line", [x for x in done_all if x.get("off_main")])]
        lines += ["", "### Settled, by type"]
        lines += [f"• **{k}:** {wl(v)}" for k, v in cuts if v]
        lines += ["", "━━━━━━━━━━━━━━━━━━━━", "\u200b"]
        print("by type:", " | ".join(f"{k} {wl(v)}" for k, v in cuts if v))
        report_send("\n".join(lines))
        return print(f"posted to Discord ({len(ps)} bets)")
    if a.mode == "whygone":   # an alert marked Gone: what the free feeds show for that game right now (lines only, no prices)
        now = datetime.now(timezone.utc)
        team = os.environ.get("SCAN_SPORTS") or a.sport or ""   # the team name rides in the sports box
        ps = [x for x in fs_recent("scan_plays", "start", (now - timedelta(hours=8)).isoformat())
              if x.get("alerted") and team.lower() in (x["home"] + " " + x["away"]).lower()]
        for x in ps:
            print(f"alert: {x['label']} @ {x['book']} kind={x['kind']} side={x['side']} line={x.get('line')} "
                  f"status={x.get('status')} gone_at={x.get('gone_at')} sup={x.get('superseded')} start={x['start']}")
        for sp in {x["sport"] for x in ps}:
            games = fair_doc(sp).get("games") or {}
            gids = {x["event_id"] for x in ps if x["sport"] == sp}
            gs = {k: v for k, v in games.items() if k in gids}
            print(f"[{sp}] saved games matched: {len(gs)} of {len(gids)}")
            q = exchange_quotes(sp, gs)
            for bk in sorted({y["book"] for y in q}):
                for kd in ("h2h", "spread", "total"):
                    ls = sorted({(y["side"], y["line"]) for y in q if y["book"] == bk and y["kind"] == kd},
                                key=lambda t: (t[0], t[1] or 0))
                    if ls:
                        print(f"  {bk} {kd}: {ls}")
        return
    if a.mode == "futures":   # daily futures board + alerts (posts once a day; 'force' in the sports box reruns)
        import futures
        if os.environ.get("SCAN_SPORTS") == "clean":
            return futures.cleanup()
        if os.environ.get("SCAN_SPORTS") == "board":   # redraw the board from today's archived prices: 0 credits, no alerts
            os.environ["FUT_REUSE_DIR"] = "oa"
            import importlib
            importlib.reload(futures)
            return futures.run(force=True)
        return futures.run(force=(os.environ.get("SCAN_SPORTS") == "force"))
    if a.mode == "pullprobe":   # why a pull came back empty: events and which books are on them (counts only)
        key = os.environ.get("ODDS_API_KEY")
        now = datetime.now(timezone.utc)
        sp_ = (os.environ.get("SCAN_SPORTS") or "ncaab").split(",")[0]
        for label, bks in (("current books", ",".join(BOOKS)), ("pinnacle only", "pinnacle")):
            r = requests.get(f"{ODDS}/{SPORTS[sp_]['odds']}/odds", timeout=60, params=dict(
                apiKey=key, bookmakers=bks, markets="h2h", oddsFormat="american",
                commenceTimeFrom=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                commenceTimeTo=(now + timedelta(hours=HOURS_AHEAD)).strftime("%Y-%m-%dT%H:%M:%SZ")))
            evs = r.json() if r.ok else []
            cnt = {}
            for e in evs if isinstance(evs, list) else []:
                for b in e.get("bookmakers", []):
                    cnt[b["key"]] = cnt.get(b["key"], 0) + 1
            print(f"{label}: status {r.status_code}, credits {r.headers.get('x-requests-last')}, events "
                  f"{len(evs) if isinstance(evs, list) else evs}, games per book {cnt}")
            if not r.ok:
                print("  body:", r.text[:200].replace(key, "***"))
        return
    if a.mode == "futclv":   # futures alerts: has the board's fair line moved toward them since? (trophy room)
        import futures
        return futures.clv_report()
    if a.mode == "futhist":   # owner (Dec 6, "run it"): last season's futures odds for the fair-price backtest -> private
        # archive only (paid odds never in this log). 24 snapshots x 4 regions x 10 = ~960 credits, once.
        import gzip
        key = os.environ.get("ODDS_API_KEY")
        plan = {"americanfootball_nfl_super_bowl_winner": ["2025-10-15", "2025-11-15", "2025-12-06", "2026-01-01", "2026-01-15", "2026-02-01"],
                "americanfootball_ncaaf_championship_winner": ["2025-10-15", "2025-11-01", "2025-11-15", "2025-12-01", "2025-12-08", "2026-01-01"],
                "basketball_nba_championship_winner": ["2025-12-06", "2026-01-15", "2026-02-15", "2026-03-15"],
                "icehockey_nhl_championship_winner": ["2025-12-06", "2026-01-15", "2026-02-15", "2026-03-15"]}
        out_dir = os.path.join(ARCHIVE_DIR, datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        os.makedirs(out_dir, exist_ok=True)
        spent = 0
        for okey, days in plan.items():
            for d in days:
                path = os.path.join(out_dir, f"futhist_{okey}_{d}.json.gz")
                r = requests.get(f"https://api.the-odds-api.com/v4/historical/sports/{okey}/odds", timeout=60, params=dict(
                    apiKey=key, regions="us,us2,us_ex,eu", markets="outrights", oddsFormat="american", date=f"{d}T17:00:00Z"))
                c = int(r.headers.get("x-requests-last") or 0)
                spent += c
                if not r.ok:
                    log(f"futhist {okey} {d}: HTTP {r.status_code}")
                    continue
                js = r.json()
                with gzip.open(path, "wt") as fh:
                    json.dump(js, fh)
                ev = js.get("data") or []
                log(f"futhist {okey} {d}: {len(ev)} event(s), {len({b['key'] for e in ev for b in e.get('bookmakers', [])})} books, {c} credits")
        log(f"futhist: {spent} credits; used this month {r.headers.get('x-requests-used')}")
        return
    if a.mode == "futprobe":   # futures (outright) markets on the Odds API and which books price them (keys/counts only)
        key = os.environ.get("ODDS_API_KEY")
        sp = requests.get(f"{ODDS}", params=dict(apiKey=key, all="true"), timeout=30).json()   # free call
        outs = [x for x in sp if x.get("has_outrights")]
        print(f"outright markets listed: {len(outs)}")
        for x in outs:
            print(f"  {x['key']:45s} active={x.get('active')}  {x.get('title')}")
        want = [x["key"] for x in outs if x.get("active") and re.search(
            r"golf_|super_bowl|nfl_super|ncaaf_championship|ncaab_championship|nba_championship|nhl_championship|stanley", x["key"])]
        for k_ in want[:8]:
            r = requests.get(f"{ODDS}/{k_}/odds", timeout=60, params=dict(
                apiKey=key, regions="us,us2,us_ex,eu", markets="outrights", oddsFormat="american"))
            evs = r.json() if r.ok else []
            bks = sorted({b["key"] for e in evs for b in e.get("bookmakers", [])})
            n_out = max((len(m.get("outcomes", [])) for e in evs for b in e.get("bookmakers", []) for m in b.get("markets", [])),
                        default=0)
            print(f"{k_}: credits {r.headers.get('x-requests-last')}, outcomes up to {n_out}, books: {', '.join(bks)}")
        return
    if a.mode == "sharpstudy":
        for sp in (os.environ.get("SCAN_SPORTS") or "nfl,ncaaf").split(","):
            sharp_study(sp, int(os.environ.get("CIRCA_MAX_CREDITS", "800")))
        return
    if a.mode == "circatest":   # one-day backtest: would Circa in the fair line have found better plays? (counts only)
        for d_ in (os.environ.get("SCAN_SPORTS") or "2026-11-23").split(","):
            circa_backtest(d_.strip(), int(os.environ.get("CIRCA_MAX_CREDITS", "1000")))
        return
    if a.mode == "bookprobe":   # every bookmaker the Odds API offers on NFL games (keys only, ~5 credits, no Firestore)
        key = os.environ.get("ODDS_API_KEY")
        r = requests.get(f"{ODDS}/americanfootball_nfl/odds", timeout=60,
                         params=dict(apiKey=key, regions="us,us2,us_ex,eu,uk,au", markets="h2h", oddsFormat="american"))
        print("status", r.status_code, "credits this call", r.headers.get("x-requests-last"),
              "account used", r.headers.get("x-requests-used"))
        bks = {}
        for e in r.json() if r.ok else []:
            for b in e.get("bookmakers", []):
                bks[b["key"]] = b.get("title")
        for k_, t_ in sorted(bks.items()):
            print(f"  {k_:22s} {t_}")
        print("circa offered:", any("circa" in (k_ + str(t_)).lower() for k_, t_ in bks.items()))
        print("bookmaker.eu offered:", any(k_.startswith("bookmaker") or "bookmaker" in str(t_).lower() for k_, t_ in bks.items()))
        return
    if a.mode == "pxprobe":
        return px_probe()
    if a.mode == "altprobe":   # which books return alternate spreads / totals (counts only), ~2 credits per sport
        key = os.environ["ODDS_API_KEY"]
        for sk in ("basketball_nba", "icehockey_nhl", "americanfootball_nfl", "basketball_ncaab", "soccer_epl"):
            evs = requests.get(f"{ODDS}/{sk}/events", params=dict(apiKey=key), timeout=30).json()
            evs = [e for e in evs if e["commence_time"] > datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")]
            if not evs:
                print(sk, "no upcoming events"); continue
            e = evs[0]
            r = requests.get(f"{ODDS}/{sk}/events/{e['id']}/odds", timeout=30, params=dict(
                apiKey=key, bookmakers=",".join(BOOKS + ["kalshi", "polymarket"]), oddsFormat="american",
                markets="alternate_spreads,alternate_totals"))
            print(sk, "status", r.status_code, "credits", r.headers.get("x-requests-last"))
            if r.status_code != 200:
                print("  ", r.text[:200]); continue
            for bm in r.json().get("bookmakers", []):
                for mk in bm.get("markets", []):
                    pts = sorted({o.get("point") for o in mk["outcomes"] if o.get("point") is not None})
                    print(f"   {bm['key']:14s} {mk['key']:18s} {len(mk['outcomes']):3d} prices, lines {pts[:3]}..{pts[-3:]}")
        return
    if a.mode == "day":   # grade now, then yesterday's alerts split into the bug-era plays and the rest (totals only)
        grade()
        now = datetime.now(timezone.utc)
        day = (now - timedelta(hours=5)).astimezone(ET).strftime("%Y-%m-%d")
        ps = [x for x in fs_recent("scan_plays", "start", (now - timedelta(days=2)).isoformat())
              if x.get("alerted") and not x.get("superseded")
              and datetime.fromisoformat(x.get("alerted_at") or x["start"]).astimezone(ET).strftime("%Y-%m-%d") == day]

        def bucket(x):
            if (x.get("alerted_at") or "") >= x["start"]:
                return "bug: posted after the start"
            if (x.get("p_fair") or 1) < LONGSHOT_P and (x.get("alerted_at") or "") < "2026-11-22T17:20":
                return "bug: longshot math (before fix)"
            return "real value plays"

        def line(label, xs):
            gr = [x for x in xs if x.get("result") in ("win", "loss", "push")]
            w = sum(x["result"] == "win" for x in gr); l_ = sum(x["result"] == "loss" for x in gr)
            usd = sum(x.get("pl_usd") or 0 for x in gr)
            mine = [x for x in gr if x.get("taken")]
            cl = [x["clv"] for x in gr if x.get("clv") is not None]
            print(f"{label:34s} alerts {len(xs):3d} | graded {len(gr):3d}: {w}-{l_}, {usd:+.0f} at suggested stakes"
                  + (f" | beat close {sum(c > 0 for c in cl)}/{len(cl)} avg {sum(cl) / len(cl):+.1%}" if cl else " | no closing lines")
                  + (f" | your bets {sum(x['result'] == 'win' for x in mine)}-{sum(x['result'] == 'loss' for x in mine)} "
                     f"{sum(x.get('pl_taken_usd') or 0 for x in mine):+.0f}"
                     + (lambda ct: f" CLV {sum(c > 0 for c in ct)}/{len(ct)} {sum(ct) / len(ct):+.1%}" if ct else "")(
                         [x["clv_taken"] for x in mine if x.get("clv_taken") is not None]) if mine else ""))
        print(f"alerts posted {day}: {len(ps)}")
        for b in ("real value plays", "bug: posted after the start", "bug: longshot math (before fix)"):
            xs = [x for x in ps if bucket(x) == b]
            if xs:
                line(b, xs)
        for sport in SPORTS:
            xs = [x for x in ps if x["sport"] == sport and bucket(x) == "real value plays"]
            if xs:
                line(f"  real plays: {SPORTS[sport]['label']}", xs)
        for bk in sorted({x["book"] for x in ps}):
            xs = [x for x in ps if x["book"] == bk and bucket(x) == "real value plays"]
            if xs:
                line(f"  real plays @ {BOOK_NAMES.get(bk, bk)}", xs)
        pend = [x for x in ps if not x.get("result")]
        print(f"not graded yet: {len(pend)} (games not final, or no ESPN match)")
        return
    if a.mode == "watchdog":   # is the scanner alive? exit 3 = down during active hours (the workflow restarts it)
        sys.exit(watchdog())
    if a.mode == "deepdive":   # your bets in a date range (ET), sliced every way: counts, ROI %, CLV %, wins vs implied
        d0, d1 = (os.environ.get("SCAN_SPORTS") or "2026-11-26:2026-11-28").split(":")
        now = datetime.now(timezone.utc)
        ps = [x for x in fs_recent("scan_plays", "start", (datetime.fromisoformat(d0).replace(tzinfo=ET) - timedelta(days=1)).isoformat())
              if x.get("taken") and x.get("kind") in ("h2h", "spread", "total") and not x.get("superseded")
              and d0 <= datetime.fromisoformat(x["start"]).astimezone(ET).strftime("%Y-%m-%d") <= d1]
        gr = [x for x in ps if x.get("result") in ("win", "loss", "push")]
        print(f"deepdive {d0}..{d1}: {len(ps)} bets logged, {len(gr)} graded")
        def pay_t(x):
            return payout(x.get("taken_odds") or x["odds"], _book_held(x), x["sport"])
        def row(name, xs):
            xs = [x for x in xs if x.get("result") in ("win", "loss", "push")]
            if len(xs) < 5:
                return
            st = sum(x.get("stake_taken") or 0 for x in xs) or 1
            pl = sum((x.get("stake_taken") or 0) * (pay_t(x) if x["result"] == "win" else -1.0 if x["result"] == "loss" else 0) for x in xs)
            w = sum(x["result"] == "win" for x in xs); l_ = sum(x["result"] == "loss" for x in xs)
            imp = sum(1 / (1 + pay_t(x)) for x in xs if x["result"] != "push")
            fair = sum(x.get("p_fair") or 0 for x in xs if x["result"] != "push")
            cl = [x for x in xs if x.get("p_close_pin") is not None]
            clv = (sum((x.get("stake_taken") or 0) * (x["p_close_pin"] * (1 + pay_t(x)) - 1) for x in cl) /
                   (sum(x.get("stake_taken") or 0 for x in cl) or 1)) if cl else float("nan")
            evb = sum((x.get("stake_taken") or 0) * ((x.get("p_fair") or 0) * (1 + pay_t(x)) - 1) for x in xs) / st
            print(f"  {name:30s} n{len(xs):4d} {w:3d}-{l_:<3d} ROI {pl / st:+6.1%} | won {w:3d} vs price {imp:6.1f} vs fair {fair:6.1f}"
                  f" | EV-at-bet {evb:+5.1%} CLV(pin) {clv:+5.1%}")
        row("ALL", ps)
        for d in sorted({datetime.fromisoformat(x["start"]).astimezone(ET).strftime("%Y-%m-%d") for x in ps}):
            row(f"day {d}", [x for x in ps if datetime.fromisoformat(x["start"]).astimezone(ET).strftime("%Y-%m-%d") == d])
        for sp in sorted({x["sport"] for x in ps}):
            row(f"sport {sp}", [x for x in ps if x["sport"] == sp])
        for k in ("h2h", "spread", "total"):
            row(f"market {k}", [x for x in ps if x["kind"] == k])
            for sd in ("a", "b"):
                lab = {"h2h": ("home ML", "away ML"), "spread": ("home spread", "away spread"), "total": ("over", "under")}[k][sd == "b"]
                row(f"  {lab}", [x for x in ps if x["kind"] == k and x["side"] == sd])
        for bk in sorted({_book_held(x) for x in ps}):
            row(f"book {bk}", [x for x in ps if _book_held(x) == bk])
        for lab, lo, hi in (("main line", -1, 0.25), ("alt 0.5-1", 0.25, 1.25), ("alt 1.5-3", 1.25, 3.25), ("alt 3+", 3.25, 99)):
            row(lab, [x for x in ps if lo <= (x.get("off_main") or 0) < hi])
        for lab, lo, hi in (("EV 2-3%", 0, 0.03), ("EV 3-5%", 0.03, 0.05), ("EV 5-8%", 0.05, 0.08), ("EV 8%+", 0.08, 9)):
            row(lab, [x for x in ps if lo <= (x.get("ev") or 0) < hi])
        for lab, lo, hi in (("fav < -150", -99999, -150), ("-150..+110", -150, 111), ("+110..+200", 111, 201), ("dog +200+", 201, 99999)):
            row(lab, [x for x in ps if lo <= int(x.get("taken_odds") or x["odds"]) < hi])
        def hrs(x):
            t = x.get("tapped_at") or x.get("alerted_at")
            try:
                return (datetime.fromisoformat(x["start"]) - datetime.fromisoformat(t)).total_seconds() / 3600
            except (TypeError, ValueError):
                return None
        for lab, lo, hi in (("bet <1h before", 0, 1), ("bet 1-3h", 1, 3), ("bet 3-6h", 3, 6), ("bet 6h+", 6, 99)):
            row(lab, [x for x in ps if hrs(x) is not None and lo <= hrs(x) < hi])
        row("paired (middle/lock/other side)", [x for x in ps if x.get("rel")])
        row("single bets", [x for x in ps if not x.get("rel")])
        row("CLV positive", [x for x in ps if x.get("p_close_pin") is not None and x["p_close_pin"] * (1 + pay_t(x)) > 1])
        row("CLV negative", [x for x in ps if x.get("p_close_pin") is not None and x["p_close_pin"] * (1 + pay_t(x)) <= 1])
        row("price worse than alert", [x for x in ps if x.get("taken_odds") and payout(x["taken_odds"], "x", x["sport"]) < payout(x["odds"], "x", x["sport"]) - 1e-9])
        row("price = alert or better", [x for x in ps if not x.get("taken_odds") or payout(x["taken_odds"], "x", x["sport"]) >= payout(x["odds"], "x", x["sport"]) - 1e-9])
        return
    if a.mode == "variants":   # every fair-line version vs actual results (counts / percentages only)
        now = datetime.now(timezone.utc)
        ps = [x for x in report_plays((now - timedelta(days=int(os.environ.get("SCAN_SPORTS") or 10))).isoformat())
              if x.get("result") in ("win", "loss") and x.get("fv") and not x.get("superseded")
              and x.get("kind") in ("h2h", "spread", "total")]
        print(f"variants vs results: {len(ps)} graded plays")
        print("  version   plays  Brier   logloss | picks at 2%+ EV: n / won / price implied / ROI")
        vs = sorted({k for x in ps for k in x["fv"]})
        for v in ["price"] + vs:
            ys = [x for x in ps if v == "price" or v in x["fv"]]
            if len(ys) < 30:
                continue
            def pr(x):
                if v == "price":
                    return 1 / (1 + payout(x["odds"], x["book"], x["sport"]))
                return min(max(x["fv"][v], 0.01), 0.99)
            br = sum((pr(x) - (x["result"] == "win")) ** 2 for x in ys) / len(ys)
            ll = -sum(math.log(pr(x) if x["result"] == "win" else 1 - pr(x)) for x in ys) / len(ys)
            pk = [x for x in ys if v != "price" and pr(x) * (1 + payout(x["odds"], x["book"], x["sport"])) - 1 >= 0.02]
            extra = ""
            if pk:
                w = sum(x["result"] == "win" for x in pk)
                imp = sum(1 / (1 + payout(x["odds"], x["book"], x["sport"])) for x in pk)
                roi = sum((payout(x["odds"], x["book"], x["sport"]) if x["result"] == "win" else -1.0) for x in pk) / len(pk)
                extra = f" | {len(pk):5d}  {w:5d}  {imp:7.1f}  {roi:+.1%}"
            print(f"  {v:9s} {len(ys):5d}  {br:.4f}  {ll:.4f}{extra}")
        return
    if a.mode == "testalert":   # owner (Dec 5): one test post to #value-plays, to confirm Discord works
        mid = discord_send("🧪 **Test alert** -- the scanner can post here. Live alerts are on (fair line v0). "
                           "This message isn't a bet.", buttons=False)
        print("test alert posted" if mid else "test alert FAILED (no message id)")
        return
    if a.mode == "movesreport":   # who moves first, and whose moves the close agrees with -- from our own data
        now = datetime.now(timezone.utc)
        mv = report_moves((now - timedelta(days=int(os.environ.get("SCAN_SPORTS") or 3))).isoformat())
        print(f"line moves logged: {len(mv)} (close = every OTHER book and exchange, all 1x -- no venue favoured)")
        # results: did the side each move went toward win more often than the pre-move price said?
        cache = {}
        for x in mv:
            if not x.get("home") or not x.get("start") or x["kind"] not in ("h2h", "spread", "total"):
                continue
            day = datetime.fromisoformat(x["start"]).astimezone(ET).strftime("%Y-%m-%d")
            if datetime.fromisoformat(x["start"]) > now - timedelta(hours=4):
                continue
            key = (x["sport"], day)
            if key not in cache:
                try:
                    cache[key] = espn_finals(*key)
                except Exception:  # noqa: BLE001
                    cache[key] = []
            fin = [f for f in cache[key] if any(name_hits(n, x["home"]) or name_hits(x["home"], n) for n in f["home"])
                   and any(name_hits(n, x["away"]) or name_hits(x["away"], n) for n in f["away"])]
            if len(fin) == 1:
                sd_ = "a" if x["to"] > x["frm"] else "b"
                r_ = grade_result(dict(kind=x["kind"], side=sd_, line=x["line"], sport=x["sport"]), fin[0]["hs"], fin[0]["as_"])
                if r_ in ("win", "loss"):
                    x["_won"] = r_ == "win"
                    x["_before"] = x["frm"] if sd_ == "a" else 1 - x["frm"]
        print("  venue            moves  neutral close went that way  median share kept | toward-side won vs pre-move price said"
              " | others followed in 10 min / exchanges moved first")
        for v_ in sorted({x["venue"] for x in mv}):
            xs = [x for x in mv if x["venue"] == v_ and (x.get("close_neutral") if x.get("close_neutral") is not None
                                                       else x.get("close")) is not None and x["to"] != x["frm"]]
            for x in xs:
                x["close"] = x["close_neutral"] if x.get("close_neutral") is not None else x["close"]
            gr = [x for x in mv if x["venue"] == v_ and "_won" in x]
            res = (f"{sum(x['_won'] for x in gr)}/{len(gr)} won vs {sum(x['_before'] for x in gr):.1f} said"
                   if gr else "-")
            if not xs:
                continue
            same = [x for x in xs if (x["close"] - x["frm"]) * (x["to"] - x["frm"]) > 0]
            kept = sorted(max(-1, min(2, (x["close"] - x["frm"]) / (x["to"] - x["frm"]))) for x in xs)
            fol, exb = {}, {}
            for x in xs:
                for o, f in (x.get("fol") or {}).items():
                    fol.setdefault(o, []).append(f)
                for o, f in (x.get("ex_before") or {}).items():
                    exb.setdefault(o, []).append(f)
            tail = " ".join(f"{o} {sum(f) / len(f):.0%}(n{len(f)})" for o, f in sorted(fol.items()))
            tail2 = " ".join(f"{o} {sum(f) / len(f):.0%}(n{len(f)})" for o, f in sorted(exb.items()))
            print(f"  {v_:16s} {len(xs):5d}  {len(same) / len(xs):6.0%}                      {kept[len(kept) // 2]:+.2f}"
                  f"           | {res} | {tail}{(' / before: ' + tail2) if tail2 else ''}")
        return
    if a.mode == "gradenow":   # grade finished games now (2 h after start, finals only), then the paper report
        os.environ["SCAN_GRADE_AFTER_H"] = "2"
        grade()
        a.mode = "paperreport"
    if a.mode == "paperreport":   # the paper test: every logged play, sliced -- wins vs price-implied (counts / % only)
        now = datetime.now(timezone.utc)
        since = os.environ.get("SCAN_SINCE") or (now - timedelta(days=int(os.environ.get("SCAN_DAYS") or os.environ.get("SCAN_SPORTS") or 3))).isoformat()
        allp = [x for x in report_plays(since) if x.get("kind") != "future"]   # one read pass (archive when it can)
        ps = [x for x in allp if x.get("result") in ("win", "loss", "push") and x.get("p_fair") and not x.get("superseded")]
        old = [x for x in allp if datetime.fromisoformat(x["start"]) < now - timedelta(hours=6)]
        cnt = {}
        for x in old:
            r_ = x.get("result") or "UNGRADED"
            r_ = "void" if r_.startswith("void") else r_
            cnt.setdefault(x["sport"], {}).setdefault(r_, 0)
            cnt[x["sport"]][r_] += 1
        print("grading audit (plays started 6h+ ago): " + "; ".join(
            f"{sp} " + ", ".join(f"{k} {v}" for k, v in sorted(d.items())) for sp, d in sorted(cnt.items())))
        print(f"paper report: {len(ps)} graded plays starting since {since[:16]}")
        print("  slice                  games  bets   won  price-said  fair-said   won-vs-price   ROI/bet   avg CLV  CLV+%")

        def row(name, xs, mn=10):
            xs = [x for x in xs if x["result"] != "push"]
            if len(xs) < mn:
                return
            n = len(xs); w = sum(x["result"] == "win" for x in xs)
            imp = [1 / (1 + payout(x["odds"], x["book"], x["sport"])) for x in xs]
            gr_ = {}   # plays on the same game move together: the honest spread is per game, not per play
            for x, q in zip(xs, imp):
                gr_[x["event_id"]] = gr_.get(x["event_id"], 0.0) + (x["result"] == "win") - q
            sd = (sum(v * v for v in gr_.values()) * len(gr_) / max(len(gr_) - 1, 1)) ** 0.5
            ew = sum(x["p_fair"] for x in xs)
            roi = sum((payout(x["odds"], x["book"], x["sport"]) if x["result"] == "win" else -1.0) for x in xs) / n
            cl = [x["clv"] for x in xs if x.get("clv") is not None]
            cs = f"{sum(cl) / len(cl):+7.1%}  {sum(c > 0 for c in cl) / len(cl):4.0%}" if cl else "      -     -"
            print(f"  {name[:22]:22s} g{len(gr_):4d} {n:5d} {w:5d}  {sum(imp):9.1f}  {ew:9.1f}   {w - sum(imp):+6.1f} ({(w - sum(imp)) / sd if sd else 0:+.1f}sd)"
                  f"  {roi:+7.1%}  {cs}")
        def hrs(x):
            t = x.get("alerted_at") or x.get("found")
            return (datetime.fromisoformat(x["start"]) - datetime.fromisoformat(t)).total_seconds() / 3600 if t else 99
        row("ALL", ps)
        for d_ in sorted({datetime.fromisoformat(x["start"]).astimezone(ET).strftime("%m-%d") for x in ps}):
            al = [x for x in ps if x.get("alerted") and x["result"] in ("win", "loss")
                  and datetime.fromisoformat(x["start"]).astimezone(ET).strftime("%m-%d") == d_]
            if al:   # what the alerts would have done at the stake each one showed (ratio only -- public log)
                risk = sum(x.get("stake_usd") or 0 for x in al)
                pl = sum((x.get("stake_usd") or 0) * (payout(x["odds"], x["book"], x["sport"]) if x["result"] == "win" else -1) for x in al)
                nfl = [x for x in al if x["sport"] == "nfl"]
                print(f"  alerts {d_}: {sum(x['result'] == 'win' for x in al)}-{sum(x['result'] == 'loss' for x in al)}, "
                      f"ROI at shown stakes {pl / risk if risk else 0:+.1%}"
                      + (f" | NFL {sum(x['result'] == 'win' for x in nfl)}-{sum(x['result'] == 'loss' for x in nfl)}" if nfl else ""))
        row("cleared the bar (not test)", [x for x in ps if not x.get("test")])
        row("1%-to-bar test plays", [x for x in ps if x.get("test") and not x.get("overcap") and not x.get("tt")])
        row("over the EV cap", [x for x in ps if x.get("overcap")])
        row("team totals (all)", [x for x in ps if x.get("tt")])
        for k in ("h2h", "spread", "total", "tt_home", "tt_away"):
            row(f"market {k}", [x for x in ps if x["kind"] == k])
        for k, sd_ in (("total", "a"), ("total", "b"), ("tt_home", "a"), ("tt_away", "a"), ("tt_home", "b"), ("tt_away", "b")):
            row(f"  {k} {'over' if sd_ == 'a' else 'under'}", [x for x in ps if x["kind"] == k and x["side"] == sd_])
        for sp in SPORTS:
            row(f"sport {sp}", [x for x in ps if x["sport"] == sp])
            row(f"  {sp} team totals", [x for x in ps if x["sport"] == sp and x.get("tt")])
            row(f"  {sp} overs", [x for x in ps if x["sport"] == sp and x["kind"] == "total" and x["side"] == "a"])
            row(f"  {sp} unders", [x for x in ps if x["sport"] == sp and x["kind"] == "total" and x["side"] == "b"])
        ov = [x for x in ps if x["kind"] == "total" and x["side"] == "a"]
        un = [x for x in ps if x["kind"] == "total" and x["side"] == "b"]
        for bk in sorted({x["book"] for x in ov}):
            row(f"overs @ {bk}", [x for x in ov if x["book"] == bk])
        for lab, xs_ in (("overs", ov), ("unders", un)):
            row(f"{lab} main line", [x for x in xs_ if (x.get("off_main") or 0) < 0.25])
            row(f"{lab} alt 0.5-3", [x for x in xs_ if 0.25 <= (x.get("off_main") or 0) < 3.25])
            row(f"{lab} alt 3+", [x for x in xs_ if (x.get("off_main") or 0) >= 3.25])
            row(f"{lab} plus money", [x for x in xs_ if x["odds"] > 0])
            row(f"{lab} minus money", [x for x in xs_ if x["odds"] < 0])
            row(f"{lab} CLV+", [x for x in xs_ if (x.get("clv") or 0) > 0])
            row(f"{lab} CLV-", [x for x in xs_ if x.get("clv") is not None and x["clv"] <= 0])
            row(f"{lab} posted", [x for x in xs_ if x.get("alerted")])
        for d_ in sorted({datetime.fromisoformat(x["start"]).astimezone(ET).strftime("%m-%d") for x in ps}):
            row(f"day {d_}", [x for x in ps if datetime.fromisoformat(x["start"]).astimezone(ET).strftime("%m-%d") == d_])
            row(f"  {d_} overs", [x for x in ov if datetime.fromisoformat(x["start"]).astimezone(ET).strftime("%m-%d") == d_])
        for bk in sorted({x["book"] for x in ps}):
            row(f"book {bk}", [x for x in ps if x["book"] == bk])
        for lab, lo, hi in (("main line", -1, 0.25), ("alt 0.5-1", 0.25, 1.25), ("alt 1.5-3", 1.25, 3.25), ("alt 3+", 3.25, 99)):
            row(f"line {lab}", [x for x in ps if lo <= (x.get("off_main") or 0) < hi])
        for lab, lo, hi in (("EV 1-2%", 0, .02), ("EV 2-3%", .02, .03), ("EV 3-5%", .03, .05), ("EV 5-8%", .05, .08), ("EV 8%+", .08, 9)):
            row(lab, [x for x in ps if lo <= x["ev"] < hi])
        for lab, lo, hi in (("found <1h out", 0, 1), ("found 1-3h out", 1, 3), ("found 3-6h out", 3, 6), ("found 6h+ out", 6, 999)):
            row(lab, [x for x in ps if lo <= hrs(x) < hi])
        avp = [x for x in ps if x.get("av") and x["result"] in ("win", "loss")]
        if avp:
            print(f"weights x methods (x = exact numbers only, i = + interpolated, f = + formula): {len(avp)} plays carry them")
            print("  version        all plays: Brier | its 2%+ picks: n  won  price-said  ROI | 2-3 books ROI | 4+ books ROI")
            for k in sorted({k for x in avp for k in x["av"]}):
                xs = [x for x in avp if k in x["av"]]
                if len(xs) < 30:
                    continue
                br = sum((x["av"][k][0] - (x["result"] == "win")) ** 2 for x in xs) / len(xs)
                def ev_(x):
                    return x["av"][k][0] * (1 + payout(x["odds"], x["book"], x["sport"])) - 1
                pk = [x for x in xs if x["av"][k][1] >= 2 and AV_BAR <= ev_(x) <= MAX_EV]
                def roi(ys):
                    return (sum((payout(y["odds"], y["book"], y["sport"]) if y["result"] == "win" else -1.0) for y in ys) / len(ys)) if ys else 0.0
                few = [x for x in pk if x["av"][k][1] <= 3]
                many = [x for x in pk if x["av"][k][1] >= 4]
                imp = sum(1 / (1 + payout(x["odds"], x["book"], x["sport"])) for x in pk)
                print(f"  {k:12s} {len(xs):6d}  {br:.4f} | {len(pk):5d} {sum(x['result'] == 'win' for x in pk):5d} {imp:8.1f} {roi(pk):+6.1%}"
                      f" | {len(few):4d} {roi(few):+6.1%} | {len(many):4d} {roi(many):+6.1%}")
        for t_ in ("middle_with_bet", "arb_with_bet", "better_other_side", "same_side"):
            row(f"follow-up: {t_}", [x for x in ps if t_ in (x.get("rel") or [])])
        row("FAIR LINE v0 plays (drive alerts from Dec 5)", [x for x in ps if x.get("v0")])
        row("  v0 alerts", [x for x in ps if x.get("v0") and x.get("alerted")])
        row("old rule only (logged, v0 disagrees)", [x for x in ps if x.get("legacy")])
        row("Pinnacle-light only (Pinnacle 1x, no veto)", [x for x in ps if x.get("nopin")])
        row("  Pinnacle-light: sportsbooks", [x for x in ps if x.get("nopin") and x["book"] not in EXCHANGES])
        row("  Pinnacle-light: exchanges", [x for x in ps if x.get("nopin") and x["book"] in EXCHANGES])
        row("  Pinnacle-light: Pinnacle itself disagreed", [x for x in ps if x.get("nopin") and (x.get("ev_pin") or 0) < 0])
        row("venue-led (book vs a moved exchange)", [x for x in ps if x.get("vled")])
        for v_ in sorted({x.get("led_by") for x in ps if x.get("vled")}):
            row(f"  led by {v_}", [x for x in ps if x.get("vled") and x.get("led_by") == v_])
        for bk in sorted({x["book"] for x in ps if x.get("vled")}):
            row(f"  venue-led @ {bk}", [x for x in ps if x.get("vled") and x["book"] == bk])
        def fair_age(x):
            try:
                return (datetime.fromisoformat(x.get("alerted_at") or x["found"]) - datetime.fromisoformat(x["fair_at"])).total_seconds() / 60
            except (KeyError, TypeError, ValueError):
                return None
        for lab, lo, hi in (("fair line 0-2 min old", 0, 2), ("fair line 2-5 min old", 2, 5), ("fair line 5-10 min old", 5, 10),
                            ("fair line 10+ min old", 10, 1e9)):
            row(lab, [x for x in ps if fair_age(x) is not None and lo <= fair_age(x) < hi])
            row(f"  exchanges, {lab[11:]}", [x for x in ps if x["book"] in EXCHANGES and fair_age(x) is not None and lo <= fair_age(x) < hi])
        for lab, lo, hi in (("Pinnacle price <2 min old", 0, 2), ("Pinnacle price 2-10 min", 2, 10), ("Pinnacle price 10+ min", 10, 1e9)):
            row(lab, [x for x in ps if x.get("pin_age_min") is not None and lo <= x["pin_age_min"] < hi])
        for lab, lo, hi in (("alt priced <10 min old", 0, 10), ("alt priced 10-30 min", 10, 30), ("alt priced 30+ min", 30, 1e9)):
            row(lab, [x for x in ps if x.get("alt_age_min") is not None and lo <= x["alt_age_min"] < hi])
        row("alt, Pinnacle priced that exact number", [x for x in ps if (x.get("off_main") or 0) > 0 and x.get("pin_exact") is True])
        row("alt, number estimated from main line", [x for x in ps if (x.get("off_main") or 0) > 0 and x.get("pin_exact") is False])
        for sp in ("ncaab", "nba", "nhl", "nfl", "ncaaf"):
            row(f"{sp} main line", [x for x in ps if x["sport"] == sp and x["kind"] != "h2h" and (x.get("off_main") or 0) < 0.25])
            row(f"{sp} alt lines", [x for x in ps if x["sport"] == sp and x["kind"] != "h2h" and (x.get("off_main") or 0) >= 0.25])
            row(f"  {sp} alts @ novig", [x for x in ps if x["sport"] == sp and x["book"] == "novig" and (x.get("off_main") or 0) >= 0.25])
        row("after an exchange move: books", [x for x in ps if x.get("steam") and x["book"] not in EXCHANGES])
        row("after an exchange move: exchanges", [x for x in ps if x.get("steam") and x["book"] in EXCHANGES])
        row("no steam: books", [x for x in ps if not x.get("steam") and x["book"] not in EXCHANGES])
        for bk in ("betrivers", "fanduel", "betmgm", "ballybet", "williamhill_us", "betonlineag"):
            row(f"  steam @ {bk}", [x for x in ps if x.get("steam") and x["book"] == bk])
        row("Pinnacle EV >= 2%", [x for x in ps if (x.get("ev_pin") or 0) >= 0.02])
        row("Pinnacle EV < consensus EV", [x for x in ps if (x.get("ev_pin") or 0) < x["ev"]])
        row("Pinnacle EV >= consensus EV", [x for x in ps if (x.get("ev_pin") or 0) >= x["ev"]])
        row("CLV positive", [x for x in ps if (x.get("clv") or 0) > 0])
        row("CLV negative", [x for x in ps if x.get("clv") is not None and x["clv"] <= 0])
        row("price -150 or shorter", [x for x in ps if x["odds"] <= -150])
        row("price -149 to +149", [x for x in ps if -150 < x["odds"] < 150])
        row("price +150 or longer", [x for x in ps if x["odds"] >= 150])
        print("EV cutoff test (every play at or above the cutoff):")
        for c_ in (0.01, 0.015, 0.02, 0.025, 0.03, 0.04, 0.05, 0.08, 0.12):
            row(f"EV >= {c_:.1%}", [x for x in ps if x["ev"] >= c_ and not x.get("overcap")])
        row("longshots (fair < 20%)", [x for x in ps if (x.get("p_fair") or 1) < 0.2])
        row("found 6h+ before start", [x for x in ps if (datetime.fromisoformat(x["start"]) - datetime.fromisoformat(x.get("alerted_at") or x["found"])).total_seconds() > 6 * 3600])
        for lab, lo, hi in (("liquidity <$50", 0, 50), ("liquidity $50-200", 50, 200), ("liquidity $200-1000", 200, 1000), ("liquidity $1000+", 1000, 1e12)):
            row(lab, [x for x in ps if x.get("size_usd") is not None and lo <= x["size_usd"] < hi])
        for lab, lo, hi in (("stake <$6", 0, 6), ("stake $6-11", 6, 11), ("stake $11+", 11, 1e9)):
            row(lab, [x for x in ps if x.get("stake_usd") is not None and lo <= x["stake_usd"] < hi])
        for lab, lo, hi in (("close taken <=5 min before", 0, 5), ("close taken 5-12 min before", 5, 12), ("close taken 12+ min before", 12, 1e9)):
            row(lab, [x for x in ps if x.get("close_min_before") is not None and lo <= x["close_min_before"] < hi])
        for lab, lo, hi in (("news <15 min before play", 0, 15), ("news 15-60 min before", 15, 60), ("news 60+ min before", 60, 1e9)):
            row(lab, [x for x in ps if x.get("news_min") is not None and lo <= x["news_min"] < hi])
        row("no news on that game", [x for x in ps if x.get("news_min") is None])
        for lab, lo, hi in (("book's price <2 min old", 0, 2), ("book's price 2-10 min old", 2, 10), ("book's price 10+ min old", 10, 1e9)):
            row(lab, [x for x in ps if x.get("book_age_min") is not None and lo <= x["book_age_min"] < hi])
        dvp = [x for x in ps if x.get("dv") and x["result"] in ("win", "loss")]
        if dvp:
            print(f"devig methods (consensus at the exact number): {len(dvp)} plays")
            for m in ("power", "mult", "add", "shin"):
                xs = [x for x in dvp if m in x["dv"]]
                if len(xs) < 30:
                    continue
                br = sum((x["dv"][m][0] - (x["result"] == "win")) ** 2 for x in xs) / len(xs)
                pk = [x for x in xs if x["dv"][m][0] * (1 + payout(x["odds"], x["book"], x["sport"])) - 1 >= 0.02]
                roi = (sum((payout(x["odds"], x["book"], x["sport"]) if x["result"] == "win" else -1.0) for x in pk) / len(pk)) if pk else 0
                print(f"  {m:6s} n{len(xs):5d} Brier {br:.4f} | 2%+ picks {len(pk):5d} ROI {roi:+.1%}")
        ocp = [x for x in ps if x.get("overcap")]
        if ocp:   # matching audit: 12%+ 'edges' are where a wrong game / side / line would show up
            print(f"over-the-cap plays (matching audit), {len(ocp)}:")
            for x in sorted(ocp, key=lambda y: y["start"])[-40:]:
                print(f"  {x['start'][:10]} {x['sport']:6s} {x['book']:11s} {x['kind']:6s} {x['label'][:40]:40s} EV {x['ev']:+.0%} {x['result']}")
        # THE SCOREBOARD: every fair-line and closing-line version scored the same way, on the same plays as the price
        # we bet at. Brier gap < 0 = that version predicted results better than the market price did (the bar a
        # trustworthy fair line has to clear); its own 2%+ picks' ROI; per-game clustered spread is in 'row' above.
        def board(title, get, pick=True):
            cand = {}
            for x in ps:
                if x["result"] not in ("win", "loss"):
                    continue
                for k, v in (get(x) or {}).items():
                    v = v[0] if isinstance(v, list) else v
                    if isinstance(v, (int, float)) and 0 < v < 1:
                        cand.setdefault(k, []).append((x, v))
            rows_ = []
            for k, xs in cand.items():
                if len(xs) < 40:
                    continue
                pr = [1 / (1 + payout(x["odds"], x["book"], x["sport"])) for x, _ in xs]
                y = [x["result"] == "win" for x, _ in xs]
                bv = sum((v - w) ** 2 for (x, v), w in zip(xs, y)) / len(xs)
                bp = sum((q - w) ** 2 for q, w in zip(pr, y)) / len(xs)
                pkv = [(x, v) for x, v in xs if v * (1 + payout(x["odds"], x["book"], x["sport"])) - 1 >= 0.02]
                pk = [x for x, v in pkv]
                roi = (sum((payout(x["odds"], x["book"], x["sport"]) if x["result"] == "win" else -1.0) for x in pk) / len(pk)) if pk else 0.0
                # the misprice test: on this version's 2%+ picks, did the neutral close (every book 1x) move toward
                # its fair line? share toward, and how much of the gap (price -> its fair) the close covered
                tw, cov = [], []
                for x, v in pkv:
                    c_ = (x.get("cv") or {}).get("equal")
                    if c_ is None:
                        continue
                    pp = 1 / (1 + payout(x["odds"], x["book"], x["sport"]))
                    if abs(v - pp) > 1e-6:
                        tw.append((c_ - pp) * (v - pp) > 0)
                        cov.append(max(-2.0, min(2.0, (c_ - pp) / (v - pp))))
                cov.sort()
                rows_.append((bv - bp, k, len(xs), len(pk), roi, len(tw), (sum(tw) / len(tw)) if tw else None,
                              cov[len(cov) // 2] if cov else None))
            if rows_:
                print(f"{title} (Brier gap vs the price we bet at: negative = beat the market)")
                for gap, k, n, npk, roi, nt, tow, cvd in sorted(rows_, key=lambda r: -(r[6] or 0) if pick else r[0])[:40]:
                    mp = (f"  | close moved toward its fair {tow:4.0%} of {nt} picks, median gap covered {cvd:+.2f}"
                          if (pick and tow is not None) else "")
                    print(f"  {k:18s} n{n:5d}  gap {gap:+.4f}" + (f"  | 2%+ picks {npk:5d} ROI {roi:+6.1%}" if pick else "") + mp)
        board("SCOREBOARD fair lines: today's + saved variants", lambda x: dict(x.get("fv") or {}, live=x.get("p_fair")))
        board("SCOREBOARD fair lines: weighting x method", lambda x: x.get("av"))
        board("SCOREBOARD fair lines: single book alone", lambda x: {f"solo:{k}": v for k, v in (x.get("solo") or {}).items()})
        board("SCOREBOARD fair lines: devig method", lambda x: {f"devig:{k}": v for k, v in (x.get("dv") or {}).items()})
        board("SCOREBOARD closing lines (what CLV should be measured against)",
              lambda x: dict({f"close:{k}": v for k, v in (x.get("cv") or {}).items()},
                             **{f"close-solo:{k}": v for k, v in (x.get("cv_solo") or {}).items()}), pick=False)
        # which closing line predicts results best? (Brier: lower = better), and does beating it mean winning?
        cvp = [x for x in ps if x["result"] in ("win", "loss") and x.get("cv")]
        if cvp:
            print(f"closing-line test: {len(cvp)} plays with every close version (lower Brier = closer to what happened)")
            for k in sorted({k for x in cvp for k in x["cv"]}):
                xs = [x for x in cvp if x["cv"].get(k) is not None]
                if len(xs) < 30:
                    continue
                br = sum((x["cv"][k] - (x["result"] == "win")) ** 2 for x in xs) / len(xs)
                bp = sum((1 / (1 + payout(x["odds"], x["book"], x["sport"])) - (x["result"] == "win")) ** 2 for x in xs) / len(xs)
                beat = [x for x in xs if x["cv"][k] * (1 + payout(x["odds"], x["book"], x["sport"])) > 1]
                roi = (sum((payout(x["odds"], x["book"], x["sport"]) if x["result"] == "win" else -1.0) for x in beat) / len(beat)) if beat else 0
                print(f"  close={k:10s} n{len(xs):5d}  Brier {br:.4f} (our price {bp:.4f})  beat it: {len(beat):5d} plays, ROI {roi:+.1%}")
        return
    if a.mode == "calib":   # results check: predicted win chance vs actual wins (counts and percentages only)
        now = datetime.now(timezone.utc)
        ps = [x for x in report_plays((now - timedelta(days=int(os.environ.get("SCAN_SPORTS") or 10))).isoformat())
              if x.get("result") in ("win", "loss") and x.get("p_fair") and not x.get("superseded")
              and x.get("kind") in ("h2h", "spread", "total")]
        def row(name, xs):
            if len(xs) < 15:
                return
            n = len(xs); w = sum(x["result"] == "win" for x in xs); ew = sum(x["p_fair"] for x in xs)
            sd = sum(x["p_fair"] * (1 - x["p_fair"]) for x in xs) ** 0.5
            roi = sum((payout(x.get("taken_odds") or x["odds"], _book_held(x), x["sport"]) if x["result"] == "win" else -1.0)
                      for x in xs) / n
            imp = sum(1 / (1 + payout(x["odds"], x["book"], x["sport"])) for x in xs)
            print(f"  {name:26s} {n:5d}  won {w:5d}  fair said {ew:7.1f}  price said {imp:7.1f}  "
                  f"diff {w - ew:+6.1f} ({(w - ew) / sd if sd else 0:+.1f} sd)  ROI/bet {roi:+.1%}")
        print("calibration: bets / won / fair-line expected wins / price-implied wins / won-minus-fair (in SDs) / ROI per $1")
        for lab, f in (("ALL logged plays", lambda x: True), ("posted alerts", lambda x: x.get("alerted")),
                       ("YOUR bets", lambda x: x.get("taken"))):
            row(lab, [x for x in ps if f(x)])
        mine = [x for x in ps if x.get("taken")]
        for lab, lo, hi in (("  main line", -1, 0.25), ("  alt 0.5-1 pt", 0.25, 1.25), ("  alt 1.5-3 pts", 1.25, 3.25),
                            ("  alt 3+ pts", 3.25, 99)):
            row("yours" + lab, [x for x in mine if lo <= (x.get("off_main") or 0) < hi])
            row("all" + lab, [x for x in ps if lo <= (x.get("off_main") or 0) < hi])
        for sp in SPORTS:
            row(f"yours {sp}", [x for x in mine if x["sport"] == sp])
            row(f"all {sp}", [x for x in ps if x["sport"] == sp])
        for k in ("h2h", "spread", "total"):
            row(f"yours {k}", [x for x in mine if x["kind"] == k])
        for bk in sorted({_book_held(x) for x in mine}):
            row(f"yours @ {bk}", [x for x in mine if _book_held(x) == bk])
        return
    if a.mode == "teamprobe":   # one game per sport: which books our feed has for team totals (counts only)
        key = os.environ.get("ODDS_API_KEY")
        for sp in ("ncaab", "nba", "nhl", "nfl", "ncaaf"):
            ok_ = SPORTS[sp]["odds"]
            evs = [e for e in requests.get(f"{ODDS}/{ok_}/events", params=dict(apiKey=key), timeout=30).json()
                   if e["commence_time"] > datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")]
            if not evs:
                print(sp, "no upcoming games"); continue
            e = evs[0]
            r = requests.get(f"{ODDS}/{ok_}/events/{e['id']}/odds", timeout=30, params=dict(
                apiKey=key, bookmakers=",".join(BOOKS), markets="team_totals,alternate_team_totals", oddsFormat="american"))
            if not r.ok:
                print(sp, "error", r.status_code); continue
            bks = {}
            for b in (r.json() or {}).get("bookmakers", []):
                for m in b.get("markets", []):
                    pts = sorted({o.get("point") for o in m.get("outcomes", []) if o.get("point") is not None})
                    bks.setdefault(b["key"], []).append(f"{m['key']}: {len(m.get('outcomes', []))} prices ({len(pts)} lines)")
            print(f"{SPORTS[sp]['label']} (credits {r.headers.get('x-requests-last')}): " +
                  ("; ".join(f"{k} [{', '.join(v)}]" for k, v in bks.items()) or "no books"))
        return
    if a.mode == "soccerprobe":   # one EPL game: which books our feed has for each extra soccer market (counts only)
        key = os.environ.get("ODDS_API_KEY")
        evs = [e for e in requests.get(f"{ODDS}/soccer_epl/events", params=dict(apiKey=key), timeout=30).json()
               if e["commence_time"] > datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")]
        if not evs:
            print("no upcoming EPL games"); return
        e = evs[0]
        spent = 0   # owner (Dec 10): corners / cards / props check, ~5-10 credits -- stops at 20
        for mkt in ("btts", "alternate_totals_corners,alternate_spreads_corners", "alternate_totals_cards,alternate_spreads_cards",
                    "player_goal_scorer_anytime,player_shots_on_target,player_shots",
                    "player_assists,player_to_receive_card"):
            if spent >= 20:
                print("credit stop at 20"); break
            r = requests.get(f"{ODDS}/soccer_epl/events/{e['id']}/odds", timeout=30, params=dict(
                apiKey=key, bookmakers=",".join(books_for("epl") + ["kalshi", "polymarket", "prophetx"]),
                markets=mkt, oddsFormat="american"))
            if not r.ok:
                print(f"{mkt:26s} not available ({r.status_code})"); continue
            spent += int(r.headers.get("x-requests-last") or 0)
            per = {}
            for b in (r.json() or {}).get("bookmakers", []):
                for m in b.get("markets", []):
                    per.setdefault(m["key"], []).append(f"{b['key']} ({len(m.get('outcomes', []))} prices)")
            print(f"{mkt} -- credits {r.headers.get('x-requests-last')}")
            for k_ in mkt.split(","):
                v_ = per.get(k_, [])
                print(f"   {k_:30s} pinnacle={'YES' if any(x.startswith('pinnacle') for x in v_) else 'no '}  books {len(v_)}: {'; '.join(v_) or '-'}")
        return
    if a.mode == "sharpprobe":   # which candidate sharp books / exchanges price our sports (counts only, ~15 credits)
        key = os.environ.get("ODDS_API_KEY")
        cands = ["betfair_ex_eu", "betfair_ex_uk", "matchbook", "smarkets", "lowvig", "betopenly", "betanysports",
                 "everygame", "gtbets", "mybookieag"]
        for sp in ("ncaab", "nba", "nhl", "nfl", "ncaaf"):
            ok_ = SPORTS[sp]["odds"]
            r = requests.get(f"{ODDS}/{ok_}/odds", timeout=60, params=dict(
                apiKey=key, bookmakers=",".join(cands), markets="h2h,spreads,totals", oddsFormat="american",
                commenceTimeTo=(datetime.now(timezone.utc) + timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")))
            evs = r.json() if r.ok else []
            n_ev = len(requests.get(f"{ODDS}/{ok_}/events", params=dict(apiKey=key, commenceTimeTo=(
                datetime.now(timezone.utc) + timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")), timeout=30).json() or [])
            cov = {b: {"h2h": 0, "spreads": 0, "totals": 0} for b in cands}
            for e in evs:
                for b in e.get("bookmakers", []):
                    for m in b.get("markets", []):
                        if b["key"] in cov and m["key"] in cov[b["key"]]:
                            cov[b["key"]][m["key"]] += 1
            print(f"{SPORTS[sp]['label']}: {n_ev} games in the next 48h (credits {r.headers.get('x-requests-last')})")
            for b in cands:
                c_ = cov[b]
                if any(c_.values()):
                    print(f"   {b:15s} ML {c_['h2h']:3d}  spread {c_['spreads']:3d}  total {c_['totals']:3d}")
        return
    if a.mode == "closefix":   # re-score closing lines since Monday from historical snapshots taken 1 min before each start
        close_backfill(os.environ.get("SCAN_SPORTS") or "2026-11-23")
        return
    if a.mode == "whatif":   # today's alerts (ET): how many the far-alternate rule (3+ pts off, EV < 4%) would cut
        now = datetime.now(timezone.utc)
        day = now.astimezone(ET).strftime("%Y-%m-%d")
        ps = [x for x in fs_recent("scan_plays", "start", (now - timedelta(hours=30)).isoformat())
              if x.get("alerted") and not x.get("superseded")
              and datetime.fromisoformat(x["start"]).astimezone(ET).strftime("%Y-%m-%d") == day]
        cut = [x for x in ps if (x.get("off_main") or 0) >= 3 and (x.get("ev") or 0) < 0.04]
        tk = [x for x in ps if x.get("taken")]
        tc = [x for x in cut if x.get("taken")]
        def rec(xs):
            w = sum(x.get("result") == "win" for x in xs); l_ = sum(x.get("result") == "loss" for x in xs)
            return f"{w}-{l_} ({sum(1 for x in xs if not x.get('result'))} open)"
        print(f"{day}: alerts {len(ps)}, you bet {len(tk)} | rule would cut {len(cut)} alerts, {len(tc)} of your bets "
              f"| by sport {dict(collections.Counter(x['sport'] for x in cut))} | your cut bets {rec(tc)}")
        return
    if a.mode == "jrimport":   # the newest Juice Reel CSV posted in the trophy room -> fix / add your bets
        jr_import()
        return
    if a.mode == "betfile":   # your logged bets (last 14 days) as a CSV file in the trophy room -- never in the log
        now = datetime.now(timezone.utc)
        ps = [x for x in fs_recent("scan_plays", "start", (now - timedelta(days=14)).isoformat())
              if x.get("taken") and x.get("kind") in ("h2h", "spread", "total")]
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        cols = ["start", "sport", "away", "home", "kind", "side", "label", "line", "alert_book", "taken_book", "stake",
                "alert_odds", "taken_odds", "taken_price", "tapped_at", "alerted_at", "result", "clv", "clv_pin", "ev",
                "p_close", "p_close_pin", "fair_at_alert"]
        w.writerow(cols)
        for x in sorted(ps, key=lambda x: x["start"]):
            w.writerow([x.get("start"), x.get("sport"), x.get("away"), x.get("home"), x.get("kind"), x.get("side"),
                        x.get("label"), x.get("line"), x.get("book"), _book_held(x), x.get("stake_taken"),
                        x.get("odds_alerted") or x.get("odds"), x.get("taken_odds"), x.get("taken_price"),
                        x.get("tapped_at"), x.get("alerted_at"), x.get("result"), x.get("clv"), x.get("clv_pin"),
                        x.get("ev"), x.get("p_close"), x.get("p_close_pin"), x.get("p_fair")])
        report_send(f"### 📎 Your logged bets (last 14 days)\n-# {len(ps)} bets you tapped Bet it on -- for the export check.")
        if _TROPHY[0]:
            r = requests.post(f"{DAPI}/channels/{_TROPHY[0]}/messages", headers={"Authorization": f"Bot {BOT}"},
                              files={"files[0]": (f"logged_bets_{now.strftime('%Y%m%d')}.csv", buf.getvalue().encode())},
                              data={"payload_json": json.dumps({"content": ""})}, timeout=60)
            log(f"bet file posted: {len(ps)} bets, HTTP {r.status_code}")
        else:
            log("bet file: trophy room not found")
        return
    if a.mode == "sweat":   # 'what to watch' now (trophy room)
        now = datetime.now(timezone.utc)
        ps = fs_recent("scan_plays", "start", (now - timedelta(hours=8)).isoformat())
        log("sweat guide posted" if post_sweat(ps, now) else "sweat guide: no logged bets in the window")
        return
    if a.mode == "boostparlay":   # sports box = "book,boost,min_odds,legs_min,sport[+sport]" e.g. "betrivers,0.25,400,2,nfl+ncaab"
        bk, bo, mo, lm, sps, *cnt = (os.environ.get("SCAN_SPORTS") or "").split(",")
        parlay_pick(sps.split("+"), bk, float(bo), int(lm), 1 + float(mo) / 100, count=int(cnt[0]) if cnt else 1)
        return
    if a.mode == "scoreparlay":   # theScore Bet 20% CBB parlay boost (3+ legs, +300 or longer)
        parlay_pick("ncaab", "espnbet", 0.20, 3, 4.0)
        return
    if a.mode == "parlaycheck":   # sports box = "ncaab:Michigan State,USC,UCLA@+260" -- ML parlay vs the fair line
        spec = os.environ.get("SCAN_SPORTS") or ""
        sp, rest = spec.split(":", 1)
        teams, offered = rest.rsplit("@", 1)
        games, _ = load_fair(sp)
        now = datetime.now(timezone.utc)

        def words(t):
            return [w for w in re.split(r"[^a-z0-9]+", t.lower().replace("state", "st")) if w]

        p_all, found, lines_ = 1.0, 0, []
        for tm in [t.strip() for t in teams.split(",") if t.strip()]:
            hit = None
            for gid, g in games.items():
                if datetime.fromisoformat(g["start"]) < now - timedelta(hours=3):
                    continue
                for side, full in (("a", g["home"]), ("b", g["away"])):
                    fw = words(full)
                    if all(w in fw for w in words(tm)) and (hit is None or len(fw) < len(words(hit[2]))):
                        hit = (g, side, full)
            if not hit or not (hit[0].get("views") or {}).get("h2h"):
                lines_.append(f"• {tm} — not found in the {sp} fair lines")
                continue
            q = fair_side(sp, "h2h", hit[0]["views"]["h2h"], None, hit[1])
            if q is None:
                lines_.append(f"• {tm} — too few books to price")
                continue
            found += 1
            p_all *= q
            lines_.append(f"• {hit[2]} ML — fair **{american(q):+d}** ({q * 100:.0f}%)")
        o = float(offered)
        ev_ = p_all / prob(o) - 1
        ok = found == len([t for t in teams.split(",") if t.strip()])
        report_send("\n".join([f"### 🔍 Parlay check: {teams} @ {offered}"] + lines_ + (
            [f"Fair parlay **{american(p_all):+d}** vs offered **{o:+.0f}** → **{ev_ * 100:+.0f}% EV** "
             + ("✅ bet it" if ev_ > 0.02 else "❌ skip")] if ok else ["Couldn't price every leg."])))
        log(f"parlaycheck: {found} legs priced, EV {ev_ * 100:+.0f}%" if ok else f"parlaycheck: {found} legs priced")
        return
    if a.mode == "mgmboost":   # BetMGM: 10% odds boost token on one straight bet + 15% parlay boost token
        boost_pick(a.sport or "nfl", "betmgm", 0.10, -10000, parlay_boost=0.15)
        return
    if a.mode == "fdboost":   # every FanDuel line ranked for a 50% profit boost (fresh pull, ~5 credits a game)
        boost_pick(a.sport or "nfl", os.environ.get("BOOST_BOOK", "fanduel"), float(os.environ.get("BOOST", "0.5")),
                   float(os.environ.get("BOOST_MIN_ODDS", "-200")))
        return
    if a.mode == "promo":   # boost builder: fair odds + the worst price worth taking with a profit boost (no credits)
        promo_board(a.sport or "nfl")
        return
    if a.mode == "fields":   # health check: are the tracking fields being saved on today's plays? (counts only)
        now = datetime.now(timezone.utc)
        ps = [x for x in fs_recent("scan_plays", "start", (now - timedelta(hours=6)).isoformat())
              if (x.get("found") or x.get("alerted_at") or "") >= (now - timedelta(hours=10)).isoformat()]
        print(f"plays found in the last 10h: {len(ps)} (posted {sum(1 for x in ps if x.get('alerted'))})")
        for f in ("fv", "off_main", "test", "overcap", "early", "shadow", "rel", "msg_id", "taken", "tapped_at", "clv_taken",
                  "p_close", "result"):
            print(f"  {f:10s} {sum(1 for x in ps if x.get(f) not in (None, False, ''))}")
        print("  fv methods:", {k: sum(1 for x in ps if k in (x.get('fv') or {})) for k in ("live", "circa3x", "circa1x", "nocirca", "circa", "pin", "equal", "fresh", "exblend")})
        print("  DraftKings (log-only):", sum(1 for x in ps if x.get("book") == "draftkings"), "plays;",
              sum(1 for x in ps if x.get("book") == "draftkings" and not x.get("test")), "at the bar")
        print("  by sport:", {SPORTS[s_]['label']: sum(1 for x in ps if x['sport'] == s_) for s_ in SPORTS if any(x['sport'] == s_ for x in ps)})
        print("  credits:", (fs_get("scan_state/credits") or {}).get("used"), "this month;",
              ((fs_get("scan_state/credits") or {}).get("days") or {}))
        print("  morning report posted for:", (fs_get("scan_state/morning") or {}).get("day"))
        for sp in ("nba", "ncaab", "nhl", "nfl", "ncaaf"):   # how fresh each sport's fair line is
            fz = fair_doc(sp)
            if fz.get("pulled"):
                age = (now - datetime.fromisoformat(fz["pulled"])).total_seconds() / 60
                up = sum(1 for g in (fz.get("games") or {}).values() if datetime.fromisoformat(g["start"]) > now)
                print(f"  fair line {sp}: last pulled {age:.0f} min ago, {up} upcoming games")
        return
    if a.mode == "timing":
        return print(timing_report(datetime.now(timezone.utc)))
    if a.mode == "cfbrecord":   # CFB plays posted to Discord this season, by kind (totals only -- public log)
        st = fs_get("cfb_odds_state/current") or {}
        ps = [x for x in (st.get("posted") or {}).values() if x.get("result") in ("win", "loss", "push")]
        print(f"{len(ps)} graded CFB posted plays; kinds: {sorted({x.get('kind', 'ev') for x in ps})}")
        for kind in sorted({x.get("kind", "ev") for x in ps}):
            xs = [x for x in ps if x.get("kind", "ev") == kind]
            for label, sub in (("all", xs), ("went off the board", [x for x in xs if x.get("status") == "off"]),
                               ("stayed on", [x for x in xs if x.get("status") != "off"])):
                if not sub:
                    continue
                w = sum(x["result"] == "win" for x in sub); l_ = sum(x["result"] == "loss" for x in sub)
                u = sum(x.get("units") or 0 for x in sub)
                c = [x["close_ev"] for x in sub if x.get("close_ev") is not None]
                print(f"  {kind:12s} {label:20s} {len(sub):4d} plays  {w}-{l_}  {u:+.2f}u ({u / len(sub):+.1%})"
                      + (f"  avg CLV {sum(c) / len(c):+.2%}, beat close {sum(v > 0 for v in c)}/{len(c)}" if c else ""))
        by_wk = {}
        for x in ps:
            by_wk.setdefault((x.get("kind", "ev"), str(x.get("ev_key", "")).split(":")[0][:12] or "?"), []).append(x)
        return
    if a.mode == "taken":   # today's alerts and your ✅/❌ (teams and books only -- this log is public)
        now = datetime.now(timezone.utc)
        ps = sorted((x for x in fs_recent("scan_plays", "start", (now - timedelta(days=1)).isoformat())
                     if x.get("alerted") and not x.get("superseded")), key=lambda x: x.get("alerted_at") or "")
        for x in ps[-40:]:
            mark = {True: "BET ✅", False: "passed ❌", None: "-"}[x.get("taken")]
            t = datetime.fromisoformat(x["alerted_at"]).astimezone(ET).strftime("%-I:%M %p") if x.get("alerted_at") else ""
            print(f"{t:>8s}  {mark:10s} {SPORTS[x['sport']]['label']:4s} {x['label'][:34]:34s} @ {BOOK_NAMES.get(x['book'], x['book']):11s}"
                  f" {'msg' if x.get('msg_id') else 'no msg'}")
        print("tapped or answered (all docs, superseded too):")
        for x in sorted((x for x in fs_recent("scan_plays", "start", (now - timedelta(days=1)).isoformat())
                         if x.get("tapped_at") or x.get("taken") is not None or x.get("status_final")),
                        key=lambda x: x.get("alerted_at") or ""):
            print(f"  {SPORTS[x['sport']]['label']:4s} {x['label'][:30]:30s} taken={x.get('taken')!s:5s} "
                  f"reason={x.get('pass_reason')!s:14s} tapped={'y' if x.get('tapped_at') else 'n'} "
                  f"final={'y' if x.get('status_final') else 'n'} sup={'y' if x.get('superseded') else 'n'} "
                  f"alerted={'y' if x.get('alerted') else 'n'} via={x.get('via')}")
        return print(f"{sum(1 for x in ps if x.get('taken'))} marked bet, {sum(1 for x in ps if x.get('taken') is False)} passed, "
                     f"{len(ps)} alerts in the last day")
    if a.mode == "cbbbooks":
        return print(cbb_book_report())
    if a.mode == "books":
        return print(book_report(datetime.now(timezone.utc)) or "no scorecard yet")
    if a.mode == "pull":
        now = datetime.now(timezone.utc)
        st = credits_state(now)
        seen = {p["_id"]: p for p in fs_recent("scan_plays", "start", (now - timedelta(days=2)).isoformat())}
        for s in sports:
            games, plays = pull(s, now, st, "manual")
            if games is not None:
                save_fair(s, games, now.isoformat(), {})
                found = list(plays)
                for x in exchange_quotes(s, games):
                    p = evaluate(s, x["g"], x["kind"], x["side"], x["line"], x["book"], x["odds"], now, x["prob"], allow_test=True)
                    if p and not (x["size"] is not None and x["size"] < MIN_SIZE_USD):
                        found.append((x["gid"], x["g"], p, x["size"]))
                log(f"[{s}] {record(found, seen, now)} alert(s)")
        return
    watch(a.minutes, sports)


if __name__ == "__main__":
    main()
