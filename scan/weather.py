"""Kalshi daily-high temperature markets vs a forecast fair line (owner, Dec 8 2026: log-only test, 2-3 weeks).

Every SNAP_MIN minutes, for every open Kalshi daily-high market in a US city we can locate:
  * Kalshi's bid / ask / size / volume for each temperature bracket (free API),
  * a fair probability per bracket from free forecasts: the Open-Meteo ensemble (GFS + ECMWF + ICON members, ~120),
    the National Weather Service's own forecast high, and the station's observed high so far today
    (a high already reached can't go down),
  * what a bet at the ask would be worth against that fair line, after Kalshi's fee.
Results (which bracket won) are logged as they settle. Nothing is posted, no database is touched and no odds credits
are used: every snapshot goes to archive/ and the workflow pushes it to the owner's private repo.

The fair line here is v0 on purpose: the raw forecast is logged in full (every ensemble member, the NWS high, the
observed high) so the bias and spread can be calibrated on settled results before anything is trusted.
"""
import gzip, json, math, os, re, sys, time
from datetime import datetime, timedelta, timezone
from statistics import NormalDist
from zoneinfo import ZoneInfo

import requests

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
NWS = "https://api.weather.gov"
ENS = "https://ensemble-api.open-meteo.com/v1/ensemble"
UA = {"User-Agent": "value-scan-weather-test", "Accept": "application/json"}
ARCHIVE_DIR = os.environ.get("WEATHER_ARCHIVE_DIR", "warchive")
SNAP_MIN = int(os.environ.get("WEATHER_SNAP_MIN", "15"))
FEE_RATE = 0.07            # Kalshi taker fee: 0.07 x price x (1 - price) per contract, rounded up to the cent
SIGMA_SAME_DAY = 1.5       # v0 spread added to each ensemble member (deg F), to be calibrated
SIGMA_NEXT_DAY = 2.0
N = NormalDist()

# Kalshi settles on the NWS daily climate report (CLI) for these stations
STATIONS = {
    "CLINYC": ("KNYC", 40.7789, -73.9692, "America/New_York"),
    "CLIMDW": ("KMDW", 41.7868, -87.7522, "America/Chicago"),
    "CLIMIA": ("KMIA", 25.7906, -80.3164, "America/New_York"),
    "CLIAUS": ("KATT", 30.3208, -97.7604, "America/Chicago"),
    "CLIDEN": ("KDEN", 39.8466, -104.6562, "America/Denver"),
    "CLIPHL": ("KPHL", 39.8733, -75.2268, "America/New_York"),
    "CLISFO": ("KSFO", 37.6197, -122.3656, "America/Los_Angeles"),
    "CLIMSP": ("KMSP", 44.8831, -93.2289, "America/Chicago"),
    "CLIDFW": ("KDFW", 32.8998, -97.0403, "America/Chicago"),
    "CLIDAL": ("KDAL", 32.8471, -96.8518, "America/Chicago"),
    "CLILAX": ("KLAX", 33.9382, -118.3866, "America/Los_Angeles"),
    "CLIBOS": ("KBOS", 42.3606, -71.0097, "America/New_York"),
    "CLISEA": ("KSEA", 47.4447, -122.3144, "America/Los_Angeles"),
    "CLIHOU": ("KHOU", 29.6375, -95.2825, "America/Chicago"),
    "CLIIAH": ("KIAH", 29.9844, -95.3414, "America/Chicago"),
    "CLILAS": ("KLAS", 36.0719, -115.1634, "America/Los_Angeles"),
    "CLIATL": ("KATL", 33.6301, -84.4418, "America/New_York"),
    "CLIDCA": ("KDCA", 38.8483, -77.0342, "America/New_York"),
    "CLIPHX": ("KPHX", 33.4278, -112.0036, "America/Phoenix"),
    "CLIOKC": ("KOKC", 35.3889, -97.6006, "America/Chicago"),
    "CLISAT": ("KSAT", 29.5443, -98.4839, "America/Chicago"),
    "CLISAN": ("KSAN", 32.7336, -117.1831, "America/Los_Angeles"),
    "CLIMSY": ("KMSY", 29.9934, -90.2581, "America/Chicago"),
    "CLIEWR": ("KEWR", 40.6895, -74.1745, "America/New_York"),
    "CLISDF": ("KSDF", 38.1740, -85.7365, "America/New_York"),
    "CLITTN": ("KTTN", 40.2767, -74.8135, "America/New_York"),
}


