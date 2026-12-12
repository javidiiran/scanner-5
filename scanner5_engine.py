#!/usr/bin/env python3
"""Scanner 5 v2: clean, sequential basket-to-signal engine."""
from __future__ import annotations
import math
import time
from typing import Any

import scanner as sc

ENGINE_VERSION = "scanner5-basket-pivot-v2"
BASKET_SIZE = 10
FINAL_WINDOW_MS = 30 * 60 * 1000
BTC_WINDOW_MS = 5 * 60 * 60 * 1000
STAGES = ("macd_1h", "sqzmom_15m", "impulse_signal_slope_5m", "impulse_pivot_1m")
STAGE_LABELS = {
    "macd_1h": "۱) هم‌جهتی MACD یک‌ساعته خود ارز",
    "sqzmom_15m": "۲) الگوی قله/دره چهار میله آخر SQZMOM پانزده‌دقیقه‌ای",
    "impulse_signal_slope_5m": "۳) هم‌جهتی شیب خط سیگنال Impulse MACD پنج‌دقیقه‌ای",
    "impulse_pivot_1m": "۴) چرخش خط سیگنال Impulse MACD یک‌دقیقه‌ای در مهلت ۳۰ دقیقه",
}


def _num(value):
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _ticker_24h_change(ticker, current):
    # Kraken Futures v3 defines change24h as a percentage value (not a fraction).
    for key in ("change24h", "change24hPercent", "percentageChange", "changePercentage", "change24hPct"):
        value = _num(ticker.get(key))
        if value is not None:
            return value
    opening = None
    for key in ("open24h", "openPrice24h", "open"):
        opening = _num(ticker.get(key))
        if opening and opening > 0:
            break
    if opening and current and current > 0:
        return (current / opening - 1.0) * 100.0
    return None


def _daily_change(symbol, ticker):
    current = sc.ticker_price(ticker)
    value = _ticker_24h_change(ticker, current)
    if value is not None:
        return value
    # The Futures ticker contract supplies change24h/open24h. Do not fan out
    # one candle request per market when the shared ticker snapshot is missing.
    return None


def _regular_macd_direction(candles):
    closes = [c.close for c in candles]
    if len(closes) < 40:
        return None
    fast, slow = sc.ema(closes, 12), sc.ema(closes, 26)
    line = [a-b for a, b in zip(fast, slow)]
    signal = sc.ema(line, 9)
    if line[-1] > signal[-1]:
        return "BUY"
    if line[-1] < signal[-1]:
        return "SELL"
    return None


def _linreg_endpoint(values):
    n = len(values)
    if n < 2:
        return None
    xmean = (n - 1) / 2.0
    ymean = sum(values) / n
    denom = sum((i-xmean)**2 for i in range(n))
    if denom == 0:
        return None
    slope = sum((i-xmean)*(values[i]-ymean) for i in range(n)) / denom
    return ymean + slope * ((n - 1) - xmean)


def sqzmom_histogram(candles, length=20):
    """LazyBear-style SQZMOM histogram from fully closed OHLC candles."""
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    closes = [c.close for c in candles]
    out = [None] * len(candles)
    if len(candles) < length:
        return out
    close_sma = sc.sma(closes, length)
    for i in range(length-1, len(candles)):
        hh = max(highs[i-length+1:i+1])
        ll = min(lows[i-length+1:i+1])
        if close_sma[i] is None:
            continue
        baseline = ((hh + ll) / 2.0 + float(close_sma[i])) / 2.0
        source = [closes[j] - (
            (max(highs[j-length+1:j+1]) + min(lows[j-length+1:j+1])) / 2.0
            + float(close_sma[j])
        ) / 2.0 for j in range(i-length+1, i+1) if close_sma[j] is not None]
        if len(source) == length:
            out[i] = _linreg_endpoint(source)
    return out


