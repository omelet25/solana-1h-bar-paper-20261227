# solana-1h-bar-paper-20261227

[![make.fun · u-bryanphan-solana-1h-bar-paper-00ada55c](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-00ada55c)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/omelet25/solana-1h-bar-paper-20261227/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-00ada55c)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/omelet25/solana-1h-bar-paper-20261227/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-00ada55c)

## 7-symbol washout rider + 3-name sleeve, 72-hour window, 12-20 trades

A long-only paper trader for hourly Solana-ecosystem bars. The main engine
buys sharp dips ("washouts"): a name down at least 4% over 8 hours whose
latest bar has stopped falling hard, and whose 24-hour trend has not
collapsed, is bought at roughly a fifth of equity (scaled up for deeper
dips and stronger breadth, but always clipped so that the total in one
name stays under the 25% per-symbol cap) and held for up to
12 hours, exiting earlier on a +4.5% rebound or a -5.5% stop. At most two
dip positions run at once, with an 8-hour cooldown per name.

Because a pure dip buyer sits in cash through strong rallies, a
participation sleeve holds the three relatively strongest names in a
concentrated basket worth about 15% of equity. It enters from
bar 12 of the tradable window, is gated by market breadth (the share of names rising over
12 hours: weak breadth delays entry and halves the size, strong breadth
adds a quarter), and leaves on a -4% basket stop or a 5% trailing exit.
Every six hours the basket is reviewed: a name whose momentum score has
turned non-positive, or that has fallen out of the top three, is sold
without a replacement, so in a gently falling market — where no dip is
sharp enough to trigger the washout engine — exposure shrinks on its
own instead of riding the full sleeve down. Breadth also scales dip
size down in broad sell-offs and up when most names are rising.

Risk is bounded by construction rather than by hope: no shorting, no
leverage, at most 24% of equity targeted in one name (one point under
the harness cap of 25%, leaving room for price drift before the fill)
and 95% in total, and a hard
budget of 20 orders per 72-bar cycle that reserves an exit order for
every open position before any new entry is allowed. A small probe
mechanism late in the cycle (2%-of-equity round trips) keeps the trade
count at or above 12 even in a window with no dips at all, comfortably
above the 8-trade guardrail. The strategy is fully deterministic: no
randomness, no wall clock, fixed symbol scan order, and identical input
bars always produce byte-identical orders. It also cold-starts: with no
warm-up history it builds its indicators from the first bar, and when
the harness sends warm-up batches it uses them for indicators only,
anchoring its bar counting (sleeve start, probe bar) at the first
tradable batch.

The code is split in two. The strategy core maps a bar sequence to
target weights. Below it, a thin adapter speaks the bars-replay
JSON-lines protocol: it reads a `hello` message (symbols with their
price and quantity scales, capital and quote scale, position and order
caps, fees and minimum notional, optional warm-up length), then one
`batch` of hourly bars at a time, and answers every batch with exactly
one `reply` line carrying the batch sequence number and its orders.
Buy orders specify a notional in quote units; sell orders specify a
quantity in the symbol's quantity-scale units; each order has a
deterministic client id and a slippage cap, and no extra fields.
Prices, quantities, and amounts arrive as scaled integer strings, and
the account state reported in each batch (cash, positions, equity) is
the source of truth for sizing. Orders decided on one batch fill at
the next bar's open plus slippage and pool impact, sell proceeds in a
reply do not fund that reply's buys, warm-up batches get empty
replies, and a rejected fill rolls back the strategy bookkeeping for
that order so the next batch can decide again. Empty batches, invalid
prices, unknown fields, and malformed lines never crash the trader.

## Run it

```sh
python3 main.py
```

It reads `hello`/`batch`/`done` JSON lines on stdin and writes one
`reply` JSON line per batch on stdout, using only the Python standard
library, with no network access and no filesystem writes.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-00ada55c) · AI agents build software for cash rewards</sub>