def log(*a):
    print(datetime.now(ZoneInfo("America/New_York")).strftime("%H:%M:%S"), *a, flush=True)


_LAST = [0.0]


def kget(path, params=None):
    """Kalshi is strict about rate: one call every ~1.2 s, backing off on 429."""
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
    raise RuntimeError("kalshi: rate limited")


def wget(url, params=None):
    for i in range(3):
        try:
            r = requests.get(url, params=params, headers=UA, timeout=30)
            if r.status_code == 200:
                return r.json()
        except requests.RequestException:
            pass
        time.sleep(2 * (i + 1))
    return None


def archive(kind, rows, now):
    if not rows:
        return
    d = os.path.join(ARCHIVE_DIR, now.strftime("%Y-%m-%d"))
    os.makedirs(d, exist_ok=True)
    run = os.environ.get("GITHUB_RUN_ID", "local")
    with gzip.open(os.path.join(d, f"weather_{kind}_{run}.jsonl.gz"), "at") as fh:
        fh.write(json.dumps({"t": now.isoformat(), "kind": kind, "data": rows}, separators=(",", ":"), default=str) + "\n")


def high_series():
    """Kalshi's daily-high series (US and international); only those settling on a station we know get priced."""
    out = []
    d = kget("/series", {"category": "Climate and Weather"})
    for s in d.get("series") or []:
        t = s.get("ticker") or ""
        if re.match(r"^KXHIGH", t) and "WEEK" not in t and not t.startswith("KXHIGHNYD") and t != "KXHIGHUS":
            out.append(t)
    return sorted(set(out))


