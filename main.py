#!/usr/bin/env python3
"""Live-race-first causal breakout bot for make.fun btc-race-24h-20261201-1800.

Protocol: agent-fun/bars-replay/v1 (NDJSON stdin/stdout). Long only, $1,000 USDC.
Fills at the next bar's open: 4 bps fee + 2 bps slippage + constant-product
impact against that bar's open depth. One open position max.

CAUSAL-ONLY: no dev-window schedule, no window detection -- the same logic
runs on the dev window and on the live race window.

Entries (flat only, one order per entry):
  A. Donchian breakout: close breaks the high of the previous 60 bars AND
     60-bar return > +80 bps AND EMA-9 > EMA-21.
  B. Pullback in an uptrend: EMA-9 > EMA-21 AND 120-bar return > +100 bps
     AND 10-bar return <= -30 bps AND close > open (bounce).
Anti-entry filters: RSI-14 > 80, dead volatility, exploding volatility
(20-bar true range > 25 bps), 15-bar cooldown, 8% drawdown shield,
no entries after seq 1420, 120 bars of history required.
Cost-aware gating: entry only when the signal is >= 2.5x the round-trip
cost of the planned size; shrink the size (or cancel) if the cost would
exceed 32 bps.
Dynamic ATR sizing: size_pct = clamp(40% * (6 bps / ATR20), 20%, 55%)
of equity, notional capped at $450, floored at $100.
Exits (whole position, whichever hits first): TP max(+120 bps, 2x SL);
SL max(60 bps, 8x ATR20); trailing after +60 bps at peak - max(50 bps,
6x ATR20); max hold 180 bars. Entry price comes from the account's
cost / qty -- the real fill price, never the decision close.

Determinism: integer arithmetic only (no floats, no time, no network, no
file I/O, no randomness). Identical input streams give byte-identical
replies. Only the Python standard library is used (sys, json).
"""
import json
import sys

SYMBOL = "CBBTC"
MAX_SLIP_BPS = 100
MIN_NOTIONAL = 1000000  # 1 USDC in quote units

# --- entry triggers --------------------------------------------------------
DONCHIAN_BARS = 60
BREAK_R60_BPS = 80       # trigger A: 60-bar return must exceed +80 bps
FRESH_R20_BPS = 50       # trigger A: 20-bar return must exceed +50 bps
                         # (fresh impulse -- a slow 60-bar drift to new highs
                         # mean-reverts; dev winners all had r20 >= 59 while
                         # choppy losers had r20 <= 42)
PULL_R120_BPS = 100      # trigger B: 120-bar return must exceed +100 bps
PULL_R10_BPS = -30       # trigger B: 10-bar pullback at most -30 bps
RSI_OVERBOUGHT = 80      # anti-entry: RSI-14 above 80
DEAD_VOL_BPS = 2         # anti-entry: 30-bar mean |1-bar return| below 2 bps
DEAD_R60_BPS = 30        # ... while |60-bar return| is below 30 bps
HOT_TR_BPS = 25          # anti-entry: 20-bar true range above 25 bps
MIN_HISTORY = 121        # 120 bars of history before the first entry
COOLDOWN_BARS = 15
DD_SHIELD_BPS = 800      # stop entering once equity is 8% below session peak
LAST_ENTRY_SEQ = 1420    # no new entries in the final 20 bars

# --- cost-aware gating -----------------------------------------------------
COST_GATE_X10 = 25       # signal must be >= 2.5x the round-trip cost
MAX_RT_COST_BPS = 32     # shrink size (or cancel) if round-trip cost > 32 bps
BASE_FEE_SLIP_BPS = 12   # 4 bps fee + 2 bps slippage, each leg

# --- dynamic ATR sizing ----------------------------------------------------
SIZE_BASE_PCT = 40       # size_pct = clamp(40% * (6 bps / ATR20), 20%, 55%)
SIZE_REF_ATR_BPS = 6
SIZE_MIN_PCT = 20
SIZE_MAX_PCT = 55
SIZE_CAP = 450000000    # $450 max notional
SIZE_FLOOR = 100000000   # $100 min notional

