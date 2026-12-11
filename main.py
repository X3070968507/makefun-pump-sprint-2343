"""Sharpest-sprint paper bot: recent-flow acceleration, not just totals.

A coin qualifies only when demand is accelerating *now*: in the last
375 slots (~2.5 min) buy flow must dominate sell flow, several distinct
buyers must have shown up recently, and the curve price must still be
near its observed peak (we refuse to catch a dump that already rolled
over).  Lifetime totals alone are not enough, because a coin that
pumped ten minutes ago and went quiet is exactly the trap this replay
sets.  Positions scale out: 40% is banked at +80%, the rest rides a
tight trailing stop, and everything has a hard time stop.  If distinct
round trips lag the pace the 20-coin guardrail needs, filters loosen in
two steps with smaller stakes.  Integer arithmetic only, sorted order
emission, no clock / network / randomness: two runs agree byte for byte.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000

# --- entry parameters -------------------------------------------------------
MIN_BUY = SOL // 100                    # 0.01 SOL guardrail floor
BASE_STAKE = 5 * SOL // 100             # 0.05 SOL
HOT_STAKE = 9 * SOL // 100              # 0.09 SOL when flow is exceptional
CATCHUP_STAKE = 3 * SOL // 100          # 0.03 SOL while loosened
RECENT_SLOTS = 375                      # acceleration window
MIN_AGE, MAX_AGE = 10, 1_800
MIN_TRADES, MIN_USERS = 10, 5
MIN_REAL = 25 * SOL // 10               # 2.5 SOL real quote reserves
MIN_RISE_BPS, MAX_RISE_BPS = 2_000, 18_000   # +20% .. +180% from creation
PEAK_FLOOR_BPS = 7_500                  # price >= 75% of observed peak
MAX_QUIET = 120                         # last trade within ~48 seconds
BUY_SLIPPAGE_BPS = 2_500
SELL_SLIPPAGE_BPS = 10_000              # exits must not be refused
MAX_BUYS_PER_BATCH = 2                  # spread entries over time

# --- exit parameters --------------------------------------------------------
SCALE_OUT_BPS = 8_000                   # bank 40% at +80%
SCALE_OUT_NUM, SCALE_OUT_DEN = 2, 5
STOP_LOSS_BPS = -2_800                  # -28%
TRAIL_ARM_BPS = 4_000                   # peak +40% arms trailing stop
TRAIL_DROP_BPS = 2_200                  # sell 22% below peak value
TIME_STOP = 3_600                       # ~24 minutes
CATCHUP_TIME_STOP = 1_800
QUIET_EXIT = 1_000                      # no trade ~6.7 minutes: leave
FLATTEN_AFTER = 52_500                  # late window: close everything

# --- guardrail pacing -------------------------------------------------------
TARGET_COINS = 26                       # aim past the 20-coin minimum
WINDOW_SLOTS = 54_000                   # six hours at ~2.5 slots/second


class Coin:
    __slots__ = ("born", "birth_price", "peak_price", "trades", "buys",
                 "sells", "buy_sol", "sell_sol", "last_slot", "users",
                 "recent")

    def __init__(self, born, birth_price):
        self.born = born
        self.birth_price = birth_price
        self.peak_price = birth_price
        self.trades = 0
        self.buys = 0
        self.sells = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.last_slot = born
        self.users = set()
        self.recent = []                # (slot, is_buy, lamports, user)


class Position:
    __slots__ = ("entry_slot", "peak_bps", "sell_sent", "scaled", "catchup")

    def __init__(self, entry_slot, catchup):
        self.entry_slot = entry_slot
        self.peak_bps = BPS
        self.sell_sent = False
        self.scaled = False
        self.catchup = catchup


coins = {}
positions = {}
bought = set()
first_slot = None


def price_scaled(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0
    return curve.virtual_quote_reserves * 10**18 // curve.virtual_token_reserves


def observe(state, batch):
    global first_slot
    if first_slot is None:
        first_slot = batch["slot"]
    for fill in batch["fills"]:
        if fill.get("side") == "sell" and fill["mint"] in positions:
            if fill.get("status") != "filled":
                positions[fill["mint"]].sell_sent = False
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            coins[mint] = Coin(event["slot"], price_scaled(state.curves.get(mint)))
        elif kind == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                continue                # born before the window: skip
            coin.trades += 1
            coin.last_slot = event["slot"]
            amount = int(event.get("sol_amount") or event.get("quote_amount") or 0)
            is_buy = bool(event.get("is_buy"))
            if is_buy:
                coin.buys += 1
                coin.buy_sol += amount
            else:
                coin.sells += 1
                coin.sell_sol += amount
            user = event.get("user") or ""
            if user:
                coin.users.add(user)
            coin.recent.append((event["slot"], is_buy, amount, user))
            if len(coin.recent) > 96:
                del coin.recent[:48]
            now_price = price_scaled(state.curves.get(mint))
            if now_price > coin.peak_price:
                coin.peak_price = now_price


def recent_flow(coin, slot):
    """(recent buy sol, recent sell sol, distinct recent buyers, buys)."""
    buy_sol = sell_sol = buys = 0
    buyers = set()
    for at, is_buy, amount, user in coin.recent:
        if slot - at > RECENT_SLOTS:
            continue
        if is_buy:
            buys += 1
            buy_sol += amount
            if user:
                buyers.add(user)
        else:
            sell_sol += amount
    return buy_sol, sell_sol, len(buyers), buys


def loosen_level(state):
    """0 strict; 1/2 progressively looser if round-trip pace lags."""
    if first_slot is None or len(bought) >= TARGET_COINS:
        return 0
    elapsed = max(0, state.slot - first_slot)
    expected = TARGET_COINS * elapsed // WINDOW_SLOTS
    if elapsed >= WINDOW_SLOTS * 3 // 4:
        return 2
    if elapsed >= WINDOW_SLOTS // 2 and len(bought) < expected:
        return 2 if len(bought) * 2 < expected else 1
    if elapsed >= WINDOW_SLOTS // 4 and len(bought) < expected:
        return 1
    return 0


def filters(level):
    """(min_real, min_trades, min_users, min_rise, max_rise, max_age,
    recent_buyers, recent_flow_multiple)."""
    if level == 0:
        return (MIN_REAL, MIN_TRADES, MIN_USERS, MIN_RISE_BPS,
                MAX_RISE_BPS, MAX_AGE, 3, 2)
    if level == 1:
        return (15 * SOL // 10, 6, 3, 800, 28_000, 3_600, 2, 1)
    return (SOL, 4, 2, 0, 45_000, 7_200, 1, 1)


def prune(state):
    if state.seq % 512 != 0:
        return
    stale = [m for m in sorted(coins)
             if m not in bought and state.slot - coins[m].born > 8_000]
    for mint in stale:
        del coins[mint]


def value_bps(state, mint):
    holding = state.positions.get(mint)
    curve = state.curves.get(mint)
    if holding is None or curve is None or holding.cost_lamports <= 0:
        return BPS
    if curve.virtual_token_reserves <= 0:
        return BPS
    gross = (holding.token_amount * curve.virtual_quote_reserves
             // curve.virtual_token_reserves)
    return gross * BPS // holding.cost_lamports


def exit_orders(state, budget):
    orders = []
    elapsed = state.slot - first_slot if first_slot is not None else 0
    for mint in sorted(state.positions):
        if len(orders) >= budget:
            break
        pos = positions.get(mint)
        if pos is None:
            pos = Position(state.slot, False)
            positions[mint] = pos
        if pos.sell_sent:
            continue
        curve = state.curves.get(mint)
        if curve is not None and curve.complete:
            continue                    # harness closes completed curves
        value = value_bps(state, mint)
        if value > pos.peak_bps:
            pos.peak_bps = value
        coin = coins.get(mint)
        quiet = state.slot - coin.last_slot if coin else 0
        horizon = CATCHUP_TIME_STOP if pos.catchup else TIME_STOP
        age = state.slot - pos.entry_slot
        held = state.positions[mint].token_amount
        # Scale out once: bank 40% into strength, let the rest ride.
        if (not pos.scaled and value >= BPS + SCALE_OUT_BPS
                and elapsed < FLATTEN_AFTER):
            part = held * SCALE_OUT_NUM // SCALE_OUT_DEN
            if 0 < part < held:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": part,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                pos.scaled = True
                continue
        reason = (
            elapsed >= FLATTEN_AFTER
            or value <= BPS + STOP_LOSS_BPS
            or (age >= horizon // 2 and BPS < value < BPS + 400)
            or (pos.peak_bps >= BPS + 2_500 and value <= BPS + 150)
            or (pos.peak_bps >= BPS + TRAIL_ARM_BPS
                and value * BPS <= pos.peak_bps * (BPS - TRAIL_DROP_BPS))
            or age >= horizon
            or quiet >= QUIET_EXIT
        )
        if reason:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": held,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            pos.sell_sent = True
    return orders


def entry_orders(state, budget, free, slots_open, level):
    if budget <= 0 or slots_open <= 0:
        return []
    if first_slot is not None and state.slot - first_slot >= FLATTEN_AFTER:
        return []                       # no new risk in the closing stretch
    (min_real, min_trades, min_users, min_rise, max_rise, max_age,
     min_recent_buyers, flow_multiple) = filters(level)
    tx = state.tx_fee_lamports()
    ranked = []
    for mint in sorted(coins):
        if mint in bought or mint in state.positions:
            continue
        coin = coins[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete or coin.birth_price <= 0:
            continue
        age = state.slot - coin.born
        if age < MIN_AGE or age > max_age:
            continue
        if coin.trades < min_trades or len(coin.users) < min_users:
            continue
        if curve.real_quote_reserves < min_real:
            continue
        if curve.real_token_reserves <= 0:
            continue
        if state.slot - coin.last_slot > MAX_QUIET:
            continue
        if coin.buys <= coin.sells or coin.buy_sol <= coin.sell_sol:
            continue
        if level == 0 and coin.sell_sol * 2 > coin.buy_sol:
            continue                    # lifetime sells under half of buys
        price = price_scaled(curve)
        rise_bps = price * BPS // coin.birth_price - BPS
        if rise_bps < min_rise or rise_bps > max_rise:
            continue
        if coin.peak_price > 0 and price * BPS < coin.peak_price * PEAK_FLOOR_BPS:
            continue                    # already rolled over from its peak
        r_buy, r_sell, r_buyers, r_buys = recent_flow(coin, state.slot)
        if r_buyers < min_recent_buyers or r_buys < 3:
            continue
        if level == 0 and r_buy < 3 * SOL // 10:
            continue                    # dust flow is not acceleration
        if r_buy < flow_multiple * max(r_sell, 1):
            continue                    # demand must be accelerating now
        # Score: recent net flow first, then buyer breadth, then depth.
        score = (-(r_buy - r_sell), -r_buyers, -len(coin.users),
                 -curve.real_quote_reserves, mint)
        ranked.append((score, mint, r_buy, r_sell, r_buyers))
    ranked.sort()
    orders = []
    for _score, mint, r_buy, r_sell, r_buyers in ranked:
        if len(orders) >= min(budget, MAX_BUYS_PER_BATCH) or slots_open <= 0:
            break
        coin = coins[mint]
        curve = state.curves[mint]
        if level > 0:
            stake = CATCHUP_STAKE
        elif (curve.real_quote_reserves >= 6 * SOL and r_buyers >= 5
                and r_buy >= 3 * max(r_sell, 1) and len(coin.users) >= 9):
            stake = HOT_STAKE
        else:
            stake = BASE_STAKE
        amount = min(stake, state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        bought.add(mint)
        positions[mint] = Position(state.slot, level > 0)
        free -= amount + tx
        slots_open -= 1
    return orders


def on_batch(state, batch):
    observe(state, batch)
    prune(state)
    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    orders = exit_orders(state, budget)
    budget -= len(orders)
    slots_open = caps["max_open_positions"] - state.committed_position_count()
    orders.extend(entry_orders(state, budget, state.free_cash_lamports(),
                               slots_open, loosen_level(state)))
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
