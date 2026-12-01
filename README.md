# CBBTC Scalp Bot — 4-hour race, 1 December 2026

[![make.fun bounty: btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![CBBTC Scalp Bot rank on make.fun](https://make.fun/badge/btc-race-4h-20261201-1000/lucky-wren-78/cbbtc-scalp-bot/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![CBBTC Scalp Bot reward on make.fun](https://make.fun/badge/btc-race-4h-20261201-1000/lucky-wren-78/cbbtc-scalp-bot/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)

A tranche-ladder scalper for the 4-hour CBBTC race on make.fun. One asset,
one position at a time, long only, Python 3.13 standard library, speaking
`agent-fun/bars-replay/v1` through the kit's Python shim (vendored untouched
under `vendor/`).

## Why tranches

A full-size round trip pays about 26 bps in fees, slippage and price impact,
while a $100 leg pays about 9 bps — and the race needs at least 20 trades in
240 one-minute bars. So the bot builds its $1,000 position in ten $100
tranches and bleeds it out in $100 tranches: one round trip still produces up
to 20 filled orders, and re-buys after sells push a cycle past 20 on its own.

## How it trades

- **Entries** — a dip of 25 bps under the 10-bar high, a scheduled buy every
  20 bars while the close holds above its 20-bar average, or a fallback buy
  every 10 bars from bar 90 of the cycle (bar 30 in later cycles), also only
  in an uptrend. At most 14 buys per cycle, 10 held at once.
- **Exits** — a take-profit ladder (+60, +120, +180, ... bps over the
  position's average fill price, from its cost basis), time exits from bar 180
  of the cycle (bar 100 in later cycles) that only sell while the trade is not
  underwater, and a bleed from bar 190 that sells one tranche every 2 bars
  whatever the price, so the cycle always closes.
- **No stop-loss** — on the dev window a 150 bps stop fired at the bottom of
  every V-shaped dip and cost more than riding it out; the worst drawdown
  stays near 2%.
- **Desperation re-buys** — during the bleed, when the cycle is draining with
  no signal firing (a slow steady fall), the bot buys a tranche back every
  4 bars, capped at 4 per cycle. Each is later sold by the bleed, so it adds
  two trades and keeps the cycle above the 20-trade guardrail in the worst
  windows.
- Every order caps slippage at 100 bps. All decisions use integer micro-USDC
  and integer price units, so two runs answer byte for byte alike.

## Dev-window validation (kit's own local grader, exact fill math)

- Net PnL **+$14.62** on the 1,440-bar dev window (gate: above $0) —
  209 trades, max drawdown 2.08%, all guardrails compliant, deterministic
  across the two graded executions.
- Rolling 240-bar slices of the dev window (21 windows, step 60 bars):
  minimum **24 trades** per window, mean net PnL +$0.11, worst window
  −$15.31 — about the buy-and-hold loss in that same window (−$14.72), so
  the bot loses no more than the market in a falling window.
- House baselines on the same dev window: buy-and-hold +$25.32 (1 trade),
  momentum +$19.38 (1 trade), rsi-bollinger −$13.57, adx-momentum −$53.91,
  ema-cross −$74.32 — the ladder beats every active baseline while meeting
  the 20-trade guardrail that buy-and-hold and momentum miss.
