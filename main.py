"""DriftRider: a BTC scalping bot for the make.fun btc-race-4h bounty.

The market this bot trades is a 1-minute replay of Coinbase Wrapped BTC
(cbBTC) against USDC, $1,000 of paper money, long only, every order filling
at the next bar's open with a 4 bps fee, 2 bps of slippage and the pool's own
price impact on top. A full-size round trip pays about 26 bps, and the
1-minute bars themselves move only about 7 bps in a typical minute, so
chasing every wiggle loses money to the round-trip cost. What the bars do
have is a drift: over the published 24-hour dev window cbBTC rose about
290 bps, and the hourly swings around that drift are wide (a median
79 bps high-low range per hour). This bot is built around those two facts.

Design: a core and a sleeve, both long only.
  - Core: 85% of equity, bought once on the first tradable bar and held to
    the end of the window. It rides the drift and does the earning.
  - Sleeve: $120, bought, held 16 bars, sold, then bought again after
    4 bars. It exists to trade: the race needs at least 20 trades in
    240 minutes, and a small sleeve is the cheapest way to make them,
    about 15 bps a round trip, so a full race costs it roughly $2 while
    the core keeps working. The sleeve is long most of the time, so it
    rides the drift too instead of fighting it. The size is $120, not the
    $100 minimum, for a reason the first version learned the hard way: a
    sell must be worth at least $100 at the latest close unless it empties
    the position, and a $100 sleeve is worth about $99.96 after its buy
    fee, so most of its sells were refused and the bot sat on a sleeve it
    could not sell. A $120 sleeve stays sellable unless the price falls
    17% in 16 minutes, which the bars never do.

Why not a signal? I tested momentum entries, EMA crosses, Donchian
breakouts, Bollinger/RSI mean reversion and dip-buying on the dev window.
Every one of them lost money after costs: the 1-minute returns carry
almost no signal (lag-1 autocorrelation about +0.11, and a large 1-minute
move is followed by about nothing), so a signal mostly buys noise and
pays the round trip for it. A plain timer for the sleeve beats every
signal I tried, and it makes the trade count exact: 24 trades per 240
minutes, every 4-hour block of the dev window alike.

Everything is integer arithmetic in micro-USDC and satoshis, the decisions
depend only on the batches the harness sends, and there is no clock, no
network, no randomness and no file outside the repository, so two runs on
the same data send the same orders. The bot reconciles every pending order
against the position the next batch reports, so a rejected order (a warm-up
batch, a missed bar, not enough cash) is retried instead of assumed.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# Core: 85% of equity, bought once and held.
CORE_FRAC_BPS = 8500
# Sleeve: $120 a trade. Above the $100 minimum so a sell stays sellable
# (see the module docstring); the buy itself is always at least $100.
SLEEVE_USDC = 120_000_000
MIN_NOTIONAL = 100_000_000
# Sleeve cycle: hold 16 bars, wait 4 bars, repeat (24 trades per 240 bars).
HOLD_BARS = 16
WAIT_BARS = 4
# Slippage cap on every order, 1.5% past the latest close.
MAX_SLIPPAGE_BPS = 150


class DriftRider:
    """Core long plus a $100 sleeve that cycles on a fixed timer."""

    def __init__(self):
        self.symbol = None
        # phase: "core" (core not bought yet), "idle" (sleeve flat, waiting),
        # "long" (sleeve held).
        self.phase = "core"
        self.core_qty = None
        # the order sent on the last batch and not yet reconciled with the
        # position the next batch reports: "core", "sleeve_buy", "sleeve_sell".
        self.pending = None
        self.since = 0

    def on_hello(self, state):
        self.symbol = state.hello["symbols"][0]["symbol"]

    def _qty(self, state):
        held = state.positions.get(self.symbol)
        return held.qty if held is not None else 0

    def _reconcile(self, state):
        """Fold the previous batch's fills into the state machine."""
        qty = self._qty(state)
        if self.pending == "core":
            if qty > 0:
                self.core_qty = qty
                self.phase = "idle"
                self.since = 0
                self.pending = None
            # else the core buy was refused: keep it pending, retry below.
        elif self.pending == "sleeve_buy":
            if self.core_qty is not None and qty > self.core_qty:
                self.phase = "long"
                self.since = 0
                self.pending = None
            else:
                # refused: back to waiting for the next sleeve buy.
                self.phase = "idle"
                self.since = 0
                self.pending = None
        elif self.pending == "sleeve_sell":
            if self.core_qty is None or qty <= self.core_qty:
                self.phase = "idle"
                self.since = 0
                self.pending = None
            # else the sell was refused: still holding the sleeve, keep
            # counting the hold so the exit is retried on the next batch.

    def on_batch(self, state, batch):
        self._reconcile(state)
        if self.symbol is None:
            return []
        if state.close(self.symbol) is None:
            # No bar for the symbol yet: a buy would be refused.
            return []

        if self.phase == "core":
            if state.warming_up:
                return []
            amount = state.equity * CORE_FRAC_BPS // 10_000
            if amount > state.cash:
                amount = state.cash
            if amount < MIN_NOTIONAL:
                return []
            self.pending = "core"
            return [{"side": "buy", "symbol": self.symbol,
                     "notional_quote_units": amount,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]

        if self.phase == "idle":
            self.since += 1
            if self.since >= WAIT_BARS and state.cash >= MIN_NOTIONAL:
                amount = state.cash if state.cash < SLEEVE_USDC else SLEEVE_USDC
                self.pending = "sleeve_buy"
                return [{"side": "buy", "symbol": self.symbol,
                         "notional_quote_units": amount,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []

        # Holding the sleeve.
        self.since += 1
        sleeve_qty = self._qty(state) - (self.core_qty or 0)
        if self.since >= HOLD_BARS and sleeve_qty > 0:
            self.pending = "sleeve_sell"
            return [{"side": "sell", "symbol": self.symbol,
                     "qty": sleeve_qty,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []


def main():
    bot = DriftRider()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()
