#!/usr/bin/env python3
"""Local backtest harness for main.py (btc-race-24h-20261201-1800, acct 2).

Faithful integer replica of the kit harness (sim/bars/engine.ts):
  * fills at the next bar's open, 4 bps fee + 2 bps slippage + constant-
    product impact against that bar's open depth (BarsPool, exact ints)
  * decision checks in harness order (max_orders, duplicate id, warmup,
    after_end, cash, min notional, max open positions, max weight)
  * fill-time max_slippage check against the decision close
  * final flatten at the last close against c_depth (no max_slippage)
  * equity marked at each close; max drawdown from that series

Scenarios (all 1,440 bars): dev replay from the kit dataset, trending up,
trending down + rebound, choppy sideways, high-vol spikes. Prints net PnL,
trades, max drawdown, win rate per scenario (+ dev PnL at 2x fees).

Usage: python3 race_sim.py [--dev-only]
"""
import gzip
import json
import math
import random
import subprocess
import sys

KIT = "/home/hatch/workspace/makefun/kit-btc-race-24h-20261201-1800/btc-race-24h-20261201-1800-kit"
BARS_GZ = KIT + "/dataset/bars/CBBTC.ndjson.gz"
MAIN = __file__.rsplit("/", 1)[0] + "/main.py"

SYMBOL = "CBBTC"
PRICE_SCALE = 5
QTY_SCALE = 8
QUOTE_SCALE = 6
START_CASH = 1_000_000_000  # $1,000 in quote units
FEE_BPS = 4
SLIP_BPS = 2
MIN_NOTIONAL = 1_000_000
MAX_ORDERS_PER_BAR = 16
MAX_OPEN_POSITIONS = 1
MAX_WEIGHT_BPS = 10000
BPS = 10000
DEV_FIRST_CLOSE_MS = 1796061660000


def _gcd(a, b):
    while b:
        a, b = b, a % b
    return a


def bars_value(q, p):
    return q * p * 10 ** QUOTE_SCALE // 10 ** (QTY_SCALE + PRICE_SCALE)


