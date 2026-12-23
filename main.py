# Deterministic 24-bar mean reversion, targeting three long positions at 24% each.
#!/usr/bin/env python3
"""Hourly mean-reversion paper trader for agent-fun/bars-replay/v1."""

import json
import sys


TOP_K = 3
TARGET_BPS = 2400
REBALANCE_EVERY = 12
LOOKBACK = 24
MAX_SLIPPAGE_BPS = 1000


def as_int(value, default=0):
    """Parse integer strings without letting malformed input stop the bot."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def symbol_scales(info):
    """Return quantity and price decimal scales."""
    return as_int(info.get("qty_scale")), as_int(info.get("price_scale"))


def position_value(position, close, info, quote_scale):
    """Value a position in quote units at its latest known close."""
    if close is None:
        return 0
    qty_scale, price_scale = symbol_scales(info)
    denominator = 10 ** max(0, qty_scale + price_scale)
    qty = as_int(position.get("qty"))
    price = as_int(close)
    return qty * price * (10 ** max(0, quote_scale)) // denominator


def usable_closes(history):
    """Return known closes in chronological order."""
    return [value for value in history if value is not None]


def score_for(history):
    """Score as negative return versus 24 bars ago, with an early fallback."""
    if not history or history[-1] is None:
        return None
    current = history[-1]
    old_index = len(history) - 1 - LOOKBACK
    if old_index >= 0 and history[old_index] is not None:
        old = history[old_index]
    else:
        earlier = [value for value in history[:-1] if value is not None]
        if not earlier:
            return None
        old = earlier[0]
    if old == 0:
        return None
    return -(current / old - 1.0)


def recent_mean(history):
    """Average the last up-to-24 non-missing closes."""
    values = usable_closes(history)[-LOOKBACK:]
    if not values:
        return None
    return sum(values) / len(values)


def read_hello(message):
    """Read the symbol metadata supplied in the hello message."""
    result = {}
    for item in message.get("symbols", []):
        if isinstance(item, dict) and isinstance(item.get("symbol"), str):
            result[item["symbol"]] = item
    return result


def update_history(history, symbols, bars):
    """Append current close or carry forward the last close for each symbol."""
    current_bars = {}
    for bar in bars:
        if isinstance(bar, dict) and isinstance(bar.get("symbol"), str):
            current_bars[bar["symbol"]] = bar
    for symbol in symbols:
        previous = history[symbol][-1] if history[symbol] else None
        bar = current_bars.get(symbol)
        if bar is None:
            history[symbol].append(previous)
            continue
        try:
            close = int(bar.get("c"))
        except (TypeError, ValueError, OverflowError):
            close = previous
        history[symbol].append(close)


def account_positions(account, symbols):
    """Normalize protocol positions by recognized symbol."""
    result = {}
    for position in account.get("positions", []):
        if (isinstance(position, dict)
                and position.get("symbol") in symbols):
            result[position["symbol"]] = position
    return result


def make_order(side, symbol, amount, order_number):
    """Create an order with an incrementing stable client ID."""
    order = {
        "side": side,
        "client_id": "o" + str(order_number),
        "symbol": symbol,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }
    if side == "buy":
        order["notional_quote_units"] = str(max(0, amount))
    else:
        order["qty"] = str(max(0, amount))
    return order


def main():
    """Read newline-delimited messages and emit one reply for each batch."""
    metadata = {}
    history = {}
    quote_scale = 0
    min_notional = 0
    warmup_bars = 0
    peak_equity = None
    order_number = 1
    first_rebalance_seq = None
    pending_buys = None
    stopped = False

    for raw_line in sys.stdin:
        try:
            message = json.loads(raw_line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(message, dict):
            continue

        kind = message.get("type")
        if kind == "done":
            return
        if kind == "hello":
            metadata = read_hello(message)
            history = {symbol: [] for symbol in metadata}
            capital = message.get("capital", {})
            fees = message.get("fees", {})
            if not isinstance(capital, dict):
                capital = {}
            if not isinstance(fees, dict):
                fees = {}
            quote_scale = as_int(capital.get("quote_scale"))
            min_notional = as_int(fees.get("min_notional_quote_units"))
            warmup_bars = max(0, as_int(message.get("warmup_bars", 0)))
            continue
        if kind != "batch":
            continue

        seq = as_int(message.get("seq"))
        account = message.get("account", {})
        if not isinstance(account, dict):
            account = {}
        bars = message.get("bars", [])
        if not isinstance(bars, list):
            bars = []
        update_history(history, metadata, bars)

        equity = as_int(account.get("equity_quote_units"))
        cash = max(0, as_int(account.get("cash_quote_units")))
        if peak_equity is None or equity > peak_equity:
            peak_equity = equity
        positions = account_positions(account, metadata)
        orders = []

        # On an 18% drawdown, liquidate once and permanently stop trading.
        if (not stopped and peak_equity is not None and peak_equity > 0
                and equity * 100 < peak_equity * 82 and positions):
            for symbol in sorted(positions):
                qty = as_int(positions[symbol].get("qty"))
                if qty > 0:
                    orders.append(
                        make_order("sell", symbol, qty, order_number)
                    )
                    order_number += 1
            stopped = True
            pending_buys = None

        if stopped:
            reply = {"type": "reply", "seq": message.get("seq"),
                     "orders": orders}
            print(json.dumps(reply, separators=(",", ":")), flush=True)
            continue

        eligible = (
            seq >= warmup_bars
            and all(len(history[symbol]) >= 25 for symbol in history)
        )
        ranked = []
        if eligible:
            for symbol in sorted(metadata):
                score = score_for(history[symbol])
                if score is not None:
                    ranked.append((score, symbol))
            ranked.sort(key=lambda item: (-item[0], item[1]))
        chosen = [symbol for _, symbol in ranked[:TOP_K]]

        rebalance = eligible and (
            first_rebalance_seq is None
            or (seq - first_rebalance_seq) % REBALANCE_EVERY == 0
        )
        do_buys = False
        if pending_buys is not None:
            chosen = pending_buys
            pending_buys = None
            do_buys = True

        if rebalance and not do_buys:
            if first_rebalance_seq is None:
                first_rebalance_seq = seq
            chosen_set = set(chosen)
            for symbol in sorted(positions):
                position = positions[symbol]
                qty = as_int(position.get("qty"))
                if qty <= 0:
                    continue
                close = history[symbol][-1] if history[symbol] else None
                value = position_value(
                    position, close, metadata[symbol], quote_scale
                )
                if symbol not in chosen_set:
                    sell_qty = qty
                else:
                    target = max(0, equity) * TARGET_BPS // 10000
                    if value <= 0 or value * 10 <= target * 11:
                        continue
                    sell_qty = qty * (value - target) // value
                if sell_qty > 0:
                    orders.append(
                        make_order("sell", symbol, sell_qty, order_number)
                    )
                    order_number += 1

            if orders:
                pending_buys = chosen
            else:
                do_buys = True

        if do_buys:
            for symbol in chosen:
                if symbol not in metadata:
                    continue
                target = max(0, equity) * TARGET_BPS // 10000
                position = positions.get(symbol, {})
                close = history[symbol][-1] if history[symbol] else None
                value = position_value(
                    position, close, metadata[symbol], quote_scale
                )
                deficit = max(0, target - value)
                amount = min(deficit, cash)
                if amount > 0 and amount >= min_notional:
                    orders.append(
                        make_order("buy", symbol, amount, order_number)
                    )
                    order_number += 1
                    cash -= amount

        reply = {"type": "reply", "seq": message.get("seq"),
                 "orders": orders}
        print(json.dumps(reply, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
