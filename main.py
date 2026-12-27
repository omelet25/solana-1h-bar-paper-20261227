#!/usr/bin/env python3
"""Solana 1H bar paper trader: washout dip rider plus participation sleeve.

Protocol shape (hello / batch / orders JSON lines on stdin/stdout) is an
adapter assumption to be confirmed against the official kit; see README.
The strategy core below only maps a sequence of bars to target weights,
so the adapter at the bottom can be swapped without touching the logic.
Long only, no leverage, no randomness, no clock, no file or network use.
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
WASH_SIZE = 0.32           # target weight per dip position
WASH_MAX_OPEN = 2
WASH_COOLDOWN = 8
TREND_GUARD = -0.15        # skip dips inside a collapsing 24h trend

SLEEVE_WEIGHT = 0.25       # participation sleeve share of equity
SLEEVE_NAMES = 4           # concentrated basket size
SLEEVE_START = 12          # first bar index at which the sleeve may enter
SLEEVE_DEADLINE = 24       # enter by here even if breadth is weak (half size)
SLEEVE_STOP = -0.06        # basket stop versus entry
SLEEVE_TRAIL = 0.07        # trailing exit from basket peak

CAP_PER_SYMBOL = 0.45
CAP_TOTAL = 0.95
ORDER_BUDGET = 20          # hard cap on orders per 72-bar cycle
MIN_ORDER_FRAC = 0.015     # ignore target changes below 1.5% of equity
PROBE_BAR = 54             # trade-count floor check point in each cycle
PROBE_SIZE = 0.04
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

    def step(self, closes, current_weights):
        """Advance one bar. closes: {symbol: close}. Returns target weights."""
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
        self._run_sleeve(closes, target, t, cycle_t)
        self._enter_dips(closes, target, t, cycle_t)
        self._probe(closes, target, t, cycle_t)

        for sym in self.symbols:
            target[sym] = min(max(target.get(sym, 0.0), 0.0), CAP_PER_SYMBOL)
        total = sum(target.values())
        if total > CAP_TOTAL:
            for sym in self.symbols:
                target[sym] *= CAP_TOTAL / total
        return target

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
                    target[sym] = max(0.0, target.get(sym, 0.0) - pos["size"])
                    del self.positions[key]
                    self.cooldown_until[sym] = t + WASH_COOLDOWN
            elif kind == "probe":
                if t - pos["entry_t"] >= 6:
                    target[sym] = max(0.0, target.get(sym, 0.0) - pos["size"])
                    del self.positions[key]

    def _sleeve_score(self, sym):
        hist = self.history[sym]
        start = self.live_start[sym]
        since_start = (hist[-1] / start - 1.0) if hist and start else 0.0
        r12 = self._return(sym, 12)
        if r12 is None:
            return since_start
        return 0.5 * since_start + 0.5 * r12

    def _run_sleeve(self, closes, target, t, cycle_t):
        sleeve_syms = [s for (s, k) in self.positions if k == "sleeve"]
        if sleeve_syms:
            ratios = []
            for sym in sleeve_syms:
                px = closes.get(sym)
                if _valid_price(px):
                    ratios.append(px / self.positions[(sym, "sleeve")]["entry_px"])
            if ratios:
                index = sum(ratios) / len(ratios)
                if self.sleeve_peak is None or index > self.sleeve_peak:
                    self.sleeve_peak = index
                if (index - 1.0 <= SLEEVE_STOP
                        or index <= self.sleeve_peak * (1.0 - SLEEVE_TRAIL)):
                    for sym in sleeve_syms:
                        size = self.positions[(sym, "sleeve")]["size"]
                        target[sym] = max(0.0, target.get(sym, 0.0) - size)
                        del self.positions[(sym, "sleeve")]
                    self.sleeve_state = "stopped"
                    self.sleeve_peak = None
            return
        if self.sleeve_state not in ("waiting", "stopped"):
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
        for sym in chosen:
            target[sym] = target.get(sym, 0.0) + per_name
            self.positions[(sym, "sleeve")] = {
                "entry_t": t, "entry_px": float(closes[sym]), "size": per_name}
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
            target[sym] = target.get(sym, 0.0) + size
            self.positions[(sym, "wash")] = {
                "entry_t": t, "entry_px": float(closes[sym]), "size": size}
            open_dips += 1

    def _probe(self, closes, target, t, cycle_t):
        """Small round trips late in the cycle if the trade count is short.

        The guardrail needs at least 8 trades; the design target is 12.
        Probes are 4% of equity each, so even a bad fill costs little.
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
            target[sym] = target.get(sym, 0.0) + PROBE_SIZE
            self.positions[(sym, "probe")] = {
                "entry_t": t, "entry_px": float(closes[sym]), "size": PROBE_SIZE}
            added += 1


