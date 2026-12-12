import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import scanner
import scanner5_engine as engine
from scanner5_continuous import TelegramControl


def sample_candles(count=300):
    return [
        scanner.Candle(
            i * 60_000,
            100.0 + i * 0.01,
            101.0 + i * 0.01,
            99.0 + i * 0.01,
            100.5 + i * 0.01,
            1000.0,
        )
        for i in range(count)
    ]


class Scanner5EngineTests(unittest.TestCase):
    def setUp(self):
        self.candles = sample_candles()

    def patch_market(self):
        stack = [
            patch.object(scanner, "fetch_candles", return_value=self.candles),
            patch.object(scanner, "last_closed_cross", return_value={
                "direction": "BUY",
                "time": int(time.time() * 1000) - 2 * 60 * 60 * 1000,
                "index": len(self.candles) - 1,
            }),
            patch.object(engine, "_btc_smc_confirmation", return_value={"bias": 1, "box_low": 99.0, "box_high": 100.0}),
            patch.object(scanner, "send_text", return_value=True),
            patch.object(scanner, "get_instruments", return_value=[
                "PF_XBTUSD", "PF_XAUTUSD", "PF_TEST",
            ]),
            patch.object(scanner, "get_tickers", return_value={
                "PF_TEST": {"last":"110", "lastTime":"2026-12-12T16:00:00.000Z"}
            }),
            patch.object(engine, "_refresh_six_hour_universe", return_value={
                "complete": True, "bucket_start_ms": 1, "failed": [],
                "metrics": {"PF_TEST": {
                    "six_hour_change": 10.0, "adx": 32.0, "plus_di": 28.0,
                    "minus_di": 12.0, "er": 0.5, "score": 16.0, "direction": "BUY"
                }}
            }),
            patch.object(engine, "_regular_macd_direction", return_value="BUY"),
            patch.object(engine, "sqzmom_histogram",
                         return_value=[None] * 296 + [4.0, 2.0, 3.0, 5.0]),
            patch.object(engine, "_impulse_signal_line",
                         return_value=[None] * 296 + [4.0, 2.0, 3.0, 5.0]),
        ]
        for item in stack:
            item.start()
            self.addCleanup(item.stop)

    def test_pivot_patterns_are_directional_and_non_monotonic(self):
        self.assertTrue(engine._pivot_pattern([4, 2, 3, 5], "BUY"))
        self.assertTrue(engine._pivot_pattern([2, 4, 3, 1], "SELL"))
        self.assertFalse(engine._pivot_pattern([1, 2, 3, 4], "BUY"))
        self.assertFalse(engine._pivot_pattern([4, 3, 2, 1], "SELL"))
        self.assertFalse(engine._pivot_pattern([1, 2, 3], "BUY"))

    def test_btc_smc_accepts_existing_aligned_box_but_requires_breakout_for_new_box(self):
        import scanner5_display as display
        candles = [
            scanner.Candle(0, 98, 99, 97, 98.5, 1),
            scanner.Candle(900_000, 99, 100, 98, 99.5, 1),
            scanner.Candle(1_800_000, 100, 102, 99, 101, 1),
        ]

        existing = SimpleNamespace(
            bias=1, created_index=0, bar_high=100, bar_low=98
        )
        with patch.object(display, "_smc_build_order_blocks",
                          side_effect=lambda cs, length, kind, return_latest:
                          [(kind, existing)] if kind == "internal" else []):
            result = engine._btc_smc_confirmation(candles, "BUY", 900_000)
        self.assertEqual(result["confirmation_type"], "preexisting_aligned_box")

        newly_formed = SimpleNamespace(
            bias=1, created_index=1, bar_high=100, bar_low=98
        )
        with patch.object(display, "_smc_build_order_blocks",
                          side_effect=lambda cs, length, kind, return_latest:
                          [(kind, newly_formed)] if kind == "internal" else []):
            result = engine._btc_smc_confirmation(candles, "BUY", 900_000)
        self.assertEqual(result["confirmation_type"], "new_box_breakout")

        no_breakout_candles = candles[:2] + [
            scanner.Candle(1_800_000, 99, 100, 98, 99.5, 1)
        ]
        with patch.object(display, "_smc_build_order_blocks",
                          side_effect=lambda cs, length, kind, return_latest:
                          [(kind, newly_formed)] if kind == "internal" else []):
            result = engine._btc_smc_confirmation(no_breakout_candles, "BUY", 900_000)
        self.assertIsNone(result)

    def test_btc_gate_waits_for_smc_then_starts_and_ends_own_five_hour_window(self):
        now_ms = int(time.time() * 1000)
        cross = {
            "direction": "BUY",
            "time": now_ms - 2 * 60 * 60 * 1000,
            "index": len(self.candles)-1,
        }
        state = {}
        with patch.object(engine.time, "time", return_value=now_ms / 1000), \
             patch.object(scanner, "fetch_candles", return_value=self.candles), \
             patch.object(scanner, "last_closed_cross", return_value=cross), \
             patch.object(engine, "_btc_smc_confirmation", return_value=None), \
             patch.object(scanner, "send_text", return_value=True) as send:
            gate, report = engine._btc_gate(state)
            self.assertIsNone(gate)
            self.assertFalse(report["active"])
            self.assertEqual(state["btc_scan_lifecycle"]["status"], "pending")
            send.assert_not_called()

        aligned_breakout = {
            "bias": 1, "box_low": 99.0, "box_high": 100.0,
            "breakout_candle_time": now_ms,
        }
        with patch.object(engine.time, "time", return_value=now_ms / 1000), \
             patch.object(scanner, "fetch_candles", return_value=self.candles), \
             patch.object(scanner, "last_closed_cross", return_value=cross), \
             patch.object(engine, "_btc_smc_confirmation", return_value=aligned_breakout), \
             patch.object(scanner, "send_text", return_value=True) as send:
            gate, report = engine._btc_gate(state)
            self.assertTrue(gate)
            self.assertTrue(report["active"])
            self.assertEqual(gate["scan_started_ms"], now_ms)
            self.assertEqual(gate["scan_ends_ms"], now_ms + engine.BTC_WINDOW_MS)
            self.assertIn("BITCOIN", send.call_args.args[0])
            self.assertIn("BUY", send.call_args.args[0])

        with patch.object(engine.time, "time", return_value=(now_ms + engine.BTC_WINDOW_MS) / 1000), \
             patch.object(scanner, "send_text", return_value=True) as send:
            gate, report = engine._btc_gate(state)
            self.assertIsNone(gate)
            self.assertFalse(report["active"])
            self.assertEqual(state["btc_scan_lifecycle"]["status"], "ended")
            self.assertIn("BITCOIN", send.call_args.args[0])
            self.assertIn("𝗘𝗡𝗗𝗘𝗗", send.call_args.args[0])

    def test_btc_cross_confirmation_expires_after_five_hours_without_start(self):
        now_ms = int(time.time() * 1000)
        cross = {
            "direction": "SELL",
            "time": now_ms - 60 * 60 * 1000,
            "index": len(self.candles)-1,
        }
        state = {}
        with patch.object(engine.time, "time", return_value=now_ms / 1000), \
             patch.object(scanner, "fetch_candles", return_value=self.candles), \
             patch.object(scanner, "last_closed_cross", return_value=cross), \
             patch.object(engine, "_btc_smc_confirmation", return_value=None), \
             patch.object(scanner, "send_text", return_value=True):
            gate, _ = engine._btc_gate(state)
            self.assertIsNone(gate)
            self.assertEqual(state["btc_scan_lifecycle"]["status"], "pending")

        expired_now = now_ms + 5 * 60 * 60 * 1000
        with patch.object(engine.time, "time", return_value=expired_now / 1000), \
             patch.object(scanner, "fetch_candles", return_value=self.candles), \
             patch.object(scanner, "last_closed_cross", return_value=cross), \
             patch.object(engine, "_btc_smc_confirmation", return_value={"bias": -1}), \
             patch.object(scanner, "send_text", return_value=True) as send:
            gate, report = engine._btc_gate(state)
            self.assertIsNone(gate)
            self.assertEqual(state["btc_scan_lifecycle"]["status"], "expired")
            self.assertIn("deadline", report["reason"])
            send.assert_not_called()

    def test_six_hour_candle_aggregation_uses_only_complete_utc_bars(self):
        base = 1_800_000_000_000
        base = (base // engine.SIX_HOUR_MS) * engine.SIX_HOUR_MS
        hourly = [
            scanner.Candle(base+i*3_600_000, 100+i, 102+i, 99+i, 101+i, 10)
            for i in range(12)
        ]
        bars = engine._aggregate_six_hour_candles(hourly, base+12*3_600_000)
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0].open, 100)
        self.assertEqual(bars[0].close, 106)
        self.assertEqual(bars[1].open, 106)
        self.assertEqual(bars[1].close, 112)

    def test_six_hour_universe_refresh_is_batched_and_cached(self):
        now_ms = int(time.time()*1000)
        bucket = (now_ms//engine.SIX_HOUR_MS)*engine.SIX_HOUR_MS
        first_bucket = bucket-30*engine.SIX_HOUR_MS
        hourly = []
        for i in range(30*6):
            stamp = first_bucket+i*3_600_000
            price = 100.0+i
            hourly.append(scanner.Candle(
                stamp, price, price+2, price-1, price+1, 10.0
            ))
        symbols = [f"PF_TEST{i}" for i in range(8)]
        state = {}
        with patch.object(scanner, "get_instruments", return_value=symbols), \
             patch.object(scanner, "fetch_candles", return_value=hourly):
            first = engine._refresh_six_hour_universe(state, set())
            self.assertFalse(first["complete"])
            self.assertEqual(len(first["metrics"]), engine.SIX_HOUR_BATCH_SIZE)
            self.assertEqual(len(first["pending"]), 2)
            second = engine._refresh_six_hour_universe(state, set())
        self.assertTrue(second["complete"])
        self.assertEqual(len(second["metrics"]), 8)
        self.assertEqual(second["bucket_start_ms"], bucket-engine.SIX_HOUR_MS)

    def test_one_symbol_with_missing_data_is_excluded_without_blocking_others(self):
        symbols = ["PF_BAD"] + [f"PF_GOOD{i}" for i in range(6)]
        bars = [
            scanner.Candle(0, 100, 102, 99, 101, 1),
            scanner.Candle(engine.SIX_HOUR_MS, 101, 103, 100, 102, 1),
        ]

        def fetch(symbol, timeframe):
            if symbol == "PF_BAD":
                raise RuntimeError("symbol-specific data unavailable")
            return []

        state = {}
        with patch.object(scanner, "get_instruments", return_value=symbols), \
             patch.object(scanner, "fetch_candles", side_effect=fetch), \
             patch.object(engine, "_aggregate_six_hour_candles", return_value=bars):
            first_live = engine._refresh_six_hour_universe(state, set())
            first = {**first_live, "metrics":dict(first_live["metrics"]),
                     "pending":list(first_live["pending"]), "failed":list(first_live["failed"])}
            second_live = engine._refresh_six_hour_universe(state, set())
            second = {**second_live, "metrics":dict(second_live["metrics"]),
                      "pending":list(second_live["pending"]), "failed":list(second_live["failed"])}
            third = engine._refresh_six_hour_universe(state, set())

        self.assertFalse(first["complete"])
        self.assertFalse(second["complete"])
        self.assertTrue(third["complete"])
        self.assertEqual(third["failed"], ["PF_BAD"])
        self.assertNotIn("PF_BAD", third["metrics"])
        self.assertEqual(set(third["metrics"]), set(symbols[1:]))
        self.assertEqual(third["pending"], [])

        movers, _ = engine._select_allowed_baskets("BUY", third["metrics"], set())
        self.assertEqual({item[0] for item in movers}, set(symbols[1:]))

    def test_adx_er_metrics_are_directional_and_composite(self):
        rising = [
            scanner.Candle(i*engine.SIX_HOUR_MS, 100+i, 102+i, 99+i, 101+i, 1)
            for i in range(40)
        ]
        falling = [
            scanner.Candle(i*engine.SIX_HOUR_MS, 200-i, 201-i, 198-i, 199-i, 1)
            for i in range(40)
        ]
        buy = engine._adx_er_metrics(rising)
        sell = engine._adx_er_metrics(falling)
        self.assertEqual(buy["direction"], "BUY")
        self.assertEqual(sell["direction"], "SELL")
        self.assertGreater(buy["plus_di"], buy["minus_di"])
        self.assertGreater(sell["minus_di"], sell["plus_di"])
        self.assertAlmostEqual(buy["score"], buy["adx"]*abs(buy["er"]))

    def test_new_contract_can_qualify_as_six_hour_mover_without_adx_history(self):
        bars = [
            scanner.Candle(0,100,102,99,100,1),
            scanner.Candle(engine.SIX_HOUR_MS,100,112,99,110,1),
        ]
        metrics = engine._six_hour_metrics(bars)
        self.assertAlmostEqual(metrics["six_hour_change"], 10.0)
        self.assertNotIn("adx", metrics)
        movers, adx_er = engine._select_allowed_baskets(
            "BUY", {"PF_NEW":metrics}, set()
        )
        self.assertEqual([x[0] for x in movers], ["PF_NEW"])
        self.assertEqual(adx_er, [])

    def test_two_allowed_baskets_rank_only_in_btc_direction(self):
        metrics = {
            "PF_A":{"six_hour_change":8.0,"adx":30,"er":0.5,"score":15,"direction":"BUY"},
            "PF_B":{"six_hour_change":19.0,"adx":20,"er":0.4,"score":8,"direction":"BUY"},
            "PF_C":{"six_hour_change":-4.0,"adx":40,"er":-0.7,"score":28,"direction":"SELL"},
            "PF_D":{"six_hour_change":12.0,"adx":35,"er":0.6,"score":21,"direction":"BUY"},
        }
        movers, adx_er = engine._select_allowed_baskets("BUY", metrics, set())
        self.assertEqual([x[0] for x in movers], ["PF_B","PF_D","PF_A"])
        self.assertEqual([x[0] for x in adx_er], ["PF_D","PF_A","PF_B"])
        movers_sell, adx_sell = engine._select_allowed_baskets("SELL", metrics, set())
        self.assertEqual([x[0] for x in movers_sell], ["PF_C"])
        self.assertEqual([x[0] for x in adx_sell], ["PF_C"])

    def test_full_four_stage_path_and_one_signal_per_basket_entry(self):
        self.patch_market()
        tickers = {"PF_TEST": {"last": "110", "change24h": 10.0}}
        state, signals, basket, funnel, gate = engine.run_engine_cycle({}, tickers)
        self.assertTrue(gate["active"])
        self.assertEqual([x["symbol"] for x in basket], ["PF_TEST"])
        self.assertEqual(basket[0]["basket_sources"], ["6H_MOVERS", "6H_ADX_ER"])
        self.assertEqual(funnel["mover_basket_size"], 1)
        self.assertEqual(funnel["adx_er_basket_size"], 1)
        self.assertEqual(len(signals), 1)
        self.assertEqual(signals[0]["signal_price"], 110.0)
        self.assertEqual(signals[0]["signal_price_last_time"], "2026-12-12T16:00:00.000Z")
        self.assertGreaterEqual(signals[0]["signal_time_ms"], signals[0]["basket_entered_at_ms"])
        self.assertLess(
            signals[0]["signal_time_ms"] - signals[0]["basket_entered_at_ms"],
            engine.FINAL_WINDOW_MS,
        )
        self.assertTrue(funnel["chain_valid"])
        for stage in engine.STAGES:
            self.assertEqual(funnel["funnel"][stage]["entered"], 1)
            self.assertEqual(funnel["funnel"][stage]["passed"], 1)
            self.assertEqual(funnel["funnel"][stage]["rejected"], 0)

        emitted_key = (
            f"PF_TEST|BUY|{signals[0]['basket_entered_at_ms']}|"
            f"{signals[0]['cross_time_ms']}|{engine.ENGINE_VERSION}"
        )
        state["emitted_cross_keys"] = [emitted_key]
        state2, repeated, basket2, funnel2, gate2 = engine.run_engine_cycle(state, tickers)
        self.assertTrue(gate2["active"])
        self.assertEqual(repeated, [])
        self.assertEqual(funnel2["already_signaled_in_basket"], 1)
        self.assertEqual(funnel2["eligible_filter_input"], 0)
        self.assertTrue(funnel2["chain_valid"])

    def test_final_deadline_is_checked_after_one_minute_data_fetch(self):
        self.patch_market()
        start_ms = int(time.time() * 1000)
        entered = start_ms - (engine.FINAL_WINDOW_MS - 1000)
        state = {"basket_entries":{
            "PF_TEST":{"entered_at_ms":entered,"direction":"BUY"}
        }}
        clock = [start_ms/1000, start_ms/1000, start_ms/1000, (start_ms+2000)/1000, (start_ms+2000)/1000, (start_ms+2000)/1000]
        with patch.object(engine.time, "time", side_effect=clock):
            _, signals, _, funnel, _ = engine.run_engine_cycle(
                state, {"PF_TEST":{"last":"110","change24h":10.0}}
            )
        self.assertEqual(signals, [])
        self.assertEqual(funnel["funnel"]["impulse_pivot_1m"]["rejected"], 1)

    def test_final_deadline_is_rechecked_after_live_ticker_request(self):
        self.patch_market()
        start_ms = int(time.time() * 1000)
        entered = start_ms - (engine.FINAL_WINDOW_MS - 2000)
        state = {"basket_entries":{
            "PF_TEST":{"entered_at_ms":entered,"direction":"BUY"}
        }}
        clock = [
            start_ms/1000,
            start_ms/1000,
            start_ms/1000,
            (start_ms+1000)/1000,
            (start_ms+3000)/1000,
            (start_ms+3000)/1000,
        ]
        with patch.object(engine.time, "time", side_effect=clock):
            _, signals, _, funnel, _ = engine.run_engine_cycle(
                state, {"PF_TEST":{"last":"110","change24h":10.0}}
            )
        self.assertEqual(signals, [])
        self.assertEqual(funnel["funnel"]["impulse_pivot_1m"]["rejected"], 1)

    def test_final_filter_expires_from_individual_basket_entry(self):
        self.patch_market()
        entered = int(time.time() * 1000) - 30 * 60 * 1000
        state = {"basket_entries": {
            "PF_TEST": {"entered_at_ms": entered, "direction": "BUY"}
        }}
        tickers = {"PF_TEST": {"last": "110", "change24h": 10.0}}
        _, signals, _, funnel, _ = engine.run_engine_cycle(state, tickers)
        final = funnel["funnel"]["impulse_pivot_1m"]
        self.assertEqual(signals, [])
        self.assertEqual(final["entered"], 1)
        self.assertEqual(final["passed"], 0)
        self.assertEqual(final["rejected"], 1)

    def test_missing_shared_ticker_snapshot_does_not_block_candle_ranked_basket(self):
        self.patch_market()
        _, signals, basket, funnel, _ = engine.run_engine_cycle({}, {})
        self.assertEqual([x["symbol"] for x in basket], ["PF_TEST"])
        self.assertEqual(funnel["basket_size"], 1)
        self.assertTrue(funnel["chain_valid"])

    def test_incomplete_six_hour_cache_preserves_existing_entry_clock(self):
        self.patch_market()
        entered = int(time.time() * 1000) - 7 * 60 * 1000
        with patch.object(engine, "_refresh_six_hour_universe", return_value={
            "complete":False,"metrics":{},"pending":["PF_TEST"],
            "failed":[],"last_batch_errors":0
        }):
            state = {"basket_entries":{
                "PF_TEST":{"entered_at_ms":entered,"direction":"BUY"}
            }}
            updated, signals, basket, funnel, _ = engine.run_engine_cycle(state, {})
        self.assertEqual(signals, [])
        self.assertEqual(basket, [])
        self.assertTrue(funnel["market_data_refreshing"])
        self.assertEqual(updated["basket_entries"]["PF_TEST"]["entered_at_ms"], entered)

    def test_first_filter_rejection_never_enters_later_filters(self):
        with patch.object(scanner, "fetch_candles", return_value=self.candles), \
             patch.object(scanner, "last_closed_cross", return_value={
                 "direction":"BUY","time":int(time.time()*1000)-2*60*60*1000,
                 "index":len(self.candles)-1
             }), \
             patch.object(engine, "_btc_smc_confirmation", return_value={"bias":1,"box_low":99,"box_high":100}), \
             patch.object(scanner, "send_text", return_value=True), \
             patch.object(scanner, "get_instruments", return_value=["PF_XBTUSD","PF_XAUTUSD","PF_TEST"]), \
             patch.object(engine, "_refresh_six_hour_universe", return_value={
                 "complete":True,"bucket_start_ms":1,"failed":[],
                 "metrics":{"PF_TEST":{"six_hour_change":10,"adx":30,"plus_di":20,
                    "minus_di":10,"er":0.5,"score":15,"direction":"BUY"}}
             }), \
             patch.object(engine, "_regular_macd_direction", return_value="SELL"):
            _, signals, _, funnel, _ = engine.run_engine_cycle(
                {}, {"PF_TEST":{"last":"110","change24h":10.0}}
            )
        self.assertEqual(signals, [])
        self.assertEqual(funnel["funnel"]["macd_1h"]["entered"], 1)
        self.assertEqual(funnel["funnel"]["macd_1h"]["rejected"], 1)
        for stage in engine.STAGES[1:]:
            self.assertEqual(funnel["funnel"][stage]["entered"], 0)
        self.assertTrue(funnel["chain_valid"])

    def test_remove_persists_exclusion_and_entry_timestamp(self):
        state = {
            "basket_entries": {"PF_TEST": {"entered_at_ms": 123, "direction": "BUY"}},
            "last_basket": [{"symbol": "PF_TEST"}],
        }
        updated = engine.remove_from_basket(state, "PF_TEST")
        self.assertIn("PF_TEST", updated["excluded_symbols"])
        self.assertNotIn("PF_TEST", updated["basket_entries"])
        self.assertEqual(updated["last_basket"], [])
        self.assertGreater(updated["excluded_symbols_at_ms"]["PF_TEST"], 0)


class Scanner5TelegramBasketRemovalTests(unittest.TestCase):
    def test_telegram_remove_callback_is_scoped_to_basket_and_direction(self):
        metrics = {}
        for i in range(1, 13):
            metrics[f"PF_UP{i:02d}"] = {
                "six_hour_change": float(i), "adx": 30.0,
                "plus_di": 20.0, "minus_di": 5.0,
                "er": 0.5, "score": float(i), "direction": "BUY",
            }
            metrics[f"PF_DOWN{i:02d}"] = {
                "six_hour_change": -float(i), "adx": 30.0,
                "plus_di": 5.0, "minus_di": 20.0,
                "er": -0.5, "score": float(i), "direction": "SELL",
            }
        state = {
            "btc_scan_lifecycle": {"direction": "BUY", "cross_time_ms": 123},
            "six_hour_universe_cache": {
                "complete": True, "bucket_start_ms": 600000, "metrics": metrics,
            },
        }
        engine.refresh_basket_snapshot(state)
        control = TelegramControl.__new__(TelegramControl)
        control.chat = "12345"
        control.state_dirty = SimpleNamespace(set=lambda: None)
        update = {
            "callback_query": {
                "id": "callback-1",
                "data": "s5_remove:6H_MOVERS:BUY:PF_UP12",
                "message": {"chat": {"id": 12345}},
            }
        }

        def apply_update(mutator):
            return mutator(state)

        with patch.object(scanner, "update_state_document", side_effect=apply_update), \
             patch.object(control, "api") as telegram_api:
            control.handle(update)

        self.assertEqual(
            state["basket_exclusions"]["6H_MOVERS"]["BUY"], ["PF_UP12"]
        )
        self.assertNotIn(
            "PF_UP12", [row["symbol"] for row in state["last_baskets"]["movers"]]
        )
        self.assertEqual(
            state["last_baskets"]["movers"][-1]["symbol"], "PF_UP02"
        )
        self.assertEqual(
            [row["symbol"] for row in state["last_baskets"]["adx_er"]],
            [f"PF_UP{i:02d}" for i in range(12, 2, -1)],
        )
        telegram_api.assert_any_call(
            "sendMessage",
            {
                "chat_id": "12345",
                "text": "PF_UP12 از سبد 6H_MOVERS در جهت BUY حذف شد؛ رتبه بعدی همان سبد و همان جهت جایگزین می‌شود. سبد دیگر و جهت مخالف تغییر نمی‌کنند.",
            },
        )


class Scanner5IndicatorTests(unittest.TestCase):
    def test_signal_price_uses_last_trade_not_mark_price(self):
        self.assertEqual(scanner.last_trade_price({"last":"101","markPrice":"99"}), 101.0)
        self.assertIsNone(scanner.last_trade_price({"markPrice":"99"}))

    def test_impulse_and_technical_rating_run_on_closed_ohlcv(self):
        candles = sample_candles()
        md, signal = scanner.impulse(candles)
        self.assertEqual(len(md), len(candles))
        self.assertEqual(len(signal), len(candles))
        self.assertIsNotNone(signal[-1])
        self.assertIn(
            scanner.calculate_technical_rating(candles),
            {"BUY", "SELL", "NEUTRAL", "N/A"},
        )

    def test_zlema_is_not_dema_and_uses_half_period_lag(self):
        values = [float(i * i + 3 * i + 7) for i in range(120)]
        length = 34
        lag = (length - 1) // 2
        advanced = [
            value + (value - (values[i-lag] if i >= lag else 0.0))
            for i, value in enumerate(values)
        ]
        self.assertEqual(scanner.zlema(values, length), scanner.ema(advanced, length))
        first = scanner.ema(values, length)
        second = scanner.ema(first, length)
        dema = [2.0 * a - b for a, b in zip(first, second)]
        self.assertNotEqual(scanner.zlema(values, length), dema)


class Scanner5ReportTests(unittest.TestCase):
    def test_manual_report_renders_real_four_stage_funnel(self):
        funnel = {
            name: {"entered":1, "passed":1 if i < 3 else 0, "rejected":0 if i < 3 else 1}
            for i, name in enumerate(engine.STAGES)
        }
        state = {
            "daily_signal_history": [],
            "last_symbols_scanned": 1,
            "last_data_errors": 0,
            "last_signals_count": 0,
            "last_filter_report": {
                "report_version":"scanner5-four-stage-v1",
                "gate":{"active":True},
                "basket_size":2,
                "mover_basket_size":1,
                "adx_er_basket_size":1,
                "already_signaled_in_basket":1,
                "eligible_filter_input":1,
                "funnel":funnel,
                "final_pass":0,
                "chain_valid":True,
            },
        }
        with patch.object(scanner, "context_text", return_value="market status"), \
             patch.object(scanner, "report_indicator_lines", return_value=[]):
            report = scanner.build_message([], state, {}, manual=True)
        self.assertIn("سیگنال‌های موتور جدید: 0 | سوابق موتور قبلی: 0", report)
        self.assertIn("اجتماع سبدهای مجاز: 2", report)
        self.assertIn("سبد رشد/افت ۶ساعته: 1", report)
        self.assertIn("سبد ADX+ER شش‌ساعته: 1", report)
        self.assertIn("ورودی فیلتر اول: 1", report)
        self.assertIn("فیلتر | ورودی | ردشده | خروجی", report)
        self.assertIn("۱) هم‌جهتی MACD یک‌ساعته خود ارز", report)
        self.assertIn("۲) الگوی قله/دره چهار میله آخر SQZMOM", report)
        self.assertIn("۳) هم‌جهتی شیب خط سیگنال", report)
        self.assertIn("۴) چرخش خط سیگنال", report)
        self.assertIn("کنترل پیوستگی زنجیره: سالم", report)


class Scanner5ArchiveTests(unittest.TestCase):
    def test_daily_package_merges_concurrent_reports_and_chart_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            day_dir = root / "reports" / "2026" / "12" / "12"
            cycle_dir = day_dir / "new-cycle"
            charts_dir = cycle_dir / "charts"
            charts_dir.mkdir(parents=True)
            (charts_dir / "PF_TEST.png").write_bytes(b"chart")
            package_path = day_dir / "daily-package.json"
            package_path.write_text(
                '{"date_tehran":"2026-12-12","signal_count":1,'
                '"signals":[{"symbol":"PF_OLD","direction":"BUY","signal_time_ms":1}],'
                '"reports":[{"cycle_id":"old-cycle","report_type":"manual",'
                '"created_at_tehran":"2026-12-12T10:00:00+03:30","charts":[]}] }',
                encoding="utf-8",
            )
            old_lock = scanner.STATE_LOCK_PATH
            scanner.STATE_LOCK_PATH = root / "state.json.lock"
            try:
                now_ms = int(time.time() * 1000)
                scanner.update_daily_package(
                    cycle_dir,
                    "new-cycle",
                    "automatic",
                    {"created_at_tehran":"2026-12-12T12:00:00+03:30"},
                    {"daily_signal_history":[
                        {"symbol":"PF_NEW","direction":"SELL","signal_time_ms":now_ms,"signal_price":12.5}
                    ]},
                )
                package = __import__("json").loads(package_path.read_text(encoding="utf-8"))
                self.assertEqual(len(package["reports"]), 2)
                self.assertEqual(len(package["signals"]), 2)
                self.assertEqual(
                    package["reports"][1]["charts"],
                    ["new-cycle/charts/PF_TEST.png"],
                )
            finally:
                scanner.STATE_LOCK_PATH = old_lock


class Scanner5StateTests(unittest.TestCase):
    def test_date_scoped_clear_keeps_previous_days_and_post_clear_signals(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            original_path, original_lock = scanner.STATE_PATH, scanner.STATE_LOCK_PATH
            scanner.STATE_PATH = path
            scanner.STATE_LOCK_PATH = path.with_suffix(".json.lock")
            try:
                now_ms = int(time.time() * 1000)
                today = time.strftime("%Y-%m-%d", time.gmtime(now_ms / 1000 + 3.5 * 3600))
                yesterday_ms = now_ms - 24 * 60 * 60 * 1000
                state = {
                    "daily_history_clear_at_ms_by_date": {today: now_ms},
                    "daily_signal_history": [],
                }
                path.write_text(
                    __import__("json").dumps({"scanner5_v1": state}),
                    encoding="utf-8",
                )
                stale = {
                    "daily_signal_history": [
                        {"symbol":"PF_YESTERDAY","signal_time_ms":yesterday_ms},
                        {"symbol":"PF_CLEARED","signal_time_ms":now_ms-1000},
                        {"symbol":"PF_AFTER_CLEAR","signal_time_ms":now_ms+1000},
                    ],
                }
                merged = scanner.save_state(stale)
                self.assertEqual(
                    [x["symbol"] for x in merged["daily_signal_history"]],
                    ["PF_YESTERDAY", "PF_AFTER_CLEAR"],
                )
            finally:
                scanner.STATE_PATH = original_path
                scanner.STATE_LOCK_PATH = original_lock


    def test_save_state_preserves_scoped_basket_exclusions(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            original_path, original_lock = scanner.STATE_PATH, scanner.STATE_LOCK_PATH
            scanner.STATE_PATH = path
            scanner.STATE_LOCK_PATH = path.with_suffix(".json.lock")
            try:
                path.write_text(
                    __import__("json").dumps({"scanner5_v1": {
                        "basket_exclusions": {
                            "6H_MOVERS": {"BUY": ["PF_OLD"]},
                        },
                    }}),
                    encoding="utf-8",
                )
                merged = scanner.save_state({
                    "basket_exclusions": {
                        "6H_MOVERS": {"BUY": ["PF_NEW"]},
                        "6H_ADX_ER": {"SELL": ["PF_SELL"]},
                    },
                })
                self.assertEqual(
                    merged["basket_exclusions"]["6H_MOVERS"]["BUY"],
                    ["PF_NEW", "PF_OLD"],
                )
                self.assertEqual(
                    merged["basket_exclusions"]["6H_ADX_ER"]["SELL"],
                    ["PF_SELL"],
                )
            finally:
                scanner.STATE_PATH = original_path
                scanner.STATE_LOCK_PATH = original_lock

    def test_save_state_merges_concurrent_removal_and_history_clear(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            original_path, original_lock = scanner.STATE_PATH, scanner.STATE_LOCK_PATH
            scanner.STATE_PATH = path
            scanner.STATE_LOCK_PATH = path.with_suffix(".json.lock")
            try:
                path.write_text(
                    '{"schema_version":1,"scanner5_v1":'
                    '{"excluded_symbols":["PF_REMOVE"],'
                    '"excluded_symbols_at_ms":{"PF_REMOVE":200},'
                    '"daily_history_clear_at_ms":200,'
                    '"daily_signal_history":[]}}',
                    encoding="utf-8",
                )
                stale = {
                    "excluded_symbols": [],
                    "basket_entries": {
                        "PF_REMOVE": {"entered_at_ms": 100, "direction": "BUY"},
                        "PF_KEEP": {"entered_at_ms": 100, "direction": "BUY"},
                    },
                    "last_basket": [
                        {"symbol": "PF_REMOVE"}, {"symbol": "PF_KEEP"}
                    ],
                    "daily_history_clear_at_ms": 100,
                    "daily_signal_history": [
                        {"symbol": "PF_OLD", "signal_time_ms": 150},
                        {"symbol": "PF_NEW", "signal_time_ms": 250},
                    ],
                }
                merged = scanner.save_state(stale)
                self.assertIn("PF_REMOVE", merged["excluded_symbols"])
                self.assertNotIn("PF_REMOVE", merged["basket_entries"])
                self.assertEqual([x["symbol"] for x in merged["last_basket"]], ["PF_KEEP"])
                self.assertEqual([x["symbol"] for x in merged["daily_signal_history"]], ["PF_NEW"])
            finally:
                scanner.STATE_PATH = original_path
                scanner.STATE_LOCK_PATH = original_lock


class Scanner5BasketSnapshotTests(unittest.TestCase):
    def test_snapshot_uses_latest_btc_direction_and_sorts_each_basket(self):
        metrics = {
            "PF_A": {"six_hour_change": -5.0, "adx": 20.0, "plus_di": 8.0, "minus_di": 18.0, "er": -0.2, "score": 4.0, "direction": "SELL"},
            "PF_B": {"six_hour_change": -2.0, "adx": 30.0, "plus_di": 7.0, "minus_di": 22.0, "er": -0.5, "score": 15.0, "direction": "SELL"},
            "PF_C": {"six_hour_change": -8.0, "adx": 25.0, "plus_di": 5.0, "minus_di": 20.0, "er": -0.3, "score": 7.5, "direction": "SELL"},
            "PF_D": {"six_hour_change": 9.0, "adx": 40.0, "plus_di": 25.0, "minus_di": 5.0, "er": 0.8, "score": 32.0, "direction": "BUY"},
        }
        state = {
            "btc_scan_lifecycle": {"direction": "SELL", "cross_time_ms": 123456},
            "six_hour_universe_cache": {
                "complete": True, "bucket_start_ms": 600000,
                "metrics": metrics,
            },
        }
        engine.refresh_basket_snapshot(state)
        snapshot = state["last_baskets"]
        self.assertEqual(snapshot["direction"], "SELL")
        self.assertEqual(snapshot["cross_time_ms"], 123456)
        self.assertEqual([x["symbol"] for x in snapshot["movers"]], ["PF_C", "PF_A", "PF_B"])
        self.assertEqual([x["symbol"] for x in snapshot["adx_er"]], ["PF_B", "PF_C", "PF_A"])
        self.assertNotIn("PF_D", [x["symbol"] for x in snapshot["movers"] + snapshot["adx_er"]])

    def test_incomplete_cache_does_not_replace_last_complete_basket_snapshot(self):
        previous = {"direction": "BUY", "movers": [{"symbol": "PF_KEEP"}], "adx_er": []}
        state = {
            "btc_scan_lifecycle": {"direction": "SELL", "cross_time_ms": 456},
            "last_baskets": previous,
            "six_hour_universe_cache": {
                "complete": False, "metrics": {
                    "PF_PARTIAL": {"six_hour_change": -9.0, "direction": "SELL", "score": 9.0, "adx": 20.0, "er": -0.4}
                },
            },
        }
        engine.refresh_basket_snapshot(state)
        self.assertEqual(state["last_baskets"], previous)

    def test_remove_from_basket_removes_symbol_from_both_saved_lists(self):
        state = {
            "last_basket": [{"symbol": "PF_A"}, {"symbol": "PF_B"}],
            "last_baskets": {
                "direction": "BUY",
                "movers": [{"symbol": "PF_A"}, {"symbol": "PF_B"}],
                "adx_er": [{"symbol": "PF_B"}, {"symbol": "PF_A"}],
            },
        }
        engine.remove_from_basket(state, "PF_A")
        self.assertEqual([x["symbol"] for x in state["last_baskets"]["movers"]], ["PF_B"])
        self.assertEqual([x["symbol"] for x in state["last_baskets"]["adx_er"]], ["PF_B"])

    def test_removing_member_refills_only_same_basket_direction(self):
        metrics = {}
        for i in range(1, 13):
            metrics[f"PF_UP{i:02d}"] = {
                "six_hour_change": float(i), "adx": 30.0,
                "plus_di": 20.0, "minus_di": 5.0,
                "er": 0.5, "score": float(i), "direction": "BUY",
            }
            metrics[f"PF_DOWN{i:02d}"] = {
                "six_hour_change": -float(i), "adx": 30.0,
                "plus_di": 5.0, "minus_di": 20.0,
                "er": -0.5, "score": float(i), "direction": "SELL",
            }
        state = {
            "btc_scan_lifecycle": {"direction": "BUY", "cross_time_ms": 123},
            "six_hour_universe_cache": {
                "complete": True, "bucket_start_ms": 600000, "metrics": metrics,
            },
        }
        engine.refresh_basket_snapshot(state)
        before_movers = [x["symbol"] for x in state["last_baskets"]["movers"]]
        before_adx = [x["symbol"] for x in state["last_baskets"]["adx_er"]]
        self.assertEqual(len(before_movers), 10)
        self.assertEqual(len(before_adx), 10)
        removed = before_movers[0]

        engine.remove_from_basket(state, removed, "6H_MOVERS", "BUY")

        after_movers = [x["symbol"] for x in state["last_baskets"]["movers"]]
        after_adx = [x["symbol"] for x in state["last_baskets"]["adx_er"]]
        self.assertEqual(len(after_movers), 10)
        self.assertNotIn(removed, after_movers)
        self.assertEqual(after_movers[-1], "PF_UP02")
        self.assertEqual(after_adx, before_adx)
        self.assertEqual(
            [x[0] for x in engine._select_allowed_baskets(
                "BUY", metrics, set(), state["basket_exclusions"]
            )[0]],
            after_movers,
        )
        self.assertEqual(
            [x[0] for x in engine._select_allowed_baskets(
                "SELL", metrics, set(), state["basket_exclusions"]
            )[0]],
            [f"PF_DOWN{i:02d}" for i in range(12, 2, -1)],
        )

    def test_automatic_report_no_longer_contains_basket_lists(self):
        with patch.object(scanner, "context_text", return_value="market status"), \
             patch.object(scanner, "report_indicator_lines", return_value=[]):
            report = scanner.build_message(
                [], {"last_basket": [{"symbol": "PF_HIDDEN"}]}, {},
                manual=False, basket=[{"symbol": "PF_HIDDEN"}],
            )
        self.assertNotIn("ALLOWED FUTURES BASKETS", report)
        self.assertNotIn("PF_HIDDEN", report)

    def test_manual_report_uses_saved_latest_btc_direction_for_baskets(self):
        state = {
            "last_baskets": {"direction": "SELL", "cross_time_ms": 123456},
            "btc_scan_lifecycle": {"direction": "SELL", "cross_time_ms": 123456},
            "daily_signal_history": [],
            "last_filter_report": {"report_version": "scanner5-four-stage-v1", "gate": {"active": False, "reason": "ended"}},
        }
        with patch.object(scanner, "context_text", return_value="market status"), \
             patch.object(scanner, "report_indicator_lines", return_value=[]):
            report = scanner.build_message([], state, {}, manual=True)
        self.assertIn("جهت آخرین تقاطع بیت‌کوین و مبنای سبدها: SELL", report)


    def test_mover_basket_fills_ten_valid_assets_in_btc_direction(self):
        metrics = {}
        for i in range(1, 13):
            metrics[f"PF_UP{i:02d}"] = {"six_hour_change": float(i), "score": None}
            metrics[f"PF_DOWN{i:02d}"] = {"six_hour_change": -float(i), "score": None}
        metrics["PF_NO_DATA"] = {"six_hour_change": None}
        metrics["PF_NONFINITE"] = {"six_hour_change": float("nan")}

        buy, _ = engine._select_allowed_baskets("BUY", metrics, set())
        sell, _ = engine._select_allowed_baskets("SELL", metrics, set())

        self.assertEqual(len(buy), 10)
        self.assertEqual([x[0] for x in buy],
                         [f"PF_UP{i:02d}" for i in range(12, 2, -1)])
        self.assertEqual(len(sell), 10)
        self.assertEqual([x[0] for x in sell],
                         [f"PF_DOWN{i:02d}" for i in range(12, 2, -1)])
        self.assertNotIn("PF_NO_DATA", [x[0] for x in buy + sell])
        self.assertNotIn("PF_NONFINITE", [x[0] for x in buy + sell])


if __name__ == "__main__":
    unittest.main()
