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

## First read: full review, Dec 2–7 (raw archive, today's rules replayed on every logged play)
Closes rebuilt from the raw archive. "Pinnacle close" = Pinnacle's last price at least 5 min after the play was found;
exchange close (average two-sided mid in the last 20 min) is the fallback. On main lines the two agree (mean
difference under 0.1%). On alternates they don't, so alternates are reported against both.

| Segment (today's rules) | Plays | CLV | Beat the close |
|---|---|---|---|
| All | 620 | −0.9% | 36% |
| Sportsbooks, main lines | 83 | +3.3% | 77% |
| Sportsbooks, alternates | 63 | +1.4% | 67% |
| Exchanges, main lines | 92 | −0.9% | 40% |
| Exchanges, alternates (vs exchange close) | 382 | −2.3% | 21% |
| Exchange alternates vs a later Pinnacle close | 54 | +1.3% | 61% |

- **Results:** 956 graded candidates won 440. The price said 413, our fair line 434, the close 412. Our fair line
  tracked results better than the price did (about 1.6 SD, not proof yet).
- **Edge size:** CLV does not improve steadily with a bigger edge, so raising the bar doesn't help.
- **Timing:** plays found under 1 h before the start beat the close most.
- **Weak spot:** the fair line on exchange alternates. Novig alternates, for example, won about what their price
  implied (134 vs 133), not what our fair line said. The open question is whether that's our alternate fair line or
  the exchange close being a harsh yardstick. A closing alternates pull (Dec 7) gives every alternate play a real
  Pinnacle close, which settles it.
- Rules unchanged by the review; the owner decides.

## Timeline
- Mon Dec 7: first scoreboard read (above). Also the testing day: Pinnacle-only pull every ~2 min near game time,
  alternates re-priced after moves.
- Mon Dec 7 (planned): first scoreboard read (inputs, weights, devig), real ladder widths, when lines move, fair-line convergence.
- Mid-December: pick v1, switch the paper scanner to it.
- Late December: check v1 on fresh results; if its picks hold up, it's the foundation to bet on.
