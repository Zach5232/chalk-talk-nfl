"""Kalshi price ladders (crypto, gold, silver, S&P, Nasdaq, oil) + free reference prices (owner, Dec 11 2026: log-only).

Every SNAP_MIN minutes:
  * Kalshi: every open market in the daily / weekly / monthly / year-end ladder series below (bid / ask / size / volume,
    strike, settlement time). No 15-minute or hourly series: those are bot territory.
  * Reference prices for a fair line: Deribit's BTC / ETH index and implied-volatility index (DVOL), CBOE's volatility
    indexes (VIX, VXN, GVZ, OVX) and index levels, and Pyth's prices (the settlement source for some Kalshi markets).
The review prices every rung from spot + implied vol and checks whether prices that looked off moved toward fair and
would have paid after fees. Nothing is posted, no database, no odds credits; snapshots go to marchive/ and the
workflow pushes them to the owner's private repo.
"""
import gzip, json, math, os, sys, time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
UA = {"User-Agent": "value-scan-markets", "Accept": "application/json"}
ARCHIVE_DIR = os.environ.get("MARKETS_ARCHIVE_DIR", "marchive")
SNAP_MIN = int(os.environ.get("MARKETS_SNAP_MIN", "15"))
SERIES = ["KXBTC15M", "KXETH15M", "KXBTCD", "KXETHD", "KXBTCY", "KXETHY", "KXSOLD26", "KXXRPY", "KXBTCMAXMON", "KXETHMAXMON",
          "KXGOLDD", "KXGOLDW", "KXGOLDMON", "KXGOLDY", "KXSILVERD", "KXSILVERW", "KXSILVERMON",
          "KXINX", "KXINXW", "KXINXM", "KXINXY", "KXINXEOYCLOSE", "KXNASDAQ100", "KXNASDAQ100W", "KXNASDAQ100M",
          "KXNASDAQ100Y", "KXWTI", "KXWTIW"]
KEEP_K = ("ticker", "event_ticker", "yes_sub_title", "floor_strike", "cap_strike", "strike_type",
          "yes_bid_dollars", "yes_ask_dollars", "no_bid_dollars", "no_ask_dollars", "yes_bid_size", "yes_ask_size",
          "last_price_dollars", "volume", "open_interest", "close_time", "expected_expiration_time", "status",
          "yes_bid_size_fp", "yes_ask_size_fp", "volume_fp", "open_interest_fp", "open_time")
CBOE = []  # cdn.cboe.com refuses automated clients (403); off
PYTH_ASSETS_ALL = {"XAU/USD": "metal", "XAG/USD": "metal", "BTC/USD": "crypto", "ETH/USD": "crypto", "SOL/USD": "crypto",
               "XRP/USD": "crypto"}
PYTH_ASSETS = {}  # Hermes price endpoint now needs an API key (401); off until the owner gets one


def log(*a):
    print(datetime.now(ZoneInfo("America/New_York")).strftime("%H:%M:%S"), *a, flush=True)


_LAST = [0.0]


def kget(path, params=None):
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


def jget(url, params=None):
    r = requests.get(url, params=params, headers=UA, timeout=30)
    r.raise_for_status()
    return r.json()


def archive(kind, payload, now):
    d = os.path.join(ARCHIVE_DIR, now.strftime("%Y-%m-%d"))
    os.makedirs(d, exist_ok=True)
    run = os.environ.get("GITHUB_RUN_ID", "local")
    with gzip.open(os.path.join(d, f"markets_{kind}_{run}.jsonl.gz"), "at") as fh:
        fh.write(json.dumps({"t": now.isoformat(), "kind": kind, "data": payload}, separators=(",", ":")) + "\n")


def kalshi_ladders():
    out = {}
    for s in SERIES:
        rows, cursor = [], None
        try:
            for _ in range(10):
                d = kget("/markets", dict(series_ticker=s, status="open", limit=1000, **({"cursor": cursor} if cursor else {})))
                rows += [{k: m.get(k) for k in KEEP_K if m.get(k) is not None} for m in d.get("markets", []) or []]
                cursor = d.get("cursor")
                if not cursor:
                    break
        except Exception as e:  # noqa: BLE001
            log(f"kalshi {s}: {type(e).__name__}: {str(e)[:80]}")
        if rows:
            out[s] = rows
    return out


def deribit():
    out = {}
    now_ms = int(time.time() * 1000)
    for cur in ("BTC", "ETH"):
        try:
            out[f"{cur}_index"] = jget("https://www.deribit.com/api/v2/public/get_index_price",
                                       dict(index_name=f"{cur.lower()}_usd"))["result"]["index_price"]
            v = jget("https://www.deribit.com/api/v2/public/get_volatility_index_data",
                     dict(currency=cur, resolution=60, start_timestamp=now_ms - 600_000, end_timestamp=now_ms))["result"]["data"]
            out[f"{cur}_dvol"] = v[-1][4] if v else None   # [ts, open, high, low, close]
        except Exception as e:  # noqa: BLE001
            log(f"deribit {cur}: {type(e).__name__}: {str(e)[:80]}")
    return out


