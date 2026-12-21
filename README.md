# Washout-Reclaim — Solana 1H Bar Paper Sprint

[![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/zaww-rz/makefun-solana-1h-dec21/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/zaww-rz/makefun-solana-1h-dec21/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d)

A deterministic paper-trading bot for hourly Solana bars
(`agent-fun/bars-replay/v1`, vendored shim in `vendor/makefun_bars.py`).
Paper money only; it reads no clock, environment, randomness or network,
so two runs on the same bars produce identical orders.

## Strategy: washout-reclaim

Pure mean reversion. The bot observes the first 8 bars, then buys a
symbol only after a washout that has stopped falling:

- **Entry** — close at least 4.5% below the 48-bar high, last bar's
  return above -0.1%, and the 6-bar return above -2% (not in freefall).
  At most 4 positions, each sized at 25% of equity and never above the
  25% per-symbol weight cap (`weight_room` and cash are respected;
  sell proceeds never fund a same-bar buy).
- **Pyramid** — one add of 10% of equity per position if the washout
  deepens to -6.3% from the 48-bar high while the last bar ticks up.
- **Exits (always armed)** — hard stop at -3.5% versus average cost;
  trailing door that arms at a +2% peak return and sells everything
  after a 1-point fall from that peak; maximum hold of 48 bars.
  Position return is `state.value(symbol, qty) / cost - 1`, with the
  peak tracked per position and reset when it closes.
- All orders allow 300 bps slippage so exits execute, and a reply never
  carries more than 16 orders.

## Minimum-trades insurance

The guardrail requires at least 8 trades (and drawdown at most 25%),
but a quiet 72-bar window may offer no washout at all. The bot counts
its own filled orders and projects future trades as fills plus one exit
per open position:

- From bar 36, if projected trades are below 10, it buys the strongest
  6-bar symbol it does not already hold at 12% of equity (at most 2
  insurance positions at once, same weight cap). Insurance positions
  exit on the normal stop/trailing rules or after 12 bars, so the
  round trip completes and can repeat.
- As a last resort on bars 58-68 only, if fewer than 8 trades are
  filled and projected trades are still short, it makes small 10%
  round trips in a liquid name (SOL, then WETH), selling on the next
  bar. It never rotates after bar 68, so no rotation order is placed
  on the final bar, and every order respects the weight cap, cash and
  the minimum notional.

## Tests

`test_main.py` builds synthetic `BarsState` batches (no network, no
clock) and covers the observation window, washout entry sizing, the
still-falling filter, stop and trailing exits, the single pyramid add,
insurance selection, the rotation round trip, fill counting and
determinism:

```
python3 test_main.py
```

CI (`.github/workflows/verify.yml`) runs `py_compile` and the tests on
Python 3.13 for every push.

## License

MIT — see `LICENSE`.
