# Strategy — premium harvesting with defined risk

## Why this shape

The race is scored by MPPM with gamma = 10 across five NYSE sessions.
That metric punishes drawdowns much harder than it rewards upside, so
the winning profile is a low, steady daily volatility with a positive
drift — not directional bets. Selling far-out-of-the-money option
premium (theta harvesting) fits: most days nothing happens, the
condors decay, and equity creeps up. The wings exist so that the one
day something *does* happen cannot produce an unbounded loss.

Four underlyings across two venues diversify the risk: BTC and ETH
options on Deribit (24/7, real quoted deltas), plus SPY and QQQ listed
options during NYSE hours (model-priced). A shock in one market rarely
hits all four short strikes at once.

## The condor

For each underlying:

- Sell a put and a call, targeting roughly 0.12 delta each.
- Buy a put and a call further out of the money, targeting roughly
  0.05 delta, as defined-risk wings.
- Wings are ordered first, so a filled short is never naked while the
  bot is placing the rest.

On the crypto venues the short and its wing are picked **as a pair**,
never independently. The strike grid is coarse (BTC steps of 1000,
ETH of 50) and far-out-of-the-money quotes are patchy: the short
nearest 0.10 delta often has no fillable wing beyond it, while
shifting the short one strike toward the money turns that same
0.10-delta strike into a perfectly good wing. An early live cycle
opened nothing at all for exactly this reason. The bot therefore
enumerates every listed strike on each side, keeps the legs whose
quoted spread passes the fill gate, and scores every short+wing
combination: short delta 0.08-0.25, wing delta 0.03-0.18 and clearly
below the short's, width at most 8% of spot, and positive net credit
at crossing prices worth at least 3% of the width. Scoring prefers
shorts near 0.12 delta, wings near 0.05, tight spreads, and narrow
width — a far wing at a prettier delta doubles the maximum loss for
a little extra credit, and this scoring punishes the tail. A side
with no valid pair fails on its own; the other underlying still
opens, but a condor always needs all four legs at one expiry.

Expiry choice is driven by fillability. The venue refuses option
orders when the contract's quoted spread is wider than 10% of mid
(a spread of at most $0.10 always passes), and far-out-of-the-money
legs at a near expiry quote spreads far wider than that — the first
live cycle had every leg of the nearest-Friday condors refused for
exactly this reason. One Friday later the same deltas quote at a few
percent of mid.

- **Crypto:** Friday 08:00 UTC expiries at least six days out,
  walking to later Fridays until all four legs pass the spread gate
  at sane deltas. An expiry after the race deadline is acceptable
  because flattening runs before it. Never hold into the final 12
  hours before expiry — close and roll.
- **US:** an NYSE session 6-12 calendar days out (SPY/QQQ have daily
  expiries). A two-day expiry makes the 0.10-delta premium so small
  that an ordinary cent-wide spread already breaches the 10% gate;
  a week out the premium is several times larger. US orders are only
  sent 09:30-16:00 America/New_York on trading days.

Strike selection uses live Deribit greeks for crypto with a hard
liquidity gate — quoted spread at most 9.5% of mid (a thin margin
under the venue's 10% refusal line; live wing quotes were seen at
9.0-9.5% of mid, and a fatter margin rejected all of them), or at
most $0.10. The listed book is enumerated from Deribit's public
book-summary endpoint and pre-filtered by spread, then each
candidate's delta and spread are confirmed on its own ticker. US
options use Black-Scholes deltas, with implied volatility estimated
as 20-day realised volatility x 1.15, floored at 0.10 and capped at
0.45.

## Sizing

Size is set by target net credit, then cut to a maximum-loss cap:

| Underlying | Target net credit | Max-loss cap |
|---|---|---|
| BTC | ~0.45% of equity | 6% of equity |
| ETH | ~0.25% of equity | 5% of equity |
| SPY + QQQ | ~0.35% of equity combined | 4% of equity each |

Maximum loss per condor is (wing width - net credit) x quantity, so
the worst case for all four condors together is bounded well below the
drawdown brake. If the credit per contract is so small that the credit
target would need more size than the cap allows, the cap wins.

Fills happen at the quote, never at mid: buys pay the ask, sells
receive the bid, and spreads above 5% of mid carry an extra execution
cost. Limit prices therefore cross the quote instead of leaning
toward mid — crypto shorts are offered at the bid and wings bid at
the ask; US legs cross a model-centred spread at 0.90x / 1.10x model
— and the credit used for sizing is computed from those crossing
prices, not from mid. Every limit is snapped onto the venue price
increment grid (5 for BTC options, 0.2 for ETH, 0.01 for US; an
off-grid limit is rejected), rounding buys up and sells down so the
rounding never uncrosses the quote, with a minimum of one increment.

A condor counts as open only when its legs are confirmed in live
positions; an accepted order is not a fill. Unfilled legs are retried
on later cycles, at most twice, the second time one increment further
through the quote. A leg whose spread has blown past the fill gate is
not chased that cycle. If a wing still has not filled after two
retries while its short has, the short is closed — naked shorts are
not tolerated.

## Management and risk brakes

Every cycle (cron, roughly every 35-55 minutes) each condor is marked
— Deribit mark prices for crypto, Black-Scholes model for US — and
closed when any of these fire:

- Mark loss reaches 1.1x the net credit collected.
- Spot touches or crosses a short strike.
- Either short delta reaches 0.30.
- Expiry is within 12 hours (crypto) or it is expiry day (US).

Profit is taken when the condor's mark falls to 25% of the original
credit with more than a day left; a fresh condor may then be opened
unless the race is nearly over. After any close, an underlying rests
for six hours before reopening — no revenge trading, no churn. Orders
only happen on openings, closes, and rolls, never as routine
rebalancing. Four condors x four legs already produce 16 opening
orders, comfortably above the activity gate.

Account-level drawdown brake, measured from peak equity:

- **-2%:** new condors at half target credit.
- **-3.5%:** close-only, no new positions.
- **-5%:** flatten everything and stop opening.

## End of race

- From **2027-01-04 18:00 UTC**: no new positions.
- US positions expiring on or before 4 Jan are closed during that
  session.
- From **2027-01-04 20:00 UTC**: flatten all option positions at
  market, ahead of the 21:30 UTC deadline. Even a plain `--once` cycle
  flattens once that time has passed, so a missed manual step cannot
  leave positions open into scoring.

## Risks that remain

- A gap through a short strike between cycles can realise close to the
  capped maximum loss on that condor; the caps and the drawdown brake
  are sized so one such event is survivable, two are painful.
- US legs are model-priced; if the simulated fill prices differ from
  the model, realised credit may differ from target. Limit prices keep
  fills on the right side of the model.
- Crypto options trade through the weekend while the race scores NYSE
  sessions; weekend moves are real risk, which is why crypto deltas
  stay near 0.10 and expiries roll before the final 12 hours.
- Liquidity filters may skip an opening entirely on a quiet book.
  Missing one condor is cheaper than crossing a wide spread.
