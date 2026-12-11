# Scanner test checklist (December research month)

Paper only, Discord silent. Every test is judged by results and by the neutral closing line, never by one book alone.
Status: ✅ done · 🟢 collecting · ⏳ starts / judged later · ❓ open question.
Agreed test for "we have an edge" (proposed, owner to confirm): a version beats the price we bet at, in both halves of
the month; its picks win more than their prices implied by ~2 SD (per-game), ~1,000+ picks; not one sport or one day.

## A. Fair line and CLV: which line to trust
| # | Test | Question it answers | Since | Judged |
|---|---|---|---|---|
| A1 | Saved fair-line versions (today's, Pinnacle only, equal, fresh, Circa on/off, exchanges on/off, exchange blend) | Which weighting finds real value | Nov 19 | Weekly |
| A2 | 18 weighting × method versions (6 weightings × exact / in-between / formula), books' + exchanges' ladders | Best way to price spreads, totals, alternates, team totals | Nov 30 | Weekly |
| A3 | Single book alone as the fair line (every book and exchange) | Is one book the sharpest? | Dec 1 | Weekly |
| A4 | Devig methods (power, multiplicative, additive, Shin) | Best way to strip the margin | Dec 1 | Weekly |
| A5 | Misprice test: does the neutral close move toward each version's fair line on its 2%+ picks | Which fair line spots real mispricing | Dec 1 | Weekly |
| A6 | Closing-line versions + every book's own close | What to measure CLV against | Nov 29 / Dec 1 | Weekly |
| A7 | Pinnacle-light (every book 1×, no Pinnacle veto) | Are we relying too much on Pinnacle? | Nov 30 | Weekly |
| A9 | **Fair line v0 drives the paper alerts** (fresh only, equal weights, real numbers only); old rule kept as logged tests | Simple, robust fair line | Dec 5 | Weekly |
| A8 | Novig's own live prices in the fair line (replaces the feed's stale copy) — a change to the live rule | Fresher inputs | Nov 30 | — |