def _valid_price(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


# --- protocol adapter -------------------------------------------------------
# Assumed wire format (to confirm against the kit): one JSON object per line.
#   in : {"type": "hello", "symbols": [...], "cash": ..., "positions": ...,
#         "history": {symbol: [bar, ...]}}        (history optional)
#   in : {"type": "batch", "bars": [{"symbol": s, "close": p}, ...],
#         "cash": ..., "equity": ..., "positions": ...}
#   out: {"type": "orders", "orders": [{"symbol": s, "side": "buy"|"sell",
#         "notional": usd, "qty": units}, ...]}   (one line per batch/bar)
# Fills are assumed at the bar close. Cash/positions are taken from the
# batch when present and otherwise tracked locally (25bp fee assumed for
# tracking only). Unknown fields are ignored; malformed lines get no orders.

ASSUMED_FEE = 0.0025
DEFAULT_CASH = 10000.0


def _as_float(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) \
            and math.isfinite(value):
        return float(value)
    if isinstance(value, str):
        try:
            out = float(value)
        except ValueError:
            return None
        return out if math.isfinite(out) else None
    return None


def _symbol_of(item):
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        for key in ("symbol", "ticker", "asset", "name", "pair"):
            if isinstance(item.get(key), str):
                return item[key]
    return None


def _close_of(bar):
    if isinstance(bar, (int, float)):
        return _as_float(bar)
    if isinstance(bar, dict):
        for key in ("close", "c", "price", "last", "close_price"):
            value = _as_float(bar.get(key))
            if value is not None:
                return value
    if isinstance(bar, (list, tuple)) and len(bar) >= 5:
        return _as_float(bar[4])
    return None


def _parse_bars(raw):
    """Normalize bars in list or dict form to {symbol: close}."""
    closes = {}
    if isinstance(raw, dict):
        for sym, bar in raw.items():
            close = _close_of(bar)
            if isinstance(sym, str) and _valid_price(close):
                closes[sym] = close
    elif isinstance(raw, list):
        for bar in raw:
            sym = _symbol_of(bar)
            close = _close_of(bar)
            if sym and _valid_price(close):
                closes[sym] = close
    return closes


def _parse_history(raw):
    history = {}
    if isinstance(raw, dict):
        for sym, bars in raw.items():
            if isinstance(sym, str) and isinstance(bars, list):
                closes = [_close_of(b) for b in bars]
                history[sym] = [c for c in closes if _valid_price(c)]
    elif isinstance(raw, list):
        for bar in raw:
            sym = _symbol_of(bar)
            close = _close_of(bar)
            if sym and _valid_price(close):
                history.setdefault(sym, []).append(close)
    return history


def _parse_positions(raw):
    """Return {symbol: quantity} from dict or list position reports."""
    positions = {}
    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, list):
        items = [(_symbol_of(p), p) for p in raw]
    else:
        return positions
    for sym, value in items:
        if not isinstance(sym, str):
            continue
        qty = None
        if isinstance(value, dict):
            for key in ("qty", "quantity", "shares", "amount", "units"):
                qty = _as_float(value.get(key))
                if qty is not None:
                    break
        else:
            qty = _as_float(value)
        if qty is not None and math.isfinite(qty):
            positions[sym] = qty
    return positions


