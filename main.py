# Rank symbols by negative 24-bar return, then rebalance toward the top three.
#!/usr/bin/env python3
"""Deterministic paper trader for agent-fun/bars-replay/v1."""

import json
import sys

TOP_K = 3
TARGET_BPS = 2400
REBALANCE_EVERY = 12
LOOKBACK = 24
MAX_SLIPPAGE_BPS = 1000


def integer(value, default=0):
    """Parse an integer protocol value, falling back safely if malformed."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def mapping(value):
    """Return a dictionary or an empty mapping for malformed input."""
    return value if isinstance(value, dict) else {}


def score_for(closes):
    """Score a symbol by negative 24-bar return when a usable base exists."""
    if not closes:
        return None
    current = closes[-1]
    if current is None or current <= 0:
        return None

    base_index = len(closes) - 1 - LOOKBACK
    base = None
    if base_index >= 0:
        candidate = closes[base_index]
        if candidate is not None and candidate > 0:
            base = candidate

    # For a shorter history, or missing lookback close, use earliest valid close.
    if base is None:
        base = next((value for value in closes
                     if value is not None and value > 0), None)
    if base is None:
        return None
    return -(current / base - 1.0)


def recent_mean(closes):
    """Average the last up-to-24 non-missing closes."""
    values = [value for value in closes[-LOOKBACK:] if value is not None]
    if not values:
        return None
    return sum(values) / len(values)


def position_value(qty, close, qty_scale, price_scale, quote_scale):
    """Convert integer quantity and price units into integer quote units."""
    if qty <= 0 or close is None or close <= 0:
        return 0
    denominator = 10 ** (qty_scale + price_scale)
    if denominator <= 0:
        return 0
    return qty * close * (10 ** quote_scale) // denominator


def main():
    symbols = {}
    histories = {}
    latest = {}
    quote_scale = 0
    min_notional = 0
    warmup_bars = 0
    batch_count = 0
    last_rebalance_count = None
    order_number = 0
    peak_equity = None
    stopped = False
    pending_buys = None

    def new_client_id():
        nonlocal order_number
        order_number += 1
        return "o" + str(order_number)

    for raw_line in sys.stdin:
        try:
            message = json.loads(raw_line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(message, dict):
            continue

        message_type = message.get("type")
        if message_type == "done":
            return

        if message_type == "hello":
            warmup_bars = max(0, integer(message.get("warmup_bars", 0)))
            capital = mapping(message.get("capital"))
            quote_scale = max(0, integer(capital.get("quote_scale", 0)))
            fees = mapping(message.get("fees"))
            min_notional = max(
                0, integer(fees.get("min_notional_quote_units", 0))
            )

            listed_symbols = message.get("symbols", [])
            if isinstance(listed_symbols, list):
                for entry in listed_symbols:
                    entry = mapping(entry)
                    symbol = entry.get("symbol")
                    if not isinstance(symbol, str) or not symbol:
                        continue
                    symbols[symbol] = {
                        "qty_scale": max(0, integer(entry.get("qty_scale", 0))),
                        "price_scale": max(
                            0, integer(entry.get("price_scale", 0))
                        ),
                    }
                    histories[symbol] = []
                    latest[symbol] = None
            continue

        if message_type != "batch":
            continue

        seq = message.get("seq")
        batch_count += 1

        # Append the current close for present symbols and carry forward absent ones.
        seen = set()
        bars = message.get("bars", [])
        if isinstance(bars, list):
            for raw_bar in bars:
                bar = mapping(raw_bar)
                symbol = bar.get("symbol")
                if symbol not in symbols:
                    continue
                parsed_close = integer(bar.get("c"), -1)
                close = parsed_close if parsed_close >= 0 else None
                latest[symbol] = close
                histories[symbol].append(close)
                seen.add(symbol)
        for symbol in symbols:
            if symbol not in seen:
                histories[symbol].append(latest[symbol])

        account = mapping(message.get("account"))
        equity = max(0, integer(account.get("equity_quote_units", 0)))
        cash = max(0, integer(account.get("cash_quote_units", 0)))
        if peak_equity is None or equity > peak_equity:
            peak_equity = equity

        positions = {}
        raw_positions = account.get("positions", [])
        if isinstance(raw_positions, list):
            for raw_position in raw_positions:
                position = mapping(raw_position)
                symbol = position.get("symbol")
                if symbol in symbols:
                    positions[symbol] = max(0, integer(position.get("qty", 0)))

        orders = []
        held = [symbol for symbol, qty in positions.items() if qty > 0]

        # On crossing the 18% drawdown threshold, liquidate once and stop.
        if (not stopped and peak_equity is not None and peak_equity > 0
                and equity * 10000 < peak_equity * 8200 and held):
            for symbol in sorted(held):
                orders.append({
                    "side": "sell",
                    "client_id": new_client_id(),
                    "symbol": symbol,
                    "qty": str(positions[symbol]),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
            stopped = True
            pending_buys = None

        elif stopped:
            pass

        # Sell proceeds are never assumed available until a later batch.
        elif pending_buys is not None:
            chosen = pending_buys
            pending_buys = None
            append_buys(
                orders, chosen, positions, latest, symbols,
                quote_scale, equity, cash, min_notional, new_client_id
            )

        else:
            eligible = (
                integer(seq, -1) >= warmup_bars
                and all(len(histories[symbol]) >= 25 for symbol in symbols)
                and (
                    last_rebalance_count is None
                    or batch_count - last_rebalance_count >= REBALANCE_EVERY
                )
            )
            if eligible:
                ranked = []
                for symbol in symbols:
                    score = score_for(histories[symbol])
                    if score is not None:
                        ranked.append((score, symbol))
                ranked.sort(key=lambda item: (-item[0], item[1]))
                chosen = [symbol for _, symbol in ranked[:TOP_K]]
                chosen_set = set(chosen)
                last_rebalance_count = batch_count

                target = equity * TARGET_BPS // 10000
                for symbol in sorted(held):
                    qty = positions[symbol]
                    if symbol not in chosen_set:
                        orders.append({
                            "side": "sell",
                            "client_id": new_client_id(),
                            "symbol": symbol,
                            "qty": str(qty),
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        })
                        continue

                    info = symbols[symbol]
                    value = position_value(
                        qty, latest[symbol], info["qty_scale"],
                        info["price_scale"], quote_scale
                    )
                    if value > target * 110 // 100 and value > 0:
                        excess_qty = qty * (value - target) // value
                        if excess_qty > 0:
                            orders.append({
                                "side": "sell",
                                "client_id": new_client_id(),
                                "symbol": symbol,
                                "qty": str(excess_qty),
                                "max_slippage_bps": MAX_SLIPPAGE_BPS,
                            })

                if orders:
                    pending_buys = chosen
                else:
                    append_buys(
                        orders, chosen, positions, latest, symbols,
                        quote_scale, equity, cash, min_notional, new_client_id
                    )

        reply = {"type": "reply", "seq": seq, "orders": orders}
        sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
        sys.stdout.flush()


def append_buys(orders, chosen, positions, latest, symbols, quote_scale,
                equity, cash, min_notional, new_client_id):
    """Buy affordable target deficits, tracking available cash across orders."""
    target = equity * TARGET_BPS // 10000
    cash_remaining = cash
    for symbol in sorted(chosen):
        info = symbols[symbol]
        value = position_value(
            positions.get(symbol, 0), latest.get(symbol),
            info["qty_scale"], info["price_scale"], quote_scale
        )
        deficit = target - value
        amount = min(deficit, cash_remaining)
        if amount <= 0 or amount < min_notional:
            continue
        orders.append({
            "side": "buy",
            "client_id": new_client_id(),
            "symbol": symbol,
            "notional_quote_units": str(amount),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        })
        cash_remaining -= amount


if __name__ == "__main__":
    main()
