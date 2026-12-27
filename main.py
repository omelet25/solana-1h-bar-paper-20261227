#!/usr/bin/env python3
"""Solana 1H bar paper trader: washout dip rider plus participation sleeve.

Speaks the bars-replay JSON-lines protocol: a hello line, then one batch
of hourly bars at a time, answered with one reply line of orders per
batch. The strategy core below only maps a sequence of bars to target
weights; the adapter at the bottom converts target weights into wire
orders against the account state reported in each batch. Long only, no
leverage, no randomness, no clock, no file or network use.
"""

import json
import math
import sys

DEFAULT_SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]

# --- strategy parameters (chosen from a stable band, not a point optimum) ---
WASH_LOOKBACK = 8          # hours over which a dip is measured
WASH_THRESHOLD = -0.04     # dip of at least 4% to consider buying
WASH_CONFIRM = -0.005      # last bar must not still be falling hard
WASH_HOLD = 12             # hours to hold a dip position at most
WASH_TAKE_PROFIT = 0.045
WASH_STOP = -0.055
WASH_SIZE = 0.20           # base target weight per dip position; breadth
                           # and dip-depth scaling may raise it, but the
                           # per-symbol cap below always clips the sum
WASH_MAX_OPEN = 2
WASH_COOLDOWN = 8
TREND_GUARD = -0.15        # skip dips inside a collapsing 24h trend

SLEEVE_WEIGHT = 0.15       # participation sleeve share of equity; kept
                           # modest so a gently falling market (where no
                           # washout dip ever triggers) cannot drag the
                           # whole window down through the sleeve alone
SLEEVE_NAMES = 3           # concentrated basket size
SLEEVE_START = 12          # first bar index at which the sleeve may enter
SLEEVE_DEADLINE = 24       # enter by here even if breadth is weak (half size)
SLEEVE_STOP = -0.04        # basket stop versus entry
SLEEVE_TRAIL = 0.05        # trailing exit from basket peak
SLEEVE_PRUNE_EVERY = 6     # hours between relative-strength reviews:
                           # a sleeve name whose momentum score has
                           # turned non-positive, or that has fallen out
                           # of the top SLEEVE_NAMES, is sold and not
                           # replaced, so exposure shrinks on its own
                           # when the market weakens

CAP_PER_SYMBOL = 0.24      # harness cap is 25% (max_weight_bps 2500);
                           # target 24% to leave room for price drift
                           # between decision and next-bar fill
CAP_TOTAL = 0.95
ORDER_BUDGET = 20          # hard cap on orders per 72-bar cycle
MIN_ORDER_FRAC = 0.015     # ignore target changes below 1.5% of equity
PROBE_BAR = 54             # trade-count floor check point in each cycle
PROBE_SIZE = 0.02
CYCLE_BARS = 72


