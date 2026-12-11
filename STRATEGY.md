# Strategy

Deterministic paper-trading bot for the pump.fun replay (10 SOL paper
capital, at most 5 open positions, 20-coin round-trip guardrail, ranked
by net PnL over a six-hour forward window). Paper only: no real funds,
wallets, or network access.

Unlike a lifetime-totals momentum filter, entry requires *recent*
acceleration: within the last 375 slots, buy flow must be at least twice
sell flow, from at least 3 distinct recent buyers, on a coin aged
10–1800 slots with at least 10 trades, 5 distinct traders, 2.5 SOL of
real quote reserves, lifetime sells under half of buys, price up
20%–180% from creation, still at or above 75% of its observed peak (no
catching a dump that already rolled over), and a trade within the last
120 slots. One position per mint, never rebought, at most 2 buys per
batch so entries spread over time. Stake is 0.05 SOL, or 0.09 SOL when
reserves reach 6 SOL with 5+ recent buyers, 3x recent flow dominance
and 9+ lifetime traders; always capped by `state.max_buy_lamports`,
floored at 0.01 SOL, and checked against free cash, tx fees, open
position and per-batch order caps.

Exits are mechanical and emitted in sorted mint order: bank 40% of the
position at +80% versus cost, then a 22% trailing stop armed after a
+40% peak on the remainder, a −28% stop-loss, a breakeven guard after a
+25% peak, a dead-money exit halfway to the horizon when barely
profitable, a 1000-slot inactivity exit, a hard 3600-slot time stop,
and a full flatten in the closing stretch of the window so round trips
are realised rather than left to the harness.

If distinct buys lag the pace needed for 26 coins over the assumed
54,000-slot window, filters relax in two steps (down to 1 SOL real
reserves, 4 trades, 2 traders, 1 recent buyer, no minimum rise, age up
to 7200 slots) with 0.03 SOL stakes and an 1800-slot time stop, so the
20-coin guardrail stays reachable. Integer arithmetic only; no clock,
environment, network, or randomness, so two executions are
byte-identical.