def _pivot_pattern(values, direction):
    """Four closed values: a clear pivot then two consecutive bars away from it."""
    if len(values) != 4 or any(v is None for v in values):
        return False
    a, b, c, d = [float(v) for v in values]
    if direction == "BUY":
        return b < a and c > b and d > c
    return b > a and c < b and d < c


def _impulse_signal_line(candles):
    _, signal = sc.impulse(candles)
    return signal


def _stage_record(result, name, passed, **details):
    result.setdefault("filter_trace", {})[name] = {
        "entered": True, "passed": bool(passed), **details
    }


def _btc_gate():
    now_ms = int(time.time() * 1000)
    btc_1h = sc.fetch_candles("PF_XBTUSD", "1h")
    cross = sc.last_closed_cross(btc_1h)
    if not cross:
        return None, {"active": False, "reason": "BTC 1h Impulse MACD cross not found"}
    # A cross is confirmed at the close of its candle, not at candle open.
    cross_confirmed_ms = int(cross["time"]) + 60 * 60 * 1000
    elapsed = now_ms - cross_confirmed_ms
    if elapsed < 0 or elapsed >= BTC_WINDOW_MS:
        return None, {"active": False, "reason": "BTC cross is outside the strict five-hour window",
                      "direction": cross["direction"], "elapsed_ms": elapsed}
    btc_15m = sc.fetch_candles("PF_XBTUSD", "15m")
    btc_box = sc.latest_confirmed_smc_box(btc_15m)
    # Re-check the strict window after SMC retrieval; do not activate on a
    # cross that expired while the gate's market data was being fetched.
    elapsed = int(time.time() * 1000) - cross_confirmed_ms
    if elapsed < 0 or elapsed >= BTC_WINDOW_MS:
        return None, {"active": False, "reason": "BTC cross is outside the strict five-hour window",
                      "direction": cross["direction"], "elapsed_ms": elapsed}
    expected = 1 if cross["direction"] == "BUY" else -1
    if btc_box is None or btc_box.get("bias") != expected:
        return None, {"active": False, "reason": "latest closed BTC 15m SMC box is not aligned",
                      "direction": cross["direction"], "btc_smc": btc_box,
                      "elapsed_ms": elapsed}
    return {
        "direction": cross["direction"], "cross": cross,
        "cross_confirmed_ms": cross_confirmed_ms,
        "elapsed_ms": elapsed, "btc_smc": btc_box,
    }, {"active": True, "direction": cross["direction"],
        "elapsed_ms": elapsed, "btc_smc": btc_box}


def _select_basket(direction, tickers, excluded):
    symbols = sc.get_instruments()
    ranked = []
    errors = []
    for symbol in symbols:
        if symbol in ("PF_XBTUSD", "PF_XAUTUSD") or symbol in excluded:
            continue
        ticker = tickers.get(symbol)
        if not isinstance(ticker, dict) or not ticker:
            errors.append((symbol, "ticker snapshot missing"))
            continue
        try:
            change = _daily_change(symbol, ticker)
            if change is None:
                errors.append((symbol, "24h percentage change unavailable"))
                continue
            if direction == "BUY" and change <= 0:
                continue
            if direction == "SELL" and change >= 0:
                continue
            ranked.append((symbol, float(change)))
        except Exception as exc:
            errors.append((symbol, str(exc)))
    ranked.sort(key=lambda item: item[1], reverse=(direction == "BUY"))
    return ranked[:BASKET_SIZE], errors


def _new_cycle_result(symbol, daily_change, entered_at_ms, direction):
    return {
        "symbol": symbol, "direction": direction,
        "daily_change": daily_change, "basket_entered_at_ms": entered_at_ms,
        "filter_trace": {}, "confirmed": False,
    }