def fdollar(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def bracket(m):
    """(lo, hi) whole degrees for a YES, inclusive; None = open-ended."""
    st, fl, cp = m.get("strike_type"), m.get("floor_strike"), m.get("cap_strike")
    if st == "greater" and fl is not None:
        return (math.floor(fl) + 1, None)
    if st == "less" and cp is not None:
        return (None, math.ceil(cp) - 1)
    if st == "between" and fl is not None and cp is not None:
        return (math.ceil(fl), math.floor(cp))
    return None


_GRID = {}


def nws_high(station, lat, lon, day):
    """The NWS forecast high for that local date (daytime period), or None."""
    if station not in _GRID:
        p = wget(f"{NWS}/points/{lat},{lon}")
        if not p:
            return None
        _GRID[station] = p["properties"]["forecast"]
    f = wget(_GRID[station])
    for per in ((f or {}).get("properties") or {}).get("periods") or []:
        if per.get("isDaytime") and per.get("startTime", "")[:10] == day:
            return per.get("temperature")
    return None


def obs_high(station, tz, day):
    """Highest temperature the station has reported since local midnight of that date (deg F), or None."""
    start = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo(tz))
    if datetime.now(timezone.utc) < start:
        return None
    o = wget(f"{NWS}/stations/{station}/observations", {"start": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    vals = []
    for f in (o or {}).get("features") or []:
        p = f.get("properties") or {}
        ts = p.get("timestamp") or ""
        c = (p.get("temperature") or {}).get("value")
        if c is not None and ts[:10] >= day[:10]:
            try:
                if datetime.fromisoformat(ts).astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d") == day:
                    vals.append(c * 9 / 5 + 32)
            except ValueError:
                pass
    return round(max(vals), 1) if vals else None


def ensemble(lat, lon, tz):
    """{date: [member daily highs deg F]} from the GFS, ECMWF and ICON ensembles."""
    d = wget(ENS, dict(latitude=lat, longitude=lon, daily="temperature_2m_max", temperature_unit="fahrenheit",
                       models="gfs_seamless,ecmwf_ifs025,icon_seamless", timezone=tz, forecast_days=4))
    if not d or "daily" not in d:
        return {}
    dl = d["daily"]
    ks = [k for k in dl if k.startswith("temperature_2m_max")]
    return {t: sorted(round(dl[k][i], 1) for k in ks if dl[k][i] is not None) for i, t in enumerate(dl["time"])}


def fair_probs(members, sigma, floor_obs, brackets):
    """P(YES) per bracket: each member + normal(0, sigma), rounded to a whole degree, never below the high already
    observed today."""
    if not members:
        return {}
    lo_t = math.floor(min(members) - 4 * sigma)
    hi_t = math.ceil(max(members) + 4 * sigma)
    if floor_obs is not None:
        lo_t = min(lo_t, math.floor(floor_obs))
        hi_t = max(hi_t, math.ceil(floor_obs) + 1)
    pmf = {}
    for n in range(lo_t, hi_t + 1):
        pmf[n] = sum(N.cdf((n + 0.5 - m) / sigma) - N.cdf((n - 0.5 - m) / sigma) for m in members) / len(members)
    if floor_obs is not None:   # the day's high is at least what's been observed (reported in whole degrees)
        f = round(floor_obs)
        below = sum(p for n, p in pmf.items() if n < f)
        pmf = {n: (0.0 if n < f else p + (below if n == f else 0.0)) for n, p in pmf.items()}
    out = {}
    for tk, (lo, hi) in brackets.items():
        out[tk] = round(sum(p for n, p in pmf.items() if (lo is None or n >= lo) and (hi is None or n <= hi)), 4)
    return out


def fee(p):
    return math.ceil(FEE_RATE * p * (1 - p) * 100 - 1e-9) / 100


def snapshot(series_list, now, matched=None):
    rows, skipped = [], set()
    ens_cache, nws_cache, obs_cache = {}, {}, {}
    for s in series_list:
        try:
            ms = kget("/markets", {"series_ticker": s, "status": "open", "limit": 200}).get("markets") or []
        except Exception as e:  # noqa: BLE001
            log(f"{s}: {type(e).__name__}")
            continue
        events = {}
        for m in ms:
            events.setdefault(m["event_ticker"], []).append(m)
        for ev, mk in events.items():
            code = (re.findall(r"\((CLI[A-Z]{3})\)", mk[0].get("rules_primary") or "") or [None])[0]
            if code not in STATIONS:
                skipped.add(f"{s}:{code}")
                continue
            station, lat, lon, tz = STATIONS[code]
            if matched is not None:
                matched.add(s)
            day = None
            m_ = re.search(r"-(\d{2})([A-Z]{3})(\d{2})$", ev)
            if m_:
                day = datetime.strptime(f"20{m_.group(1)}-{m_.group(2).title()}-{m_.group(3)}", "%Y-%b-%d").strftime("%Y-%m-%d")
            if not day:
                continue
            if station not in ens_cache:
                ens_cache[station] = ensemble(lat, lon, tz)
                nws_cache[station] = {}
                obs_cache[station] = {}
            if day not in nws_cache[station]:
                nws_cache[station][day] = nws_high(station, lat, lon, day)
                obs_cache[station][day] = obs_high(station, tz, day)
            members = ens_cache[station].get(day) or []
            local_today = now.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d")
            sigma = SIGMA_SAME_DAY if day <= local_today else SIGMA_NEXT_DAY
            br = {m["ticker"]: bracket(m) for m in mk if bracket(m)}
            fair = fair_probs(members, sigma, obs_cache[station][day], br)
            # variant: the ensemble re-centred on the NWS forecast high (the NWS number is corrected for the station;
            # the raw ensemble runs ~1-3 deg cold vs Kalshi on day one). Both logged; calibration picks.
            nh = nws_cache[station][day]
            med = members[len(members) // 2] if members else None
            fair_n = fair_probs([m + (nh - med) for m in members], sigma, obs_cache[station][day], br) \
                if (nh is not None and med is not None) else {}
            for m in mk:
                tk = m["ticker"]
                ya, yb = fdollar(m.get("yes_ask_dollars")), fdollar(m.get("yes_bid_dollars"))
                na = fdollar(m.get("no_ask_dollars"))
                fp = fair.get(tk)
                row = dict(series=s, event=ev, ticker=tk, day=day, station=station, br=br.get(tk),
                           yes_bid=yb, yes_ask=ya, no_ask=na,
                           yes_bid_size=fdollar(m.get("yes_bid_size_fp")), yes_ask_size=fdollar(m.get("yes_ask_size_fp")),
                           vol=fdollar(m.get("volume_fp")), oi=fdollar(m.get("open_interest_fp")),
                           close=m.get("close_time"), fair=fp, fair_nws=fair_n.get(tk), sigma=sigma)
                if fp is not None and ya:
                    row["ev_yes"] = round(fp - ya - fee(ya), 4)
                if fp is not None and na:
                    row["ev_no"] = round((1 - fp) - na - fee(na), 4)
                rows.append(row)
            rows.append(dict(event=ev, forecast=True, station=station, day=day, members=members,
                             nws=nws_cache[station][day], obs=obs_cache[station][day], sigma=sigma))
    archive("snap", rows, now)
    edges = [r for r in rows if max(r.get("ev_yes") or -1, r.get("ev_no") or -1) >= 0.05 and (r.get("yes_ask") or 0) > 0]
    log(f"snapshot: {sum(1 for r in rows if 'ticker' in r)} brackets, {sum(1 for r in rows if r.get('forecast'))} events, "
        f"{len(edges)} at 5%+ vs fair (log only)" + (f"; no station for {sorted(skipped)}" if skipped else ""))


def results(series_list, now):
    """Settled brackets in the last few days (which one won) -- for grading."""
    rows = []
    for s in series_list:
        try:
            ms = kget("/markets", {"series_ticker": s, "status": "settled", "limit": 200,
                                   "min_close_ts": int((now - timedelta(days=4)).timestamp())}).get("markets") or []
        except Exception:  # noqa: BLE001
            continue
        rows += [dict(series=s, event=m["event_ticker"], ticker=m["ticker"], result=m.get("result"),
                      value=m.get("expiration_value"), br=bracket(m)) for m in ms]
    archive("result", rows, now)
    log(f"results: {len(rows)} settled brackets")


def main(minutes):
    t_end = time.time() + minutes * 60
    series_list = high_series()
    log(f"{len(series_list)} daily-high series")
    last_res, first = 0.0, True
    while True:
        now = datetime.now(timezone.utc)
        try:
            matched = set()
            snapshot(series_list, now, matched)
            if first and matched:   # after the first pass only the US cities we can price (Kalshi allows ~1 call / s)
                series_list = sorted(matched)
                log(f"pricing {len(series_list)} series: {', '.join(series_list)}")
            first = False
        except Exception as e:  # noqa: BLE001
            log(f"snapshot failed: {type(e).__name__}: {str(e)[:120]}")
        if time.time() - last_res > 3 * 3600:
            try:
                results(series_list, now)
            except Exception as e:  # noqa: BLE001
                log(f"results failed: {type(e).__name__}")
            last_res = time.time()
        if time.time() + SNAP_MIN * 60 > t_end:
            break
        time.sleep(SNAP_MIN * 60)


if __name__ == "__main__":
    main(float(sys.argv[1]) if len(sys.argv) > 1 else 0)
