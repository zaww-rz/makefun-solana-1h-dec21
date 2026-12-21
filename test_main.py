"""Deterministic synthetic tests for the washout-reclaim bot.

Builds BarsState objects by hand (no network, no clock, no randomness)
and checks the entry, exit, pyramid, insurance and rotation rules.
Run: python3 test_main.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import main  # noqa: E402
from makefun_bars import BarsState  # noqa: E402

EQUITY = 10_000_000_000  # 10,000 USDC in micro-units


def hello(symbols=("SOL", "WETH", "RAY")):
    return {
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "1",
        "warmup_bars": 0,
        "capital": {"quote": "USDC", "quote_scale": 6,
                    "quote_units": str(EQUITY)},
        "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
                 "max_weight_bps": 2500},
        "fees": {"fee_bps": 10, "slippage_bps": 5,
                 "min_notional_quote_units": "1000000"},
        "symbols": [{"symbol": s, "qty_scale": 6, "price_scale": 6}
                    for s in symbols],
    }


def batch(seq, prices, positions=(), fills=(), cash=None):
    """One batch: prices maps symbol -> (close, high) in whole units."""
    bars = []
    for sym in sorted(prices):
        close, high = prices[sym]
        bars.append({"symbol": sym, "t": seq * 3600,
                     "o": str(close * 1_000_000), "h": str(high * 1_000_000),
                     "l": str(close * 1_000_000), "c": str(close * 1_000_000),
                     "v": None, "o_depth": ["100000000000"],
                     "c_depth": ["100000000000"]})
    pos_value = 0
    pos_list = []
    for sym, qty, cost in positions:
        pos_list.append({"symbol": sym, "qty": str(qty),
                         "cost_quote_units": str(cost)})
        pos_value += qty * prices[sym][0]  # qty_scale=price_scale=quote_scale
    if cash is None:
        cash = EQUITY - pos_value
    return {"type": "batch", "seq": seq, "t": seq * 3600, "bars": bars,
            "fills": list(fills),
            "account": {"cash_quote_units": str(cash),
                        "equity_quote_units": str(cash + pos_value),
                        "positions": pos_list}}


def feed(bot, state, seq, prices, **kw):
    b = batch(seq, prices, **kw)
    state.apply_batch(b)
    return bot.on_batch(state, b)


def flat(price=100):
    return {"SOL": (price, price), "WETH": (price, price),
            "RAY": (price, price)}


def test_no_buy_during_observation():
    bot, state = main.Bot(), BarsState(hello())
    # SOL already washed out from bar 0, but the first 8 bars observe only.
    prices = {"SOL": (94, 100), "WETH": (100, 100), "RAY": (100, 100)}
    for seq in range(8):
        orders = feed(bot, state, seq, prices)
        assert orders == [], (seq, orders)


def test_washout_entry_and_sizing():
    bot, state = main.Bot(), BarsState(hello())
    for seq in range(8):
        feed(bot, state, seq, flat())
    # SOL: -6% from the 48-bar high, last bar flat, 6-bar return -6% is
    # too steep, so first lift it a little: closes 100...94 -> ret6 ok
    # only once the drop is older than 6 bars. Feed the drop gradually.
    prices = {"SOL": (94, 100), "WETH": (100, 100), "RAY": (100, 100)}
    orders = []
    for seq in range(8, 16):
        orders = feed(bot, state, seq, prices)
        if orders:
            break
    assert len(orders) == 1 and orders[0]["side"] == "buy", orders
    assert orders[0]["symbol"] == "SOL"
    assert orders[0]["notional_quote_units"] == EQUITY // 4  # 25% cap
    assert orders[0]["max_slippage_bps"] == 300


def test_no_entry_while_still_falling():
    bot, state = main.Bot(), BarsState(hello())
    price = 100
    for seq in range(20):
        price = max(80, price - 1)  # steady -1%/bar slide: ret1 too weak
        orders = feed(bot, state, seq,
                      {"SOL": (price, 100), "WETH": (100, 100),
                       "RAY": (100, 100)})
        assert all(o["symbol"] != "SOL" for o in orders), (seq, orders)


def test_stop_and_trailing_exits():
    # Stop: bought at 100 (cost), now worth 96 -> -4% <= -3.5% stop.
    bot, state = main.Bot(), BarsState(hello())
    qty = 25_000_000  # 25 units at qty_scale 6
    cost = 2_500_000_000
    for seq in range(9):
        feed(bot, state, seq, flat())
    orders = feed(bot, state, 9, {"SOL": (96, 100), "WETH": (100, 100),
                                  "RAY": (100, 100)},
                  positions=[("SOL", qty, cost)])
    assert orders and orders[0]["side"] == "sell" and orders[0]["qty"] == qty

    # Trailing: peak +3% then back to +1.5% -> door fires.
    bot, state = main.Bot(), BarsState(hello())
    for seq in range(9):
        feed(bot, state, seq, flat())
    feed(bot, state, 9, {"SOL": (103, 103), "WETH": (100, 100),
                         "RAY": (100, 100)}, positions=[("SOL", qty, cost)])
    orders = feed(bot, state, 10, {"SOL": (101, 103), "WETH": (100, 100),
                                   "RAY": (100, 100)},
                  positions=[("SOL", qty, cost)])
    # +1% vs peak +3%: drop of 2pts >= 1pt and peak armed -> sell.
    assert orders and orders[0]["side"] == "sell", orders


def test_pyramid_once():
    bot, state = main.Bot(), BarsState(hello())
    qty = 10_000_000
    cost = 940_000_000  # bought near 94
    for seq in range(9):
        feed(bot, state, seq, {"SOL": (100, 100), "WETH": (100, 100),
                               "RAY": (100, 100)})
    # Deeper washout (-7% from high) with an uptick bar -> one 10% add.
    feed(bot, state, 9, {"SOL": (92, 100), "WETH": (100, 100),
                         "RAY": (100, 100)}, positions=[("SOL", qty, cost)])
    orders = feed(bot, state, 10, {"SOL": (93, 100), "WETH": (100, 100),
                                   "RAY": (100, 100)},
                  positions=[("SOL", qty, cost)])
    buys = [o for o in orders if o["side"] == "buy" and o["symbol"] == "SOL"]
    assert len(buys) == 1, orders
    assert buys[0]["notional_quote_units"] <= EQUITY // 10
    # Second deeper bar must not add again.
    feed(bot, state, 11, {"SOL": (92, 100), "WETH": (100, 100),
                          "RAY": (100, 100)}, positions=[("SOL", qty, cost)])
    orders = feed(bot, state, 12, {"SOL": (93, 100), "WETH": (100, 100),
                                   "RAY": (100, 100)},
                  positions=[("SOL", qty, cost)])
    assert not [o for o in orders if o["side"] == "buy"], orders


def test_insurance_buys_strongest():
    bot, state = main.Bot(), BarsState(hello())
    orders = []
    for seq in range(40):
        # RAY drifts up 0.2%/bar (strongest ret6), others flat, no washout.
        ray = 100 + seq // 5
        orders = feed(bot, state, seq,
                      {"SOL": (100, 100), "WETH": (100, 100),
                       "RAY": (ray, ray)})
        if seq < 36:
            assert orders == [], (seq, orders)
        if orders:
            break
    assert orders and orders[0]["side"] == "buy", orders
    assert orders[0]["symbol"] == "RAY", orders
    assert orders[0]["notional_quote_units"] == int(EQUITY * 0.12)


def test_rotation_round_trip():
    bot, state = main.Bot(), BarsState(hello())
    bot.fills = 6  # still short of 8 late in the window
    orders = []
    for seq in range(59):
        # Insurance buys may fire from bar 36 (fills are short); the
        # rotation layer itself must stay silent until bar 58, which
        # the 10%-of-equity SOL order below identifies.
        orders = feed(bot, state, seq, flat())
    assert orders and orders[0]["side"] == "buy", orders
    assert orders[0]["symbol"] == "SOL"
    assert orders[0]["notional_quote_units"] == int(EQUITY * 0.10)
    # Next bar the rotation position is sold again.
    qty = 10_000_000
    orders = feed(bot, state, 59, flat(),
                  positions=[("SOL", qty, 1_000_000_000)])
    assert orders and orders[0]["side"] == "sell", orders


def test_fill_counting_and_determinism():
    def run_once():
        bot, state = main.Bot(), BarsState(hello())
        out = []
        fill = {"client_id": "o1", "symbol": "SOL", "side": "buy",
                "status": "filled", "reason": None, "decided_bar": 0,
                "fill_bar": 1, "price": "100000000", "qty": "1",
                "notional_quote_units": "100", "fee_quote_units": "1"}
        rejected = dict(fill, client_id="o2", status="rejected",
                        reason="max_weight")
        for seq in range(45):
            fills = [fill, rejected] if seq == 1 else []
            out.append(feed(bot, state, seq, flat(), fills=fills))
        return out, bot.fills

    first, fills = run_once()
    second, _ = run_once()
    assert fills == 1  # only the filled order counts
    assert first == second  # byte-for-byte deterministic decisions


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print("ok", test.__name__)
    print(f"{len(tests)} tests passed")
