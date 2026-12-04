# Fair line v1 (minimum viable) — plan

Everything (stale sportsbook lines, exchange pick-offs, alternates, posting our own orders later) depends on a fair
line we trust. The goal: at any moment, predict where the **close** will land. A price better than that is a misprice.

## Principle: capture everything, test from the archive
New ideas are analyses on the private archive (NHL-Model `odds-archive` branch), not more live code.

| Data | Captured | How often |
|---|---|---|
| Exchange prices (every line incl. alternates) + money at best price | ✅ | every ~3 min |
| Sportsbooks + Pinnacle main lines (10 books) | ✅ | morning look, CBB 9–11 AM, every 15 min in last 90 min, quick pulls on moves, closes |
| Alternate ladders + team totals (books + Pinnacle) | ✅ | last 2 h before start |
| Closing lines | ✅ | final pull ≤5 min before start |
| Line moves (who / when) | ✅ | every move |
| Play log (fair line, alerts, CLV, results) | ✅ | every play |
| Injury / goalie news timestamps | ✅ (Dec 4) | every check |
| Final scores | ESPN | any time |
| Full order-book depth | ❌ | add later if the posted-order test needs it |
| Owner's real fills | Juice Reel exports | when sent |

## Step 1 — main-line fair price
- Inputs: fresh prices only — Pinnacle, the exchanges' live two-sided prices (Novig, ProphetX, Kalshi, Polymarket;
  maybe weighted by money on offer), the sharper books. Anything older than a few minutes is dropped.
- Strip each source's margin and blend. **Which weights / devig method: decided by the scoreboard** (single books vs
  blends, Pinnacle 3× vs equal, 4 devig methods).
- Winner = the version whose 2%+ picks the close moves toward most (misprice test), and that wins vs price.

## Step 2 — alternates and team totals from that fair price
- Center = step 1's fair price at the main line.
- Shape: (1) real prices on both sides of the number → interpolate, using every book's and exchange's ladder;
  (2) else this game's own fitted ladder width (median across books); (3) else the formula width proven on results
  (CBB spread 11.3, total 17.2; NBA / NHL from the archive).
- No number far from anything real.
- Winner = misprice test on alternates + alternate-tail (B9) + alternate-lag (C11) results.

## Step 3 — freeze as v1
One fair-line function used everywhere (books, exchanges, alternates, team totals, later the order-posting bot).

## Timeline
- Mon Dec 7: first scoreboard read (inputs, weights, devig), real ladder widths, when lines move, fair-line convergence.
- Mid-December: pick v1, switch the paper scanner to it.
- Late December: check v1 on fresh results; if its picks hold up, it's the foundation to bet on.
