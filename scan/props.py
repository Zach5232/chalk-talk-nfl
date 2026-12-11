"""Player props from the free exchange feeds (owner, Dec 11 2026: start collecting, log-only).

Every SNAP_MIN minutes, for NBA / NFL / NHL games starting within WITHIN_H hours:
  * Novig: every open player-prop market (points, rebounds, assists, PRA, threes, steals, blocks, yards, ...) with
    each outcome's best bid / ask and size,
  * Kalshi: every open market in its player-prop series for those games (bid / ask / size / volume).
The last snapshot before a game starts is its free "close": the review blends the exchanges' no-vig mids into a
closing line per player prop and measures which prices beat it. Nothing is posted, no database is touched and no
odds credits are used; snapshots go to parchive/ and the workflow pushes them to the owner's private repo.
"""
import gzip, json, os, sys, time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

NOVIG = "https://api.novig.com/v3/public"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
UA = {"User-Agent": "value-scan-props", "Accept": "application/json"}
ARCHIVE_DIR = os.environ.get("PROPS_ARCHIVE_DIR", "parchive")
SNAP_MIN = int(os.environ.get("PROPS_SNAP_MIN", "10"))
WITHIN_H = float(os.environ.get("PROPS_WITHIN_H", "4"))
LEAGUES = ("NBA", "NFL", "NHL")
GAME_TYPES = {"MONEY", "SPREAD", "TOTAL", "TEAM_TOTAL", "SPREAD_1H", "TOTAL_1H", "TEAM_TOTAL_1H", "MONEY_1H",
              "SPREAD_1Q", "TOTAL_1Q", "MONEY_1Q", "SPREAD_1P", "TOTAL_1P", "MONEY_1P"}
KALSHI_SERIES = {
    "NBA": ["KXNBAPTS", "KXNBAREB", "KXNBAAST", "KXNBA3PT", "KXNBAPRA", "KXNBAPR", "KXNBAPA", "KXNBARA", "KXNBASTL",
            "KXNBABLK", "KXNBASTOCK", "KXNBA2DPROT", "KXNBALADDERPTS", "KXNBALADDER3PT"],
    "NFL": ["KXNFLPASSYDS", "KXNFLRSHYDS", "KXNFLRECYDS", "KXNFLANYTD", "KXNFLLADDERREC", "KXNFLLADDERRSHYDS",
            "KXNFL2TD", "KXNFLFIRSTTD"],
    "NHL": ["KXNHLSAVES", "KXNHLSAVE"],
}
KEEP_K = ("ticker", "event_ticker", "title", "subtitle", "yes_sub_title", "no_sub_title", "floor_strike", "cap_strike",
          "strike_type", "yes_bid", "yes_ask", "no_bid", "no_ask", "yes_bid_dollars", "yes_ask_dollars",
          "no_bid_dollars", "no_ask_dollars", "yes_bid_size", "yes_ask_size", "volume", "open_interest",
          "expected_expiration_time", "close_time", "status", "rules_primary")


def log(*a):
    print(datetime.now(ZoneInfo("America/New_York")).strftime("%H:%M:%S"), *a, flush=True)


_LAST = [0.0]


def kget(path, params=None):
    """Kalshi allows about one call a second; back off on 429."""
    for i in range(6):
        wait = 1.2 - (time.time() - _LAST[0])
        if wait > 0:
            time.sleep(wait)
        _LAST[0] = time.time()
        r = requests.get(f"{KALSHI}{path}", params=params, headers=UA, timeout=30)
        if r.status_code == 429:
            time.sleep(3 * (i + 1))
            continue
        r.raise_for_status()
        return r.json()
    return {}


def nget(path, params=None):
    r = requests.get(f"{NOVIG}{path}", params=params, headers=UA, timeout=30)
    r.raise_for_status()
    return r.json()


def archive(kind, payload, now):
    d = os.path.join(ARCHIVE_DIR, now.strftime("%Y-%m-%d"))
    os.makedirs(d, exist_ok=True)
    run = os.environ.get("GITHUB_RUN_ID", "local")
    with gzip.open(os.path.join(d, f"props_{kind}_{run}.jsonl.gz"), "at") as fh:
        fh.write(json.dumps({"t": now.isoformat(), "kind": kind, "data": payload}, separators=(",", ":")) + "\n")


def novig_props(league, now):
    """Open player-prop markets for games starting within WITHIN_H hours (with best bid / ask where quoted)."""
    lim = (now + timedelta(hours=WITHIN_H)).timestamp() * 1000
    events = {e["eventId"]: e.get("description") for e in (nget("/catalog/events", dict(league=league)) or {}).get("items", [])}
    out, after = [], None
    for _ in range(40):
        d = nget("/catalog/markets", dict(league=league, **({"after": after} if after else {})))
        for m in d.get("items", []):
            if (m.get("status") != "OPEN" or m.get("marketType") in GAME_TYPES
                    or not (now.timestamp() * 1000 < (m.get("startsTs") or 0) <= lim)):
                continue
            out.append(dict(id=m["marketId"], ev=m.get("eventId"), game=events.get(m.get("eventId")), type=m.get("marketType"),
                            desc=m.get("description"), strike=m.get("strike"), start=m.get("startsTs"), voids=m.get("voids"),
                            vol=m.get("volume"), oi=m.get("openInterest"),
                            outs=[{k: o.get(k) for k in ("name", "side", "bid", "ask", "last")} for o in m.get("outcomes", [])]))
        after = d.get("next")
        if not after:
            break
    return out


def kalshi_props(league, now):
    lim = now + timedelta(hours=WITHIN_H + 4)   # a prop expires after its game ends (~3 h after the start)
    out = []
    for s in KALSHI_SERIES[league]:
        cursor = None
        for _ in range(10):
            d = kget("/markets", dict(series_ticker=s, status="open", limit=1000, **({"cursor": cursor} if cursor else {})))
            for m in d.get("markets", []) or []:
                exp = m.get("expected_expiration_time") or m.get("close_time")
                try:
                    if exp and datetime.fromisoformat(exp.replace("Z", "+00:00")) > lim:
                        continue
                except ValueError:
                    pass
                out.append({k: m.get(k) for k in KEEP_K if m.get(k) is not None})
            cursor = d.get("cursor")
            if not cursor:
                break
    return out


def snapshot(now):
    for lg in LEAGUES:
        try:
            nv = novig_props(lg, now)
        except Exception as e:  # noqa: BLE001 -- one feed down never stops the other
            nv = []
            log(f"[{lg}] novig: {type(e).__name__}: {str(e)[:100]}")
        try:
            ks = kalshi_props(lg, now) if nv else []   # Kalshi only when there are games in the window
        except Exception as e:  # noqa: BLE001
            ks = []
            log(f"[{lg}] kalshi: {type(e).__name__}: {str(e)[:100]}")
        if nv or ks:
            archive(lg.lower(), dict(novig=nv, kalshi=ks), now)
        quoted = sum(1 for m in nv if any((o.get("bid") or {}).get("price") for o in m["outs"]))
        log(f"[{lg}] novig {len(nv)} prop markets ({quoted} quoted), kalshi {len(ks)}")


def main(minutes):
    t_end = time.time() + minutes * 60
    while True:
        try:
            snapshot(datetime.now(timezone.utc))
        except Exception as e:  # noqa: BLE001
            log(f"snapshot failed: {type(e).__name__}: {str(e)[:120]}")
        if time.time() + SNAP_MIN * 60 > t_end:
            break
        time.sleep(SNAP_MIN * 60)


if __name__ == "__main__":
    main(float(sys.argv[1]) if len(sys.argv) > 1 else 0)
