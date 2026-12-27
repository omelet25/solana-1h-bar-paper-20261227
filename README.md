# Concentrated Washout Rider — Solana 1H Bar Paper Sprint

[![make.fun competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/omelet25/solana-1h-bar-paper-20261227/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/omelet25/solana-1h-bar-paper-20261227/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c)

A deterministic, long-only paper-trading bot for the
[make.fun](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c)
Solana 1H Bar Paper Sprint (72 hours of 1h bars, seven symbols, orders
fill at the next bar's open).

## Strategy

- **Concentrated washout (main trade).** When a symbol has fallen at
  least 4% over 8 hours, is not still crashing on the latest bar, and
  has not collapsed over 24 hours, buy the single deepest dip at 24% of
  equity. Take profit at +4.5%, stop at -7%, exit after 12 hours at the
  latest, then cool down 12 hours. Only one washout runs at a time:
  simultaneous dips are correlated crash exposure, not diversification.
- **Participation sleeve.** At bar 12, buy the two strongest symbols by
  6h return with 15% of equity in total, scaled to a quarter of that
  when market breadth is weak. Every 4 hours, prune names whose
  momentum has turned non-positive or that fell out of the top two
  (no refill), so the basket shrinks by itself in weak markets. A
  basket stop (-4%) and trailing stop (5%) bound the loss; the sleeve
  pyramids only while breadth is strong and the basket is in profit.
- **Probe.** A 1%-per-name round trip in the four strongest symbols
  late in the window keeps the trade count safely above the minimum.
- **Order budget.** New buys stop once 20 orders in total (buys plus
  sells) have been placed; exits for held positions are always allowed,
  so the budget can never strand a position.

Everything is causal: decisions use only bars already received
(warmup bars, when sent, build history), there is no clock, randomness,
network, or file access, and two runs on the same input produce
byte-identical orders.

## Run

```sh
python3 main.py
```

The bot speaks the bars-replay protocol on stdin/stdout: it reads
`hello`, `batch`, and `done` JSON lines and replies to every batch
with its `orders`.
