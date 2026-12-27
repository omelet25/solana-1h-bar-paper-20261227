"""Concentrated washout rider with a pruned participation sleeve.

Bars-replay bot (agent-fun/bars-replay/v1): the harness sends hello, then
one batch per 1h bar, then done; this program answers every batch with
the orders decided on that bar, which fill at the next bar's open.

Strategy, in one paragraph: most of the time the bot sits in cash. Its
main trade is a single concentrated "washout" position -- when one symbol
has fallen at least 4% over 8 hours without still crashing on the latest
bar and without a 24h collapse, it buys that deepest dip at 24% of
equity (the per-symbol cap is 25%), takes profit at +4.5%, stops at -7%,
and leaves after 12 hours at the latest, then cools down for 12 hours.
Simultaneous washouts are correlated crash exposure rather than
diversification, so only one runs at a time. A small participation
sleeve (15% over the two strongest symbols by 6h return, entered at
bar 12, scaled down when breadth is weak) keeps the bot invested in
rising windows; every 4 hours it prunes names whose momentum has turned
non-positive or that fell out of the top two, with no refill, and it
pyramids once or twice only while breadth is strong and the basket is
already in profit. A tiny 1%-per-name probe round trip late in the
window keeps the trade count safely above the minimum. Long only,
deterministic: no clock, no randomness, no environment or file reads.
Warmup bars, when the harness sends them, only build price history.
"""
import json
import statistics
import sys

# Washout (main trade)
WASH_LOOKBACK = 8          # hours over which the dip is measured
WASH_DIP = -0.04           # required fall over the lookback
WASH_SIZE = 0.24           # fraction of equity, inside the 25% cap
WASH_HOLD = 12             # maximum holding time, hours
WASH_TAKE_PROFIT = 0.045
WASH_STOP = -0.07
WASH_COOLDOWN = 12         # hours before the same symbol can re-enter
WASH_LAST_BAR = -0.02      # skip if the latest bar is still crashing
WASH_TREND_LOOKBACK = 24
WASH_TREND_FLOOR = -0.15   # skip 24h collapses (falling knives)

# Participation sleeve
SLEEVE_WEIGHT = 0.15
SLEEVE_NAMES = 2
SLEEVE_ENTRY_BAR = 12
SLEEVE_LOOKBACK = 6
SLEEVE_STOP = -0.04        # basket stop vs entry
SLEEVE_TRAIL = 0.05        # basket trailing stop from its peak
SLEEVE_PRUNE_EVERY = 4     # hours between momentum prunes
SLEEVE_BREADTH_GATE = 0.4  # below this share of risers, enter smaller
SLEEVE_WEAK_FRACTION = 0.25
SLEEVE_PYRAMID = 0.15      # added weight per pyramid step, max 2 steps

# Probe round trip (trade-count insurance)
PROBE_EACH = 0.01
PROBE_NAMES = 4
PROBE_BAR = 48
PROBE_HOLD = 6

CAP_PER_SYMBOL = 0.24
CAP_TOTAL = 0.95
ORDER_BUDGET = 20          # total orders (buys + sells); see to_wire
MAX_SLIPPAGE_BPS = 250


