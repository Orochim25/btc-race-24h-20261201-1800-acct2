# BTC 24H Race Bot — btc-race-24h-20261201-1800 (Account 2)

[![make.fun](https://make.fun/badge/btc-race-24h-20261201-1800.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800)
[![rank](https://make.fun/badge/btc-race-24h-20261201-1800/Orochim25/btc-race-24h-20261201-1800-acct2/rank.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800)
[![reward](https://make.fun/badge/btc-race-24h-20261201-1800/Orochim25/btc-race-24h-20261201-1800-acct2/reward.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800)

Live-race-first causal breakout bot for the 24-hour cbBTC race. Fresh code,
standard library only, deterministic, integer arithmetic throughout. No
dev-window schedule, no window detection — the same logic runs on the dev
window and on the live race window.

## Strategy

**Entries (flat only, one order per entry, one position max):**
- **A. Donchian breakout:** close breaks the high of the previous 60 bars,
  60-bar return > +80 bps, EMA-9 > EMA-21, and a fresh-impulse filter
  (20-bar return > +50 bps — slow drifts to new highs mean-revert; real
  breakouts arrive with impulse).
- **B. Pullback in an uptrend:** EMA-9 > EMA-21, 120-bar return > +100 bps,
  10-bar return ≤ −30 bps, close > open (bounce).

**Anti-entry filters:** RSI-14 > 80 (overbought), dead volatility (30-bar
mean |1-bar return| < 2 bps while |60-bar return| < 30 bps), exploding
volatility (20-bar true range > 25 bps), 15-bar cooldown, 8% drawdown
shield, no entries after seq 1420, 120 bars of history required.

**Cost-aware gating:** entry only when the signal is ≥ 2.5× the round-trip
cost of the planned size (12 bps fee+slippage plus 2× impact from the last
close depth); shrink the size if round-trip cost would exceed 32 bps.

**Dynamic ATR sizing:** `size_pct = clamp(40% × (6 bps / ATR20), 20%, 55%)`
of equity — small when volatility is high, larger when it is calm. Notional
capped at $450, floored at $100.

**Volatility-based exits (whole position, whichever hits first):** TP
max(+120 bps, 2× SL); SL max(60 bps, 8× ATR20); trailing after +60 bps at
peak − max(50 bps, 6× ATR20); max hold 180 bars; stale-trade exit (held
≥ 60 bars and pnl < +20 bps — a breakout that has not paid after an hour
is a failed breakout). Entry price comes from the account's cost / qty —
the real fill price, never the decision close.

## Dev-window results (grade-local, official kit, --driver process)

| metric | value |
|---|---|
| net PnL | **+$2.06** |
| trades | **6** |
| max drawdown | **0.37%** |
| rejected orders | 0 |
| determinism | byte-identical on re-run |

Net PnL at 2x fees still +$1.37. Regime checks (race_sim.py): trending
up +$0.78, down + rebound −$0.99, choppy sideways −$1.36, high-vol spikes
+$0.50 — all max DD under 0.5%.

## Files

- `main.py` — the entry (stdlib only).
- `race_sim.py` — local backtest harness across five 24-hour market regimes
  (next-bar-open fills, fee 4 bps + slippage 2 bps + size-based impact,
  prints net PnL / trades / max DD).
