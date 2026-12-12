# 4-sigma daily Bollinger paper line

Separate paper line. Long only, no leverage, no stop. $20 account, 4 slots of $5, at most one new entry per day. Fees 0.12% round trip.

- **Entry:** on a completed daily close, buy when `close < mean20 - 4*sd20`, where mean and sd are taken over the 20 closes ending the *previous* day.
- **Exit:** at the close of the first day whose close > that same mean20, or at day 10, whichever comes first.
- **Universe:** USDT perpetuals listed on both MEXC and Bitget (509 coins had enough daily history at the last run). MEXC prices, Bitget where MEXC has no contract.
- **Last completed bar processed:** 2026-12-11
- **Started:** 2026-12-06T19:18:02Z

## Bottom line

- Equity: **$20.00** (start $20.00, +0.00)
- Closed trades: 0 (0W / 0L, win rate 0.0%)
- Average per trade: +0.00% · median +0.00%
- Max drawdown so far: $0.00
- Open now: 2/4 slots

## Open positions

| coin | entered | entry price | z at entry | source |
|---|---|---|---|---|
| FF | 2026-12-07 | 0.04853 | -4.46 | mexc |
| CVXSTOCK | 2026-12-11 | 199.09 | -5.73 | mexc |

## Closed trades (newest last)

_No closed trades yet._

## This run

- Bar: 2026-12-11
- Signals seen: 1
- Opened CVXSTOCK at 199.09 (z -5.73)
- Closed: none

_Paper only. No orders are sent anywhere; prices are public exchange data._
