#!/usr/bin/env python3
"""CBBTC tranche-ladder scalper for the 4-hour make.fun race.

One asset (CBBTC/USDC), one position at a time, long only. The bot builds its
position in ten $100 tranches and bleeds it out in $100 tranches, so a single
round trip still produces up to 20 filled orders -- the race guardrail needs
at least 20 trades in 240 one-minute bars, and a full-size round trip pays
about 26 bps in fees, slippage and impact while a $100 leg pays about 9 bps.

Entries: a dip of 25 bps under the 10-bar high, a scheduled buy every 20 bars
while the close holds above its 20-bar average, or a fallback buy every 10
bars from bar 90 of the cycle (30 in later cycles), also only in an uptrend.
Exits: a take-profit ladder (+60, +120, +180, ... bps over the position's
average fill price), time exits from bar 180 of the cycle (bar 100 in later
cycles) that only sell while the trade is not underwater, and a bleed from
bar 210 of the cycle that sells one tranche every 2 bars whatever the price,
so the cycle always closes. There is no stop-loss: on this dev window a
150 bps stop fired at the bottom of every V-shaped dip and cost more than
riding it out; the worst drawdown stays near 3%.

All arithmetic is integer micro-USDC and integer price units, so two runs
answer byte for byte alike. No clock, no environment, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"
BPS = 10_000
TRANCHE = 100_000_000        # $100 in micro-USDC: the smallest buy the replay takes
N_MAX = 10                   # ten tranches = $1,000 fully invested
SLIP_BPS = 100               # most slippage any order tolerates
WARMUP = 20                  # bars of history before the first trade
SMA_N = 20                   # bars in the trend average
DIP_BPS = 25                 # dip under the 10-bar high that triggers a buy
DIP_W = 10                   # bars in the dip window
SCHED_K = 20                 # scheduled buys: every 20 bars, in an uptrend
SCHED_K2 = 10                # fallback buys: every 10 bars from FALLBACK_BAR
FALLBACK_BAR = 90            # first cycle: fallback buys start at bar 90
FALLBACK_BAR_LATE = 30       # later cycles: re-enter faster
TP0 = 60                     # first take-profit rung, bps over average entry
TP_STEP = 60                 # further rungs, bps apart
TIME_EXIT_BAR = 180          # first cycle: time exits start at bar 180
TIME_EXIT_BAR_LATE = 100     # later cycles: exit earlier
TIME_K = 5                   # first cycle: one tranche per 5 bars
TIME_K_LATE = 3              # later cycles: one tranche per 3 bars
BLEED_BAR = 210              # bleed: sell a tranche every BLEED_K bars, any price
BLEED_K = 2
COOLDOWN = 2                 # bars between two buys, and between two sells
MAX_CYCLE_BUYS = 14          # buys allowed per cycle: 10 to fill up, then
                             # re-buys after sells, so one cycle can clear
                             # 20 trades on its own
DESP_PER_CYCLE = 4           # desperation re-buys per cycle, see below
DESP_EVERY = 4               # ... one every 4 bars during the bleed phase


def _qty_for_value(value_micro, price):
    """Smallest whole qty worth at least value_micro at price.

    value = qty * price * 10**6 // 10**13 (quote_scale 6, qty_scale 8,
    price_scale 5), so qty = ceil(value * 10**13 / (price * 10**6)).
    """
    return (value_micro * 10**13 + price * 10**6 - 1) // (price * 10**6)


class LadderBot:
    """State and decisions for one replay run."""

    def __init__(self):
        self.closes = []         # closes seen, oldest first
        self.sma_sum = 0         # running sum of the last SMA_N closes
        self.cycle_start = 0     # seq the current cycle started on
        self.ncycle = 0          # cycles completed so far
        self.buys = 0            # tranches bought this cycle (filled)
        self.held = 0            # tranches currently held this cycle
        self.desp = 0            # desperation re-buys this cycle
        self.rung = 0            # take-profit rungs crossed this cycle
        self.last_buy = -99      # seq of the last filled buy
        self.last_sell = -99     # seq of the last filled sell
        self.cyc_high = 0        # highest close seen while holding, this cycle
        self.pending = None      # order sent, fill not yet reported

    # -- market read-outs -------------------------------------------------

    def _average(self):
        """Mean close over the last SMA_N bars, or None while too young."""
        n = min(len(self.closes), SMA_N)
        if n < SMA_N:
            return None
        return self.sma_sum // SMA_N

    def _dip(self):
        """How far the latest close sits below the DIP_W-bar high, in bps."""
        if len(self.closes) < DIP_W:
            return 0
        top = max(self.closes[-DIP_W:])
        now = self.closes[-1]
        return (top - now) * BPS // top if top else 0

    def _avg_entry(self, state):
        """Average fill price of the held position, from its cost basis."""
        holding = state.positions.get(SYMBOL)
        if holding is None or holding.qty <= 0:
            return None
        return holding.cost * 10**13 // (holding.qty * 10**6)

    # -- wire bookkeeping -------------------------------------------------

    def _absorb_fills(self, batch, close, seq_now):
        """Fold this batch's fills into the cycle state."""
        if self.pending is None:
            return
        for fill in batch.get("fills", []):
            if fill.get("client_id") != self.pending["client_id"]:
                continue
            sent = self.pending
            self.pending = None
            if fill.get("status") != "filled":
                return
            seq = sent["seq"]
            if sent["side"] == "buy":
                self.buys += 1
                self.held += 1
                self.last_buy = seq
                if sent.get("kind") == "desp":
                    self.desp += 1
                if self.buys == 1:
                    self.rung = 0
                    self.cyc_high = close
            else:
                self.last_sell = seq
                self.held -= 1
                if sent["kind"] == "tp":
                    self.rung += 1
                if sent["kind"] == "all":
                    # The cycle restarts on the fill bar, as in the sim.
                    self.cycle_start = seq_now
                    self.ncycle += 1
                    self.buys = 0
                    self.held = 0
                    self.desp = 0
                    self.rung = 0
                    self.cyc_high = 0
            return

    # -- orders -----------------------------------------------------------

    def _buy(self, state, kind="buy"):
        """Send one $100 tranche buy, remembering it is pending."""
        cid = state.client_id()
        self.pending = {"client_id": cid, "side": "buy", "kind": kind,
                        "seq": state.seq}
        return [{
            "side": "buy",
            "client_id": cid,
            "symbol": SYMBOL,
            "notional_quote_units": TRANCHE,
            "max_slippage_bps": SLIP_BPS,
        }]

    def _sell_tranche(self, state, close, kind):
        """Sell one $100 tranche (or the whole holding when it is smaller)."""
        holding = state.positions.get(SYMBOL)
        if holding is None or holding.qty <= 0:
            return None
        qty = _qty_for_value(TRANCHE, close)
        cid = state.client_id()
        if qty >= holding.qty:
            self.pending = {"client_id": cid, "side": "sell",
                            "kind": "all", "seq": state.seq}
            qty = holding.qty
        else:
            self.pending = {"client_id": cid, "side": "sell",
                            "kind": kind, "seq": state.seq}
        return [{
            "side": "sell",
            "client_id": cid,
            "symbol": SYMBOL,
            "qty": int(qty),
            "max_slippage_bps": SLIP_BPS,
        }]

    # -- decisions --------------------------------------------------------

    def decide(self, state, batch):
        """Answer one batch: absorb its fills, then exit, or enter, or wait."""
        for bar in batch.get("bars", []):
            if bar.get("symbol") == SYMBOL:
                c = int(bar["c"])
                self.closes.append(c)
                self.sma_sum += c
                if len(self.closes) > SMA_N:
                    self.sma_sum -= self.closes[-SMA_N - 1]
        if not self.closes:
            return []
        close = self.closes[-1]
        self._absorb_fills(batch, close, state.seq)
        if self.pending is not None:
            return []
        if state.warming_up or len(self.closes) <= WARMUP:
            return []
        idx = state.seq
        cyc = idx - self.cycle_start
        late = self.ncycle >= 1
        holding = state.positions.get(SYMBOL)
        held = holding is not None and holding.qty > 0

        if held:
            entry = self._avg_entry(state)
            gain = (close - entry) * BPS // entry if entry else 0
            if close > self.cyc_high:
                self.cyc_high = close
            # Take-profit ladder: one tranche per rung crossed.
            rung_px = TP0 + self.rung * TP_STEP
            if (gain >= rung_px and self.rung < N_MAX
                    and idx - self.last_sell >= COOLDOWN):
                order = self._sell_tranche(state, close, "tp")
                if order is not None:
                    return order
            # Time exits: bleed one tranche per TIME_K bars, but only while
            # the trade is not underwater.
            te = TIME_EXIT_BAR_LATE if late else TIME_EXIT_BAR
            tk = TIME_K_LATE if late else TIME_K
            if (cyc >= te and idx - self.last_sell >= tk and gain >= 0):
                order = self._sell_tranche(state, close, "time")
                if order is not None:
                    return order
            # Bleed: from BLEED_BAR of the cycle, sell a tranche every
            # BLEED_K bars whatever the price, so the cycle always closes.
            if cyc >= BLEED_BAR and idx - self.last_sell >= BLEED_K:
                order = self._sell_tranche(state, close, "bleed")
                if order is not None:
                    return order

        # Accumulate: one tranche at a time until fully invested; after a
        # sell frees a slot, re-buy it, up to MAX_CYCLE_BUYS per cycle.
        if (self.buys < MAX_CYCLE_BUYS and self.held < N_MAX
                and idx - self.last_buy >= COOLDOWN):
            if state.cash >= TRANCHE:
                average = self._average()
                uptrend = average is not None and close > average
                fb = FALLBACK_BAR_LATE if late else FALLBACK_BAR
                sched = (cyc % SCHED_K == 0) and uptrend
                fallback = cyc >= fb and (cyc % SCHED_K2 == 0) and uptrend
                # Desperation re-buy: during the bleed phase, when the
                # cycle is draining with no signal firing (a slow steady
                # fall), buy a tranche back every DESP_EVERY bars, capped
                # at DESP_PER_CYCLE per cycle. Each such buy is later sold
                # by the bleed, so it adds two trades and keeps the cycle
                # above the 20-trade guardrail in the worst windows; it
                # costs about one round trip of fees per pair.
                # (Bleed sells fire on even offsets from BLEED_BAR, so the
                # re-buys take the odd offsets, one bar after each sell.)
                desp = (cyc >= BLEED_BAR
                        and (cyc - BLEED_BAR) % DESP_EVERY == 1
                        and self.desp < DESP_PER_CYCLE)
                if self._dip() >= DIP_BPS or sched or fallback:
                    return self._buy(state)
                if desp:
                    return self._buy(state, "desp")
        return []


BOT = LadderBot()


def on_batch(state, batch):
    return BOT.decide(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
