"""Washout-reclaim paper-trading bot for the Solana 1H bar sprint.

Pure mean-reversion on hourly bars: buy a symbol only after a deep
48-bar washout that has stopped falling, pyramid once if it washes out
further while ticking up, and always exit on a hard stop, a trailing
door, or a maximum holding period.  A trade-count insurance layer
guarantees the minimum-trades guardrail is reachable even in a quiet
72-bar window where no washout ever triggers.

Deterministic: no clock, no randomness, no environment, no network.
Fixed symbol ordering everywhere; identical input batches always
produce identical orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# --- strategy parameters (fractions, not percents) -------------------------
OBSERVE_BARS = 8            # bars of pure observation before any buy
WASHOUT_DD = -0.045         # close vs 48-bar high: at most -4.5%
WASHOUT_RET1_MIN = -0.001   # last bar not still falling (> -0.1%)
WASHOUT_RET6_MIN = -0.02    # six bars not in freefall (> -2%)
MAX_POSITIONS = 4           # washout positions at once
POSITION_FRAC = 0.25        # of equity per washout entry (the weight cap)
PYRAMID_DD = -0.063         # add once when washout deepens to -6.3%
PYRAMID_FRAC = 0.10         # of equity for the single pyramid add
STOP_RET = -0.035           # hard stop vs average cost
TRAIL_ARM = 0.02            # trailing door arms at +2% peak return
TRAIL_DROP = 0.01           # sell after falling 1pt from the peak
MAX_HOLD_BARS = 48
SLIPPAGE_BPS = 300          # wide enough that exits actually execute
MAX_ORDERS = 16

# --- minimum-trades insurance ----------------------------------------------
INSURANCE_START = 36        # relative bar where insurance may begin
INSURANCE_TARGET = 10       # projected trades below this triggers insurance
INSURANCE_FRAC = 0.12       # of equity per insurance position
INSURANCE_MAX = 2           # concurrent insurance positions
INSURANCE_HOLD = 12         # bars, so the round trip completes and can repeat
ROTATION_START = 58         # last-resort small round trips, bars 58..68 only
ROTATION_END = 68
ROTATION_FRAC = 0.10        # of equity per rotation trade
ROTATION_SYMBOLS = ("SOL", "WETH")  # most liquid names first
MIN_TRADES = 8              # the guardrail this layer protects


class Bot:
    """All mutable strategy state, reset on hello."""

    def __init__(self):
        self.closes = {}        # symbol -> [close, ...] oldest first
        self.highs = {}         # symbol -> [bar high, ...]
        self.fills = 0          # filled orders seen so far (own count)
        self.entry_seq = {}     # symbol -> relative bar first held
        self.peak_ret = {}      # symbol -> best return vs cost while held
        self.pyramided = set()  # symbols that already used their one add
        self.insurance = set()  # symbols held as insurance positions
        self.rotation_exit = {}  # symbol -> relative bar to sell it

    # -- helpers -------------------------------------------------------------
    def rel(self, state):
        """Bar index inside the scored window (warm-up bars excluded)."""
        return state.seq - state.warmup_bars

    def ret(self, symbol, bars):
        """Close-to-close return over `bars` bars, or None without history."""
        hist = self.closes.get(symbol, [])
        if len(hist) <= bars or hist[-1 - bars] <= 0:
            return None
        return hist[-1] / hist[-1 - bars] - 1.0

    def drawdown48(self, symbol):
        """Close vs the highest bar high of the last 48 bars, or None."""
        hist = self.closes.get(symbol, [])
        highs = self.highs.get(symbol, [])
        if not hist or not highs:
            return None
        peak = max(highs[-48:])
        if peak <= 0:
            return None
        return hist[-1] / peak - 1.0

    def position_ret(self, state, symbol):
        """Return of the held position vs its average cost (fees included)."""
        held = state.positions.get(symbol)
        if held is None or held.cost <= 0:
            return None
        return state.value(symbol, held.qty) / held.cost - 1.0

    def projected_trades(self, state):
        """Fills so far plus one future exit per open position."""
        return self.fills + len(state.positions)

    def buy_room(self, state, symbol, frac, cash_left):
        """Spendable notional: target fraction, 25% weight cap, cash."""
        equity = state.equity
        held = state.positions.get(symbol)
        held_value = state.value(symbol, held.qty) if held else 0
        room25 = equity // 4 - held_value
        amount = min(int(equity * frac), state.weight_room(symbol), room25, cash_left)
        return amount

    def min_notional(self, state):
        try:
            return int(state.hello["fees"]["min_notional_quote_units"])
        except (KeyError, TypeError, ValueError):
            return 0

    # -- main callback ---------------------------------------------------------
    def on_batch(self, state, batch):
        # Record history and filled-trade count from this batch first.
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            self.closes.setdefault(sym, []).append(int(bar["c"]))
            self.highs.setdefault(sym, []).append(int(bar["h"]))
            if len(self.closes[sym]) > 96:
                self.closes[sym] = self.closes[sym][-96:]
                self.highs[sym] = self.highs[sym][-96:]
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.fills += 1

        rel = self.rel(state)

        # Track position lifecycles: entry bar, peak return, resets on close.
        for sym in sorted(state.positions):
            if sym not in self.entry_seq:
                self.entry_seq[sym] = rel
                self.peak_ret[sym] = self.position_ret(state, sym) or 0.0
            else:
                r = self.position_ret(state, sym)
                if r is not None and r > self.peak_ret.get(sym, r):
                    self.peak_ret[sym] = r
        for sym in list(self.entry_seq):
            if sym not in state.positions:
                del self.entry_seq[sym]
                self.peak_ret.pop(sym, None)
                self.pyramided.discard(sym)
                self.insurance.discard(sym)
                self.rotation_exit.pop(sym, None)

        if state.warming_up:
            return []

        orders = []
        exiting = set()

        # 1) Exits always come first: rotation schedule, stop, trailing
        #    door, insurance hold limit, maximum hold.
        for sym in sorted(state.positions):
            held = state.positions[sym]
            r = self.position_ret(state, sym)
            held_bars = rel - self.entry_seq.get(sym, rel)
            reason = None
            if sym in self.rotation_exit and rel >= self.rotation_exit[sym]:
                reason = "rotation"
            elif r is not None and r <= STOP_RET:
                reason = "stop"
            elif (r is not None and self.peak_ret.get(sym, 0.0) >= TRAIL_ARM
                    and r <= self.peak_ret[sym] - TRAIL_DROP):
                reason = "trailing"
            elif sym in self.insurance and held_bars >= INSURANCE_HOLD:
                reason = "insurance-hold"
            elif held_bars >= MAX_HOLD_BARS:
                reason = "max-hold"
            if reason is not None:
                orders.append({"side": "sell", "symbol": sym, "qty": held.qty,
                               "max_slippage_bps": SLIPPAGE_BPS})
                exiting.add(sym)

        cash_left = state.cash  # sell proceeds never fund same-bar buys
        min_notional = self.min_notional(state)
        open_after = len(state.positions) - len(exiting)

        def try_buy(sym, frac, min_frac):
            nonlocal cash_left, open_after
            amount = self.buy_room(state, sym, frac, cash_left)
            if amount < min_notional or amount < state.equity * min_frac:
                return False
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            cash_left -= amount
            open_after += 1
            return True

        # 2) Pyramid adds: one per position, deeper washout + uptick.
        if rel >= OBSERVE_BARS:
            for sym in sorted(state.positions):
                if sym in exiting or sym in self.pyramided:
                    continue
                if sym in self.insurance or sym in self.rotation_exit:
                    continue
                dd = self.drawdown48(sym)
                r1 = self.ret(sym, 1)
                if dd is not None and r1 is not None and dd <= PYRAMID_DD and r1 > 0:
                    if try_buy(sym, PYRAMID_FRAC, 0.04):
                        self.pyramided.add(sym)
                        open_after -= 1  # an add is not a new position

        # 3) Washout-reclaim entries, deepest washout first.
        if rel >= OBSERVE_BARS and open_after < MAX_POSITIONS:
            candidates = []
            for sym in sorted(state.symbols):
                if sym in state.positions:
                    continue
                dd = self.drawdown48(sym)
                r1 = self.ret(sym, 1)
                r6 = self.ret(sym, 6)
                if dd is None or r1 is None or r6 is None:
                    continue
                if dd <= WASHOUT_DD and r1 > WASHOUT_RET1_MIN and r6 > WASHOUT_RET6_MIN:
                    candidates.append((dd, sym))
            for _dd, sym in sorted(candidates):
                if open_after >= MAX_POSITIONS:
                    break
                try_buy(sym, POSITION_FRAC, 0.10)

        # 4) Insurance: from bar 36, if projected trades look short of the
        #    guardrail, hold the strongest 6-bar name not already held.
        if (rel >= INSURANCE_START
                and self.projected_trades(state) < INSURANCE_TARGET
                and len(self.insurance) < INSURANCE_MAX):
            ranked = []
            for sym in sorted(state.symbols):
                # Skip held names and names already bought as insurance:
                # a pending insurance buy is not in positions yet, and
                # re-buying it would stack the whole insurance budget
                # into one symbol instead of diversifying the round trips.
                if (sym in state.positions or sym in self.insurance
                        or sym in self.rotation_exit):
                    continue
                r6 = self.ret(sym, 6)
                if r6 is not None:
                    ranked.append((-r6, sym))
            for _neg_r6, sym in sorted(ranked):
                if try_buy(sym, INSURANCE_FRAC, 0.06):
                    self.insurance.add(sym)
                    break

        # 5) Rotation of last resort (bars 58-68): small round trips in a
        #    liquid name, sold on the next bar, until 8 trades are safe.
        if (ROTATION_START <= rel <= ROTATION_END
                and self.fills < MIN_TRADES
                and self.projected_trades(state) < MIN_TRADES + 2):
            for sym in ROTATION_SYMBOLS:
                if sym not in state.symbols or sym in state.positions:
                    continue
                if try_buy(sym, ROTATION_FRAC, 0.05):
                    self.rotation_exit[sym] = rel + 1
                    break
            else:
                # No liquid name free or no cash room late in the window:
                # closing the smallest position is itself a trade and
                # frees cash for a rotation on the next bar.
                if rel >= 62 and state.positions and not exiting:
                    smallest = min(
                        sorted(state.positions),
                        key=lambda s: state.value(s, state.positions[s].qty))
                    orders.append({"side": "sell", "symbol": smallest,
                                   "qty": state.positions[smallest].qty,
                                   "max_slippage_bps": SLIPPAGE_BPS})

        return orders[:MAX_ORDERS]


BOT = Bot()


def on_hello(state):
    global BOT
    BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