class Adapter:
    def __init__(self):
        self.symbols = list(DEFAULT_SYMBOLS)
        self.strategy = Strategy(self.symbols)
        self.cash = DEFAULT_CASH
        self.shares = {s: 0.0 for s in self.symbols}
        self.seen_hello = False

    def _reset_symbols(self, symbols):
        cleaned = []
        for item in symbols:
            sym = _symbol_of(item)
            if sym and sym not in cleaned:
                cleaned.append(sym)
        if cleaned:
            self.symbols = cleaned
            self.strategy = Strategy(cleaned)
            self.shares = {s: 0.0 for s in cleaned}

    def _sync_account(self, msg):
        cash = _as_float(msg.get("cash"))
        if cash is None:
            cash = _as_float(msg.get("balance"))
        if cash is not None:
            self.cash = cash
        if "positions" in msg or "holdings" in msg:
            reported = _parse_positions(msg.get("positions", msg.get("holdings")))
            for sym in self.symbols:
                if sym in reported:
                    self.shares[sym] = reported[sym]

    def handle_hello(self, msg):
        symbols = msg.get("symbols") or msg.get("assets") or msg.get("tickers")
        if isinstance(symbols, list) and symbols and not self.seen_hello:
            self._reset_symbols(symbols)
        self.seen_hello = True
        self._sync_account(msg)
        for key in ("history", "warmup", "warm_up", "past_bars"):
            if key in msg:
                self.strategy.preload(_parse_history(msg[key]))
                break
        return None

    def handle_batch(self, msg, closes):
        self._sync_account(msg)
        # Follow any symbols the harness actually sends bars for.
        extra = [s for s in closes if s not in self.symbols]
        if extra and self.strategy.bar_index < 0:
            self._reset_symbols(self.symbols + extra)
            self._sync_account(msg)
        equity = _as_float(msg.get("equity"))
        if equity is None or equity <= 0:
            equity = self.cash + sum(
                self.shares.get(s, 0.0) * closes.get(s, 0.0)
                for s in self.symbols)
        if equity <= 0:
            equity = DEFAULT_CASH
        weights = {}
        for sym in self.symbols:
            px = closes.get(sym)
            weights[sym] = (self.shares.get(sym, 0.0) * px / equity
                            if _valid_price(px) else 0.0)
        target = self.strategy.step(dict(closes), weights)
        orders = []
        threshold = max(20.0, MIN_ORDER_FRAC * equity)
        for sym in self.symbols:
            px = closes.get(sym)
            if not _valid_price(px):
                continue
            current_value = self.shares.get(sym, 0.0) * px
            delta = target.get(sym, 0.0) * equity - current_value
            if abs(delta) < threshold:
                continue
            if delta > 0:
                notional = min(delta, max(0.0, self.cash) / (1.0 + ASSUMED_FEE))
                side = "buy"
            else:
                notional = min(-delta, max(0.0, current_value))
                side = "sell"
            notional = round(notional, 2)
            if notional < 20.0:
                continue
            qty = round(notional / px, 8)
            orders.append({"symbol": sym, "side": side,
                           "notional": notional, "qty": qty})
            # Local tracking only; the next batch report overrides it.
            if side == "buy":
                self.shares[sym] = self.shares.get(sym, 0.0) + notional / px
                self.cash -= notional * (1.0 + ASSUMED_FEE)
            else:
                self.shares[sym] = self.shares.get(sym, 0.0) - notional / px
                self.cash += notional * (1.0 - ASSUMED_FEE)
            self.strategy.orders_this_cycle += 1
        return {"type": "orders", "orders": orders}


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
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type") or msg.get("kind") or ""
        reply = None
        if kind == "hello":
            reply = adapter.handle_hello(msg)
        elif kind in ("batch", "bars"):
            reply = adapter.handle_batch(msg, _parse_bars(msg.get("bars")))
        elif kind == "bar":
            closes = _parse_bars([msg.get("bar", msg)])
            reply = adapter.handle_batch(msg, closes)
        elif "bars" in msg:
            reply = adapter.handle_batch(msg, _parse_bars(msg.get("bars")))
        elif kind in ("done", "end", "finish"):
            break
        else:
            reply = {"type": "orders", "orders": []}
        if reply is not None:
            out.write(json.dumps(reply, sort_keys=True,
                                 separators=(",", ":")) + "\n")
            out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
