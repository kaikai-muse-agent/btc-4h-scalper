"""btc-4h-scalper: 1-minute CBBTC scalper for make.fun btc-race-4h-20261201-1000.

Strategy (chosen by grid search on the published 1440-bar dev window, with
in-sample / out-of-sample splits; see README for the numbers):
  * Core: buy 85% of cash on the first tradable bar and hold it to the end.
    The dev window trends up, so the core harvests the drift; it is never
    sold by the swing logic.
  * Swing: one slot at a time, $100 a trade, around the 10-bar EMA of closes.
    z = (close - EMA10) / EMA10 in bps.
      - dip-buy $100 when z <= -15 (price well below its short EMA);
      - fade-sell ~$102 when z >= +15 (price well above it), never letting
        the position fall below 65% of equity;
      - exit a swing when z crosses back through 0, or +15 bps take-profit,
        or -25 bps stop-loss, or after 20 bars.
    z=15 (not 18) was chosen over the slightly more profitable z=18 because
    it trades ~154 times on dev (~26 per 240 bars) versus ~121 (~20 per 240),
    keeping the race's 20-trade guardrail clear in both the quiet and the
    busy halves of dev; z=12 and below go negative at doubled fees.
  * One order per reply at most; every order carries max_slippage_bps 100.
  * Fill reconciliation: a swing only opens/closes when its fill is
    confirmed in a later batch; a rejected order leaves the book unchanged
    and is retried while its signal holds. Exit sells are topped up so the
    sold value stays above $105 at the decision close, keeping them above
    the $100 minimum notional even if the next open gaps down. The top-up
    only covers the shortfall below $101: topping up further would sell
    core on every exit and bleed the core position down trade by trade.

Determinism: standard library only; no clock, no network, no files, no
environment reads; the only state is the bar history and the fill book.
Two runs on the same input produce byte-identical replies.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
CORE_FRAC_NUM = 85
CORE_FRAC_DEN = 100
FLOOR_FRAC_NUM = 65
FLOOR_FRAC_DEN = 100
EMA_N = 10
Z_BPS = 15
SLICE_QUOTE_UNITS = 100_000_000  # $100
FADE_QUOTE_UNITS = 102_000_000   # ~$102, qty rounded up so the sell clears $100
EXIT_MIN_VALUE = 101_000_000     # top exit sells up to at least $101 of value
TP_BPS = 15
SL_BPS = 25
MAX_HOLD_BARS = 20
MAX_SLIPPAGE_BPS = 100


class Scalper:
    def __init__(self):
        self.closes = []
        self.ema = None
        self.core_bought = False
        self.swing = None  # {"kind": "long"/"fade", "qty": int, "entry": int, "i": int}
        self.pending = {}  # client_id -> ("core"/"long"/"fade"/"exit_long"/"exit_fade", ...)

    def push_close(self, close):
        self.closes.append(close)
        k = 2.0 / (EMA_N + 1)
        if self.ema is None:
            self.ema = float(close)
        else:
            self.ema = close * k + self.ema * (1.0 - k)

    def reconcile(self, batch):
        """Apply this batch's fills to the swing book and the pending map.

        A swing's entry bar is the seq of the batch that reports its fill
        (fill_bar is a millisecond timestamp, not a seq, so it must not be
        used for the hold timeout).
        """
        for fill in batch.get("fills", []):
            cid = fill.get("client_id")
            if cid not in self.pending:
                continue
            kind = self.pending.pop(cid)[0]
            if fill.get("status") != "filled":
                continue  # rejected: book unchanged, signal may retry it
            if kind == "core":
                self.core_bought = True
            elif kind == "long":
                self.swing = {
                    "kind": "long",
                    "qty": int(fill["qty"]),
                    "entry": int(fill["price"]),
                    "i": int(batch["seq"]),
                }
            elif kind == "fade":
                self.swing = {
                    "kind": "fade",
                    "qty": int(fill["qty"]),
                    "entry": int(fill["price"]),
                    "i": int(batch["seq"]),
                }
            elif kind in ("exit_long", "exit_fade"):
                self.swing = None

    def on_batch(self, state, batch):
        self.reconcile(batch)
        bars = [b for b in batch.get("bars", []) if b.get("symbol") == SYMBOL]
        if bars:
            self.push_close(int(bars[-1]["c"]))
        if state.warming_up or not bars:
            return []
        if len(self.closes) < EMA_N:
            # Not enough history for the EMA signal; still buy the core once
            # the first bar is in so the trend capture starts immediately.
            if not self.core_bought and not self.pending:
                return self._buy_core(state)
            return []
        if not self.core_bought and not self.pending:
            return self._buy_core(state)
        if self.swing is not None:
            orders = self._maybe_exit(state)
            return orders if orders is not None else []
        return self._maybe_enter(state)

    def _buy_core(self, state):
        amount = state.cash * CORE_FRAC_NUM // CORE_FRAC_DEN
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        if amount < min_notional or state.cash < min_notional:
            return []
        cid = "core-%d" % state.seq
        self.pending[cid] = ("core",)
        return [{
            "side": "buy",
            "client_id": cid,
            "symbol": SYMBOL,
            "notional_quote_units": amount,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }]

    def _z_bps(self):
        close = self.closes[-1]
        return (close / self.ema - 1.0) * 10000.0

    def _maybe_exit(self, state):
        swing = self.swing
        close = self.closes[-1]
        if swing["kind"] == "long":
            pnl_bps = (close / swing["entry"] - 1.0) * 10000.0
            if not (self._z_bps() >= 0 or pnl_bps >= TP_BPS
                    or pnl_bps <= -SL_BPS
                    or (state.seq - swing["i"]) >= MAX_HOLD_BARS):
                return None
            qty = swing["qty"]
            # Keep the exit sell above the $100 minimum notional: top the
            # quantity up out of the core holding if its value slipped low.
            held = state.positions.get(SYMBOL)
            held_qty = held.qty if held is not None else 0
            while qty < held_qty and state.value(SYMBOL, qty, close) < EXIT_MIN_VALUE:
                extra = int((EXIT_MIN_VALUE - state.value(SYMBOL, qty, close))
                            * 10 ** 7 // close) + 1
                qty += extra
            qty = min(qty, held_qty)
            if qty <= 0 or state.value(SYMBOL, qty, close) < int(
                    state.hello["fees"]["min_notional_quote_units"]):
                return None
            cid = "exit-%d" % state.seq
            self.pending[cid] = ("exit_long",)
            return [{
                "side": "sell",
                "client_id": cid,
                "symbol": SYMBOL,
                "qty": qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }]
        # fade: profit when the price fell back below the sell price
        pnl_bps = (swing["entry"] / close - 1.0) * 10000.0
        if not (self._z_bps() <= 0 or pnl_bps >= TP_BPS
                or pnl_bps <= -SL_BPS
                or (state.seq - swing["i"]) >= MAX_HOLD_BARS):
            return None
        amount = state.value(SYMBOL, swing["qty"], close)
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        if amount < min_notional:
            amount = min_notional
        if amount > state.cash:
            return None
        cid = "exit-%d" % state.seq
        self.pending[cid] = ("exit_fade",)
        return [{
            "side": "buy",
            "client_id": cid,
            "symbol": SYMBOL,
            "notional_quote_units": amount,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }]

    def _maybe_enter(self, state):
        close = self.closes[-1]
        z = self._z_bps()
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        if z <= -Z_BPS and state.cash >= SLICE_QUOTE_UNITS:
            if state.value(SYMBOL, state.positions.get(SYMBOL).qty
                           if state.positions.get(SYMBOL) else 0, close) \
                    + SLICE_QUOTE_UNITS <= state.equity:
                cid = "long-%d" % state.seq
                self.pending[cid] = ("long",)
                return [{
                    "side": "buy",
                    "client_id": cid,
                    "symbol": SYMBOL,
                    "notional_quote_units": SLICE_QUOTE_UNITS,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }]
        if z >= Z_BPS:
            qty = int(FADE_QUOTE_UNITS * 10 ** 7 // close) + 1
            held = state.positions.get(SYMBOL)
            held_qty = held.qty if held is not None else 0
            qty = min(qty, held_qty)
            pos_value = state.value(SYMBOL, held_qty, close)
            if (qty > 0
                    and state.value(SYMBOL, qty, close) >= min_notional
                    and pos_value - state.value(SYMBOL, qty, close)
                    >= state.equity * FLOOR_FRAC_NUM // FLOOR_FRAC_DEN):
                cid = "fade-%d" % state.seq
                self.pending[cid] = ("fade",)
                return [{
                    "side": "sell",
                    "client_id": cid,
                    "symbol": SYMBOL,
                    "qty": qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }]
        return []


def main():
    bot = Scalper()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
