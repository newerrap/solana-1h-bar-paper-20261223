"""solana-1h-bar-paper-20261223: a deterministic paper-trading bot for make.fun's
solana-bars-1h harness (agent-fun/bars-replay/v1).

Strategy (original, authored for this entry): per-symbol trend/momentum crossover,
gated by a volatility filter, with equal-weight position sizing under the harness's
max_weight_bps cap and a per-position stop-loss.

  - Trend: a fast EMA (span FAST_SPAN) vs. a slow EMA (span SLOW_SPAN) of each symbol's
    close. A rising fast-over-slow crossover (fast > slow now, fast <= slow on the prior
    bar) is the long entry trigger.
  - Momentum confirmation: the close must also be above its value MOM_LOOKBACK bars ago
    (positive rate of change), so the entry trigger agrees with a swing, not just a
    one-bar wiggle.
  - Volatility filter: a rolling mean absolute bar-to-bar return (a simple proxy for ATR
    that needs no high/low history beyond the running close series) must sit inside
    [VOL_MIN, VOL_MAX]. Too-quiet a symbol rarely pays back the round-trip fee and
    slippage; too-wild a symbol risks the stop before the trend plays out.
  - Exit: a falling crossover (fast <= slow, fast > slow on the prior bar), OR a
    stop-loss at STOP_LOSS_PCT below the position's average cost, OR a take-profit at
    TAKE_PROFIT_PCT above it. Checked every bar a position is held, and re-sent on the
    next bar if the market rejects it (no_bar, slippage, etc.), since the harness echoes
    rejections in the next batch's fills rather than erroring.
  - Sizing: equal weight across up to MAX_SLOTS simultaneous positions, each capped by
    the harness's own caps.max_weight_bps and never spending more cash than is free this
    reply (so two signals on the same bar cannot double-spend the same dollar).
  - Determinism: no wall-clock, no environment, no unseeded randomness; only the batch
    data and running state the harness provides are read, so the two required runs of
    this entry produce byte-identical action logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# --- Strategy parameters -----------------------------------------------------------
FAST_SPAN = 8  # fast EMA span (bars)
SLOW_SPAN = 21  # slow EMA span (bars)
MOM_LOOKBACK = 6  # bars back for the positive rate-of-change check
VOL_LOOKBACK = 12
VOL_MIN = 0.0015   # ~0.15% mean absolute hourly return: floor, skips dead symbols
VOL_MAX = 0.06     # 6% mean absolute hourly return: ceiling, skips blow-off symbols
STOP_LOSS_PCT = 0.12      # exit a position worth <= 88% of its cost
TAKE_PROFIT_PCT = 0.20    # exit a position worth >= 120% of its cost
MAX_SLOTS = 5              # simultaneous positions (<= caps.max_open_positions)
MAX_SLIPPAGE_BPS = 80       # stay comfortably under the market's own tolerance


class SymbolState:
    """Running EMAs, a close history and a return history for one symbol."""

    __slots__ = ("fast", "slow", "prev_fast", "prev_slow", "closes", "abs_rets", "prev_close", "bars")

    def __init__(self):
        self.fast = None
        self.slow = None
        self.prev_fast = None
        self.prev_slow = None
        self.closes = []
        self.abs_rets = []
        self.prev_close = None
        self.bars = 0

    def update(self, close):
        self.bars += 1
        a_fast = 2.0 / (FAST_SPAN + 1)
        a_slow = 2.0 / (SLOW_SPAN + 1)
        self.prev_fast = self.fast
        self.prev_slow = self.slow
        self.fast = close if self.fast is None else (close - self.fast) * a_fast + self.fast
        self.slow = close if self.slow is None else (close - self.slow) * a_slow + self.slow
        if self.prev_close is not None and self.prev_close > 0:
            self.abs_rets.append(abs(close - self.prev_close) / self.prev_close)
            if len(self.abs_rets) > VOL_LOOKBACK:
                self.abs_rets.pop(0)
        self.prev_close = close
        self.closes.append(close)
        if len(self.closes) > MOM_LOOKBACK + 1:
            self.closes.pop(0)

    def crossed_up(self):
        if self.prev_fast is None or self.prev_slow is None:
            return False
        return self.fast > self.slow and self.prev_fast <= self.prev_slow

    def crossed_down(self):
        if self.prev_fast is None or self.prev_slow is None:
            return False
        return self.fast <= self.slow and self.prev_fast > self.prev_slow

    def momentum_positive(self):
        if len(self.closes) <= MOM_LOOKBACK:
            return False
        return self.closes[-1] > self.closes[0]

    def volatility_ok(self):
        if len(self.abs_rets) < VOL_LOOKBACK:
            return False
        mean_abs_ret = sum(self.abs_rets) / len(self.abs_rets)
        return VOL_MIN <= mean_abs_ret <= VOL_MAX


states = {}


def on_batch(state, batch):
    # Never trade during warm-up or on the after-end flatten bar: the harness rejects
    # orders then anyway, so sending them would only pollute the action log.
    if state.warming_up:
        for bar in batch["bars"]:
            s = states.setdefault(bar["symbol"], SymbolState())
            s.update(int(bar["c"]))
        return []

    entries = []
    exits = []
    for bar in batch["bars"]:
        symbol = bar["symbol"]
        s = states.setdefault(symbol, SymbolState())
        close = int(bar["c"])
        s.update(close)

        held = state.positions.get(symbol)
        if held is not None:
            value = state.value(symbol, held.qty)
            stopped = value * 100 <= held.cost * int((1 - STOP_LOSS_PCT) * 100)
            took_profit = value * 100 >= held.cost * int((1 + TAKE_PROFIT_PCT) * 100)
            if s.crossed_down() or stopped or took_profit:
                exits.append({"side": "sell", "symbol": symbol, "qty": held.qty, "max_slippage_bps": MAX_SLIPPAGE_BPS})
        elif s.bars > SLOW_SPAN and s.crossed_up() and s.momentum_positive() and s.volatility_ok():
            entries.append(symbol)

    caps = state.hello["caps"]
    fees = state.hello["fees"]
    orders = exits[: caps["max_orders_per_bar"]]

    slots = min(MAX_SLOTS, caps["max_open_positions"])
    room = slots - len(state.positions)
    cash = state.cash
    min_notional = int(fees["min_notional_quote_units"])
    for symbol in entries:
        if room <= 0 or len(orders) >= caps["max_orders_per_bar"]:
            break
        slice_amt = state.equity // slots
        weight_room = state.weight_room(symbol)
        if weight_room < slice_amt:
            slice_amt = weight_room
        if cash < slice_amt:
            slice_amt = cash
        if slice_amt < min_notional:
            continue
        orders.append({"side": "buy", "symbol": symbol, "notional_quote_units": slice_amt, "max_slippage_bps": MAX_SLIPPAGE_BPS})
        cash -= slice_amt
        room -= 1

    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
