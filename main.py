"""Phase-staggered sleeve allocator for the 24h tokenized-stock race.

Concept (distinct from a breakout rider and from dip buying): capital is
split into two sleeves. Each sleeve re-scores the universe every 240 bars,
offset by 120 bars from the other, so the book is never hostage to one
rebalance phase. A sleeve's target weights come from a volatility-normalised
multi-horizon trend score (60-bar and 240-bar returns plus the R^2-weighted
120-bar regression slope), softmax-weighted over the top three names.
Between sleeve updates a risk overlay runs every bar: a 1% trailing exit
from the peak close, a -0.8% stop versus average cost, and a half profit
lock at +3%. A severe index-breadth drop halves new exposure, an equity
drawdown brake de-risks the book, and a pace keeper guarantees the race
guardrail trade count is reachable even in a flat window.

Protocol: agent-fun/bars-replay/v1 via the vendored kit shim. The bot reads
hello, then one batch of bars per minute, and answers with orders. It uses
no clock, no network and no randomness: identical bars give identical orders.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

QUOTE = 1_000_000  # quote units per USDC
SLEEVE_STEP = 120  # bars between sleeve updates (each sleeve: every 240)
FIRST_DECISION = 240  # bars of history before the first sleeve scores
TOP_N = 3
MIN_SCORE = 0.35
SOFTMAX_TEMP = 1.3
MAX_EXPOSURE = 0.95
MAX_WEIGHT = 0.50
DEADBAND_USD = 8.0
MIN_BUY_USD = 5.0
TRAIL = 0.010
STOP_LOSS = 0.008
PROFIT_LOCK = 0.030
BREADTH_SEVERE = -0.004
BREADTH_SCALE = 0.55
DD_BRAKE = 0.06
SLIPPAGE_BPS = 200
PACE_TARGETS = {720: 10, 1080: 16, 1320: 22}  # bar -> minimum filled orders


class SleeveAllocator:
    def __init__(self):
        self.closes = {}  # symbol -> [close in dollars, oldest first]
        self.sleeves = [{}, {}]  # per-sleeve target weights
        self.peak_close = {}
        self.profit_locked = {}
        self.fills = 0
        self.peak_equity = 0
        self.brake_until = -1

    # -- feature helpers -------------------------------------------------
    def _volatility(self, symbol, window=120):
        closes = self.closes[symbol]
        rets = [
            math.log(closes[i] / closes[i - 1])
            for i in range(max(1, len(closes) - window), len(closes))
        ]
        if len(rets) < 10:
            return 0.001
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 1e-5)

    def _return(self, symbol, horizon):
        closes = self.closes[symbol]
        if len(closes) <= horizon:
            return 0.0
        return closes[-1] / closes[-1 - horizon] - 1.0

    def _slope_quality(self, symbol, window=120):
        """Regression slope of log price, scaled by its own R^2."""
        closes = self.closes[symbol][-window:]
        n = len(closes)
        if n < 30:
            return 0.0
        ys = [math.log(c) for c in closes]
        mx = (n - 1) / 2.0
        my = sum(ys) / n
        sxx = sum((i - mx) ** 2 for i in range(n))
        sxy = sum((i - mx) * (ys[i] - my) for i in range(n))
        slope = sxy / sxx
        ss = sum((y - my) ** 2 for y in ys)
        r2 = max(0.0, min(1.0, slope * sxy / ss)) if ss > 0 else 0.0
        vol = self._volatility(symbol)
        return 0.7 * (slope * window / max(vol * math.sqrt(window), 0.0005)) * r2

    def score(self, symbol):
        vol = self._volatility(symbol)
        z60 = self._return(symbol, 60) / max(vol * math.sqrt(60), 0.0005)
        z240 = self._return(symbol, 240) / max(vol * math.sqrt(240), 0.0005)
        return (2.0 * z60 + z240) / 3.0 + self._slope_quality(symbol)

    def _breadth_scale(self):
        idx = [s for s in ("QQQX", "SPYX") if len(self.closes.get(s, [])) > 240]
        if not idx:
            return 1.0
        breadth = sum(self._return(s, 240) for s in idx) / len(idx)
        return BREADTH_SCALE if breadth < BREADTH_SEVERE else 1.0

    def _sleeve_targets(self, symbols):
        scores = {s: self.score(s) for s in symbols}
        ranked = sorted(symbols, key=lambda s: (-scores[s], s))
        eligible = [s for s in ranked[:TOP_N] if scores[s] > MIN_SCORE]
        exposure = MAX_EXPOSURE * self._breadth_scale()
        weights = {s: 0.0 for s in symbols}
        if eligible:
            raw = {
                s: math.exp(min(3.0, (scores[s] - MIN_SCORE) / SOFTMAX_TEMP))
                for s in eligible
            }
            total = sum(raw.values())
            for s in eligible:
                weights[s] = min(MAX_WEIGHT, exposure * raw[s] / total)
        return weights

    # -- order construction ----------------------------------------------
    def _sell(self, symbol, qty):
        return {
            "side": "sell",
            "symbol": symbol,
            "qty": int(qty),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def _buy(self, symbol, usd):
        return {
            "side": "buy",
            "symbol": symbol,
            "notional_quote_units": int(usd * QUOTE),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def on_batch(self, state, batch):
        symbols = sorted(state.symbols)
        for bar in batch["bars"]:
            sym = bar["symbol"]
            scale = 10 ** state.symbols[sym]["price_scale"]
            self.closes.setdefault(sym, []).append(int(bar["c"]) / scale)
        for fill in batch["fills"]:
            if fill["status"] == "filled" and not fill["client_id"].startswith("_"):
                self.fills += 1

        equity = state.equity / QUOTE
        self.peak_equity = max(self.peak_equity, state.equity)
        orders = []

        # Risk overlay, evaluated on every bar.
        for sym in symbols:
            held = state.positions.get(sym)
            close = self.closes[sym][-1] if self.closes.get(sym) else None
            if close is None:
                continue
            if held and held.qty > 0:
                self.peak_close[sym] = max(self.peak_close.get(sym, close), close)
                value = state.value(sym, held.qty)
                gain = value / held.cost - 1.0 if held.cost > 0 else 0.0
                if close < self.peak_close[sym] * (1.0 - TRAIL):
                    orders.append(self._sell(sym, held.qty))
                    for sleeve in self.sleeves:
                        sleeve[sym] = 0.0
                elif gain < -STOP_LOSS:
                    orders.append(self._sell(sym, held.qty))
                    for sleeve in self.sleeves:
                        sleeve[sym] = 0.0
                elif gain > PROFIT_LOCK and not self.profit_locked.get(sym):
                    orders.append(self._sell(sym, held.qty // 2))
                    self.profit_locked[sym] = True
            else:
                self.peak_close[sym] = close
                self.profit_locked[sym] = False

        # Equity drawdown brake: halve the book, pause sleeve updates.
        if (
            not orders
            and self.peak_equity > 0
            and state.equity < self.peak_equity * (1.0 - DD_BRAKE)
            and state.seq > self.brake_until
            and state.positions
        ):
            for sym in symbols:
                held = state.positions.get(sym)
                if held and held.qty > 0:
                    orders.append(self._sell(sym, held.qty // 2))
            self.sleeves = [{}, {}]
            self.brake_until = state.seq + 240
            return orders

        # Sleeve update: one sleeve re-scores, the book moves to the
        # average of both sleeves' targets.
        if (
            not orders
            and state.seq >= FIRST_DECISION
            and state.seq % SLEEVE_STEP == 0
            and state.seq > self.brake_until
            and all(len(self.closes.get(s, [])) > 240 for s in symbols)
        ):
            idx = (state.seq // SLEEVE_STEP) % 2
            self.sleeves[idx] = self._sleeve_targets(symbols)
            aggregate = {
                s: sum(sleeve.get(s, 0.0) for sleeve in self.sleeves) / 2.0
                for s in symbols
            }
            deltas = {}
            for sym in symbols:
                held = state.positions.get(sym)
                current = (
                    state.value(sym, held.qty) / QUOTE / equity
                    if held and equity > 0
                    else 0.0
                )
                deltas[sym] = (aggregate[sym] - current) * equity
            for sym in symbols:
                held = state.positions.get(sym)
                if held and deltas[sym] < -DEADBAND_USD:
                    close = self.closes[sym][-1]
                    qty = min(held.qty, int(-deltas[sym] / close * 10 ** state.symbols[sym]["qty_scale"]))
                    if qty > 0 and state.value(sym, qty) >= QUOTE:
                        orders.append(self._sell(sym, qty))
            cash = state.cash / QUOTE
            for sym in sorted(symbols, key=lambda s: (-deltas[s], s)):
                if deltas[sym] > DEADBAND_USD:
                    held = state.positions.get(sym)
                    held_value = state.value(sym, held.qty) / QUOTE if held else 0.0
                    amount = min(deltas[sym], cash, MAX_WEIGHT * equity - held_value)
                    if amount >= MIN_BUY_USD:
                        orders.append(self._buy(sym, amount))
                        cash -= amount

        # Pace keeper: if the window has been too quiet to reach the
        # guardrail trade count, rotate a small ticket into the strongest
        # name. In a normally active window this never fires.
        if state.seq in PACE_TARGETS and self.fills < PACE_TARGETS[state.seq]:
            scored = sorted(
                (s for s in symbols if len(self.closes.get(s, [])) > 240),
                key=lambda s: (-self.score(s), s),
            )
            cash = state.cash / QUOTE
            for sym in scored:
                held = state.positions.get(sym)
                held_value = state.value(sym, held.qty) / QUOTE if held else 0.0
                amount = min(35.0, cash, MAX_WEIGHT * equity - held_value)
                if amount >= MIN_BUY_USD:
                    orders.append(self._buy(sym, amount))
                    break

        return orders[:16]


_allocator = SleeveAllocator()


def on_batch(state, batch):
    return _allocator.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