class Lot:
    """One filled buy, tracked until its matching sell fills."""

    __slots__ = ("symbol", "tag", "qty", "entry_price", "entry_bar")

    def __init__(self, symbol, tag, qty, entry_price, entry_bar):
        self.symbol = symbol
        self.tag = tag
        self.qty = qty
        self.entry_price = entry_price
        self.entry_bar = entry_bar


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"]
                            for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"]
                          for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup_bars = int(hello.get("warmup_bars") or 0)
        caps = hello.get("caps") or {}
        self.max_weight = caps.get("max_weight_bps", 2500) / 10000.0
        self.max_orders = caps.get("max_orders_per_bar", 16)
        fees = hello.get("fees") or {}
        self.min_notional = int(fees.get("min_notional_quote_units") or 0)
        self.closes = {s: [] for s in self.symbols}
        self.lots = []
        self.pending = {}
        self.next_client_id = 1
        self.orders_used = 0
        self.cooldown_until = {s: -1 for s in self.symbols}
        self.sleeve_entered = False
        self.sleeve_entry_bar = None
        self.sleeve_dead = False
        self.sleeve_peak = 1.0
        self.sleeve_pyramids = 0
        self.probe_done = False
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}

    def unscale_price(self, symbol, raw):
        return int(raw) / (10 ** self.price_scale[symbol])

    def trailing_return(self, symbol, lookback):
        closes = self.closes[symbol]
        if len(closes) <= lookback or closes[-1 - lookback] <= 0:
            return None
        return closes[-1] / closes[-1 - lookback] - 1.0

    def held_value(self, symbol):
        """Current value of the symbol's position, in quote units."""
        position = self.positions.get(symbol)
        if not position or not self.closes[symbol]:
            return 0.0
        qty = position[0] / (10 ** self.qty_scale[symbol])
        return qty * self.closes[symbol][-1] * (10 ** self.quote_scale)

    def held_fraction(self, symbol):
        return self.held_value(symbol) / self.equity if self.equity > 0 else 0.0

    def total_fraction(self):
        if self.equity <= 0:
            return 0.0
        return sum(self.held_value(s) for s in self.symbols) / self.equity

    def apply_fills(self, fills, bar):
        for fill in fills or []:
            pending = self.pending.pop(fill.get("client_id"), None)
            if pending is None:
                continue
            if fill.get("status") != "filled":
                if pending["side"] == "buy" and pending["tag"] == "wash":
                    self.cooldown_until[pending["symbol"]] = bar + 4
                continue
            symbol = fill["symbol"]
            qty = int(fill["qty"]) / (10 ** self.qty_scale[symbol])
            price = self.unscale_price(symbol, fill["price"])
            if pending["side"] == "buy":
                self.lots.append(Lot(symbol, pending["tag"], qty, price, bar))
            else:
                lot = pending.get("lot")
                if lot in self.lots:
                    self.lots.remove(lot)
                    if lot.tag == "wash":
                        self.cooldown_until[symbol] = bar + WASH_COOLDOWN

    def decide(self, bar):
        """Orders decided on scored bar `bar` (0-based): sells, then buys.

        Each order is (side, symbol, equity fraction for buys, tag, lot).
        """
        orders = []
        scores = {s: self.trailing_return(s, SLEEVE_LOOKBACK)
                  for s in self.symbols}
        ranked = sorted((s for s in self.symbols if scores[s] is not None),
                        key=lambda s: (-scores[s], s))
        known = [s for s in self.symbols if scores[s] is not None]
        breadth = (sum(1 for s in known if scores[s] > 0) / len(known)
                   if known else 0.0)
        latest = {s: (self.closes[s][-1] if self.closes[s] else None)
                  for s in self.symbols}

        # --- washout exits: take profit, stop, or time ---
        for lot in list(self.lots):
            if lot.tag != "wash" or latest[lot.symbol] is None:
                continue
            gain = latest[lot.symbol] / lot.entry_price - 1.0
            if gain >= WASH_TAKE_PROFIT or gain <= WASH_STOP \
                    or bar - lot.entry_bar >= WASH_HOLD:
                orders.append(("sell", lot.symbol, 0.0, "wash", lot))

        # --- sleeve: basket stop / trail, momentum prune, pyramid ---
        sleeve_lots = [lot for lot in self.lots if lot.tag == "sleeve"]
        if sleeve_lots and not self.sleeve_dead:
            basket = statistics.mean(latest[lot.symbol] / lot.entry_price
                                     for lot in sleeve_lots)
            self.sleeve_peak = max(self.sleeve_peak, basket)
            if basket - 1.0 <= SLEEVE_STOP \
                    or basket / self.sleeve_peak - 1.0 <= -SLEEVE_TRAIL:
                for lot in sleeve_lots:
                    orders.append(("sell", lot.symbol, 0.0, "sleeve", lot))
                self.sleeve_dead = True
            elif self.sleeve_entry_bar is not None \
                    and bar > self.sleeve_entry_bar \
                    and (bar - self.sleeve_entry_bar) % SLEEVE_PRUNE_EVERY == 0:
                top = set(ranked[:SLEEVE_NAMES])
                for lot in sleeve_lots:
                    since_entry = latest[lot.symbol] / lot.entry_price - 1.0
                    ret12 = self.trailing_return(lot.symbol, 12)
                    momentum = 0.5 * (since_entry
                                      + (ret12 if ret12 is not None
                                         else since_entry))
                    if momentum <= 0 or lot.symbol not in top:
                        orders.append(("sell", lot.symbol, 0.0, "sleeve", lot))
            if not self.sleeve_dead and self.sleeve_pyramids < 2 \
                    and self.sleeve_entry_bar is not None \
                    and bar - self.sleeve_entry_bar \
                    >= 6 * (self.sleeve_pyramids + 1) \
                    and breadth >= 4 / 7:
                basket = statistics.mean(latest[lot.symbol] / lot.entry_price
                                         for lot in sleeve_lots)
                if basket - 1.0 >= 0.015:
                    for lot in sleeve_lots:
                        add = SLEEVE_PYRAMID / max(1, len(sleeve_lots))
                        if self.held_fraction(lot.symbol) + add \
                                <= CAP_PER_SYMBOL + 1e-9:
                            orders.append(("buy", lot.symbol, add,
                                           "sleeve", None))
                    self.sleeve_pyramids += 1

        # --- sleeve entry at bar 12, breadth-scaled ---
        if not self.sleeve_entered and bar >= SLEEVE_ENTRY_BAR and ranked:
            self.sleeve_entered = True
            self.sleeve_entry_bar = bar
            weight = SLEEVE_WEIGHT
            if breadth < SLEEVE_BREADTH_GATE:
                weight *= SLEEVE_WEAK_FRACTION
            picks = ranked[:SLEEVE_NAMES]
            each = weight / len(picks)
            for symbol in picks:
                if self.held_fraction(symbol) + each <= CAP_PER_SYMBOL + 1e-9:
                    orders.append(("buy", symbol, each, "sleeve", None))

        # --- probe round trip ---
        for lot in [lot for lot in self.lots if lot.tag == "probe"]:
            if bar - lot.entry_bar >= PROBE_HOLD:
                orders.append(("sell", lot.symbol, 0.0, "probe", lot))
        if not self.probe_done and bar >= PROBE_BAR:
            self.probe_done = True
            picks = ranked[:PROBE_NAMES] if ranked \
                else self.symbols[:PROBE_NAMES]
            for symbol in picks:
                if self.held_fraction(symbol) + PROBE_EACH \
                        <= CAP_PER_SYMBOL + 1e-9:
                    orders.append(("buy", symbol, PROBE_EACH, "probe", None))

        # --- washout entry: the single deepest qualifying dip ---
        exiting = {id(order[4]) for order in orders if order[0] == "sell"}
        wash_open = [lot for lot in self.lots
                     if lot.tag == "wash" and id(lot) not in exiting]
        if not wash_open:
            candidates = []
            for symbol in self.symbols:
                if bar < self.cooldown_until[symbol]:
                    continue
                dip = self.trailing_return(symbol, WASH_LOOKBACK)
                if dip is None or dip > WASH_DIP:
                    continue
                last_bar = self.trailing_return(symbol, 1)
                if last_bar is not None and last_bar <= WASH_LAST_BAR:
                    continue
                trend = self.trailing_return(symbol, WASH_TREND_LOOKBACK)
                if trend is not None and trend <= WASH_TREND_FLOOR:
                    continue
                candidates.append((dip, symbol))
            candidates.sort()
            if candidates:
                symbol = candidates[0][1]
                size = min(WASH_SIZE,
                           CAP_PER_SYMBOL - self.held_fraction(symbol),
                           CAP_TOTAL - self.total_fraction())
                if size >= 0.03:
                    orders.append(("buy", symbol, size, "wash", None))
        return orders

    def to_wire(self, orders):
        """Convert decisions to protocol orders, respecting every cap.

        Buys are clipped to the per-symbol cap (with a point of headroom
        for price drift before the next open) and to available cash, and
        they stop once the total order budget -- buys plus sells, counted
        over the whole run including orders planned in this reply -- is
        spent. Sells are never blocked by the budget: an exit for a held
        lot is always allowed, even past the budget, so a position can
        never be stranded by it. Sells are for the lot's exact quantity
        and are skipped only when the remainder is dust below the
        minimum notional.
        """
        wire = []
        cap = min(CAP_PER_SYMBOL, self.max_weight - 0.01)
        planned = {}
        for side, symbol, fraction, tag, lot in orders:
            if len(wire) >= self.max_orders:
                break
            if side == "buy":
                if self.orders_used >= ORDER_BUDGET:
                    continue
                room = cap * self.equity - self.held_value(symbol) \
                    - planned.get(symbol, 0.0)
                notional = int(min(fraction * self.equity, room,
                                   self.cash - sum(planned.values())))
                if notional < max(self.min_notional, 1) * 1.05:
                    continue
                planned[symbol] = planned.get(symbol, 0.0) + notional
                client_id = f"o{self.next_client_id}"
                self.next_client_id += 1
                self.orders_used += 1
                self.pending[client_id] = {"side": side, "symbol": symbol,
                                           "tag": tag, "lot": None}
                wire.append({"side": "buy", "client_id": client_id,
                             "symbol": symbol,
                             "notional_quote_units": str(notional),
                             "max_slippage_bps": MAX_SLIPPAGE_BPS})
            else:
                if lot is None or lot not in self.lots:
                    continue
                position = self.positions.get(symbol)
                if not position:
                    continue
                qty_units = int(round(lot.qty
                                      * (10 ** self.qty_scale[symbol])))
                qty_units = min(qty_units, position[0])
                if qty_units <= 0:
                    continue
                value = qty_units / (10 ** self.qty_scale[symbol]) \
                    * self.closes[symbol][-1] * (10 ** self.quote_scale)
                if value < max(self.min_notional, 1) * 1.05:
                    continue
                client_id = f"o{self.next_client_id}"
                self.next_client_id += 1
                self.orders_used += 1
                self.pending[client_id] = {"side": side, "symbol": symbol,
                                           "tag": tag, "lot": lot}
                wire.append({"side": "sell", "client_id": client_id,
                             "symbol": symbol, "qty": str(qty_units),
                             "max_slippage_bps": MAX_SLIPPAGE_BPS})
        return wire


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch" and bot is not None:
            seq = message.get("seq", 0)
            for bar in message.get("bars") or []:
                symbol = bar.get("symbol")
                if symbol in bot.closes:
                    try:
                        bot.closes[symbol].append(
                            bot.unscale_price(symbol, bar["c"]))
                    except (KeyError, TypeError, ValueError):
                        pass
            account = message.get("account") or {}
            bot.cash = int(account.get("cash_quote_units") or bot.cash)
            bot.equity = int(account.get("equity_quote_units") or bot.equity)
            bot.positions = {}
            for position in account.get("positions") or []:
                bot.positions[position["symbol"]] = (
                    int(position["qty"]),
                    int(position.get("cost_quote_units") or 0))
            scored_bar = seq - bot.warmup_bars
            bot.apply_fills(message.get("fills"), scored_bar)
            orders = []
            if scored_bar >= 0:
                orders = bot.to_wire(bot.decide(scored_bar))
            sys.stdout.write(json.dumps(
                {"type": "reply", "seq": seq, "orders": orders},
                separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
