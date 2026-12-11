"""Momentum / RSI check, Kalshi-style prices (owner, Dec 11 2026).

The hourly test (momo.py) used each hour's last trade, which can flicker between bid and ask. Kalshi's 15-minute and
hourly crypto markets settle on a 60-second AVERAGE of the CF Benchmarks index, so this version rebuilds that:
each minute's price = the average of that 1-minute Coinbase candle (open+high+low+close)/4, the closest free
stand-in for a 60-second average. Last 365 days of 1-minute candles.

Question, exactly as KXBTC15M asks it: is the averaged price at mark+h at least the averaged price at mark?
h = 15 min, 1 h, 4 h. Signals: past move over 15 min / 1 h / 4 h / 24 h, RSI(14) on 15-min and 1-hour bars.
Quintile cuts from the first 2/3 (train), applied unchanged to the last 1/3 (test). Non-overlapping samples.
Same bar as momo.py: test gap (top vs bottom quintile) >= 4 points, same sign in train, |z| >= 2.
"""
import math
import os
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

DAYS = int(os.environ.get("MOMO_DAYS", "365"))
COINS = ["BTC-USD", "ETH-USD"]
HORIZONS = [15, 60, 240]          # minutes
GAP_BAR = 0.04


def candles_1m(product):
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    t, rows, n = end - timedelta(days=DAYS), [], 0
    while t < end:
        t2 = min(t + timedelta(minutes=300), end)
        for i in range(6):
            try:
                r = requests.get(f"https://api.exchange.coinbase.com/products/{product}/candles",
                                 params=dict(granularity=60, start=t.isoformat(), end=t2.isoformat()),
                                 headers={"User-Agent": "research-script"}, timeout=30)
                if r.status_code == 429:
                    time.sleep(2 * (i + 1))
                    continue
                r.raise_for_status()
                rows += r.json()
                break
            except Exception as e:  # noqa: BLE001
                print(f"  retry {product} {t:%Y-%m-%d %H:%M}: {e}", flush=True)
                time.sleep(2 * (i + 1))
        t, n = t2, n + 1
        if n % 300 == 0:
            print(f"  {product}: {t:%Y-%m-%d}", flush=True)
        time.sleep(0.12)
    df = pd.DataFrame(rows, columns=["t", "low", "high", "open", "close", "vol"]).drop_duplicates("t")
    df["t"] = pd.to_datetime(df["t"], unit="s", utc=True) + pd.Timedelta(minutes=1)   # stamp = end of the minute
    df = df.set_index("t").sort_index()
    avg = (df["open"] + df["high"] + df["low"] + df["close"]) / 4
    return avg.asfreq("min").ffill()


def rsi(s, n=14):
    d = s.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def evaluate(coin, p, out):
    p15 = p[p.index.minute % 15 == 0]                    # 15-minute marks, like KXBTC15M
    lp = np.log(p15)
    f = pd.DataFrame(index=p15.index)
    for name, k in (("mom_15m", 1), ("mom_1h", 4), ("mom_4h", 16), ("mom_24h", 96)):
        f[name] = lp - lp.shift(k)
    f["rsi_15m"] = rsi(p15)
    ph = np.arange(len(p15)) % 4                           # hourly RSI as of each 15-min mark
    f["rsi_1h"] = pd.concat([rsi(p15[ph == k]) for k in range(4)]).sort_index()
    split = p15.index[int(len(p15) * 2 / 3)]
    out.append(f"\n## {coin}  ({p15.index[0]:%Y-%m-%d} to {p15.index[-1]:%Y-%m-%d}, test from {split:%Y-%m-%d})\n")
    out.append("| signal | ahead | base P(up) test | Q1 train | Q5 train | Q1 test | Q5 test | gap test | z test | "
               "Q1 / Q5 avg move test (bp) | passes |")
    out.append("|---|---|---|---|---|---|---|---|---|---|---|")
    hits = []
    for h in HORIZONS:
        k = h // 15
        fwd = lp.shift(-k) - lp
        idx = p15.index[::k]
        for col in f.columns:
            d = pd.DataFrame({"x": f[col], "fwd": fwd}).loc[idx].dropna()
            d["up"] = (d["fwd"] >= 0).astype(float)       # Kalshi: "at least" the start price
            tr, te = d[d.index < split], d[d.index >= split]
            cuts = np.quantile(tr["x"], [0.2, 0.4, 0.6, 0.8])
            qtr, qte = np.digitize(tr["x"], cuts), np.digitize(te["x"], cuts)
            pr = lambda s, q, j: s["up"][q == j].mean()
            n1, n5 = (qte == 0).sum(), (qte == 4).sum()
            g_tr, g_te = pr(tr, qtr, 4) - pr(tr, qtr, 0), pr(te, qte, 4) - pr(te, qte, 0)
            z = g_te / math.sqrt(0.25 / max(n1, 1) + 0.25 / max(n5, 1))
            ok = abs(g_te) >= GAP_BAR and np.sign(g_te) == np.sign(g_tr) and abs(z) >= 2
            if ok:
                hits.append(f"{coin} {col} -> {h}m ahead: gap {g_te:+.1%} (z {z:+.1f})")
            out.append(f"| {col} | {h}m | {te['up'].mean():.1%} | {pr(tr, qtr, 0):.1%} | {pr(tr, qtr, 4):.1%} | "
                       f"{pr(te, qte, 0):.1%} | {pr(te, qte, 4):.1%} | {g_te:+.1%} | {z:+.1f} | "
                       f"{te['fwd'][qte == 0].mean() * 1e4:+.1f} / {te['fwd'][qte == 4].mean() * 1e4:+.1f} "
                       f"(sd {te['fwd'].std() * 1e4:.0f}) | {'YES' if ok else ''} |")
    return hits


def main():
    out = ["# Momentum / RSI vs coin flip, Kalshi-style averaged prices (1-minute Coinbase candles)",
           f"Bar: top-vs-bottom quintile gap >= {GAP_BAR:.0%}, same sign train & test, |z| >= 2 in test."]
    hits = []
    for coin in COINS:
        if os.environ.get("MOMO_FAKE"):
            n = 1440 * 60
            p = pd.Series(30000 * np.exp(np.cumsum(np.random.default_rng(2).normal(0, 0.0008, n))),
                          index=pd.date_range("2026-01-01", periods=n, freq="min", tz="UTC"))
        else:
            p = candles_1m(coin)
        print(f"{coin}: {len(p)} minutes", flush=True)
        hits += evaluate(coin, p, out)
    out.append("\n## Verdict\n")
    out.append("\n".join(f"- {h}" for h in hits) if hits else "- Nothing clears the bar on Kalshi-style prices.")
    txt = "\n".join(out)
    print(txt)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        open(os.environ["GITHUB_STEP_SUMMARY"], "a").write(txt + "\n")


if __name__ == "__main__":
    main()
