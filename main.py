"""Solana 1H Bar Paper Sprint bot (bars-replay/v1).

Strategy, in one paragraph: start diversified across the whole universe,
then tilt toward cross-sectional momentum while a market-trend and
drawdown governor controls gross exposure.  The prize bar is equal-weight
buy-and-hold over 72 hourly bars, so the bot must stay mostly invested
when the tape rises (cash drag loses to buy-and-hold), concentrate in
the strongest names, and step aside only when the broad tape is falling
hard enough that avoiding drawdown beats the forgone upside.

Mechanics:
  * Bar 0 (first tradable batch): buy every priced symbol, roughly equal
    weight, ~92% gross, respecting the 25% per-symbol cap.  This also
    banks most of the >=8-trade guardrail immediately.
  * Every bar thereafter, score each symbol by volatility-adjusted
    momentum over several lookbacks (6h / 12h / 24h, whichever history
    exists) plus a small defensive bonus for the calmer names.
  * Gross exposure target comes from the universe's average momentum
    and from the account's own drawdown from peak equity: strong tape
    -> up to 96% invested; weak tape -> scale down toward 25%; a deep
    account drawdown cuts exposure further, well inside the 25% cap.
  * Target weights blend an equal-weight base (so a washed-out name
    that rebounds is never held at zero) with a momentum tilt
    proportional to positive scores, capped at 24% per symbol.
  * Rebalance only when a weight drifts more than a band from target
    (or on a 12-bar schedule), so the 10bps fee + 5bps slippage is paid
    on real rotations, not on noise.  Sells do not fund buys in the
    same reply, so rotations complete over two bars; a cash-heavy
    account far below its gross target is allowed to buy off-schedule.
  * A position down sharply from its average cost with negative
    momentum is cut harder than the tilt alone would cut it.
  * Illiquid pools are avoided: if the modelled price impact of the
    intended trade is large, the trade is shrunk or skipped.
  * Near the end of the window the bot stops opening new risk (the
    harness flattens at the last close anyway) but still de-risks.

Deterministic: no clock, no environment, no randomness.  Pure stdlib.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# --- Tunable constants -------------------------------------------------------
INITIAL_GROSS = 0.92          # fraction of equity invested on bar 0
MAX_GROSS = 0.96              # ceiling when the tape is strong
MIN_GROSS = 0.25              # floor when the tape is weak (still beats cash)
MAX_WEIGHT = 0.24             # per-symbol cap, inside the 2500bps harness cap
BASE_SHARE = 0.45             # equal-weight base inside the target mix
REBALANCE_EVERY = 12          # bars between scheduled rebalances
DRIFT_BAND = 0.055            # weight drift (of equity) that forces a trade
MIN_TRADE_FRAC = 0.030        # ignore trades smaller than this share of equity
MAX_ORDERS_PER_REBALANCE = 10  # largest deltas only; the rest wait a cycle
STOP_LOSS = -0.09             # position return vs avg cost that triggers a cut
MAX_IMPACT_BPS = 60           # skip/shrink trades with worse modelled impact
SLIPPAGE_BPS = 1000           # wide: fills are at next open either way
DEFENSIVE = {"SOL": 0.0015, "WETH": 0.0015, "JITOSOL": 0.0020}

history = {}                  # symbol -> list of closes (floats, scaled)
peak_equity = 0
orders_sent = 0
started = False
last_rebalance_seq = -10**9


def closes(symbol):
    return history.setdefault(symbol, [])


def momentum(prices, lookback):
    """Return over `lookback` bars, or since the first price if shorter."""
    if len(prices) < 2:
        return 0.0
    k = min(lookback, len(prices) - 1)
    if prices[-1 - k] <= 0:
        return 0.0
    return prices[-1] / prices[-1 - k] - 1.0


def volatility(prices, lookback=24):
    """Std-dev of hourly log returns over the recent window."""
    rets = []
    for i in range(max(1, len(prices) - lookback), len(prices)):
        if prices[i - 1] > 0 and prices[i] > 0:
            rets.append(math.log(prices[i] / prices[i - 1]))
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.002)


def score_symbol(symbol):
    """Volatility-adjusted multi-horizon momentum score."""
    prices = closes(symbol)
    if len(prices) < 2:
        return 0.0
    # Longer horizons than a first draft used: 3h momentum on hourly
    # memecoin bars is mostly noise and churned the account in replay.
    raw = (0.30 * momentum(prices, 6)
           + 0.40 * momentum(prices, 12)
           + 0.30 * momentum(prices, 24))
    vol = volatility(prices)
    return raw / (vol + 0.006) + DEFENSIVE.get(symbol, 0.0)


def gross_target(state, symbols):
    """How much of equity to keep invested, from tape + own drawdown."""
    if not symbols:
        return 0.0
    tape = sum(momentum(closes(s), 12) for s in symbols) / len(symbols)
    tape_long = sum(momentum(closes(s), 24) for s in symbols) / len(symbols)
    signal = 0.6 * tape + 0.4 * tape_long
    # Map signal to gross: +1.5% broad momentum -> full, -2.5% -> floor.
    # Replay on the dev window showed a slower de-risking left the bot
    # holding near-full exposure through a broad slide.
    frac = (signal + 0.025) / 0.04
    gross = MIN_GROSS + (MAX_GROSS - MIN_GROSS) * min(1.0, max(0.0, frac))
    # Drawdown governor: protect the 25% guardrail with room to spare.
    if peak_equity > 0 and state.equity > 0:
        dd = 1.0 - state.equity / peak_equity
        if dd > 0.15:
            gross = min(gross, 0.30)
        elif dd > 0.10:
            gross = min(gross, 0.50)
        elif dd > 0.06:
            gross = min(gross, 0.75)
    return gross


def target_weights(state, symbols):
    """Target weight per symbol (fraction of equity), caps respected."""
    gross = gross_target(state, symbols)
    scores = {s: score_symbol(s) for s in symbols}
    positive = {s: max(0.0, v) for s, v in scores.items()}
    total_pos = sum(positive.values())
    weights = {}
    for s in symbols:
        base = BASE_SHARE / len(symbols)
        if total_pos > 0:
            tilt = (1.0 - BASE_SHARE) * positive[s] / total_pos
        else:
            # Everything is falling: hide in the least-bad / calmest names.
            ranked = sorted(symbols, key=lambda x: scores[x], reverse=True)
            tilt = (1.0 - BASE_SHARE) / 3.0 if s in ranked[:3] else 0.0
        weights[s] = gross * (base + tilt)
    # Stop-loss overlay: a loser with negative momentum gets cut to a stub.
    for s in symbols:
        held = state.positions.get(s)
        if held and held.qty > 0 and held.cost > 0:
            value = state.value(s, held.qty)
            if value > 0 and value / held.cost - 1.0 < STOP_LOSS and scores[s] < 0:
                weights[s] = min(weights[s], 0.03)
    # Enforce the per-symbol cap, redistributing the excess once.
    excess = 0.0
    for s in symbols:
        if weights[s] > MAX_WEIGHT:
            excess += weights[s] - MAX_WEIGHT
            weights[s] = MAX_WEIGHT
    if excess > 0:
        room = [s for s in symbols if weights[s] < MAX_WEIGHT]
        if room:
            add = excess / len(room)
            for s in room:
                weights[s] = min(MAX_WEIGHT, weights[s] + add)
    return weights


def impact_ok(state, symbol, amount):
    """Shrink `amount` until modelled impact is acceptable; 0 = skip."""
    while amount > 0:
        impact = state.impact_bps(symbol, amount)
        if impact is None or impact <= MAX_IMPACT_BPS:
            return amount
        amount //= 2
    return 0


def on_batch(state, batch):
    global peak_equity, orders_sent, started, last_rebalance_seq

    # Record history from every bar in the batch (warm-up included).
    for bar in batch["bars"]:
        closes(bar["symbol"]).append(float(int(bar["c"])))
    if state.equity > peak_equity:
        peak_equity = state.equity
    if state.warming_up or state.equity <= 0:
        return []

    symbols = [s["symbol"] for s in state.hello["symbols"]
               if state.close(s["symbol"]) is not None]
    if not symbols:
        return []
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    max_orders = int(state.hello["caps"]["max_orders_per_bar"])
    seq = state.seq
    total_bars = state.hello.get("bars") or state.hello.get("total_bars")
    bars_left = (int(total_bars) - seq) if total_bars else None

    orders = []

    # --- Opening allocation: diversified, near-fully invested. ---
    if not started:
        started = True
        last_rebalance_seq = seq
        per_symbol = int(state.equity * INITIAL_GROSS / len(symbols))
        cash_left = state.cash
        for s in symbols:
            amount = min(per_symbol, state.weight_room(s), cash_left)
            amount = impact_ok(state, s, amount)
            if amount >= min_notional and len(orders) < max_orders:
                orders.append({"side": "buy", "symbol": s,
                               "notional_quote_units": amount,
                               "max_slippage_bps": SLIPPAGE_BPS})
                cash_left -= amount
        orders_sent += len(orders)
        return orders

    weights = target_weights(state, symbols)
    current = {}
    for s in symbols:
        held = state.positions.get(s)
        current[s] = (state.value(s, held.qty) / state.equity
                      if held and held.qty > 0 else 0.0)
    drift = max(abs(weights[s] - current[s]) for s in symbols)
    gross_now = sum(current.values())
    gross_want = sum(weights.values())
    cash_heavy = gross_want - gross_now > 0.18 and state.cash > 0.10 * state.equity

    scheduled = seq - last_rebalance_seq >= REBALANCE_EVERY
    if not (scheduled or drift > DRIFT_BAND * 1.8 or cash_heavy):
        return []
    # In the final bars, only de-risk: new buys cannot earn their fees back.
    endgame = bars_left is not None and bars_left <= 3

    sells, buys = [], []
    for s in symbols:
        delta = weights[s] - current[s]          # fraction of equity
        if abs(delta) < MIN_TRADE_FRAC and not scheduled:
            continue
        if abs(delta) < MIN_TRADE_FRAC * 0.6:
            continue
        held = state.positions.get(s)
        if delta < 0 and held and held.qty > 0:
            value = state.value(s, held.qty)
            if value <= 0:
                continue
            frac = min(1.0, -delta * state.equity / value)
            qty = int(held.qty * frac)
            if qty > 0 and value * frac >= min_notional * 0.5:
                qty = qty if impact_ok(state, s, int(value * frac)) else qty // 2
                if qty > 0:
                    sells.append((-delta, {"side": "sell", "symbol": s, "qty": qty,
                                           "max_slippage_bps": SLIPPAGE_BPS}))
        elif delta > 0 and not endgame:
            amount = int(delta * state.equity)
            amount = min(amount, state.weight_room(s))
            amount = impact_ok(state, s, amount)
            if amount >= min_notional:
                buys.append((delta, s, amount))

    # Buys are funded only by cash on hand (same-reply sells do not count).
    buys.sort(reverse=True)
    cash_left = state.cash
    buy_orders = []
    for _delta, s, amount in buys:
        amount = min(amount, cash_left)
        if amount >= min_notional:
            buy_orders.append({"side": "buy", "symbol": s,
                               "notional_quote_units": amount,
                               "max_slippage_bps": SLIPPAGE_BPS})
            cash_left -= amount

    sells.sort(key=lambda item: item[0], reverse=True)
    orders = ([order for _size, order in sells] + buy_orders)
    orders = orders[:min(max_orders, MAX_ORDERS_PER_REBALANCE)]
    if orders:
        last_rebalance_seq = seq
        orders_sent += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