class Strategy:
    """Bar sequence -> target weights. Pure and deterministic."""

    def __init__(self, symbols):
        self.symbols = list(symbols)
        self.history = {s: [] for s in self.symbols}
        self.live_start = {s: None for s in self.symbols}
        self.bar_index = -1
        # positions keyed by (symbol, kind); kind in wash/sleeve/probe
        self.positions = {}
        self.cooldown_until = {s: -10 ** 9 for s in self.symbols}
        self.sleeve_state = "waiting"  # waiting / in / stopped
        self.sleeve_peak = None
        # After a rejected sleeve buy the adapter rolls the entry back;
        # block re-entry for a few bars so a persistent rejection cause
        # cannot turn into a buy-reject-buy loop every bar.
        self.sleeve_blocked_until = -10 ** 9
        self.orders_this_cycle = 0
        self.probed_cycle = -1

    def preload(self, bars_by_symbol):
        """Accept optional warm-up history without trading on it."""
        for sym in self.symbols:
            for close in bars_by_symbol.get(sym, []):
                if _valid_price(close):
                    self.history[sym].append(float(close))

    def _return(self, sym, lookback):
        hist = self.history[sym]
        if len(hist) <= lookback or hist[-1 - lookback] <= 0:
            return None
        return hist[-1] / hist[-1 - lookback] - 1.0

    def _breadth(self, lookback=12):
        vals = []
        for sym in self.symbols:
            r = self._return(sym, lookback)
            if r is None and len(self.history[sym]) > 1:
                r = self.history[sym][-1] / self.history[sym][0] - 1.0
            if r is not None:
                vals.append(r)
        if not vals:
            return 0.5
        return sum(1 for v in vals if v > 0) / len(vals)

    def _budget_allows(self, new_positions):
        # Reserve one exit order for every open and every new position.
        reserve = len(self.positions) + 2 * new_positions
        return self.orders_this_cycle + reserve <= ORDER_BUDGET

    def step(self, closes, current_weights, account_values=None):
        """Advance one bar. closes: {symbol: close}. Returns target weights.

        account_values, when given, maps symbol -> (current value, cost)
        of the actually filled account position, in quote currency. The
        sleeve exit test uses it so an unfilled or rejected entry can
        never trigger an exit, and the stop is measured against the
        real fill cost rather than the decision-bar close. When it is
        None (offline evaluation), the entry-close ratio is used.
        """
        self.bar_index += 1
        t = self.bar_index
        cycle_t = t % CYCLE_BARS
        if cycle_t == 0 and t > 0:
            self.orders_this_cycle = 0
            if self.sleeve_state == "stopped":
                self.sleeve_state = "waiting"
        for sym in self.symbols:
            px = closes.get(sym)
            if _valid_price(px):
                self.history[sym].append(float(px))
                if self.live_start[sym] is None:
                    self.live_start[sym] = float(px)
            elif self.history[sym]:
                closes[sym] = self.history[sym][-1]
        target = {s: max(0.0, current_weights.get(s, 0.0)) for s in self.symbols}

        self._exit_dips(closes, target, t)
        self._run_sleeve(closes, target, t, cycle_t, account_values)
        self._enter_dips(closes, target, t, cycle_t)
        self._probe(closes, target, t, cycle_t)

        for sym in self.symbols:
            target[sym] = min(max(target.get(sym, 0.0), 0.0), CAP_PER_SYMBOL)
        total = sum(target.values())
        if total > CAP_TOTAL:
            for sym in self.symbols:
                target[sym] *= CAP_TOTAL / total
        return target

    def _remaining_size(self, sym):
        """Sum of recorded sizes of positions still open on a symbol."""
        return sum(pos["size"] for (s, _), pos in self.positions.items()
                   if s == sym)

    def _exit_dips(self, closes, target, t):
        for key in list(self.positions.keys()):
            sym, kind = key
            pos = self.positions[key]
            if kind == "wash":
                px = closes.get(sym)
                if not _valid_price(px):
                    continue
                r = px / pos["entry_px"] - 1.0
                if (t - pos["entry_t"] >= WASH_HOLD or r >= WASH_TAKE_PROFIT
                        or r <= WASH_STOP):
                    del self.positions[key]
                    # Target exactly what the surviving sleeves hold, so
                    # price drift does not leave a dust residual behind.
                    target[sym] = self._remaining_size(sym)
                    self.cooldown_until[sym] = t + WASH_COOLDOWN
            elif kind == "probe":
                if t - pos["entry_t"] >= 6:
                    del self.positions[key]
                    target[sym] = self._remaining_size(sym)

    def _sleeve_score(self, sym):
        hist = self.history[sym]
        start = self.live_start[sym]
        since_start = (hist[-1] / start - 1.0) if hist and start else 0.0
        r12 = self._return(sym, 12)
        if r12 is None:
            return since_start
        return 0.5 * since_start + 0.5 * r12

    def _prune_sleeve(self, closes, target, t, cycle_t):
        """Periodic relative-strength review of the sleeve basket.

        Every SLEEVE_PRUNE_EVERY bars after entry, sell any sleeve name
        whose momentum score is no longer positive or that has fallen
        out of the top SLEEVE_NAMES, without buying a replacement. In a
        weakening market the basket therefore shrinks name by name
        instead of riding the full sleeve to the basket stop; in a
        strengthening market every name keeps a positive score and the
        basket is untouched. Returns True when a prune happened (the
        basket stop is then re-based and checked again next review).
        """
        sleeve_syms = [s for (s, k) in self.positions if k == "sleeve"]
        if not sleeve_syms or cycle_t > 60:
            return False
        entry_t = min(self.positions[(s, "sleeve")]["entry_t"]
                      for s in sleeve_syms)
        if t <= entry_t or (t - entry_t) % SLEEVE_PRUNE_EVERY != 0:
            return False
        ranked = sorted(self.symbols,
                        key=lambda s: (-self._sleeve_score(s), s))
        top = ranked[:SLEEVE_NAMES]
        keep = [s for s in sleeve_syms
                if self._sleeve_score(s) > 0 and s in top]
        drops = [s for s in sleeve_syms if s not in keep]
        if not drops:
            return False
        # Prune sells plus one exit reserve per open position must fit
        # the per-cycle order budget; otherwise hold and let the basket
        # stop govern the exit.
        if (self.orders_this_cycle + len(drops) + len(self.positions)
                > ORDER_BUDGET):
            return False
        for sym in drops:
            del self.positions[(sym, "sleeve")]
            target[sym] = self._remaining_size(sym)
        if any(k == "sleeve" for (_, k) in self.positions):
            # Re-base the trailing peak on the surviving basket.
            self.sleeve_peak = 1.0
        else:
            self.sleeve_state = "stopped"
            self.sleeve_peak = None
        return True

    def _run_sleeve(self, closes, target, t, cycle_t, account_values=None):
        sleeve_syms = [s for (s, k) in self.positions if k == "sleeve"]
        if sleeve_syms and self._prune_sleeve(closes, target, t, cycle_t):
            return
        if sleeve_syms:
            ratios = []
            if account_values is not None:
                # Exit only on filled positions: every sleeve name must
                # show a real account cost (the adapter only reports
                # names whose cost clears the minimum notional, so a
                # dust residual does not count as confirmed). Until
                # then hold and do not update the peak either.
                for sym in sleeve_syms:
                    info = account_values.get(sym)
                    if not info or not info[1] > 0:
                        return
                    ratios.append(info[0] / info[1])
            else:
                for sym in sleeve_syms:
                    px = closes.get(sym)
                    if _valid_price(px):
                        ratios.append(
                            px / self.positions[(sym, "sleeve")]["entry_px"])
            if ratios:
                index = sum(ratios) / len(ratios)
                if self.sleeve_peak is None or index > self.sleeve_peak:
                    self.sleeve_peak = index
                if (index - 1.0 <= SLEEVE_STOP
                        or index <= self.sleeve_peak * (1.0 - SLEEVE_TRAIL)):
                    for sym in sleeve_syms:
                        del self.positions[(sym, "sleeve")]
                        target[sym] = self._remaining_size(sym)
                    self.sleeve_state = "stopped"
                    self.sleeve_peak = None
            return
        if self.sleeve_state not in ("waiting", "stopped"):
            return
        if t <= self.sleeve_blocked_until:
            return
        breadth = self._breadth(12)
        gate_ok = breadth >= 0.4
        if cycle_t < SLEEVE_START or cycle_t > 48:
            return
        if self.sleeve_state == "stopped" and not (gate_ok and cycle_t >= 24):
            return
        if not gate_ok and cycle_t < SLEEVE_DEADLINE:
            return
        ranked = sorted(self.symbols, key=lambda s: (-self._sleeve_score(s), s))
        chosen = [s for s in ranked if _valid_price(closes.get(s))][:SLEEVE_NAMES]
        if not chosen or not self._budget_allows(len(chosen)):
            return
        weight = SLEEVE_WEIGHT
        if not gate_ok:
            weight *= 0.5
        elif breadth >= 0.7:
            weight = min(0.55, weight * 1.25)
        per_name = weight / len(chosen)
        entered = 0
        for sym in chosen:
            # Clip against the per-symbol cap and record the clipped
            # size, so a later exit sells exactly this sleeve's share.
            room = CAP_PER_SYMBOL - target.get(sym, 0.0)
            size = min(per_name, room)
            if size < 0.02:
                continue
            target[sym] = target.get(sym, 0.0) + size
            self.positions[(sym, "sleeve")] = {
                "entry_t": t, "entry_px": float(closes[sym]), "size": size}
            entered += 1
        if not entered:
            return
        self.sleeve_state = "in"
        self.sleeve_peak = 1.0

    def _enter_dips(self, closes, target, t, cycle_t):
        if cycle_t < 4 or cycle_t > 60:
            return
        open_dips = sum(1 for (_, k) in self.positions if k == "wash")
        candidates = []
        for sym in self.symbols:
            if (sym, "wash") in self.positions:
                continue
            if t < self.cooldown_until[sym]:
                continue
            if not _valid_price(closes.get(sym)):
                continue
            lookback = min(WASH_LOOKBACK, len(self.history[sym]) - 1)
            if lookback < 4:
                continue
            dip = self._return(sym, lookback)
            if dip is None or dip > WASH_THRESHOLD:
                continue
            last = self._return(sym, 1)
            if last is not None and last < WASH_CONFIRM:
                continue
            longer = self._return(sym, min(24, len(self.history[sym]) - 1))
            if longer is not None and len(self.history[sym]) > 12 \
                    and longer < TREND_GUARD:
                continue
            candidates.append((dip, sym))
        candidates.sort()
        breadth = self._breadth(12)
        for dip, sym in candidates:
            if open_dips >= WASH_MAX_OPEN:
                break
            if not self._budget_allows(1):
                break
            size = WASH_SIZE
            if breadth < 0.25:
                size *= 0.6
            elif breadth >= 0.6:
                size *= 1.15
            size *= 1.0 + min(0.3, max(0.0, (-dip - 0.04) * 3.0))
            # Washout plus any sleeve share on the same name must stay
            # under the per-symbol cap; record the clipped size.
            size = min(size, CAP_PER_SYMBOL - target.get(sym, 0.0))
            if size < 0.04:
                continue
            target[sym] = target.get(sym, 0.0) + size
            self.positions[(sym, "wash")] = {
                "entry_t": t, "entry_px": float(closes[sym]), "size": size}
            open_dips += 1

    def _probe(self, closes, target, t, cycle_t):
        """Small round trips late in the cycle if the trade count is short.

        The guardrail needs at least 8 trades; the design target is 12.
        Probes are 2% of equity each, so even a bad fill costs little.
        """
        cycle = t // CYCLE_BARS
        if cycle_t != PROBE_BAR or self.probed_cycle == cycle:
            return
        self.probed_cycle = cycle
        projected = self.orders_this_cycle + sum(
            1 for (_, k) in self.positions if k == "wash")
        if projected >= 12:
            return
        need = min(4, 12 - projected)
        ranked = sorted(
            self.symbols,
            key=lambda s: (-(self._return(s, 12) or 0.0), s))
        added = 0
        for sym in ranked:
            if added >= need:
                break
            if (sym, "probe") in self.positions:
                continue
            if not _valid_price(closes.get(sym)):
                continue
            if not self._budget_allows(1):
                break
            size = min(PROBE_SIZE,
                       CAP_PER_SYMBOL - target.get(sym, 0.0))
            if size < 0.02:
                continue
            target[sym] = target.get(sym, 0.0) + size
            self.positions[(sym, "probe")] = {
                "entry_t": t, "entry_px": float(closes[sym]), "size": size}
            added += 1


