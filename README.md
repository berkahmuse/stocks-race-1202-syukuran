# 2-Sleeve Staggered Allocator — 28 Trades, +15.00 Dev PnL, 0.69% Drawdown

![make.fun competition](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)
![make.fun rank](https://make.fun/badge/stocks-race-24h-20261202-0400/berkahmuse/stocks-race-1202-syukuran/rank.svg)
![make.fun reward](https://make.fun/badge/stocks-race-24h-20261202-0400/berkahmuse/stocks-race-1202-syukuran/reward.svg)

Entry for [Race a tokenized stock trading bot live for 24 hours](https://make.fun/c/stocks-race-24h-20261202-0400) on make.fun: a paper-trading bot for NVDAX, QQQX, SPYX and TSLAX on 1-minute bars, starting with 1,000 USDC, long only.

## Strategy

Capital is split into two sleeves. Each sleeve re-scores the universe every 240 bars, offset by 120 bars from the other, so the book is never hostage to a single rebalance phase — the phase sensitivity that makes one-shot periodic allocators fragile. A sleeve's target weights come from a volatility-normalised trend score:

- 60-bar and 240-bar returns, each divided by realised volatility over the same span (60-bar weighted double),
- plus the 120-bar log-price regression slope, scaled by its own R² so only clean trends count.

The top three names scoring above 0.35 share up to 95% exposure by softmax weight, capped at 50% per name. A severe drop in index breadth (QQQX/SPYX 240-bar return below −0.4%) scales new exposure to 55%.

Between sleeve updates a risk overlay runs on every bar:

- 1.0% trailing exit from the peak close while held,
- −0.8% stop versus average cost,
- half profit lock at +3% versus average cost,
- an equity drawdown brake that halves the book beyond −6% from peak equity,
- a pace keeper that rotates a small ticket into the strongest name only if a quiet window would otherwise miss the 20-trade guardrail.

## Dev-window grade (local, kit harness, two executions)

| Metric | Value |
|---|---|
| Net PnL | +15.001249 USDC |
| Trades | 28 (0 rejected) |
| Max drawdown | 0.694% |
| Fees | 3.804193 USDC |
| Net PnL at 2× fees | +11.193632 USDC |
| Guardrails | met (≥20 trades, drawdown ≤25%) |
| Determinism | action log reproduced byte for byte |

## Layout

- `main.py` — the bot (Python 3.13, standard library only), speaking `agent-fun/bars-replay/v1`: it reads the hello message, then one batch of bars per minute, and answers each batch with orders. No clock, no network, no randomness.
- `vendor/makefun_bars.py` — the competition kit's Python protocol shim, vendored unchanged.
- `.makefun/freshness.json` — the kit init anchor record; `.makefun/owner.json` — the claim file naming the entry wallet.

## License

MIT — see `LICENSE`.
