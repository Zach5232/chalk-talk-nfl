"""Does momentum / RSI predict BTC & ETH direction better than a coin flip? (owner, Dec 11 2026)

Free Coinbase hourly candles, Jan 2022 -> now. For each signal (past returns, RSI, distance from the 20-day
average) and horizon (1 h, 4 h, 24 h ahead) it reports P(price ends higher) per signal quintile.
Quintile cut points come from the first 2/3 of the data (train) and are applied unchanged to the last 1/3 (test),
so the test numbers are out of sample. Samples are non-overlapping (one every `h` hours).

Bar for "worth anything on Kalshi": the top-vs-bottom quintile gap in P(up) is >= 4 points, has the same sign in
train and test, and is at least 2 standard errors in test. (Kalshi's fee near 50c is ~1.75c a side, so smaller
tilts can't pay.)
"""
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

START = datetime(2022, 1, 1, tzinfo=timezone.utc)
COINS = ["BTC-USD", "ETH-USD"]
HORIZONS = [1, 4, 24]
GAP_BAR = 0.04


def candles(product):
    rows, t = [], START
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    while t < end:
        t2 = min(t + timedelta(hours=300), end)
        for i in range(5):
            try:
                r = requests.get(f"https://api.exchange.coinbase.com/products/{product}/candles",
                                 params=dict(granularity=3600, start=t.isoformat(), end=t2.isoformat()),
                                 headers={"User-Agent": "research-script"}, timeout=30)
                r.raise_for_status()
                rows += r.json()
                break
            except Exception as e:  # noqa: BLE001
                print(f"  retry {product} {t:%Y-%m-%d}: {e}", flush=True)
                time.sleep(2 * (i + 1))
        t = t2
        time.sleep(0.25)
    df = pd.DataFrame(rows, columns=["t", "low", "high", "open", "close", "vol"]).drop_duplicates("t")
    df["t"] = pd.to_datetime(df["t"], unit="s", utc=True)
    df = df.set_index("t").sort_index()
    return df["close"].asfreq("h").ffill()   # fill the rare missing hour with the last close


def rsi(s, n=14):
    d = s.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def features(c):
    lc = np.log(c)
    f = pd.DataFrame(index=c.index)
    for k in (1, 4, 24, 72, 168):
        f[f"mom_{k}h"] = lc - lc.shift(k)
    f["rsi_1h"] = rsi(c)
    # daily RSI14 as of each hour: RSI over the closes 24, 48, ... hours back (one series per hour-of-day phase)
    ph = np.arange(len(c)) % 24
    f["rsi_1d"] = pd.concat([rsi(c[ph == p]) for p in range(24)]).sort_index()
    f["vs_ma20d"] = c / c.rolling(480, min_periods=480).mean() - 1
    return f


def evaluate(coin, c, out):
    f = features(c)
    lc = np.log(c)
    split = c.index[int(len(c) * 2 / 3)]
    out.append(f"\n## {coin}  ({c.index[0]:%Y-%m-%d} to {c.index[-1]:%Y-%m-%d}, test from {split:%Y-%m-%d})\n")
    out.append("| signal | ahead | base P(up) test | Q1 train | Q5 train | Q1 test | Q5 test | gap test (Q5-Q1) | z test | Q1 / Q5 avg move test (bp) | passes |")
    out.append("|---|---|---|---|---|---|---|---|---|---|---|")
    hits = []
    for h in HORIZONS:
        fwd = (lc.shift(-h) - lc)
        idx = c.index[::h]
        for col in f.columns:
            d = pd.DataFrame({"x": f[col], "up": (fwd > 0).astype(float), "fwd": fwd}).loc[idx].dropna()
            d = d[d["fwd"] != 0]
            tr, te = d[d.index < split], d[d.index >= split]
            if len(tr) < 200 or len(te) < 100:
                continue
            cuts = np.quantile(tr["x"], [0.2, 0.4, 0.6, 0.8])
            qtr, qte = np.digitize(tr["x"], cuts), np.digitize(te["x"], cuts)
            p = lambda s, q, k: s["up"][q == k].mean()
            n1, n5 = (qte == 0).sum(), (qte == 4).sum()
            g_tr = p(tr, qtr, 4) - p(tr, qtr, 0)
            g_te = p(te, qte, 4) - p(te, qte, 0)
            se = math.sqrt(0.25 / max(n1, 1) + 0.25 / max(n5, 1))
            z = g_te / se
            ok = abs(g_te) >= GAP_BAR and np.sign(g_te) == np.sign(g_tr) and abs(z) >= 2
            if ok:
                hits.append(f"{coin} {col} {h}h: gap {g_te:+.1%} (z {z:+.1f})")
            out.append(f"| {col} | {h}h | {te['up'].mean():.1%} | {p(tr, qtr, 0):.1%} | {p(tr, qtr, 4):.1%} | "
                       f"{p(te, qte, 0):.1%} | {p(te, qte, 4):.1%} | {g_te:+.1%} | {z:+.1f} | "
                       f"{te['fwd'][qte == 0].mean() * 1e4:+.1f} / {te['fwd'][qte == 4].mean() * 1e4:+.1f} (sd {te['fwd'].std() * 1e4:.0f}) | "
                       f"{'YES' if ok else ''} |")
        # classic RSI zones, test period only
        for col in ("rsi_1h", "rsi_1d"):
            d = pd.DataFrame({"x": f[col], "up": (fwd > 0).astype(float), "fwd": fwd}).loc[idx].dropna()
            te = d[(d.index >= split) & (d["fwd"] != 0)]
            z30, z70 = te[te.x < 30], te[te.x > 70]
            out.append(f"| {col} zones | {h}h | {te['up'].mean():.1%} | | | <30: {z30['up'].mean():.1%} (n {len(z30)}) | "
                       f">70: {z70['up'].mean():.1%} (n {len(z70)}) | | | | |")
    return hits


def main():
    out = ["# Momentum / RSI vs coin flip (BTC, ETH hourly, Coinbase)",
           f"Bar: top-vs-bottom quintile gap >= {GAP_BAR:.0%}, same sign train & test, |z| >= 2 in test."]
    hits = []
    for coin in COINS:
        if os.environ.get("MOMO_FAKE"):
            n = 24 * 900
            c = pd.Series(30000 * np.exp(np.cumsum(np.random.default_rng(1).normal(0, 0.006, n))),
                          index=pd.date_range(START, periods=n, freq="h"))
        else:
            c = candles(coin)
        print(f"{coin}: {len(c)} hours", flush=True)
        hits += evaluate(coin, c, out)
    out.append("\n## Verdict\n")
    out.append("\n".join(f"- {h}" for h in hits) if hits else "- Nothing clears the bar: no usable momentum / RSI tilt.")
    txt = "\n".join(out)
    print(txt)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        open(os.environ["GITHUB_STEP_SUMMARY"], "a").write(txt + "\n")


if __name__ == "__main__":
    sys.exit(main())
