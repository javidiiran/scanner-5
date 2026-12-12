#!/usr/bin/env python3
"""Scanner 5 v2: clean, sequential basket-to-signal engine."""
from __future__ import annotations
import math
import time
from typing import Any

import scanner as sc

ENGINE_VERSION = "scanner5-basket-pivot-v2"
BASKET_SIZE = 10
SIX_HOUR_MS = 6 * 60 * 60 * 1000
SIX_HOUR_BATCH_SIZE = 6
SIX_HOUR_CACHE_RETRIES = 3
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


def _aggregate_six_hour_candles(hourly_candles, now_ms=None):
    """Aggregate complete UTC-aligned groups of six closed 1h candles."""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    grouped = {}
    for candle in hourly_candles:
        stamp = int(candle.time)
        if stamp % 3_600_000:
            continue
        bucket = (stamp // SIX_HOUR_MS) * SIX_HOUR_MS
        if bucket + SIX_HOUR_MS > now_ms:
            continue
        grouped.setdefault(bucket, {})[stamp] = candle
    output = []
    for bucket in sorted(grouped):
        hours = grouped[bucket]
        expected = [bucket + i * 3_600_000 for i in range(6)]
        if any(stamp not in hours for stamp in expected):
            continue
        bars = [hours[stamp] for stamp in expected]
        output.append(sc.Candle(
            bucket, bars[0].open, max(x.high for x in bars),
            min(x.low for x in bars), bars[-1].close,
            sum(x.volume for x in bars),
        ))
    return output


def _adx_er_metrics(candles, length=14):
    """Return Wilder ADX/DI and signed Kaufman ER from closed 6h bars."""
    n = len(candles)
    if n < 2 * length + 1:
        return None
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    tr = [0.0] * n
    for i in range(1, n):
        up = candles[i].high - candles[i-1].high
        down = candles[i-1].low - candles[i].low
        plus_dm[i] = up if up > down and up > 0 else 0.0
        minus_dm[i] = down if down > up and down > 0 else 0.0
        tr[i] = max(
            candles[i].high-candles[i].low,
            abs(candles[i].high-candles[i-1].close),
            abs(candles[i].low-candles[i-1].close),
        )
    sm_tr = [None] * n
    sm_plus = [None] * n
    sm_minus = [None] * n
    first = length
    sm_tr[first] = sum(tr[1:first+1])
    sm_plus[first] = sum(plus_dm[1:first+1])
    sm_minus[first] = sum(minus_dm[1:first+1])
    for i in range(first+1, n):
        sm_tr[i] = sm_tr[i-1] - sm_tr[i-1]/length + tr[i]
        sm_plus[i] = sm_plus[i-1] - sm_plus[i-1]/length + plus_dm[i]
        sm_minus[i] = sm_minus[i-1] - sm_minus[i-1]/length + minus_dm[i]
    dx = [None] * n
    pdi = [None] * n
    mdi = [None] * n
    for i in range(first, n):
        if not sm_tr[i]:
            continue
        pdi[i] = 100.0 * sm_plus[i] / sm_tr[i]
        mdi[i] = 100.0 * sm_minus[i] / sm_tr[i]
        denom = pdi[i] + mdi[i]
        dx[i] = 100.0 * abs(pdi[i]-mdi[i]) / denom if denom else 0.0
    seed = 2*length-1
    if any(v is None for v in dx[first:seed+1]):
        return None
    adx = sum(dx[first:seed+1]) / length
    for i in range(seed+1, n):
        adx = (adx*(length-1)+dx[i])/length
    net = candles[-1].close-candles[-1-length].close
    path = sum(abs(candles[i].close-candles[i-1].close)
               for i in range(n-length, n))
    er = net/path if path > 0 else 0.0
    plus_now = float(pdi[-1] or 0.0)
    minus_now = float(mdi[-1] or 0.0)
    direction = (
        "BUY" if er > 0 and plus_now > minus_now else
        "SELL" if er < 0 and minus_now > plus_now else None
    )
    return {
        "adx": float(adx), "plus_di": plus_now, "minus_di": minus_now,
        "er": float(er), "score": float(adx * abs(er)),
        "direction": direction,
    }


def _six_hour_metrics(candles_6h):
    if len(candles_6h) < 2:
        return None
    previous = candles_6h[-2].close
    current = candles_6h[-1].close
    if previous <= 0:
        return None
    change = (current / previous - 1.0) * 100.0
    trend = _adx_er_metrics(candles_6h)
    if trend is None:
        return None
    return {"six_hour_change": float(change), **trend}


def _refresh_six_hour_universe(state, excluded):
    """Refresh six-hour closed-candle metrics in small batches, cached per UTC 6h bar."""
    now_ms = int(time.time() * 1000)
    bucket_start = (now_ms // SIX_HOUR_MS) * SIX_HOUR_MS - SIX_HOUR_MS
    universe = [
        symbol for symbol in sc.get_instruments()
        if symbol not in ("PF_XBTUSD", "PF_XAUTUSD") and symbol not in excluded
    ]
    cache = state.get("six_hour_universe_cache")
    if not isinstance(cache, dict) or int(cache.get("bucket_start_ms", 0) or 0) != bucket_start:
        cache = {
            "bucket_start_ms": bucket_start,
            "metrics": {},
            "pending": list(universe),
            "attempts": {},
            "failed": [],
            "complete": False,
        }
    else:
        metrics = cache.setdefault("metrics", {})
        pending = cache.setdefault("pending", [])
        queued = set(pending)
        for symbol in universe:
            if symbol not in metrics and symbol not in queued and symbol not in cache.get("failed", []):
                pending.append(symbol)
                queued.add(symbol)

    metrics = cache.setdefault("metrics", {})
    pending = cache.setdefault("pending", [])
    attempts = cache.setdefault("attempts", {})
    failed = cache.setdefault("failed", [])
    batch = pending[:SIX_HOUR_BATCH_SIZE]
    del pending[:len(batch)]
    errors = 0
    for symbol in batch:
        try:
            hourly = sc.fetch_candles(symbol, "1h")
            six_hour = _aggregate_six_hour_candles(hourly, now_ms)
            result = _six_hour_metrics(six_hour)
            if result is None:
                raise ValueError("insufficient closed 6h candles for ADX(14)/ER(14)")
            metrics[symbol] = result
            attempts.pop(symbol, None)
        except Exception as exc:
            errors += 1
            count = int(attempts.get(symbol, 0) or 0) + 1
            attempts[symbol] = count
            if count < SIX_HOUR_CACHE_RETRIES:
                pending.append(symbol)
            else:
                failed.append(symbol)
                LOG = getattr(sc, "LOG", None)
                if LOG:
                    LOG.warning("Six-hour ranking data unavailable for %s after %d attempts: %s",
                                symbol, count, exc)
    cache["complete"] = not pending
    cache["last_batch_at_ms"] = now_ms
    cache["last_batch_errors"] = errors
    cache["failed"] = sorted(set(failed))
    state["six_hour_universe_cache"] = cache
    return cache


def _select_allowed_baskets(direction, metrics, excluded):
    movers = []
    adx_er = []
    for symbol, values in metrics.items():
        if symbol in excluded or not isinstance(values, dict):
            continue
        change = _num(values.get("six_hour_change"))
        score = _num(values.get("score"))
        er = _num(values.get("er"))
        adx = _num(values.get("adx"))
        if change is not None:
            if direction == "BUY" and change > 0:
                movers.append((symbol, change, values))
            elif direction == "SELL" and change < 0:
                movers.append((symbol, change, values))
        if (values.get("direction") == direction and score is not None
                and er is not None and adx is not None):
            adx_er.append((symbol, score, values))
    movers.sort(key=lambda x: x[1], reverse=(direction == "BUY"))
    adx_er.sort(key=lambda x: x[1], reverse=True)
    return movers[:BASKET_SIZE], adx_er[:BASKET_SIZE]


def _new_cycle_result(symbol, metrics, entered_at_ms, direction, sources):
    return {
        "symbol": symbol, "direction": direction,
        "six_hour_change": metrics.get("six_hour_change"),
        "adx": metrics.get("adx"), "plus_di": metrics.get("plus_di"),
        "minus_di": metrics.get("minus_di"), "er": metrics.get("er"),
        "adx_er_score": metrics.get("score"),
        "basket_sources": list(sources),
        "basket_entered_at_ms": entered_at_ms,
        "filter_trace": {}, "confirmed": False,
    }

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
    """Run BTC gate, union of two six-hour baskets, and the four-stage funnel."""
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
    try:
        cache = _refresh_six_hour_universe(state, excluded)
    except Exception as exc:
        cache = {"complete": False, "metrics": {}, "pending": [],
                 "failed": [], "last_batch_errors": 1}
        state["six_hour_universe_cache"] = cache
        gate_report = {**gate_report, "basket_data_error": str(exc)}
    if not cache.get("complete"):
        summary = {
            "report_version": "scanner5-four-stage-v1", "gate": gate_report,
            "basket_size": 0, "six_hour_cache_complete": False,
            "six_hour_pending": len(cache.get("pending", [])),
            "six_hour_failed": len(cache.get("failed", [])),
            "six_hour_refresh_errors": int(cache.get("last_batch_errors", 0) or 0),
            "mover_basket_size": 0, "adx_er_basket_size": 0,
            "funnel": {name: {"entered": 0, "passed": 0, "rejected": 0}
                       for name in STAGES},
            "final_pass": 0, "confirmed_signals": 0, "chain_valid": True,
            "market_data_refreshing": True,
        }
        state["last_filter_report"] = summary
        state["last_basket"] = []
        state["last_data_errors"] = int(cache.get("last_batch_errors", 0) or 0)
        state["last_symbols_scanned"] = 0
        state["last_signals_count"] = 0
        return state, [], [], summary, gate_report

    mover_ranked, adx_er_ranked = _select_allowed_baskets(
        direction, cache.get("metrics", {}), excluded
    )
    union = {}
    for symbol, change, values in mover_ranked:
        union[symbol] = {
            "metrics": values,
            "sources": ["6H_MOVERS"],
        }
    for symbol, score, values in adx_er_ranked:
        if symbol in union:
            union[symbol]["sources"].append("6H_ADX_ER")
        else:
            union[symbol] = {
                "metrics": values,
                "sources": ["6H_ADX_ER"],
            }

    basket_now_ms = int(time.time() * 1000)
    old_entries = state.get("basket_entries", {})
    if not isinstance(old_entries, dict):
        old_entries = {}
    new_entries = {}
    basket = []
    results = {}
    for symbol, selection in union.items():
        values = selection["metrics"]
        previous = old_entries.get(symbol, {})
        if previous.get("direction") == direction and previous.get("entered_at_ms"):
            entered_at = int(previous["entered_at_ms"])
        else:
            entered_at = basket_now_ms
        new_entries[symbol] = {"entered_at_ms": entered_at, "direction": direction}
        entry = {
            "symbol": symbol,
            "six_hour_change": values.get("six_hour_change"),
            "adx": values.get("adx"),
            "er": values.get("er"),
            "adx_er_score": values.get("score"),
            "plus_di": values.get("plus_di"),
            "minus_di": values.get("minus_di"),
            "basket_sources": list(selection["sources"]),
            "entered_at_ms": entered_at,
            "elapsed_ms": max(0, basket_now_ms-entered_at),
        }
        basket.append(entry)
        results[symbol] = _new_cycle_result(
            symbol, values, entered_at, direction, selection["sources"]
        )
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
        "mover_basket_size": len(mover_ranked),
        "adx_er_basket_size": len(adx_er_ranked),
        "six_hour_cache_complete": True,
        "six_hour_failed_symbols": len(cache.get("failed", [])),
        "ranking_errors": len(cache.get("failed", [])),
        "filter_data_errors": stage_data_errors,
        "data_errors": len(cache.get("failed", [])) + stage_data_errors,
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
        "six_hour_bucket_start_ms": cache.get("bucket_start_ms"),
        "directional_adx_er_formula": "ADX(14) * abs(ER(14)); DI direction and signed ER must both align with BTC",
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