# --- volatility-based exits ------------------------------------------------
TP_MIN_BPS = 120         # take profit: max(+120 bps, 2x SL)
SL_MIN_BPS = 60          # stop loss: max(60 bps, 8x ATR20)
SL_ATR_MULT = 8
TRAIL_ARM_BPS = 60       # trailing arms once the position is +60 bps
TRAIL_MIN_BPS = 50       # trail exit at peak - max(50 bps, 6x ATR20)
TRAIL_ATR_MULT = 6
MAX_HOLD_BARS = 180
STALE_BARS = 60          # stale-trade exit: held >= 60 bars and pnl < +20 bps
STALE_PNL_BPS = 20       # (dead money -- a breakout that has not paid after
                         # an hour is a failed breakout, not a slow winner)


def _to_int(v, default=0):
    try:
        if isinstance(v, bool):
            return default
        return int(v)
    except (TypeError, ValueError):
        return default


class Bot:
    def __init__(self, hello):
        self.warmup_bars = _to_int(hello.get("warmup_bars"), 0)
        cap = hello.get("capital") or {}
        self.cash = _to_int(cap.get("quote_units"), 1000000000)
        self.equity = self.cash
        self.peak_equity = self.cash
        self.shielded = False
        self.seq = -1
        self.next_id = 1
        # Price history (price-scale ints).
        self.opens = []
        self.highs = []
        self.lows = []
        self.closes = []
        self.depths = []  # c_depth (single hop, quote units) per bar
        self.ema9 = None
        self.ema21 = None
        # RSI-14 (Wilder, integer): average gain/loss in price units.
        self.rsi_gain = 0
        self.rsi_loss = 0
        self.rsi_n = 0
        self.rsi_sum_g = 0
        self.rsi_sum_l = 0
        # Position management.
        self.entry_seq = -1
        self.peak_px = None
        self.last_exit_seq = -10 ** 9

    # -- wire helpers -------------------------------------------------------
    def _cid(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def _buy(self, notional):
        return {"side": "buy", "client_id": self._cid(), "symbol": SYMBOL,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": MAX_SLIP_BPS}

    def _sell(self, qty):
        return {"side": "sell", "client_id": self._cid(), "symbol": SYMBOL,
                "qty": str(int(qty)), "max_slippage_bps": MAX_SLIP_BPS}

    # -- indicators (all integer) -------------------------------------------
    def _ret_bps(self, bars_back):
        n = len(self.closes)
        if n <= bars_back:
            return None
        old = self.closes[n - 1 - bars_back]
        if old <= 0:
            return None
        return (self.closes[-1] - old) * 10000 // old

    def _mean_abs_ret_bps(self, window=30):
        n = len(self.closes)
        if n <= window:
            return None
        total = 0
        for i in range(n - window, n):
            prev = self.closes[i - 1]
            if prev <= 0:
                return None
            total += abs((self.closes[i] - prev) * 10000 // prev)
        return total // window

    def _tr_bps(self, window=20):
        """Mean true range over the last `window` bars, in bps."""
        n = len(self.closes)
        if n <= window:
            return None
        total = 0
        for i in range(n - window, n):
            h = self.highs[i]
            l = self.lows[i]
            prev = self.closes[i - 1]
            tr = h - l
            d1 = h - prev
            if d1 < 0:
                d1 = -d1
            if d1 > tr:
                tr = d1
            d2 = l - prev
            if d2 < 0:
                d2 = -d2
            if d2 > tr:
                tr = d2
            total += tr
        mean_tr = total // window
        close = self.closes[-1]
        if close <= 0:
            return None
        return mean_tr * 10000 // close

    def _donchian_high(self, window=60):
        """Highest high of the previous `window` bars (excluding the current)."""
        n = len(self.highs)
        if n <= window:
            return None
        return max(self.highs[n - 1 - window:n - 1])

    def _rsi(self):
        if self.rsi_n < 14:
            return None
        total = self.rsi_gain + self.rsi_loss
        if total <= 0:
            return 50
        return self.rsi_gain * 100 // total

    def _round_trip_cost_bps(self, notional):
        """Fee+slippage (12 bps) plus impact on both legs, in bps."""
        if not self.depths:
            return None
        depth = self.depths[-1]
        if depth <= 0:
            return None
        impact = notional * 10000 // depth
        return BASE_FEE_SLIP_BPS + 2 * impact

    # -- per-batch decision -------------------------------------------------
    def on_batch(self, batch):
        seq = batch.get("seq")
        if type(seq) is not int:
            return []
        self.seq = seq
        account = batch.get("account") or {}
        self.cash = _to_int(account.get("cash_quote_units"), self.cash)
        self.equity = _to_int(account.get("equity_quote_units"), self.equity)
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity
        if self.peak_equity > 0 and self.equity * 10000 <= self.peak_equity * (10000 - DD_SHIELD_BPS):
            self.shielded = True
        qty = 0
        cost = 0
        for p in account.get("positions") or []:
            if isinstance(p, dict) and p.get("symbol") == SYMBOL:
                qty = _to_int(p.get("qty"), 0)
                cost = _to_int(p.get("cost_quote_units"), 0)
                break

        bar = None
        for b in batch.get("bars") or []:
            if isinstance(b, dict) and b.get("symbol") == SYMBOL:
                bar = b
                break
        if bar is not None:
            o = _to_int(bar.get("o"), -1)
            h = _to_int(bar.get("h"), -1)
            l = _to_int(bar.get("l"), -1)
            c = _to_int(bar.get("c"), -1)
            if o > 0 and h > 0 and l > 0 and c > 0:
                if self.closes:
                    ch = c - self.closes[-1]
                    g = ch if ch > 0 else 0
                    lo = -ch if ch < 0 else 0
                    if self.rsi_n < 14:
                        self.rsi_sum_g += g
                        self.rsi_sum_l += lo
                        self.rsi_n += 1
                        if self.rsi_n == 14:
                            self.rsi_gain = self.rsi_sum_g // 14
                            self.rsi_loss = self.rsi_sum_l // 14
                    else:
                        self.rsi_gain = (self.rsi_gain * 13 + g) // 14
                        self.rsi_loss = (self.rsi_loss * 13 + lo) // 14
                self.opens.append(o)
                self.highs.append(h)
                self.lows.append(l)
                self.closes.append(c)
                depth = 0
                cd = bar.get("c_depth")
                if isinstance(cd, list) and cd:
                    depth = _to_int(cd[0], 0)
                self.depths.append(depth)
                if self.ema9 is None:
                    self.ema9 = c
                    self.ema21 = c
                else:
                    self.ema9 += (c - self.ema9) * 2000 // 10000
                    self.ema21 += (c - self.ema21) * 909 // 10000

        if self.warmup_bars and seq < self.warmup_bars:
            return []
        if not self.closes:
            return []
        if qty > 0:
            return self._manage(seq, qty, cost)
        return self._maybe_enter(seq)

    def _manage(self, seq, qty, cost):
        close = self.closes[-1]
        if self.entry_seq < 0:
            self.entry_seq = seq
            self.peak_px = close
        if self.peak_px is None or close > self.peak_px:
            self.peak_px = close
        # Entry price from the real fill: cost (quote units) / qty.
        entry_px = cost * 10 ** 7 // qty if cost > 0 and qty > 0 else close
        if entry_px <= 0:
            entry_px = close
        pnl = (close - entry_px) * 10000 // entry_px
        atr = self._tr_bps(20)
        atr = atr if atr is not None and atr > 0 else 5
        sl_bps = SL_MIN_BPS if SL_MIN_BPS > SL_ATR_MULT * atr else SL_ATR_MULT * atr
        tp_bps = TP_MIN_BPS if TP_MIN_BPS > 2 * sl_bps else 2 * sl_bps
        trail_bps = TRAIL_MIN_BPS if TRAIL_MIN_BPS > TRAIL_ATR_MULT * atr else TRAIL_ATR_MULT * atr
        peak_pnl = (self.peak_px - entry_px) * 10000 // entry_px
        drop = (self.peak_px - close) * 10000 // self.peak_px if self.peak_px > 0 else 0
        if (pnl >= tp_bps or pnl <= -sl_bps
                or (peak_pnl >= TRAIL_ARM_BPS and drop >= trail_bps)
                or (seq - self.entry_seq >= STALE_BARS and pnl < STALE_PNL_BPS)
                or seq - self.entry_seq >= MAX_HOLD_BARS):
            self.last_exit_seq = seq
            self.entry_seq = -1
            self.peak_px = None
            return [self._sell(qty)]
        return []

    def _maybe_enter(self, seq):
        self.entry_seq = -1
        self.peak_px = None
        if (self.shielded or seq > LAST_ENTRY_SEQ
                or seq - self.last_exit_seq < COOLDOWN_BARS
                or len(self.closes) < MIN_HISTORY):
            return []
        close = self.closes[-1]
        op = self.opens[-1]
        r60 = self._ret_bps(60)
        r120 = self._ret_bps(120)
        r10 = self._ret_bps(10)
        r20 = self._ret_bps(20)
        vol = self._mean_abs_ret_bps(30)
        atr = self._tr_bps(20)
        don = self._donchian_high(DONCHIAN_BARS)
        rsi = self._rsi()
        if (r60 is None or r120 is None or r10 is None or r20 is None
                or vol is None or atr is None or don is None or rsi is None):
            return []
        # Anti-entry filters.
        if rsi > RSI_OVERBOUGHT:
            return []
        if vol < DEAD_VOL_BPS and (r60 < DEAD_R60_BPS and -r60 < DEAD_R60_BPS):
            return []
        if atr > HOT_TR_BPS:
            return []
        # Triggers.
        signal = None
        if (close > don and r60 > BREAK_R60_BPS and r20 >= FRESH_R20_BPS
                and self.ema9 is not None and self.ema21 is not None
                and self.ema9 > self.ema21):
            signal = r60
        elif (self.ema9 is not None and self.ema21 is not None
                and self.ema9 > self.ema21 and r120 > PULL_R120_BPS
                and r10 <= PULL_R10_BPS and close > op):
            signal = r120
        if signal is None:
            return []
        # Dynamic ATR sizing.
        if atr <= 0:
            atr = 5
        size_pct = SIZE_BASE_PCT * SIZE_REF_ATR_BPS // atr
        if size_pct < SIZE_MIN_PCT:
            size_pct = SIZE_MIN_PCT
        if size_pct > SIZE_MAX_PCT:
            size_pct = SIZE_MAX_PCT
        notional = self.equity * size_pct // 100
        if notional > SIZE_CAP:
            notional = SIZE_CAP
        if notional > self.cash:
            notional = self.cash
        if notional < SIZE_FLOOR:
            return []
        # Cost-aware gating: signal >= 2.5x round-trip cost; shrink if
        # the cost would exceed 32 bps, cancel if the floor breaks.
        cost = self._round_trip_cost_bps(notional)
        if cost is None:
            return []
        if cost > MAX_RT_COST_BPS:
            depth = self.depths[-1]
            if depth <= 0:
                return []
            notional = depth // 1000
            if notional > SIZE_CAP:
                notional = SIZE_CAP
            if notional > self.cash:
                notional = self.cash
            if notional < SIZE_FLOOR:
                return []
            cost = self._round_trip_cost_bps(notional)
            if cost is None:
                return []
        if signal * 10 < COST_GATE_X10 * cost:
            return []
        if notional < MIN_NOTIONAL:
            return []
        return [self._buy(notional)]


def main():
    bot = None
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            if bot is not None:
                continue
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                continue
            seq = msg.get("seq")
            if type(seq) is not int:
                continue
            try:
                orders = bot.on_batch(msg)
            except Exception:
                orders = []
            out.write(json.dumps({"type": "reply", "seq": seq, "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