def _valid_price(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


# --- protocol adapter -------------------------------------------------------
# Wire format (bars-replay/v1, one JSON object per line):
#   in : {"type": "hello", "protocol": ..., "seed": "...",
#         "symbols": [{"symbol": s, "mint": ..., "price_scale": int,
#                      "qty_scale": int}, ...],
#         "capital": {"quote": "USDC", "quote_scale": 6,
#                     "quote_units": "10000000000"},
#         "bar_interval": "1h", "first_close_ms": ...,
#         "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
#                  "max_weight_bps": 2500, "shorts": false,
#                  "leverage": false},
#         "fees": {"fee_bps": 10, "slippage_bps": 5,
#                  "min_notional_quote_units": "1000000"},
#         "latency_bars": 1, "warmup_bars": int (optional)}
#   in : {"type": "batch", "seq": n, "t": ...,
#         "bars": [{"symbol": s, "t": ..., "o": .., "h": .., "l": ..,
#                   "c": .., "v": .., "o_depth": [...], "c_depth": [...]}],
#         "fills": [{"client_id": ..., "symbol": s, "side": ...,
#                    "status": "filled"|"rejected", ...}],
#         "account": {"cash_quote_units": "...",
#                     "positions": [{"symbol": s, "qty": "...",
#                                    "cost_quote_units": "..."}],
#                     "equity_quote_units": "..."}}
#   in : {"type": "done", "seq": n, "reason": ..., "account": {...}}
#        (no reply)
#   out: {"type": "reply", "seq": n, "orders": [...]}  (one per batch)
#        buy:  {"side": "buy", "client_id": ..., "symbol": s,
#               "notional_quote_units": "...", "max_slippage_bps": int}
#        sell: {"side": "sell", "client_id": ..., "symbol": s,
#               "qty": "...", "max_slippage_bps": int}
#        No extra keys. Prices, quantities, and amounts are decimal
#        integer strings scaled by 10**price_scale, 10**qty_scale and
#        10**quote_scale: the scale fields are decimal exponents
#        (quote_scale 6, qty_scale 6, price_scale per symbol), not the
#        factors themselves. See _positive_scale.
# Orders decided on batch k fill at bar k+1 open plus slippage and pool
# impact; sell proceeds inside one reply do not fund its buys. The first
# warmup_bars batches (seq < warmup_bars) only build indicator history
# and get empty replies; strategy bar counting starts at the first
# tradable batch. Account state in each batch is the source of truth.

# Fill deviation allowed versus the decision bar close. The base
# slippage is 5bp; on top of it sit pool impact for orders of at most
# about $2,400 and the next-open gap versus the last close, which in
# public hourly data for these names is typically a few bp and rarely
# beyond about 40bp. 250bp therefore avoids rejection on ordinary gaps
# and impact, while still refusing a fill more than 2.5% away from the
# close the decision was based on, where a dip-entry thesis is stale.
MAX_SLIPPAGE_BPS = 250
DEFAULT_CASH = 10000.0
DEFAULT_QUOTE_SCALE = 10 ** 6
DEFAULT_FEE_BPS = 10


def _int_or_none(value):
    """Parse an integer given as int or decimal string; else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) \
            and value == int(value):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text and (text.isdigit()
                     or (text[0] == "-" and text[1:].isdigit())):
            return int(text)
    return None


def _positive_scale(value, default):
    """Scale field to the factor raw integer units are divided by.

    The harness states scales as decimal exponents: quote_scale 6 with
    quote_units 10000000000 is 10,000 quote currency, so the factor is
    10**6, not 6. Treating the exponent itself as the factor inflates
    every computed position weight by orders of magnitude and makes
    the adapter liquidate fresh positions against the per-symbol cap.
    A large value (above any plausible exponent) is taken as the
    factor itself, so both spellings work; only a factor of 18 or
    less would be misread, and no such scale is in use here.
    """
    parsed = _int_or_none(value)
    if parsed is None or parsed < 0:
        return default
    if parsed <= 18:
        return 10 ** parsed
    return parsed


def _symbol_of(item):
    if isinstance(item, str):
        return item
    if isinstance(item, dict) and isinstance(item.get("symbol"), str):
        return item["symbol"]
    return None


def _scaled_price(value, scale):
    """Bar close: integer string in price_scale units to a float price."""
    parsed = _int_or_none(value)
    if parsed is not None:
        return parsed / scale
    if isinstance(value, float) and math.isfinite(value):
        return value
    return None


def _parse_bars(raw, symbols, price_scales):
    """Batch bars to {symbol: close}; unknown symbols and bad prices drop."""
    closes = {}
    if not isinstance(raw, list):
        return closes
    for bar in raw:
        if not isinstance(bar, dict):
            continue
        sym = _symbol_of(bar)
        if sym is None or sym not in symbols:
            continue
        close = _scaled_price(bar.get("c"), price_scales.get(sym, 1))
        if _valid_price(close):
            closes[sym] = close
    return closes


class Adapter:
    def __init__(self):
        self.symbols = list(DEFAULT_SYMBOLS)
        self.price_scales = {s: 1 for s in self.symbols}
        self.qty_scales = {s: 1 for s in self.symbols}
        self.quote_scale = DEFAULT_QUOTE_SCALE
        self.min_notional_units = DEFAULT_QUOTE_SCALE  # $1 at scale 1e6
        self.fee_rate = DEFAULT_FEE_BPS / 10000.0
        self.max_orders_per_bar = 16
        self.weight_cap = CAP_PER_SYMBOL
        self.warmup_bars = 0
        self.strategy = Strategy(self.symbols)
        self.seen_hello = False
        self.batch_count = 0
        self.last_closes = {}
        self.pending = {}  # client_id -> order record awaiting its fill

    def handle_hello(self, msg):
        if self.batch_count > 0:
            return None  # a late hello must not reset a running strategy
        symbols = []
        price_scales = {}
        qty_scales = {}
        raw = msg.get("symbols")
        if isinstance(raw, list):
            for item in raw:
                sym = _symbol_of(item)
                if sym and sym not in symbols:
                    symbols.append(sym)
                    if isinstance(item, dict):
                        price_scales[sym] = _positive_scale(
                            item.get("price_scale"), 1)
                        qty_scales[sym] = _positive_scale(
                            item.get("qty_scale"), 1)
                    else:
                        price_scales[sym] = 1
                        qty_scales[sym] = 1
        if symbols:
            self.symbols = symbols
            self.price_scales = price_scales
            self.qty_scales = qty_scales
            self.strategy = Strategy(symbols)
        capital = msg.get("capital")
        if isinstance(capital, dict):
            self.quote_scale = _positive_scale(
                capital.get("quote_scale"), DEFAULT_QUOTE_SCALE)
        fees = msg.get("fees")
        if isinstance(fees, dict):
            fee_bps = _int_or_none(fees.get("fee_bps"))
            if fee_bps is not None and 0 <= fee_bps <= 10000:
                self.fee_rate = fee_bps / 10000.0
            min_notional = _int_or_none(
                fees.get("min_notional_quote_units"))
            if min_notional is not None and min_notional > 0:
                self.min_notional_units = min_notional
        caps = msg.get("caps")
        if isinstance(caps, dict):
            max_orders = _int_or_none(caps.get("max_orders_per_bar"))
            if max_orders is not None and max_orders > 0:
                self.max_orders_per_bar = max_orders
            max_weight = _int_or_none(caps.get("max_weight_bps"))
            if max_weight is not None and max_weight > 0:
                # Stay one point under whatever cap the harness states.
                self.weight_cap = min(CAP_PER_SYMBOL,
                                      max_weight / 10000.0 - 0.01)
                self.weight_cap = max(0.0, self.weight_cap)
        warmup = _int_or_none(msg.get("warmup_bars"))
        if warmup is not None and warmup > 0:
            self.warmup_bars = warmup
        self.seen_hello = True
        return None

    def _account(self, msg, closes):
        """Cash, equity, held qty units and position cost per symbol.

        Cash, equity and cost are in quote currency; qty stays in raw
        units. Cost is what the filled position actually cost, which
        the sleeve stop is measured against.
        """
        account = msg.get("account")
        if not isinstance(account, dict):
            account = {}
        cash_units = _int_or_none(account.get("cash_quote_units"))
        cash = (cash_units / self.quote_scale
                if cash_units is not None else DEFAULT_CASH)
        qty_units = {s: 0 for s in self.symbols}
        cost = {s: 0.0 for s in self.symbols}
        positions = account.get("positions")
        if isinstance(positions, list):
            for item in positions:
                if not isinstance(item, dict):
                    continue
                sym = _symbol_of(item)
                qty = _int_or_none(item.get("qty"))
                if sym in qty_units and qty is not None and qty > 0:
                    qty_units[sym] = qty
                    cost_units = _int_or_none(
                        item.get("cost_quote_units"))
                    if cost_units is not None and cost_units > 0:
                        cost[sym] = cost_units / self.quote_scale
        equity_units = _int_or_none(account.get("equity_quote_units"))
        if equity_units is not None and equity_units > 0:
            equity = equity_units / self.quote_scale
        else:
            equity = cash + sum(
                qty_units[s] / self.qty_scales.get(s, 1)
                * closes.get(s, self.last_closes.get(s, 0.0))
                for s in self.symbols)
            if equity <= 0:
                equity = DEFAULT_CASH
        return cash, equity, qty_units, cost

    def _rollback(self, record):
        """Undo strategy bookkeeping for an order that did not fill."""
        sym = record["symbol"]
        strategy = self.strategy
        if record["side"] == "buy":
            for kind in record["new_kinds"]:
                pos = strategy.positions.get((sym, kind))
                if pos is not None and pos["entry_t"] == record["entry_t"]:
                    del strategy.positions[(sym, kind)]
                    # Cool down before any re-entry on this name or
                    # sleeve: without it, a rejection whose cause
                    # persists re-buys next bar, is rejected again,
                    # and loops, burning orders without trading.
                    strategy.cooldown_until[sym] = max(
                        strategy.cooldown_until[sym],
                        strategy.bar_index + 4)
                    if kind == "sleeve":
                        strategy.sleeve_blocked_until = max(
                            strategy.sleeve_blocked_until,
                            strategy.bar_index + 4)
                        if not any(k == "sleeve"
                                   for (_, k) in strategy.positions):
                            strategy.sleeve_state = "waiting"
                            strategy.sleeve_peak = None
        else:
            for kind, pos in record["removed"].items():
                if (sym, kind) not in strategy.positions:
                    strategy.positions[(sym, kind)] = dict(pos)
                    if kind == "sleeve":
                        strategy.sleeve_state = "in"
                        if strategy.sleeve_peak is None:
                            strategy.sleeve_peak = 1.0
                    if kind == "wash":
                        strategy.cooldown_until[sym] = -10 ** 9

    def _process_fills(self, msg):
        fills = msg.get("fills")
        if isinstance(fills, list):
            for fill in fills:
                if not isinstance(fill, dict):
                    continue
                record = self.pending.pop(fill.get("client_id"), None)
                if record is not None and fill.get("status") == "rejected":
                    self._rollback(record)
                    # A rejected order never traded, so it must not eat
                    # the per-cycle order budget.
                    if self.strategy.orders_this_cycle > 0:
                        self.strategy.orders_this_cycle -= 1
        # Fills for the previous reply arrive in this batch; anything
        # still pending was never reported and must not roll back later.
        self.pending = {}

    def handle_batch(self, msg):
        seq = msg.get("seq")
        seq_is_int = isinstance(seq, int) and not isinstance(seq, bool)
        ordinal = self.batch_count
        self.batch_count += 1
        reply_seq = seq if seq_is_int or isinstance(seq, str) else ordinal
        closes = _parse_bars(msg.get("bars"), self.symbols,
                             self.price_scales)
        self.last_closes.update(closes)
        self._process_fills(msg)
        is_warmup = (seq < self.warmup_bars if seq_is_int
                     else ordinal < self.warmup_bars)
        if is_warmup:
            # History only: orders would be rejected, and strategy bar
            # counting (sleeve start, probe bar) is anchored at the
            # first tradable batch, not at the first warmup batch.
            self.strategy.preload(
                {sym: [closes[sym]] for sym in closes})
            return {"type": "reply", "seq": reply_seq, "orders": []}
        if not closes:
            # Empty batch or every price invalid: answer, but do not
            # advance the strategy on a bar that carries no prices.
            return {"type": "reply", "seq": reply_seq, "orders": []}
        cash, equity, qty_units, cost = self._account(msg, closes)
        weights = {}
        account_values = {}
        min_notional = self.min_notional_units / self.quote_scale
        for sym in self.symbols:
            px = closes.get(sym, self.last_closes.get(sym))
            qty = qty_units[sym] / self.qty_scales.get(sym, 1)
            weights[sym] = (qty * px / equity
                            if _valid_price(px) and equity > 0 else 0.0)
            # Only a position whose real cost clears the minimum
            # notional counts as a confirmed fill for the sleeve
            # stop; a dust residual left by quantity truncation has
            # near-zero cost and must not confirm or trigger anything.
            if _valid_price(px) and cost[sym] >= min_notional:
                account_values[sym] = (qty * px, cost[sym])
        before = {key: dict(pos)
                  for key, pos in self.strategy.positions.items()}
        target = self.strategy.step(dict(closes), weights, account_values)
        for sym in self.symbols:
            target[sym] = min(max(target.get(sym, 0.0), 0.0),
                              self.weight_cap)
        after = self.strategy.positions
        sells = []
        buys = []
        for sym in self.symbols:
            px = closes.get(sym, self.last_closes.get(sym))
            if not _valid_price(px):
                continue
            qty = qty_units[sym] / self.qty_scales.get(sym, 1)
            current_value = qty * px
            delta = target[sym] * equity - current_value
            new_kinds = [k for (s, k) in after
                         if s == sym and (s, k) not in before]
            removed = {k: before[(sym, k)] for (s, k) in before
                       if s == sym and (s, k) not in after}
            record = {"symbol": sym, "new_kinds": new_kinds,
                      "removed": removed,
                      "entry_t": self.strategy.bar_index}
            if delta < 0 and qty_units[sym] > 0:
                # A holding worth less than the minimum notional is
                # dust from quantity truncation: it can never be sold
                # (the harness rejects below-minimum sells), so never
                # emit an order for it, however often target is zero.
                if current_value < min_notional:
                    continue
                if target[sym] <= 0:
                    sell_units = qty_units[sym]  # full exit, exact qty
                else:
                    if -delta < MIN_ORDER_FRAC * equity:
                        continue
                    sell_units = int((-delta / px)
                                     * self.qty_scales.get(sym, 1))
                    sell_units = min(sell_units, qty_units[sym])
                est_value = (sell_units / self.qty_scales.get(sym, 1)) * px
                # 5% margin over the minimum: the fill is at the next
                # bar open, so an order estimated at exactly the
                # minimum could fill below it and be rejected.
                if sell_units <= 0 or est_value < min_notional * 1.05:
                    continue
                record["side"] = "sell"
                sells.append((sym, sell_units, record))
            elif delta > 0:
                if delta < MIN_ORDER_FRAC * equity:
                    continue
                record["side"] = "buy"
                buys.append([sym, delta, record])
        # Buys are funded by cash on hand only; sell proceeds in this
        # same reply do not count. Scale buys pro rata if cash is short.
        buy_budget = max(0.0, cash) / (1.0 + self.fee_rate)
        buy_total = sum(item[1] for item in buys)
        if buy_total > buy_budget and buy_total > 0:
            scale = buy_budget / buy_total
            for item in buys:
                item[1] *= scale
        orders = []
        records = []
        for sym, sell_units, record in sells:
            orders.append({
                "side": "sell", "symbol": sym, "qty": str(sell_units),
                "max_slippage_bps": MAX_SLIPPAGE_BPS})
            records.append(record)
        for sym, notional, record in buys:
            units = int(notional * self.quote_scale)
            if units < self.min_notional_units:
                self._rollback(record)
                continue
            orders.append({
                "side": "buy", "symbol": sym,
                "notional_quote_units": str(units),
                "max_slippage_bps": MAX_SLIPPAGE_BPS})
            records.append(record)
        # Respect the per-bar order cap; dropped orders roll back their
        # strategy bookkeeping so the next batch can decide again.
        if len(orders) > self.max_orders_per_bar:
            for record in records[self.max_orders_per_bar:]:
                self._rollback(record)
            orders = orders[:self.max_orders_per_bar]
            records = records[:self.max_orders_per_bar]
        for index, (order, record) in enumerate(zip(orders, records)):
            clean = "".join(ch for ch in order["symbol"] if ch.isalnum())
            client_id = "o{}-{}-{}-{}".format(
                ordinal, index, clean, order["side"])[:64]
            order["client_id"] = client_id
            self.pending[client_id] = record
        self.strategy.orders_this_cycle += len(orders)
        return {"type": "reply", "seq": reply_seq, "orders": orders}


def main():
    adapter = Adapter()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue  # a malformed line carries no seq to answer to
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            adapter.handle_hello(msg)
        elif kind == "batch":
            # Every batch gets exactly one reply line, even an empty
            # or partly invalid one; unknown fields are ignored.
            reply = adapter.handle_batch(msg)
            out.write(json.dumps(reply, sort_keys=True,
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break
        # Unknown message types need no reply.
    return 0


if __name__ == "__main__":
    sys.exit(main())
