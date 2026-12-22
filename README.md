# Solana 1H Bar Paper Sprint bot

[![make.fun · u-bryanphan-solana-1h-bar-paper-8d67937f](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-8d67937f) [![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f/qsc985/u-bryanphan-solana-1h-bar-paper-8d67937f/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-8d67937f) [![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f/qsc985/u-bryanphan-solana-1h-bar-paper-8d67937f/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-8d67937f)

A deterministic paper-trading bot for make.fun's `bars-replay/v1`
harness on hourly Solana DEX bars (FARTCOIN, JITOSOL, POPCAT, RAY,
SOL, WETH, WIF), built to beat the equal-weight buy-and-hold baseline
over the 72-hour final window.

## Strategy

- **Start diversified**: on the first tradable bar, buy every symbol
  at roughly equal weight (~92% gross), respecting the 25%
  per-symbol cap. This avoids cash drag against buy-and-hold and
  banks most of the minimum-trades guardrail at once.
- **Momentum tilt**: each symbol is scored by volatility-adjusted
  momentum over 6h / 12h / 24h lookbacks (with a small defensive
  bonus for SOL, WETH and JITOSOL). Target weights blend a 45%
  equal-weight base with a 55% tilt toward positive scores, capped
  at 24% per symbol; when everything is falling, the tilt hides in
  the three least-bad names.
- **Gross-exposure governor**: broad-tape momentum maps to a gross
  target between 25% and 96%, and the account's own drawdown from
  peak equity cuts exposure further (75% / 50% / 30% at 6% / 10% /
  15% drawdown), keeping well inside the 25% max-drawdown guardrail.
- **Turnover control**: rebalance on a 12-bar schedule or when a
  weight drifts far from target, ignoring sub-3%-of-equity trades
  and capping each rebalance at the 10 largest deltas,
  so the 10bps fee + 5bps slippage is paid on real rotations only.
  Rotations complete over two bars because same-reply sells do not
  fund buys.
- **Risk overlays**: a position down more than 9% from average cost
  with negative momentum is cut to a stub; trades whose modelled
  pool price impact exceeds 60bps are shrunk or skipped; in the
  final bars the bot only de-risks.

Pure Python standard library, no clock / environment / randomness:
the two grading executions produce identical action logs.
`vendor/makefun_bars.py` is the kit's protocol shim, copied verbatim.
