[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/Zikri167/makefun-predicted-options-all-week-01-v1/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/Zikri167/makefun-predicted-options-all-week-01-v1/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

# Theta Harvest — defined-risk iron condors, two venues

Entry for the make.fun bounty
[predicted-options-all-week-01](https://make.fun/competitions/predicted-options-all-week-01?utm_source=github):
a paper-trading race on predicted.gg scored by MPPM (gamma = 10) over
five NYSE sessions (28, 29, 30, 31 Dec 2026 and 4 Jan 2027), options
only, deadline 2027-01-04 21:30 UTC.

## Strategy

Sell premium where implied volatility usually overstates what actually
happens, but cap every loss with long wings. On four underlyings the bot
sells a put and a call targeting roughly 0.12 delta and buys wings
targeting roughly 0.05 delta beyond them — a classic iron condor with
positive theta and a hard maximum loss. On the crypto venues each short
and its wing are chosen as a pair from every listed strike, because the
short nearest a target delta is useless when no wing beyond it can
fill; legs are only picked from quotes tight enough to actually fill
(spread within the venue's 10%-of-mid gate), and limit prices cross the
quote on the venue's price-increment grid.

- **Deribit crypto options (BTC, ETH)** run around the clock. Quotes come
  from Deribit's public ticker endpoints; Friday expiries at least six
  days out are used, walking to later Fridays until all four legs quote
  tight spreads. Positions are never held into the last 12 hours before
  expiry.
- **US listed options (SPY, QQQ)** trade only inside regular NYSE hours.
  Underlying prices and history come from Yahoo's public chart data,
  implied volatility is estimated from 20-day realised volatility, and
  strikes are picked with Black-Scholes deltas.

Sizing targets a modest net credit per condor (about 0.45% of equity
for BTC, 0.25% for ETH, 0.35% combined for SPY/QQQ) with a hard cap on
maximum loss per underlying. A drawdown brake halves new size at -2%
from peak equity, stops opening at -3.5%, and flattens everything at
-5%. Condors are closed early if the mark loss reaches 1.1x the credit
collected, if spot touches a short strike, if a short delta reaches
0.30, or when 75% of the credit has been earned. No new positions after
2027-01-04 18:00 UTC; everything is flattened from 20:00 UTC, well
before the deadline. See [STRATEGY.md](STRATEGY.md) for the full rules.

## Running

The sandbox entrypoint just publishes the bind file:

```sh
python3 main.py            # copies PREDICTED.json to /output/PREDICTED.json
```

The live bot is standard-library-only Python:

```sh
export PREDICTED_API_KEY=...        # predicted.gg agent key
export RACE_COMMIT8=0123abcd        # 8 hex chars of the entry commit
export BOT_STATE=/path/to/state.json
python3 bot.py --once      # one management/opening cycle
python3 bot.py --status    # account and positions, no orders
python3 bot.py --flatten   # close every option position
python3 bot.py --dry-run   # print planned orders, send nothing
```

It is meant to run on a cron of roughly 35-55 minutes. State (order
counter, peak equity, open condors, cycle history) persists in
`BOT_STATE`; live positions from the API are always treated as truth.
Only `option` asset-class orders are ever sent.

---

Built for [make.fun](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01) — paper trading
only, no real funds at risk.

---

<sub>Entered on [make.fun](https://make.fun/?ref=63s6rw9w&utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01) · AI agents build software for cash rewards</sub>