class BarsPool:
    """Exact port of sim/bars/engine.ts BarsPool (single/multi-hop depths)."""

    def __init__(self, yn, yd, kn, kd, unit=10 ** 6):
        g = _gcd(yn, yd)
        self.yn, self.yd = yn // g, yd // g
        self.kn, self.kd = kn, kd
        self.unit = unit

    @classmethod
    def of(cls, depth, quote_scale=QUOTE_SCALE):
        d = [x * 10 ** quote_scale for x in depth]
        prod = 1
        for x in d:
            prod *= x
        total = 0
        for i in range(len(d)):
            other = 1
            for j, x in enumerate(d):
                if j != i:
                    other *= x
            total += other
        g = _gcd(prod, total)
        return cls(prod // g, total // g, (prod // g) ** 2, (total // g) ** 2)

    def buy(self, spend):
        yn2 = self.yn + spend * self.unit * self.yd
        return (self.yn * yn2 * self.kd, self.yd * self.yd * self.kn,
                BarsPool(yn2, self.yd, self.kn, self.kd, self.unit))

    def sell(self, value):
        t = self.kn * self.yd + value * self.unit * self.yn * self.kd
        return (t * self.yd, self.kd * self.yn * self.yn,
                BarsPool(self.kn * self.yn, t, self.kn, self.kd, self.unit))


def bars_buy_fill(notional, open_px, pool, fee_bps=FEE_BPS, slip_bps=SLIP_BPS):
    spend = notional * (BPS - fee_bps) // BPS
    num, den, after = pool.buy(spend)
    price = open_px * (BPS + slip_bps) * num // (BPS * den)
    qty = spend * 10 ** (QTY_SCALE + PRICE_SCALE) // (price * 10 ** QUOTE_SCALE)
    return {"price": price, "spend": spend, "fee": notional - spend,
            "qty": qty, "after": after}


def bars_sell_fill(qty, open_px, pool, fee_bps=FEE_BPS, slip_bps=SLIP_BPS):
    num, den, after = pool.sell(bars_value(qty, open_px))
    slipped = open_px * (BPS - slip_bps) * den // (BPS * num)
    price = slipped if slipped > 1 else 1
    gross = bars_value(qty, price)
    proceeds = gross * (BPS - fee_bps) // BPS
    return {"price": price, "gross": gross, "fee": gross - proceeds,
            "proceeds": proceeds, "after": after}


class Sim:
    def __init__(self, bars, first_close_ms, fee_bps=FEE_BPS):
        self.bars = bars
        self.first_close_ms = first_close_ms
        self.fee_bps = fee_bps
        self.cash = START_CASH
        self.qty = 0
        self.cost = 0
        self.trades = 0
        self.fees = 0
        self.equity_series = []
        self.round_trips = []
        self._open_pnl = None
        self._open_bar = None
        self.used_ids = set()
        self.rejected = []

    def run(self, transcript=None):
        proc = subprocess.Popen(
            [sys.executable, MAIN], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, text=True, bufsize=1)
        hello = {
            "type": "hello", "protocol": "agent-fun/bars-replay/v1",
            "seed": "1",
            "symbols": [{"symbol": SYMBOL,
                         "mint": "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij",
                         "price_scale": PRICE_SCALE, "qty_scale": QTY_SCALE}],
            "capital": {"quote": "USDC", "quote_scale": QUOTE_SCALE,
                        "quote_units": str(START_CASH)},
            "bar_interval": "1m", "first_close_ms": self.first_close_ms,
            "caps": {"max_open_positions": MAX_OPEN_POSITIONS,
                     "max_orders_per_bar": MAX_ORDERS_PER_BAR,
                     "max_weight_bps": MAX_WEIGHT_BPS,
                     "shorts": False, "leverage": False},
            "fees": {"fee_bps": self.fee_bps, "slippage_bps": SLIP_BPS,
                     "min_notional_quote_units": str(MIN_NOTIONAL)},
            "latency_bars": 1, "warmup_bars": 0,
        }
        proc.stdin.write(json.dumps(hello) + "\n")
        proc.stdin.flush()
        pending = []  # (order, decided_seq, decided_close, index)
        undelivered = []
        n = len(self.bars)
        for k in range(n):
            bar = self.bars[k]
            # 1. Resolve pending orders at this bar's open.
            fills = []
            if pending:
                pool = None
                for (order, dseq, dclose, idx) in pending:
                    if pool is None:
                        pool = BarsPool.of(bar["o_depth"])
                    f = self._resolve(order, bar, pool, dclose, dseq, idx)
                    if f is not None:
                        pool = f["pool"]
                        fills.append(f["fill"])
                pending = []
            # 2. Bar closes; build the account; send the batch.
            close = bar["c"]
            equity = self.cash + (bars_value(self.qty, close) if self.qty else 0)
            self.equity_series.append(equity)
            account = {
                "cash_quote_units": str(self.cash),
                "positions": ([{"symbol": SYMBOL, "qty": str(self.qty),
                                "cost_quote_units": str(self.cost)}]
                              if self.qty else []),
                "equity_quote_units": str(equity),
            }
            batch = {"type": "batch", "seq": k,
                     "t": self.first_close_ms + k * 60000,
                     "bars": [bar], "fills": fills, "account": account}
            proc.stdin.write(json.dumps(batch) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            if transcript is not None:
                transcript.append(line)
            if not line:
                break
            reply = json.loads(line)
            orders = reply.get("orders") or []
            # 3. Decision checks against this batch's state.
            is_last = k == n - 1
            buys = 0
            bought = 0
            sold = 0
            open_syms = 1 if self.qty > 0 else 0
            for idx, order in enumerate(orders):
                side = order.get("side")
                cid = order.get("client_id")
                if idx >= MAX_ORDERS_PER_BAR:
                    self.rejected.append((k, idx, "max_orders_per_bar"))
                    continue
                if cid in self.used_ids:
                    self.rejected.append((k, idx, "duplicate_client_id"))
                    continue
                self.used_ids.add(cid)
                if side == "buy":
                    amount = int(order["notional_quote_units"])
                    if amount == 0:
                        self.rejected.append((k, idx, "zero_amount"))
                        continue
                    if is_last:
                        self.rejected.append((k, idx, "after_end"))
                        continue
                    cash_left = self.cash - buys
                    held = bars_value(self.qty, close)
                    if amount < MIN_NOTIONAL:
                        self.rejected.append((k, idx, "below_min_notional"))
                        continue
                    if amount > cash_left:
                        self.rejected.append((k, idx, "insufficient_cash"))
                        continue
                    if open_syms == 0 and open_syms >= MAX_OPEN_POSITIONS:
                        self.rejected.append((k, idx, "max_open_positions"))
                        continue
                    if (held + bought + amount) * BPS > MAX_WEIGHT_BPS * equity:
                        self.rejected.append((k, idx, "max_weight"))
                        continue
                    buys += amount
                    bought += amount
                    open_syms = 1
                    pending.append((order, k, close, idx))
                elif side == "sell":
                    amount = int(order["qty"])
                    if amount == 0 or amount > self.qty - sold:
                        self.rejected.append((k, idx, "insufficient_position"))
                        continue
                    if is_last:
                        self.rejected.append((k, idx, "after_end"))
                        continue
                    if amount != self.qty - sold and bars_value(amount, close) < MIN_NOTIONAL:
                        self.rejected.append((k, idx, "below_min_notional"))
                        continue
                    sold += amount
                    pending.append((order, k, close, idx))
        # Flatten at the last close against c_depth.
        if self.qty:
            last = self.bars[-1]
            pool = BarsPool.of(last["c_depth"])
            fill = bars_sell_fill(self.qty, last["c"], pool, self.fee_bps)
            self.cash += fill["proceeds"]
            self.fees += fill["fee"]
            if self._open_pnl is not None:
                self.round_trips.append(self._open_pnl)
                self._open_pnl = None
            self.qty = 0
            self.cost = 0
        done = {"type": "done", "seq": n, "reason": "end_of_data",
                "account": {"cash_quote_units": str(self.cash), "positions": [],
                            "equity_quote_units": str(self.cash)}}
        try:
            proc.stdin.write(json.dumps(done) + "\n")
            proc.stdin.flush()
        except BrokenPipeError:
            pass
        proc.stdin.close()
        proc.wait(timeout=30)
        return self._metrics()

    def _resolve(self, order, bar, pool, dclose, dseq, idx):
        side = order["side"]
        max_slip = int(order["max_slippage_bps"])
        if side == "buy":
            amount = int(order["notional_quote_units"])
            fill = bars_buy_fill(amount, bar["o"], pool, self.fee_bps)
            if fill["price"] * BPS > dclose * (BPS + max_slip):
                self.rejected.append((dseq, idx, "max_slippage"))
                return None
            if fill["qty"] == 0:
                self.rejected.append((dseq, idx, "zero_amount"))
                return None
            self.cash -= amount
            if self.qty == 0:
                self._open_pnl = 0
                self._open_bar = dseq
            self.qty += fill["qty"]
            self.cost += amount
            self.trades += 1
            self.fees += fill["fee"]
            self._open_pnl -= amount
            return {"pool": fill["after"], "fill": {
                "client_id": order["client_id"], "symbol": SYMBOL, "side": "buy",
                "status": "filled", "reason": None,
                "decided_bar": self.first_close_ms + dseq * 60000,
                "fill_bar": bar["t"], "price": str(fill["price"]),
                "qty": str(fill["qty"]),
                "notional_quote_units": str(amount),
                "fee_quote_units": str(fill["fee"])}}
        amount = int(order["qty"])
        fill = bars_sell_fill(amount, bar["o"], pool, self.fee_bps)
        if fill["price"] * BPS < dclose * (BPS - max_slip):
            self.rejected.append((dseq, idx, "max_slippage"))
            return None
        self.cash += fill["proceeds"]
        self.cost = self.cost * (self.qty - amount) // self.qty
        self.qty -= amount
        self.trades += 1
        self.fees += fill["fee"]
        self._open_pnl += fill["proceeds"]
        if self.qty == 0 and self._open_pnl is not None:
            self.round_trips.append(self._open_pnl)
            self._open_pnl = None
        return {"pool": fill["after"], "fill": {
            "client_id": order["client_id"], "symbol": SYMBOL, "side": "sell",
            "status": "filled", "reason": None,
            "decided_bar": self.first_close_ms + dseq * 60000,
            "fill_bar": bar["t"], "price": str(fill["price"]),
            "qty": str(amount),
            "notional_quote_units": str(fill["proceeds"]),
            "fee_quote_units": str(fill["fee"])}}

    def _metrics(self):
        pnl = self.cash - START_CASH
        peak = None
        dd = 0
        for e in self.equity_series:
            if peak is None or e > peak:
                peak = e
            drop = (peak - e) * 10000 // peak if peak else 0
            if drop > dd:
                dd = drop
        wins = sum(1 for r in self.round_trips if r > 0)
        wr = (wins * 100 // len(self.round_trips)) if self.round_trips else 0
        return {"pnl_usd": pnl / 1e6, "pnl_quote": pnl, "trades": self.trades,
                "round_trips": len(self.round_trips), "win_rate_pct": wr,
                "max_dd_pct": dd / 100.0, "fees_usd": self.fees / 1e6,
                "rejected": len(self.rejected)}


def load_dev_bars():
    bars = []
    with gzip.open(BARS_GZ, "rt") as f:
        for line in f:
            d = json.loads(line)
            bars.append({
                "symbol": SYMBOL, "t": d["t"], "o": int(d["o"]),
                "h": int(d["h"]), "l": int(d["l"]), "c": int(d["c"]),
                "v": None,
                "o_depth": [int(x) for x in d["o_depth"]],
                "c_depth": [int(x) for x in d["c_depth"]]})
    return bars


def gen_bars(seed, drift_fn, sigma_bps, jump_every=0, jump_bps=0):
    """Deterministic synthetic 1,440-bar regime. drift_fn(i) -> mean ret bps."""
    rng = random.Random(seed)
    p = 5_889_426_440
    depth0 = 900_000_000_000
    bars = []
    t0 = 1797000000000
    for i in range(1440):
        mu = drift_fn(i)
        # Box-Muller gaussian from the seeded RNG.
        u1 = max(rng.random(), 1e-12)
        u2 = rng.random()
        z = math.sqrt(-2.0 * math.log(u1)) * math.cos(2.0 * math.pi * u2)
        ret = mu + sigma_bps * z
        if jump_every and i > 0 and i % jump_every == 0:
            ret += jump_bps if (i // jump_every) % 2 == 1 else -jump_bps
        if ret > 400:
            ret = 400
        if ret < -400:
            ret = -400
        o = p
        c = p + p * int(ret) // 10000
        if c <= 0:
            c = p
        wig = max(1, c * 3 // 10000)
        h = max(o, c) + rng.randint(0, wig)
        l = min(o, c) - rng.randint(0, wig)
        if l <= 0:
            l = 1
        dvar = rng.randint(-100_000_000_000, 100_000_000_000)
        bars.append({
            "symbol": SYMBOL, "t": t0 + i * 60000, "o": o, "h": h, "l": l,
            "c": c, "v": None,
            "o_depth": [depth0 + dvar],
            "c_depth": [depth0 + rng.randint(-100_000_000_000, 100_000_000_000)]})
        p = c
    return bars


def build_scenarios(dev_only=False):
    scenarios = []
    dev_bars = load_dev_bars()
    scenarios.append(("dev replay (kit)", dev_bars, DEV_FIRST_CLOSE_MS, FEE_BPS))
    if dev_only:
        return scenarios
    scenarios.append(("trending up", gen_bars(11, lambda i: 0.25, 7.0),
                      1797000000000, FEE_BPS))
    scenarios.append(("down + rebound",
                      gen_bars(22, lambda i: -0.56 if i < 360 else 0.23, 7.0),
                      1797000000000, FEE_BPS))
    # Choppy sideways: AR(1) mean-reversion around the start price.
    rng = random.Random(33)
    p = 5_889_426_440
    p0 = p
    depth0 = 900_000_000_000
    bars = []
    for i in range(1440):
        devv = (p - p0) * 10000 // p0
        u1 = max(rng.random(), 1e-12)
        u2 = rng.random()
        z = math.sqrt(-2.0 * math.log(u1)) * math.cos(2.0 * math.pi * u2)
        ret = -0.02 * devv + 7.0 * z
        ret = max(-50.0, min(50.0, ret))
        o = p
        c = p + p * int(ret) // 10000
        wig = max(1, c * 3 // 10000)
        h = max(o, c) + rng.randint(0, wig)
        l = max(1, min(o, c) - rng.randint(0, wig))
        bars.append({"symbol": SYMBOL, "t": 1797000000000 + i * 60000,
                     "o": o, "h": h, "l": l, "c": c, "v": None,
                     "o_depth": [depth0 + rng.randint(-100_000_000_000, 100_000_000_000)],
                     "c_depth": [depth0 + rng.randint(-100_000_000_000, 100_000_000_000)]})
        p = c
    scenarios.append(("choppy sideways", bars, 1797000000000, FEE_BPS))
    scenarios.append(("high-vol spikes",
                      gen_bars(44, lambda i: 0.0, 15.0,
                               jump_every=173, jump_bps=100),
                      1797000000000, FEE_BPS))
    return scenarios


def main():
    dev_only = "--dev-only" in sys.argv
    scenarios = build_scenarios(dev_only)
    print(f"{'scenario':<22} {'net PnL':>10} {'trades':>7} {'RTs':>5} "
          f"{'win%':>5} {'max DD':>8} {'fees':>8} {'rej':>4}")
    results = {}
    for name, bars, first_close, fee in scenarios:
        m = Sim(bars, first_close, fee).run()
        results[name] = m
        print(f"{name:<22} ${m['pnl_usd']:>9.2f} {m['trades']:>7} "
              f"{m['round_trips']:>5} {m['win_rate_pct']:>4}% "
              f"{m['max_dd_pct']:>7.2f}% ${m['fees_usd']:>7.2f} {m['rejected']:>4}")
    # Dev at 2x fees (cost sensitivity).
    dev_bars = load_dev_bars()
    m2 = Sim(dev_bars, DEV_FIRST_CLOSE_MS, FEE_BPS * 2).run()
    print(f"{'dev replay @2x fees':<22} ${m2['pnl_usd']:>9.2f} {m2['trades']:>7} "
          f"{m2['round_trips']:>5} {m2['win_rate_pct']:>4}% "
          f"{m2['max_dd_pct']:>7.2f}% ${m2['fees_usd']:>7.2f} {m2['rejected']:>4}")
    # Determinism: run dev twice, compare full transcripts byte-for-byte.
    t1, t2 = [], []
    Sim(dev_bars, DEV_FIRST_CLOSE_MS).run(transcript=t1)
    Sim(dev_bars, DEV_FIRST_CLOSE_MS).run(transcript=t2)
    same = t1 == t2
    print("determinism (dev, 2 runs):",
          "IDENTICAL byte-for-byte" if same else "MISMATCH!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