## B. Alternate lines and team totals
| # | Test | Question | Since | Judged |
|---|---|---|---|---|
| B1 | Formula vs Pinnacle's real alternate prices, by distance | How wrong is the formula? (CBB spreads ~2% at 2 pts, NBA 4% at 3+) | Nov 30 | ✅ first read |
| B2 | Ladder width per book (spreads, totals, team totals) | What curve does each book really use? | Nov 30 | 🟢 |
| B3 | Ladder coverage per book | Which books' ladders come through the feed | Nov 30 | ✅ (books 2–5× Pinnacle; BetOnline/Circa none) |
| B4 | Exact number vs estimated from the main line | Never bet numbers no book priced? | Nov 30 | Weekly |
| B5 | Stale alternate-price fix + alternate price age per play | Was stale-vs-stale costing us? | Nov 30 | Weekly |
| B6 | College basketball alternates | — | Nov 29 | Weekly |
| B7 | Team totals, all 5 sports | — | Nov 29 | Weekly (−11% early) |
| B8 | Alternate formula backtest, CBB 4 seasons (20,900 games) | Better formula? | Dec 1 | ✅ all tie; width 11 is right |
| B9 | **Alternate tails underpriced?** (books' ladders narrower than real results) | The top lead | archive | ⏳ Dec 7 |

## C. Timing, stale lines, who moves first
| # | Test | Question | Since | Judged |
|---|---|---|---|---|
| C1 | Who-moves-first log (every venue, neutral close + results) | Who's actually sharp / fast | Nov 30 (fixed 3:35 PM) | Weekly |
| C2 | Re-price books after any exchange move + books vs the moved exchange price | Are some books behind? | Nov 30 | Weekly |
| C3 | Feed freshness by book + bet book's own price age | Is the feed stale? | Dec 1 | ✅ feed is fresh (<1 min) |
| C4 | Fair-line age / Pinnacle price age slices | Stale vs stale | Nov 30 | Weekly |
| C5 | Final close re-taken within 5 min of start + close timing | Accurate closes | Dec 1 | ✅ working |
| C6 | Sportsbook stale prices (by book) | Our one positive signal | ongoing | Weekly |
| C7 | **When do lines move?** Size of price moves by sport and hour (exchanges every ~3 min, all day; CBB sportsbooks 9–11 AM too) | Owner's 9–11 AM CBB belief: real or not? | archive, Dec 4 | ⏳ Dec 7 |
| C8 | **When is the fair line good?** Gap between the fair line and the eventual close at 6h / 3h / 1h / 30m / 15m before start | When to trust the fair line, per sport | archive, Dec 4 | ⏳ Dec 7 |
| C10 | Quick pulls: when an exchange moves within 3 h of start, just that market re-pulled (1 credit) within ~3 min | Catch news/steam between timed pulls | Dec 4 | Weekly |
| C11 | **Alternate lag after news**: when an exchange's main line moves, how long until that venue's alternates catch up, and would picking off the stale ones have paid (vs close + results) | Stale exchange alternate orders = limit-free edge? | archive | ⏳ Dec 7 |
| C12 | **Staleness map** (scan/stalemap.py on the archive): every price 2%+ better than fair line v0 from the other venues — by sport, market type, venue, hour, time before start — and whether the close agreed | Where stale prices really happen | Dec 5 | ✅ first run (3 days) · weekly |
| C9 | Option A credit plan: one morning look, CBB 9–11 AM window, every 15 min in the last 90 min, alternates in the last 2 h, move-triggers only within 3 h | Credits go where lines move | Dec 4 | Weekly |

## D. Exchanges
| # | Test | Question | Since | Judged |
|---|---|---|---|---|
| D1 | Price gaps between venues: arbs + cheap middles (size, how long they last) | Free money between exchanges? | Dec 2 | ⏳ Dec 7 |
| D2 | Posting our own prices (maker): fill rate, were fills bad | Earn the spread instead of paying it? | archive | ⏳ Dec 7 |
| D3 | Kalshi / Polymarket casual-money bias (longshots, popular sides) | Retail mispricing? | archive | ⏳ Dec 7 |
| D4 | Order-book size: results by money available | Thin prices = unreliable / unfillable? | Dec 1 | Weekly |
| D5 | Paper prices vs your real fills (Juice Reel) | Do we fill at the alert price? | — | ✅ yes (82%); ProphetX worse |

## E. Rules and thresholds
| # | Test | Since | Judged |
|---|---|---|---|
| E1 | EV cutoff table (1% … 12%) | Dec 1 | Weekly |
| E2 | Longshots, 6h+ early, stake size, price ranges | Dec 1 | Weekly |
| E3 | Over-the-cap (12%+) matching audit | Dec 1 | ❓ Spurs game: matching bug or stale line? |
| E4 | Paper follow-ups as if every alert was bet: protect-your-bet, middles, locks, other side | Dec 2 | Weekly |
| E5 | Injury / goalie news timing | Dec 1 | Weekly |

## F. Backtests already done
| # | Backtest | Result |
|---|---|---|
| F1 | 11 days, fair-line versions vs price | All lose −3% to −6%; price ≥ fair line in accuracy |
| F2 | NHL morning vs close, 1,510 games | No 2%+ misprices on main lines; BetOnline best single fair line; BetRivers/Bally worst |
| F3 | NHL closing accuracy, 3 seasons | Pinnacle close best by a hair; all blends tie |
| F4 | CBB alternate formulas, 4 seasons | Formulas tie; books' ladders may be too steep (lead → B9) |

| F5 | Full review Dec 2–7: today's rules on every logged play | Sportsbooks +2.4% CLV, beat 73% (n=146); exchange alternates −2.3% vs exchange close (21%) but +1.3% vs a later Pinnacle close (61%, n=54); edge size not monotone, so no higher bar; 956 graded: won 440, fair said 434, price 413 |
| F6 | Pinnacle-move lag at our pull cadence | Adds nothing: bets on books lagging a Pinnacle move gave back about −1.7% (our 10–15 min pulls see moves late, so it's unclear whether Pinnacle overreacts or we're slow) → Dec 7 fast-Pinnacle test |
| F7 | Exchange moves of 2%+ within 10 min | Pinnacle followed 173 times vs 17 the other way. Sportsbook bets while the book hadn't followed: +2.7% CLV, beat 73% (n=307) vs +2.0% baseline; moves of 4%+: +4.2% (n=36). By exchange, the close kept at least half the move about 65–70% of the time and reversed 13–19% (Kalshi, Novig, Polymarket, ProphetX alike) |
| F8 | Alternate lines after an exchange's main line moves | Same exchange: 59% of alternates move in the same snapshot, 19% don't move in 10 min. Other exchanges: 53% move with it, 8% catch up within 10 min, 23% don't move. The laggers average under +1% at the midpoint (before fees and spread), so no stale exchange value. Sportsbook alternates: Dec 7 test |

| F9 | Alternates vs Pinnacle's real alternate close (closing alternates pull, Dec 7) | Exchange alternates −2.8% CLV, beat 30% (n=103; Novig over the bar −5.5%, 15%); sportsbook alternates +2.6%, beat 74% (n=31). Owner (Dec 8): exchange alternates log-only |

## G. Data and plumbing
| # | Item | Status |
|---|---|---|
| G1 | Odds archive (every pull, alternates, exchange prices + size every ~3 min, play log, line moves) → NHL-Model `odds-archive` | ✅ live Dec 2 |
| G2 | Scanner memory in NHL-Model `scanner-state` (no database reads to remember; runs even if the database is maxed out) | ✅ live Dec 2 (~55 reads per run) |
| G3 | Database read budget (grading 20h, credits every 30 cycles, report reads once) | ✅ |
| G4 | Grading audit | ✅ clean |
| G5 | Reports read from the archive instead of the database | ✅ Dec 3 (falls back to the database for windows before Dec 2) |

| G6 | Testing day Dec 7: Pinnacle-only pull ~every 2 min for games within the hour (from 5 PM ET, 900 credits max); moves trigger the quick sportsbook re-price and alternates re-price (300 max). Archived as `pinfast` / `pinmove` | ✅ Dec 7 |
| G7 | Closing alternates pull for games with an alternate-line play: one pull in the last 12 min (200 credits/day max), so alternate plays get a real Pinnacle close | ✅ daily from Dec 7 |
| G8 | ⚠️ Sun Dec 6: the 1,500-credit day budget ran out at 6:42 PM ET, so no paid pulls (and no Pinnacle closes) for Sunday's night games | Found Dec 7 |

## H. Waiting on the owner
- Items 3 (higher bar: data says no) and 4 (exchange limit orders, untested); exchange-move alert rule; exchange
  alternates at test size; decision rule: cut segments with CLV ≤ 0 over 50+ bets
- Historical download for CBB + NBA main lines (~5,000 credits) — not approved yet
- Props: small sample test later (expensive per market)
- Showing order-book size on alerts when betting resumes

## Weather (Kalshi daily highs) -- parked, still collecting (Dec 11)
- Early read (69 settled city-days, Dec 6-10): Kalshi's prices beat our forecast badly (Brier 0.063 vs 0.114).
  Best bias-corrected version (+1.7F, sigma 1.5) still 0.095; betting 10%+ "edges" lost ~10%. No bets.
- Owner: keep collecting to revisit with better forecast sources. Ideas for next time: HRRR / NBM (hourly, high
  resolution), NWS hourly grids, live METAR station obs through the day, radar / satellite for cloud cover and
  fronts, model-output statistics (MOS) for each settlement station.

## Player props -- free collector started (Dec 11)
- scan/props.py (props.yml): Novig + Kalshi player props every 10 min for NBA / NFL / NHL games within 4 h ->
  private props-archive branch. No credits.
- Close: the last snapshot before tip, exchange no-vig mids blended (free). Optional paid check from Jan 1: one
  Odds API prop pull per game near tip (Pinnacle where it prices props), ~4-8 credits a game.