def deribit_options():
    """Hourly: every BTC / ETH option's mark implied vol (the smile, for strikes far from spot)."""
    out = {}
    for cur in ("BTC", "ETH"):
        try:
            res = jget("https://www.deribit.com/api/v2/public/get_book_summary_by_currency",
                       dict(currency=cur, kind="option"))["result"]
            out[cur] = [[x["instrument_name"], x.get("mark_iv"), x.get("underlying_price")] for x in res]
        except Exception as e:  # noqa: BLE001
            log(f"deribit options {cur}: {type(e).__name__}: {str(e)[:80]}")
    return out


def cboe():
    out = {}
    for s in CBOE:
        try:
            d = jget(f"https://cdn.cboe.com/api/global/delayed_quotes/quotes/{s}.json").get("data", {})
            out[s] = {k: d.get(k) for k in ("current_price", "prev_day_close", "last_trade_time")}
        except Exception as e:  # noqa: BLE001
            log(f"cboe {s}: {type(e).__name__}: {str(e)[:80]}")
    return out


_PYTH_IDS = {}


def pyth():
    if not _PYTH_IDS:
        for sym in PYTH_ASSETS:
            base = sym.split("/")[0]
            try:
                feeds = jget("https://hermes.pyth.network/v2/price_feeds", dict(query=base))
                def _ok(f):
                    vals = [str(v).upper() for v in (f.get("attributes") or {}).values()]
                    return any(v == sym or v.endswith("." + sym) or v == sym.replace("/", "") for v in vals)
                hit = [f for f in feeds if _ok(f)]
                if hit:
                    _PYTH_IDS[sym] = hit[0]["id"]
                else:
                    log(f"pyth lookup {sym}: no match in {len(feeds)} feeds; sample {str(feeds[:1])[:300]}")
            except Exception as e:  # noqa: BLE001
                log(f"pyth lookup {sym}: {type(e).__name__}: {str(e)[:80]}")
    if not _PYTH_IDS:
        return {}
    try:
        d = jget("https://hermes.pyth.network/v2/updates/price/latest",
                 [("ids[]", i) for i in _PYTH_IDS.values()] + [("parsed", "true")])
        by_id = {v: k for k, v in _PYTH_IDS.items()}
        out = {}
        for p in d.get("parsed", []):
            pr = p["price"]
            out[by_id.get(p["id"], p["id"])] = dict(price=int(pr["price"]) * 10 ** int(pr["expo"]),
                                                    conf=int(pr["conf"]) * 10 ** int(pr["expo"]), t=pr["publish_time"])
        return out
    except Exception as e:  # noqa: BLE001
        log(f"pyth prices: {type(e).__name__}: {str(e)[:80]}")
        return {}


def snapshot(now, with_options):
    lad = kalshi_ladders()
    ref = dict(deribit=deribit(), cboe=cboe(), pyth=pyth())
    if with_options:
        ref["deribit_options"] = deribit_options()
    archive("snap", dict(kalshi=lad, ref=ref), now)
    quoted = sum(1 for rows in lad.values() for m in rows if m.get("yes_ask_dollars") not in (None, "0.0000", "1.0000"))
    log(f"kalshi {len(lad)} series, {sum(len(v) for v in lad.values())} markets ({quoted} quoted); "
        f"refs: deribit {len(ref['deribit'])}, cboe {len(ref['cboe'])}, pyth {len(ref['pyth'])}"
        + (f", options {sum(len(v) for v in ref.get('deribit_options', {}).values())}" if with_options else ""))


def main(minutes):
    t_end = time.time() + minutes * 60
    last_opt = 0.0
    while True:
        try:
            opt = time.time() - last_opt >= 3600
            snapshot(datetime.now(timezone.utc), opt)
            if opt:
                last_opt = time.time()
        except Exception as e:  # noqa: BLE001
            log(f"snapshot failed: {type(e).__name__}: {str(e)[:120]}")
        # next snapshot 1 minute after a quarter hour, so each Kalshi 15-minute window is seen just after it opens
        now = time.time()
        nxt = math.floor((now - 60) / 900) * 900 + 960
        if nxt - now < 120:
            nxt += 900
        if nxt > t_end:
            break
        time.sleep(nxt - now)


if __name__ == "__main__":
    main(float(sys.argv[1]) if len(sys.argv) > 1 else 0)
