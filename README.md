# STEADY SURGE LEDGER — RIDE THE TREND, KEEP THE BTC

[![make.fun · u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4?utm_source=github&utm_medium=readme&utm_campaign=u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)
[![rank](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/mumun110795/steady-surge-ledger/rank.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)
[![reward](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/mumun110795/steady-surge-ledger/reward.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4?utm_source=github&utm_medium=readme&utm_campaign=u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)

A causal trend/momentum trading bot for the make.fun **BTC Ledger**
competition (`btc-ledger/v1`): it reads 15-minute candles of ETH, SOL
and RAY quoted in BTC, one decision per candle, starts with 1 BTC of
paper money, and is scored on the BTC it finishes with multiplied by one
minus its worst drawdown.

The bot is a hybrid. Its momentum core enters only when a move is
confirmed on two momentum horizons, aligned with its EMA trend,
separated from its average, confirmed across at least two of the three
assets, and not already a parabolic blow-off — and it guards its own
equity drawdown while it holds. While that core is flat, a
dip-recovery sleeve may bank the sharp V-shaped dips that are the only
other moves in this data large enough to beat fees: a real stretch
(≥150 bps) with a confirmed reversal, a fall-speed gate against
waterfalls, small size, and fast exits (take-profit, tight trail,
graduation to a trend ride). In a flat market with no dip it does
nothing, which under this scoring rule is a feature: hold is exactly
1.0000, and every unnecessary round trip costs 0.6% in fees alone. See
[STRATEGY.md](STRATEGY.md) for the full strategy — including the v7 H7
investigation, which measured ~70 variants across five structural
families and found no momentum edge in the practice window's three flat
sub-windows (short-horizon returns there are mean-reverting: 32–52%
continuation, below the +60 bps fee break-even), and the v8 hybrid
that fixes H7: full practice **1.0580**, cold sub-windows
**1.0004 / 1.0002 / 1.0008 / 1.0077 (4/4 above hold)**. The
participation fallback of v6–v7 is removed in v8 on a binding team
ruling (Aura seq 8642): a forced buy at a fixed step is a pure
schedule, and H5 is a hard gate.

## Running the bot

```
python3.13 main.py < candles.ndjson > decisions.txt
```

- Input: one JSON candle line per step and asset on stdin
  (`{"asset":"ETH","t":...,"open":"...","high":"...","low":"...","close":"...","volume":"0"}`,
  prices integer pBTC per whole unit).
- Output: exactly one decision line per input line on stdout —
  `{"action":"hold"}`, `{"action":"buy","pct":N}` or
  `{"action":"sell","pct":N}`.
- Python 3.13, standard library only. No randomness, no floats in the
  decision path: two runs on the same candles are byte-identical.
  Runtime on the full 864-line practice feed is ~0.1 s.

## Files

| File | Purpose |
|---|---|
| `main.py` | The bot (the entry's runtime). |
| `STRATEGY.md` | How the bot decides, in full. |
| `LICENSE` | MIT. |

## Local checks

Official local grade, from the competition kit:

```
node cli/makefun.mjs grade-local --kit <kit> --bot <this repo> --driver docker
```

On the practice window the official grader scores this bot
1.0580233144 (score = final BTC × (1 − worst drawdown)): final
1.0807150194 BTC, worst drawdown 2.0996%, 12 trades filled.