def run_engine_cycle(state, tickers=None):
    """Run BTC gate, daily-mover basket, and the four filters as one real funnel."""
    tickers = tickers if isinstance(tickers, dict) else sc.get_tickers()
    state = state if isinstance(state, dict) else {}
    gate, gate_report = _btc_gate()
    if gate is None:
        summary = {
            "report_version": "scanner5-four-stage-v1", "gate": gate_report,
            "basket_size": 0, "funnel": {name: {"entered": 0, "passed": 0, "rejected": 0}
                                        for name in STAGES},
            "final_pass": 0, "confirmed_signals": 0, "chain_valid": True,
        }
        state["last_filter_report"] = summary
        state["last_basket"] = []
        state["basket_entries"] = {}
        state["last_data_errors"] = 0
        state["last_symbols_scanned"] = 0
        state["last_signals_count"] = 0
        return state, [], [], summary, gate_report

    direction = gate["direction"]
    excluded = set(state.get("excluded_symbols", []))
    ranked, ranking_errors = _select_basket(direction, tickers, excluded)
    if not ranked and ranking_errors:
        # A failed/missing shared ticker snapshot is not evidence that every
        # symbol left the basket. Preserve per-symbol entry clocks until market
        # data recovers, but do not scan or publish a stale basket as current.
        summary = {
            "report_version": "scanner5-four-stage-v1",
            "gate": gate_report,
            "basket_size": 0,
            "ranking_errors": len(ranking_errors),
            "filter_data_errors": 0,
            "data_errors": len(ranking_errors),
            "eligible_filter_input": 0,
            "already_signaled_in_basket": 0,
            "market_data_unavailable": True,
            "funnel": {name: {"entered": 0, "passed": 0, "rejected": 0} for name in STAGES},
            "final_pass": 0,
            "confirmed_signals": 0,
            "chain_valid": True,
        }
        state["last_filter_report"] = summary
        state["last_basket"] = []
        state["last_data_errors"] = len(ranking_errors)
        state["last_symbols_scanned"] = 0
        state["last_signals_count"] = 0
        return state, [], [], summary, gate_report

    basket_now_ms = int(time.time() * 1000)
    old_entries = state.get("basket_entries", {})
    if not isinstance(old_entries, dict):
        old_entries = {}
    new_entries = {}
    basket = []
    results = {}
    for symbol, change in ranked:
        previous = old_entries.get(symbol, {})
        if previous.get("direction") == direction and previous.get("entered_at_ms"):
            entered_at = int(previous["entered_at_ms"])
        else:
            entered_at = basket_now_ms
        new_entries[symbol] = {"entered_at_ms": entered_at, "direction": direction}
        basket.append({"symbol": symbol, "daily_change": change,
                       "entered_at_ms": entered_at,
                       "elapsed_ms": max(0, basket_now_ms-entered_at)})
        results[symbol] = _new_cycle_result(symbol, change, entered_at, direction)
    state["basket_entries"] = new_entries
    state["last_basket"] = basket
    state["last_basket_at_ms"] = basket_now_ms
    state["last_basket_direction"] = direction

    counts = {name: {"entered": 0, "passed": 0, "rejected": 0} for name in STAGES}
    emitted_keys = set(state.get("emitted_cross_keys", []))
    cross_time_ms = int(gate["cross"]["time"])
    current = [
        symbol for symbol, item in results.items()
        if f"{symbol}|{direction}|{item['basket_entered_at_ms']}|{cross_time_ms}|{ENGINE_VERSION}" not in emitted_keys
    ]
    already_signaled = len(results) - len(current)
    initial_filter_input = len(current)
    stage_data_errors = 0

    # Stage 1: the asset's own 1h regular MACD direction.
    next_symbols = []
    for symbol in current:
        item = results[symbol]
        counts["macd_1h"]["entered"] += 1
        error = None
        try:
            candles = sc.fetch_candles(symbol, "1h")
            actual = _regular_macd_direction(candles)
        except Exception as exc:
            actual = None
            error = str(exc)
        if error:
            stage_data_errors += 1
        passed = actual == direction
        _stage_record(item, "macd_1h", passed, observed=actual, error=error)
        if passed:
            counts["macd_1h"]["passed"] += 1
            next_symbols.append(symbol)
    counts["macd_1h"]["rejected"] = counts["macd_1h"]["entered"]-counts["macd_1h"]["passed"]
    current = next_symbols

    # Stage 2: the last four SQZMOM histogram tips must form the requested pivot.
    next_symbols = []
    for symbol in current:
        item = results[symbol]
        counts["sqzmom_15m"]["entered"] += 1
        error = None
        try:
            candles = sc.fetch_candles(symbol, "15m")
            histogram = sqzmom_histogram(candles)
            pattern = _pivot_pattern(histogram[-4:], direction)
            last_four = histogram[-4:] if len(histogram) >= 4 else []
        except Exception as exc:
            pattern = False
            last_four = []
            error = str(exc)
        if error:
            stage_data_errors += 1
        _stage_record(item, "sqzmom_15m", pattern, last_four=last_four, error=error)
        if pattern:
            counts["sqzmom_15m"]["passed"] += 1
            next_symbols.append(symbol)
    counts["sqzmom_15m"]["rejected"] = counts["sqzmom_15m"]["entered"]-counts["sqzmom_15m"]["passed"]
    current = next_symbols

    # Stage 3: 5m Impulse MACD Signal line slope aligns with the BTC direction.
    next_symbols = []
    expected = 1 if direction == "BUY" else -1
    for symbol in current:
        item = results[symbol]
        counts["impulse_signal_slope_5m"]["entered"] += 1
        error = None
        try:
            candles = sc.fetch_candles(symbol, "5m")
            line = _impulse_signal_line(candles)
            slope = (1 if line[-1] > line[-2] else -1 if line[-1] < line[-2] else 0) if len(line) >= 2 and line[-1] is not None and line[-2] is not None else 0
        except Exception as exc:
            slope = 0
            error = str(exc)
        if error:
            stage_data_errors += 1
        passed = slope == expected
        _stage_record(item, "impulse_signal_slope_5m", passed, slope=slope, error=error)
        if passed:
            counts["impulse_signal_slope_5m"]["passed"] += 1
            next_symbols.append(symbol)
    counts["impulse_signal_slope_5m"]["rejected"] = counts["impulse_signal_slope_5m"]["entered"]-counts["impulse_signal_slope_5m"]["passed"]
    current = next_symbols

    # Stage 4: wait for a 1m Impulse Signal-line pivot. The 30m clock is
    # checked after candle retrieval, and the signal price is fetched live
    # only when the pivot is confirmed.
    signals = []
    next_symbols = []
    for symbol in current:
        item = results[symbol]
        counts["impulse_pivot_1m"]["entered"] += 1
        entered_at_ms = int(item["basket_entered_at_ms"])
        error = None
        try:
            candles = sc.fetch_candles(symbol, "1m")
            line = _impulse_signal_line(candles)
            pattern = _pivot_pattern(line[-4:], direction)
            last_four = line[-4:] if len(line) >= 4 else []
        except Exception as exc:
            candles = []
            pattern = False
            last_four = []
            error = str(exc)
        confirmation_time_ms = int(time.time() * 1000)
        elapsed = max(0, confirmation_time_ms-entered_at_ms)
        within_window = elapsed < FINAL_WINDOW_MS

        live_ticker = None
        signal_price = None
        price_error = None
        if within_window and pattern and not error:
            try:
                latest_tickers = sc.get_tickers(symbol)
                live_ticker = latest_tickers.get(symbol, {})
                signal_price = sc.last_trade_price(live_ticker)
                if signal_price is None:
                    price_error = "latest Futures last-trade price unavailable"
            except Exception as exc:
                price_error = str(exc)
            # Include the live ticker request in the 30m deadline.
            confirmation_time_ms = int(time.time() * 1000)
            elapsed = max(0, confirmation_time_ms-entered_at_ms)
            within_window = elapsed < FINAL_WINDOW_MS

        if error or price_error:
            stage_data_errors += 1
        passed = within_window and pattern and not error and signal_price is not None
        _stage_record(
            item, "impulse_pivot_1m", passed,
            elapsed_ms=elapsed,
            remaining_ms=max(0, FINAL_WINDOW_MS-elapsed),
            last_four=last_four,
            error=error or price_error,
            reason=(
                "expired" if not within_window else
                "data_error" if error else
                "signal_price_unavailable" if price_error or (pattern and signal_price is None) else
                "pivot_not_confirmed" if not pattern else
                "confirmed"
            ),
        )
        if passed:
            counts["impulse_pivot_1m"]["passed"] += 1
            item["confirmed"] = True
            item["price"] = signal_price
            item["signal_time_ms"] = confirmation_time_ms
            item["signal_price"] = signal_price
            item["signal_price_last_time"] = live_ticker.get("lastTime")
            item["cross_time_ms"] = int(gate["cross"]["time"])
            item["btc_cross_confirmed_ms"] = gate["cross_confirmed_ms"]
            item["btc_smc"] = gate["btc_smc"]
            item["engine_version"] = ENGINE_VERSION
            signals.append(item)
        else:
            next_symbols.append(symbol)
    counts["impulse_pivot_1m"]["rejected"] = counts["impulse_pivot_1m"]["entered"]-counts["impulse_pivot_1m"]["passed"]

    chain_valid = (
        counts["macd_1h"]["passed"] == counts["sqzmom_15m"]["entered"]
        and counts["sqzmom_15m"]["passed"] == counts["impulse_signal_slope_5m"]["entered"]
        and counts["impulse_signal_slope_5m"]["passed"] == counts["impulse_pivot_1m"]["entered"]
    )
    summary = {
        "report_version": "scanner5-four-stage-v1",
        "gate": gate_report, "basket_size": len(basket),
        "ranking_errors": len(ranking_errors),
        "filter_data_errors": stage_data_errors,
        "data_errors": len(ranking_errors) + stage_data_errors,
        "eligible_filter_input": initial_filter_input,
        "already_signaled_in_basket": already_signaled,
        "funnel": counts,
        "final_pass": counts["impulse_pivot_1m"]["passed"],
        "confirmed_signals": len(signals), "chain_valid": chain_valid,
        "chain_checks": {
            "basket_to_macd": counts["macd_1h"]["entered"] + already_signaled == len(basket),
            "macd_to_sqzmom": counts["macd_1h"]["passed"] == counts["sqzmom_15m"]["entered"],
            "sqzmom_to_impulse5m": counts["sqzmom_15m"]["passed"] == counts["impulse_signal_slope_5m"]["entered"],
            "impulse5m_to_impulse1m": counts["impulse_signal_slope_5m"]["passed"] == counts["impulse_pivot_1m"]["entered"],
            "last_stage_to_signals": counts["impulse_pivot_1m"]["passed"] == len(signals),
        },
        "stage_labels": STAGE_LABELS,
        "direction": direction,
        "btc_cross_time_ms": int(gate["cross"]["time"]),
    }
    summary["chain_valid"] = all(summary["chain_checks"].values())
    state["last_filter_report"] = summary
    state["last_symbols_scanned"] = counts["macd_1h"]["entered"]
    state["last_data_errors"] = len(ranking_errors) + stage_data_errors
    state["last_signals_count"] = len(signals)
    state["last_cycle_at_ms"] = int(time.time() * 1000)
    state["last_basket"] = basket
    return state, signals, basket, summary, gate_report


def remove_from_basket(state, symbol):
    symbol = str(symbol).upper()
    excluded = set(state.get("excluded_symbols", []))
    excluded.add(symbol)
    state["excluded_symbols"] = sorted(excluded)
    times = state.get("excluded_symbols_at_ms", {})
    if not isinstance(times, dict):
        times = {}
    times[symbol] = int(time.time() * 1000)
    state["excluded_symbols_at_ms"] = times
    entries = state.get("basket_entries", {})
    if isinstance(entries, dict):
        entries.pop(symbol, None)
        state["basket_entries"] = entries
    state["last_basket"] = [x for x in state.get("last_basket", [])
                            if str(x.get("symbol", "")).upper() != symbol]
    return state
