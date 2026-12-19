import ast
import asyncio
import logging
import os
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
import pandas as pd

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

import main as bot_main
import pullback_tracker as pt
from config import to_shark_symbol
from executor import MultiAccountExecutor, SharkExchangeExecutor


def _extract_eligibility_fn():
    with open(os.path.join(REPO_ROOT, "main.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    target = None
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_check_auto_trade_eligibility":
            target = node
            break
    assert target is not None, "_check_auto_trade_eligibility not found in main.py"
    target.col_offset = 0
    ast.fix_missing_locations(target)
    mod = ast.Module(body=[target], type_ignores=[])
    ns = {"logger": bot_main.logger, "session": MagicMock()}
    exec(compile(mod, filename=os.path.join(REPO_ROOT, "main.py"), mode="exec"), ns)
    return ns["_check_auto_trade_eligibility"]


def _make_retest_df(n=60, tf_minutes=60, age_minutes=48):
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    last_open = now - timedelta(minutes=age_minutes)
    times = [last_open - timedelta(minutes=tf_minutes * (n - 1 - i)) for i in range(n)]
    idx = pd.DatetimeIndex(times)
    closes = [110.0 - i * 0.2 for i in range(n - 18)] + [95.0 + i * 0.7 for i in range(17)]
    closes.append(closes[-1] * 0.999)
    opens = [closes[0]] + closes[:-1]
    highs = [max(o, c) * 1.003 for o, c in zip(opens, closes)]
    lows = [min(o, c) * 0.997 for o, c in zip(opens, closes)]
    vols = [1000.0] * n
    opens[-2] = closes[-2] * 1.005
    lows[-1] = min(opens[-1], closes[-1]) * 0.985
    closes[-1] = opens[-1] * 1.001
    highs[-1] = closes[-1] * 1.001
    return pd.DataFrame({
        "open": opens, "high": highs, "low": lows, "close": closes, "volume": vols,
    }, index=idx)


class TestOrderSweeperAndAutoHeal(unittest.IsolatedAsyncioTestCase):
    async def test_sweep_expired_entry_orders_all_scenarios(self):
        now_utc = datetime.now(timezone.utc)
        ms_35m_ago = str(int((now_utc - timedelta(minutes=35)).timestamp() * 1000))
        ms_10m_ago = str(int((now_utc - timedelta(minutes=10)).timestamp() * 1000))
        ms_90m_ago = str(int((now_utc - timedelta(minutes=90)).timestamp() * 1000))

        ex = SharkExchangeExecutor("TestAcc", "test_api_key_123456", "test_api_secret_123456", "http://127.0.0.1")
        ex.send_alert = AsyncMock()
        ex.shark_delete = AsyncMock(return_value=(200, {"status": "CANCELLED"}))

        open_orders = [
            {"symbol": "SOLUSDT", "type": "LIMIT", "placeType": "ORDER_FORM", "reduceOnly": False, "clientOrderId": "cid_old_sol", "createdAt": ms_35m_ago},
            {"symbol": "ETHUSDT", "type": "LIMIT", "placeType": "ORDER_FORM", "reduceOnly": False, "clientOrderId": "cid_fresh_eth", "createdAt": ms_10m_ago},
            {"symbol": "BTCUSDT", "type": "LIMIT", "placeType": "POSITION", "reduceOnly": True, "clientOrderId": "cid_pos_tp", "createdAt": ms_90m_ago},
            {"contractPair": "XRP-USDT", "type": "LIMIT", "placeType": "ORDER_FORM", "reduceOnly": False, "orderId": "oid_xrp_old", "createTime": (now_utc - timedelta(minutes=32)).isoformat()},
            {"symbol": "DOGEUSDT", "type": "LIMIT", "placeType": "ORDER_FORM", "reduceOnly": False, "clientOrderId": "cid_nots_doge"},
        ]
        ex.get_open_orders = AsyncMock(return_value=open_orders)

        with patch("executor.is_night_maintenance_window", return_value=False), \
             patch("state.get_latest_symbol_state", return_value={"outcome": "CLOSED", "limit_expire_mins": 45.0}):
            await ex.sweep_expired_entry_orders(session=MagicMock(), max_minutes=30.0)

        deleted_params = [call.args[2] for call in ex.shark_delete.call_args_list]
        self.assertIn({"clientOrderId": "cid_old_sol"}, deleted_params)
        self.assertIn({"orderId": "oid_xrp_old"}, deleted_params)
        self.assertNotIn({"clientOrderId": "cid_fresh_eth"}, deleted_params)
        self.assertNotIn({"clientOrderId": "cid_pos_tp"}, deleted_params)
        self.assertNotIn({"clientOrderId": "cid_nots_doge"}, deleted_params)
        self.assertIn("cid_nots_doge", ex._sweep_first_seen)

        # Fallback #3 clock expiry
        ex.shark_delete.reset_mock()
        ex._sweep_first_seen["cid_nots_doge"] = datetime.now(timezone.utc) - timedelta(minutes=31)
        ex.get_open_orders = AsyncMock(return_value=[open_orders[4]])
        with patch("executor.is_night_maintenance_window", return_value=False), \
             patch("state.get_latest_symbol_state", return_value=None):
            await ex.sweep_expired_entry_orders(session=MagicMock(), max_minutes=30.0)
        self.assertEqual(ex.shark_delete.await_count, 1)
        self.assertEqual(ex.shark_delete.call_args[0][2], {"clientOrderId": "cid_nots_doge"})

        # Night maintenance purge
        ex.shark_delete.reset_mock()
        ex.get_open_orders = AsyncMock(return_value=[open_orders[1], open_orders[2]])
        with patch("executor.is_night_maintenance_window", return_value=True), \
             patch("state.get_latest_symbol_state", return_value=None):
            await ex.sweep_expired_entry_orders(session=MagicMock(), max_minutes=30.0)
        self.assertEqual(ex.shark_delete.await_count, 1)
        self.assertEqual(ex.shark_delete.call_args[0][2], {"clientOrderId": "cid_fresh_eth"})

    async def test_worker_error_alerts_are_rate_limited(self):
        ex = SharkExchangeExecutor("TestAcc", "test_api_key_123456", "test_api_secret_123456", "http://127.0.0.1")
        ex.send_alert = AsyncMock()
        ex.get_open_orders = AsyncMock(side_effect=RuntimeError("simulated sweeper failure"))
        await ex.sweep_expired_entry_orders(session=MagicMock(), max_minutes=30.0)
        await ex.sweep_expired_entry_orders(session=MagicMock(), max_minutes=30.0)
        self.assertEqual(ex.send_alert.await_count, 1)

    async def test_executor_auto_heal_sl_widen_tp_resync_buy_and_sell(self):
        ex = SharkExchangeExecutor("TestAcc", "test_api_key_123456", "test_api_secret_123456", "http://127.0.0.1")
        ex.enabled = True
        ex.leverage = 10
        ex._tp_order_count_cache = {"SOLUSDT": 1}
        ex._known_live_positions = {"SOLUSDT": {"symbol": "SOLUSDT"}}
        ex.extract_order_qty = lambda o: float(o.get("qty") or 0)

        pos = {"symbol": "SOLUSDT", "contractName": "SOLUSDT", "positionType": "LONG", "quantity": "10", "entryPrice": "100.0", "markPrice": "100.1", "liquidationPrice": "90.0"}
        sl_ord = {"symbol": "SOLUSDT", "orderId": "sl1", "type": "STOP_MARKET", "placeType": "POSITION", "subType": "STOP_LOSS", "reduceOnly": True, "stopPrice": "99.4", "stopLossPrice": "99.4", "qty": "10"}
        tp_ord = {"symbol": "SOLUSDT", "orderId": "tp1", "type": "LIMIT", "placeType": "POSITION", "subType": "TAKE_PROFIT", "reduceOnly": True, "price": "100.9", "qty": "10", "curMarketPrice": "100.1"}
        state_entry = {"symbol": "SOLUSDT", "side": "BUY", "direction": "BUY", "initial_sl": 99.4, "cur_sl": 99.4, "tp1": 100.9, "tp1_hit": False, "tp2_hit": False, "status": "OPEN", "target_r": 1.5}

        ex.cancel_over_limit_pending_orders = AsyncMock()
        ex.sweep_expired_entry_orders = AsyncMock()
        ex.get_open_positions = AsyncMock(return_value=[pos])
        ex.get_open_orders = AsyncMock(return_value=[sl_ord, tp_ord])
        ex.modify_stop_loss = AsyncMock(return_value=True)
        ex.place_tp_limits = AsyncMock(return_value=True)

        def mock_upd(sym, upd):
            state_entry.update(upd)
            return True

        with patch("state.get_latest_symbol_state", side_effect=lambda s: dict(state_entry)), \
             patch("state.update_latest_shark_state", side_effect=mock_upd), \
             patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
             patch("indicators.get_min_sl_percent", return_value=0.012), \
             patch("indicators.get_sl_cap_percent", return_value=0.025), \
             patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l, liq: sl):
            await ex.sync_and_manage_live_orders(session=MagicMock())

        self.assertAlmostEqual(ex.modify_stop_loss.call_args[0][3], 98.8, places=6)
        self.assertAlmostEqual(ex.place_tp_limits.call_args[0][4], 101.8, places=6)
        self.assertAlmostEqual(state_entry["initial_sl"], 98.8, places=6)
        self.assertAlmostEqual(state_entry["tp1"], 101.8, places=6)

        # Idempotent 2nd tick
        ex.modify_stop_loss.reset_mock()
        ex.place_tp_limits.reset_mock()
        sl_ord["stopPrice"] = sl_ord["stopLossPrice"] = "98.8"
        tp_ord["price"] = "101.8"
        with patch("state.get_latest_symbol_state", side_effect=lambda s: dict(state_entry)), \
             patch("state.update_latest_shark_state", side_effect=mock_upd), \
             patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
             patch("indicators.get_min_sl_percent", return_value=0.012), \
             patch("indicators.get_sl_cap_percent", return_value=0.025), \
             patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l, liq: sl):
            await ex.sync_and_manage_live_orders(session=MagicMock())
        ex.modify_stop_loss.assert_not_awaited()
        ex.place_tp_limits.assert_not_awaited()

    async def test_get_open_orders_symbol_filter_matches_contract_pair_aliases(self):
        ex = SharkExchangeExecutor("TestAcc", "test_api_key_123456", "test_api_secret_123456", "http://127.0.0.1")
        ex.shark_get = AsyncMock(return_value=(200, [
            {"contractPair": "XAU-USDT", "clientOrderId": "c1", "type": "LIMIT"},
            {"contractName": "SOLUSDT", "clientOrderId": "c2", "type": "LIMIT"},
        ]))
        xau_orders = await ex.get_open_orders(MagicMock(), symbol="XAU/USD")
        self.assertEqual([o["clientOrderId"] for o in xau_orders], ["c1"])

    async def test_execute_fail_closed_nested_data_leverage_cache_and_no_timeout_retry(self):
        ex = SharkExchangeExecutor("TestAcc", "test_api_key_123456", "test_api_secret_123456", "http://127.0.0.1")
        ex.send_alert = AsyncMock()
        ex.get_wallet_balance_summary = AsyncMock(return_value="")

        # 1. Fail CLOSED if exchange position fetch fails
        ex._positions_cache = (0.0, None)
        ex.shark_get = AsyncMock(return_value=(500, {"error": "down"}))
        ex.shark_post = AsyncMock()
        res_fail = await ex.execute_signal_trade(MagicMock(), "SOL/USDT", "BUY", 100.0, 98.0, 103.0, 103.0)
        self.assertEqual(res_fail["status"], "skipped")
        ex.shark_post.assert_not_awaited()

        # 2. Nested {"data": {...}} acceptance, leverage cached, and fast execution
        ex._invalidate_order_caches()
        ex.get_open_position = AsyncMock(return_value=None)
        ex._last_positions_fetch_ok = True
        ex.has_active_trade_on_exchange = AsyncMock(return_value=False)
        ex.get_available_margin_inr = AsyncMock(return_value=50000.0)
        ex.update_leverage = AsyncMock(return_value=True)
        ex.shark_post = AsyncMock(return_value=(200, {"data": {"orderId": "ord99", "clientOrderId": "cid99"}}))

        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("state.is_trading_paused", return_value=(False, 0, "")), \
             patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
             patch("executor.round_coin_qty", side_effect=lambda s, q, price=None: round(float(q), 3)), \
             patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l: sl):
            res_ok = await ex.execute_signal_trade(MagicMock(), "SOL/USDT", "BUY", 100.0, 98.0, 103.0, 103.0)

        self.assertEqual(res_ok["status"], "success")
        self.assertEqual(res_ok["order_id"], "ord99")
        self.assertEqual(res_ok["client_order_id"], "cid99")
        # place-order explicitly passed _retry_on_exc=False so network timeouts never double-place
        self.assertIs(ex.shark_post.call_args.kwargs.get("_retry_on_exc"), False)
        await asyncio.gather(*list(ex._bg_tasks), return_exceptions=True)

    async def test_multi_account_cancel_all_open_orders_and_bracket_safety(self):
        acc1 = SharkExchangeExecutor("Acc1", "test_api_key_123456_1", "test_api_secret_123456_1", "http://127.0.0.1")
        acc2 = SharkExchangeExecutor("Acc2", "test_api_key_123456_2", "test_api_secret_123456_2", "http://127.0.0.1")

        # Acc1 has no position and an order missing clientOrderId (orderId fallback)
        acc1.get_open_position = AsyncMock(return_value=None)
        acc1.get_open_orders = AsyncMock(return_value=[{"symbol": "SOLUSDT", "orderId": "oid1", "type": "LIMIT", "placeType": "ORDER_FORM"}])
        acc1.shark_delete = AsyncMock(return_value=(200, {"status": "CANCELLED"}))

        # Acc2 has open position + SL (reduceOnly even without placeType=POSITION) + extra stale entry
        acc2.get_open_position = AsyncMock(return_value={"symbol": "SOLUSDT", "positionAmount": "-5"})
        acc2.get_open_orders = AsyncMock(return_value=[
            {"symbol": "SOLUSDT", "clientOrderId": "sl_keep", "type": "STOP_MARKET", "reduceOnly": True},
            {"symbol": "SOLUSDT", "clientOrderId": "ent_cancel", "type": "LIMIT", "placeType": "ORDER_FORM"},
        ])
        acc2.shark_delete = AsyncMock(return_value=(200, {"status": "CANCELLED"}))
        acc2._pending_entry_orders["SOLUSDT"] = {"clientOrderId": "ent_cancel"}
        acc2._session_active_symbols["SOLUSDT"] = 12345.0

        multi = MultiAccountExecutor.__new__(MultiAccountExecutor)
        multi.accounts = [acc1, acc2]
        multi._parity_synced_pos_ids = set()
        multi._dispatch_sem = asyncio.Semaphore(5)

        ok = await multi.cancel_all_open_orders(MagicMock(), "SOL/USDT")
        self.assertTrue(ok)
        acc1.shark_delete.assert_awaited_once()
        self.assertEqual(acc1.shark_delete.call_args[0][2], {"orderId": "oid1"})
        acc2.shark_delete.assert_awaited_once()
        self.assertEqual(acc2.shark_delete.call_args[0][2], {"clientOrderId": "ent_cancel"})
        self.assertNotIn("SOLUSDT", acc2._pending_entry_orders)
        self.assertNotIn("SOLUSDT", acc2._session_active_symbols)

    async def test_just_closed_resets_tp_cache_cleanly(self):
        ex = SharkExchangeExecutor("TestAcc", "test_api_key_123456", "test_api_secret_123456", "http://127.0.0.1")
        ex._tp_order_count_cache["SOLUSDT"] = 1
        ex._tp_sl_heal_lock["SOLUSDT_tp1_realigned"] = True
        ex._tp_sl_heal_lock["SOLUSDT_shock_be"] = 999.0
        ex._tp_touch_timer["SOLUSDT"] = 999.0
        ex._reset_symbol_locks("SOLUSDT")
        self.assertNotIn("SOLUSDT", ex._tp_order_count_cache)
        self.assertNotIn("SOLUSDT_tp1_realigned", ex._tp_sl_heal_lock)
        self.assertNotIn("SOLUSDT_shock_be", ex._tp_sl_heal_lock)
        self.assertNotIn("SOLUSDT", ex._tp_touch_timer)

    async def test_multi_account_slot_parity_and_fill_parity_guards(self):
        acc1 = SharkExchangeExecutor("Acc1", "test_api_key_123456_1", "test_api_secret_123456_1", "http://127.0.0.1")
        acc2 = SharkExchangeExecutor("Acc2", "test_api_key_123456_2", "test_api_secret_123456_2", "http://127.0.0.1")
        multi = MultiAccountExecutor.__new__(MultiAccountExecutor)
        multi.accounts = [acc1, acc2]
        multi._parity_synced_pos_ids = set()
        multi._dispatch_sem = asyncio.Semaphore(5)

        # 1. Directional slot parity: Acc1 full (blocked), Acc2 free -> only Acc1 skipped
        acc1.get_directional_risk_slots = AsyncMock(return_value={
            "allowed": False, "at_risk_count": 5, "max_at_risk": 5,
            "at_risk_syms": ["A", "B", "C", "D", "E"], "breakeven_syms": [], "reason": "Full",
        })
        acc2.get_directional_risk_slots = AsyncMock(return_value={
            "allowed": True, "at_risk_count": 3, "max_at_risk": 5,
            "at_risk_syms": ["A", "B", "C"], "breakeven_syms": [], "reason": "OK",
        })
        slot_info = await multi.get_directional_risk_slots(MagicMock(), signal="BUY", max_at_risk=5)
        self.assertTrue(slot_info["allowed"])
        self.assertEqual(slot_info["blocked_accounts"], ["Acc1"])

        acc1.execute_signal_trade = AsyncMock(return_value={"status": "success", "total_qty": 1.0})
        acc2.execute_signal_trade = AsyncMock(return_value={"status": "success", "total_qty": 1.0})
        with patch("config.is_night_maintenance_window", return_value=False):
            disp_res = await multi.execute_signal_trade(
                MagicMock(), "SOL/USDT", "BUY", 100.0, 98.0, 103.0,
                skip_accounts=slot_info["blocked_accounts"],
            )
        self.assertEqual(disp_res["status"], "success")
        acc1.execute_signal_trade.assert_not_awaited()
        acc2.execute_signal_trade.assert_awaited_once()

        # 2. Fill parity guards: numeric ms createdAt, recent close guard, seen-together guard, poor R:R guard
        now_ms = str(int((datetime.now(timezone.utc) - timedelta(minutes=2)).timestamp() * 1000))
        acc1.get_open_positions = AsyncMock(return_value=[
            {"symbol": "SOLUSDT", "positionId": "p_sol", "createdAt": now_ms, "quantity": "5", "positionType": "LONG", "entryPrice": "100.0", "markPrice": "100.2"},
            {"symbol": "ETHUSDT", "positionId": "p_eth", "createdAt": now_ms, "quantity": "2", "positionType": "LONG", "entryPrice": "2000.0", "markPrice": "2005.0"},
            {"symbol": "BTCUSDT", "positionId": "p_btc", "createdAt": now_ms, "quantity": "0.1", "positionType": "LONG", "entryPrice": "100.0", "markPrice": "102.6"},
        ])
        acc1.get_open_orders = AsyncMock(return_value=[
            {"symbol": "SOLUSDT", "subType": "STOP_LOSS", "type": "STOP_MARKET", "stopLossPrice": "96.0"},
            {"symbol": "SOLUSDT", "placeType": "POSITION", "type": "LIMIT", "price": "103.0"},
            {"symbol": "ETHUSDT", "subType": "STOP_LOSS", "type": "STOP_MARKET", "stopLossPrice": "1960.0"},
            {"symbol": "ETHUSDT", "placeType": "POSITION", "type": "LIMIT", "price": "2060.0"},
            {"symbol": "BTCUSDT", "subType": "STOP_LOSS", "type": "STOP_MARKET", "stopLossPrice": "98.0"},
            {"symbol": "BTCUSDT", "placeType": "POSITION", "type": "LIMIT", "price": "103.0"},
        ])
        # Acc2 holds ETHUSDT (seen together), recently closed SOLUSDT -> ONLY nothing synced! Then clear SOLUSDT close -> SOLUSDT syncs cleanly while BTCUSDT (0.09R) is blocked!
        import time as _t
        acc2._recent_closed_ts = {"SOLUSDT": _t.time() - 30.0}
        acc2.get_open_positions = AsyncMock(return_value=[
            {"symbol": "ETHUSDT", "positionId": "p_eth_b", "createdAt": now_ms, "quantity": "2", "positionType": "LONG", "entryPrice": "2000.0", "markPrice": "2005.0"},
        ])
        acc2.get_open_orders = AsyncMock(return_value=[])
        acc2.execute_signal_trade = AsyncMock(return_value={"status": "success"})

        with patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)):
            await multi.sync_accounts_fill_parity(MagicMock())
        acc2.execute_signal_trade.assert_not_awaited()
        self.assertIn(("Acc2", "p_eth"), multi._parity_synced_pos_ids)
        self.assertIn(("Acc2", "p_btc"), multi._parity_synced_pos_ids)

        # Now test fresh SOLUSDT with numeric ms createdAt and NO recent close on Acc2 -> MUST sync cleanly with clamped SL!
        multi._parity_synced_pos_ids.discard(("Acc2", "p_sol"))
        acc2._recent_closed_ts.clear()
        multi._parity_retry_ts = {}
        with patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)):
            await multi.sync_accounts_fill_parity(MagicMock())
        acc2.execute_signal_trade.assert_awaited_once()
        self.assertEqual(acc2.execute_signal_trade.call_args[0][1], "SOLUSDT")
        self.assertAlmostEqual(acc2.execute_signal_trade.call_args[0][4], round(100.2501 * (1.0 - 0.0160), 4), places=4)

        # 3. Fill parity MUST block Account 2 when Account 2 is already at 5/5 directional risk slots
        acc2.execute_signal_trade.reset_mock()
        multi._parity_synced_pos_ids.discard(("Acc2", "p_sol"))
        multi._parity_retry_ts = {}
        acc2.get_directional_risk_slots = AsyncMock(return_value={
            "allowed": False, "at_risk_count": 5, "max_at_risk": 5,
            "at_risk_syms": ["A", "B", "C", "D", "E"], "breakeven_syms": [],
            "reason": "Directional Limit Reached (Already 5/5 at-risk LONG trades)",
        })
        with patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)):
            await multi.sync_accounts_fill_parity(MagicMock())
        acc2.execute_signal_trade.assert_not_awaited()

    async def test_live_resolve_ignores_binance_wick_fake_fill(self):
        with open(os.path.join(REPO_ROOT, "main.py"), encoding="utf-8") as f:
            msrc = f.read()
        self.assertIn("candle_touched = (not shark_order_placed) and (", msrc)
        self.assertIn("if (not shark_order_placed) and candle_dt > expire_cutoff:", msrc)

    async def test_circuit_breaker_alert_text_interleaved_dedup_and_cooldown_reset(self):
        import state as st
        import telegram_bot as tb
        import time as _t_cb

        mem_state = {}
        with patch("state._load", side_effect=lambda: mem_state), \
             patch("state._save", side_effect=lambda d: mem_state.update(d)):
            # Interleaved 2-account closes of BTC and ETH must count as 2 SLs, NOT 4!
            st.record_trade_result(True, "BTC/USDT")
            st.record_trade_result(True, "ETH/USDT")
            st.record_trade_result(True, "BTC/USDT")  # duplicate from Account 2
            st.record_trade_result(True, "ETH/USDT")  # duplicate from Account 2
            self.assertEqual(st.get_circuit_breaker_status()["total_sl_today"], 2)
            self.assertEqual(st.get_circuit_breaker_status()["consecutive_sl_count"], 2)

            # A genuine TP win resets consecutive_sl_count to 0 so non-consecutive SLs do NOT pause!
            st.record_trade_result(False, "LINK/USDT")
            self.assertEqual(st.get_circuit_breaker_status()["consecutive_sl_count"], 0)
            self.assertEqual(st.get_circuit_breaker_status()["total_sl_today"], 2)

            # 3 more SLs in a row after the win = 5 total daily SLs, but streak is 3 -> NO PAUSE
            st.record_trade_result(True, "SOL/USDT")
            st.record_trade_result(True, "XRP/USDT")
            trig3, cb3 = st.record_trade_result(True, "DOGE/USDT", pause_minutes=120, max_consecutive_sl=5)
            self.assertFalse(trig3)
            self.assertEqual(cb3["total_sl_today"], 5)
            self.assertEqual(cb3["consecutive_sl_count"], 3)
            self.assertEqual(float(cb3.get("paused_until") or 0.0), 0.0)

            # 4th and 5th continuous (consecutive) SLs/BEs -> triggers 2-hour (120m) pause
            trig4, _ = st.record_trade_result(True, "AVAX/USDT", pause_minutes=120, max_consecutive_sl=5)
            self.assertFalse(trig4)
            trig5, cb5 = st.record_trade_result(True, "TON/USDT", pause_minutes=120, max_consecutive_sl=5)
            self.assertTrue(trig5)
            self.assertEqual(cb5["consecutive_sl_count"], 5)
            self.assertEqual(cb5["total_sl_today"], 7)
            now_chk = _t_cb.time()
            self.assertGreaterEqual(cb5["paused_until"], now_chk + 7100)
            self.assertLessEqual(cb5["paused_until"], now_chk + 7260)

            # Verify alert formatting mentions 5 Consecutive SLs and 2 Hours (120 min) pause
            with patch("telegram_bot.send_text_alert", new_callable=AsyncMock) as m_send:
                await tb.send_circuit_breaker_alert(cb5["paused_until"], cb5["consecutive_sl_count"], "TONUSDT", pause_minutes=120)
                sent_msg = m_send.call_args[0][0]
                self.assertIn("5 Consecutive Stop Losses Hit!", sent_msg)
                self.assertIn("2 HOURS (120 MIN)", sent_msg)
                self.assertNotIn("REST OF TODAY", sent_msg)
                self.assertNotIn("12:00 AM IST", sent_msg)

            # 6th SL while already paused must NOT re-trigger duplicate alert or raise consecutive streak
            trig6, cb6 = st.record_trade_result(True, "ADA/USDT", pause_minutes=120, max_consecutive_sl=5)
            self.assertFalse(trig6)
            self.assertEqual(cb6["consecutive_sl_count"], 5)

            # Once 1-hour pause expires, trading automatically resumes with consecutive streak reset to 0
            mem_state["_CIRCUIT_BREAKER_STATE"]["paused_until"] = _t_cb.time() - 1.0
            paused_now, _, _ = st.is_trading_paused()
            self.assertFalse(paused_now)
            self.assertEqual(st.get_circuit_breaker_status()["consecutive_sl_count"], 0)

            # Day rollover -> resets daily counters back to 0 cleanly
            mem_state["_CIRCUIT_BREAKER_STATE"]["date"] = "1999-01-01"
            self.assertEqual(st.get_circuit_breaker_status()["total_sl_today"], 0)
            self.assertEqual(st.get_circuit_breaker_status()["consecutive_sl_count"], 0)


class TestEligibilityAndPullbackFilters(unittest.IsolatedAsyncioTestCase):
    async def test_main_eligibility_30m_rsi_and_gold_alias_dedup(self):
        self.assertEqual(to_shark_symbol("XAU/USD"), "XAUUSDT")
        self.assertEqual(to_shark_symbol("XAU/USDT"), "XAUUSDT")

        check_elig = _extract_eligibility_fn()
        base_cand = {
            "symbol": "SOL/USDT", "signal": "BUY", "aligned_count": 4, "rsi": 52.0,
            "adx": 24.0, "volume": 1500.0, "volume_sma": 1000.0, "macd_line": 1.0,
            "macd_signal_val": 0.5, "body_ratio": 0.6, "tf_label": "1H",
            "cross_type": "9/26 EMA CROSS", "is_retest": False,
        }
        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("config.is_allowed_trading_asset", return_value=True), \
             patch("fetcher.fetch_futures_microstructure_async", new_callable=AsyncMock, return_value={"funding_pct": 0.01}), \
             patch("signal_analyser.analyse_signal", return_value={"score": 88, "verdict": "STRONG", "components": {}}):
            ok_30m, r_30m = await check_elig(dict(base_cand, tf_label="30M"))
            self.assertFalse(ok_30m)
            self.assertIn("30M Crossover", r_30m)

            ok_1h, _ = await check_elig(dict(base_cand))
            self.assertTrue(ok_1h)

            ok_buy_71, _ = await check_elig(dict(base_cand, rsi=71.0, is_retest=True, cross_type="1H 9 EMA RETEST"))
            self.assertFalse(ok_buy_71)

            ok_buy_69, _ = await check_elig(dict(base_cand, rsi=69.0, is_retest=True, cross_type="1H 9 EMA RETEST"))
            self.assertTrue(ok_buy_69)

            ok_sell_23, _ = await check_elig(dict(base_cand, signal="SELL", rsi=23.0, macd_line=-1.0, macd_signal_val=-0.5, is_retest=True, cross_type="1H 9 EMA RETEST"))
            self.assertFalse(ok_sell_23)

            ok_sell_29, _ = await check_elig(dict(base_cand, signal="SELL", rsi=29.0, macd_line=-1.0, macd_signal_val=-0.5, is_retest=True, cross_type="1H 9 EMA RETEST"))
            self.assertTrue(ok_sell_29)

    async def test_pullback_late_candle_pace_and_rsi(self):
        log_msgs = []
        class ListHandler(logging.Handler):
            def emit(self, record):
                log_msgs.append(self.format(record))

        h = ListHandler()
        pt.logger.addHandler(h)
        old_lvl = pt.logger.level
        pt.logger.setLevel(logging.INFO)
        try:
            tf_data_early = {"1H": _make_retest_df(60, 60, 15), "4H": _make_retest_df(60, 240, 50)}
            with patch("market_cache.is_commodity_symbol", return_value=False), \
                 patch("market_cache.is_stock_symbol", return_value=False), \
                 patch("pullback_tracker.queue_alert", new_callable=AsyncMock, return_value=False):
                await pt.check_symbol_pullbacks("SOL/USDT", tf_data_early)
            self.assertTrue(any("skipped early forming candle" in m and "[1h]" in m.lower() for m in log_msgs))

            log_msgs.clear()
            with patch("market_cache.is_commodity_symbol", return_value=True), \
                 patch("market_cache.is_stock_symbol", return_value=False), \
                 patch("pullback_tracker.queue_alert", new_callable=AsyncMock, return_value=False):
                await pt.check_symbol_pullbacks("XAU/USDT", {"5M": _make_retest_df(60, 5, 2)})
            self.assertFalse(any("skipped early forming candle" in m for m in log_msgs))

            now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
            idx = pd.DatetimeIndex([now - timedelta(minutes=45) - timedelta(minutes=60 * i) for i in range(49, -1, -1)])
            rows = [{
                "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0,
                "volume": 1000.0, "ema_9": 100.5, "ema_26": 99.0, "rsi": 55.0,
                "adx": 28.0, "atr": 1.5, "vol_sma": 800.0, "macd_line": 0.5, "macd_signal": 0.2,
            } for _ in range(50)]
            rows[-2].update({"open": 102.0, "close": 100.8})
            rows[-1].update({"open": 100.6, "close": 101.2, "low": 99.0, "high": 101.3, "volume": 500.0, "rsi": 71.0})
            synth_df = pd.DataFrame(rows, index=idx)

            log_msgs.clear()
            with patch("pullback_tracker._compute_indicators", return_value=synth_df), \
                 patch("market_cache.is_commodity_symbol", return_value=False), \
                 patch("market_cache.is_stock_symbol", return_value=False), \
                 patch("market_cache.is_btc_safe_for_altcoins", return_value=(True, "OK")), \
                 patch("pullback_tracker.get_macro_structure", return_value="HL"), \
                 patch("pullback_tracker.get_crossover_context", return_value=(8, 98.0, "10:00")), \
                 patch("pullback_tracker.get_trend_state", return_value="bullish"), \
                 patch("pullback_tracker.is_same_level_retest", return_value=False), \
                 patch("pullback_tracker.is_already_sent", return_value=False), \
                 patch("pullback_tracker.find_liquidity_pool_targets", return_value=(98.5, (103.5, 105.0), (1.5, 2.5), ("1.5R", "2.5R"))), \
                 patch("signal_analyser.analyse_signal", return_value={"score": 90}), \
                 patch("pullback_tracker.queue_alert", new_callable=AsyncMock, return_value=False) as m_q:
                await pt.check_symbol_pullbacks("SOL/USDT", {"1H": synth_df})
                self.assertTrue(any("blocked by hard RSI exhaustion cap" in m for m in log_msgs))
                m_q.assert_not_awaited()
        finally:
            pt.logger.removeHandler(h)
            pt.logger.setLevel(old_lvl)

    async def test_btc_exhaustion_reclaim_gold_sl_and_universal_adx20(self):
        import indicators as ind
        import market_cache as mc

        # 1. BTC 1H RSI oversold exhaustion (<=32) & 2-bar EMA26 reclaim block altcoin SHORTS; Gold exempt
        n = 50
        base_idx = pd.date_range("2026-12-01 00:00", periods=n, freq="1h", tz="UTC")
        closes_down = [62000.0 - i * 80.0 for i in range(n)]
        df_15m = pd.DataFrame({
            "open": [100.0] * n, "high": [101.0] * n, "low": [99.0] * n,
            "close": [100.0] * n, "volume": [500.0] * n,
        }, index=pd.date_range("2026-12-01 00:00", periods=n, freq="15min", tz="UTC"))
        df_1h_oversold = pd.DataFrame({
            "open": closes_down, "high": [c + 40.0 for c in closes_down],
            "low": [c - 40.0 for c in closes_down], "close": closes_down,
            "volume": [1000.0] * n,
        }, index=base_idx)
        df_4h = df_1h_oversold.iloc[::4].copy()
        mc.update_btc_pulse({"15M": df_15m, "1H": df_1h_oversold, "4H": df_4h})
        ok_alt_sell, r_alt = mc.is_btc_safe_for_altcoins("SELL", "SOL/USDT")
        self.assertFalse(ok_alt_sell)
        self.assertIn("oversold", r_alt.lower())
        ok_gold_sell, _ = mc.is_btc_safe_for_altcoins("SELL", "XAU/USDT")
        self.assertTrue(ok_gold_sell)

        # 2-bar closed reclaim above EMA26 before EMA9>EMA26 cross must block altcoin SELL
        mc._BTC_PULSE = {
            "btc_15m_dumping": False, "btc_15m_pumping": False,
            "btc_1h_bullish": False, "btc_1h_bearish": False,
            "btc_1h_reclaimed_bull": True, "btc_1h_reclaimed_bear": False,
            "btc_1h_rsi": 48.0, "btc_1h_live_rsi": 49.0,
            "btc_2h_ret": 0.4, "btc_4h_ret": 0.2,
        }
        ok_reclaim, r_rec = mc.is_btc_safe_for_altcoins("SELL", "ADA/USDT")
        self.assertFalse(ok_reclaim)
        self.assertIn("2 consecutive 1H bars above 26 EMA", r_rec)

        # Overbought exhaustion (>=72) blocks altcoin BUY
        mc._BTC_PULSE["btc_1h_reclaimed_bull"] = False
        mc._BTC_PULSE["btc_1h_rsi"] = 74.0
        ok_ob, _ = mc.is_btc_safe_for_altcoins("BUY", "ETH/USDT")
        self.assertFalse(ok_ob)

        # 2. Wider ATR & Liquidity-Pool SL caps/floors + clamp helper
        self.assertEqual(ind.get_min_sl_percent("XAU/USDT"), 0.0070)
        self.assertEqual(ind.get_min_sl_percent("XAU/USDT", tf_label="5M"), 0.0070)
        self.assertEqual(ind.get_min_sl_percent("XAU/USDT", tf_label="15M"), 0.0070)
        self.assertEqual(ind.get_min_sl_percent("XAU/USDT", tf_label="1H"), 0.0085)
        self.assertEqual(ind.get_sl_cap_percent("XAU/USDT"), 0.0120)
        self.assertEqual(ind.get_min_sl_percent("BTC/USDT"), 0.0065)
        self.assertEqual(ind.get_sl_cap_percent("BTC/USDT"), 0.0140)
        self.assertEqual(ind.get_min_sl_percent("SOL/USDT"), 0.0110)
        self.assertEqual(ind.get_sl_cap_percent("SOL/USDT"), 0.0160)
        self.assertEqual(ind.get_min_sl_percent("ETH/USDT"), 0.0080)
        self.assertEqual(ind.get_sl_cap_percent("ETH/USDT"), 0.0150)
        self.assertEqual(ind.get_min_sl_percent("CL/USDT"), 0.0075)
        self.assertEqual(ind.get_sl_cap_percent("CL/USDT"), 0.0150)
        self.assertAlmostEqual(ind.clamp_sl_to_asset_bounds("XAU/USDT", 3600.0, 3595.0, "BUY"), 3600.0 * 0.993, places=4)
        self.assertAlmostEqual(ind.clamp_sl_to_asset_bounds("XAU/USDT", 3600.0, 3595.0, "BUY", tf_label="1H"), 3600.0 * 0.9915, places=4)
        self.assertAlmostEqual(ind.clamp_sl_to_asset_bounds("SOL/USDT", 100.0, 97.0, "BUY"), 98.40, places=4)
        gold_idx = pd.date_range("2026-12-01 00:00", periods=60, freq="1h", tz="UTC")
        gold_df = pd.DataFrame({
            "open": [3635.0] * 60, "high": [3641.0] * 60, "low": [3632.0] * 60,
            "close": [3636.0] * 60, "volume": [100.0] * 60,
            "ema_9": [3635.0] * 60, "ema_26": [3636.0] * 60, "atr": [24.0] * 60,
        }, index=gold_idx)
        sl_gold_sell, _, _, _ = ind.find_liquidity_pool_targets(
            gold_df, "SELL", 3636.86, 3638.0, symbol="XAU/USDT"
        )
        # 1.25x ATR (30.0 -> 0.82%) exceeds 0.70% floor and stays under 1.20% cap
        self.assertGreaterEqual(sl_gold_sell, 3636.86 + 30.0 - 1e-6)
        self.assertLessEqual(sl_gold_sell, 3636.86 * 1.012 + 1e-6)

        sl_gold_buy, _, _, _ = ind.find_liquidity_pool_targets(
            gold_df, "BUY", 3636.86, 3635.0, symbol="XAU/USDT"
        )
        self.assertLessEqual(sl_gold_buy, 3636.86 - 30.0 + 1e-6)
        self.assertGreaterEqual(sl_gold_buy, 3636.86 * 0.988 - 1e-6)

        # BTC SELL clears a recent 1H BSL swing-high liquidity pool (101.10) + 0.35x ATR instead of sitting underneath it
        btc_lp_df = pd.DataFrame({
            "open": [100.0] * 60, "high": [100.2] * 60, "low": [99.6] * 60,
            "close": [100.0] * 60, "volume": [1000.0] * 60,
            "ema_9": [99.9] * 60, "ema_26": [100.0] * 60, "atr": [0.8] * 60,
        }, index=gold_idx)
        btc_lp_df.iloc[35, btc_lp_df.columns.get_loc("high")] = 101.10
        sl_btc_lp, _, _, _ = ind.find_liquidity_pool_targets(btc_lp_df, "SELL", 100.0, 100.2, symbol="BTC/USDT")
        self.assertGreater(sl_btc_lp, 101.10)
        self.assertLessEqual(sl_btc_lp, 101.40 + 1e-6)

        # 3. Universal ADX >= 20 in analyze_crossovers (overrides stale config ADX_THRESHOLD=15.0)
        cross_df = pd.DataFrame({
            "open": [100.0] * 55, "high": [101.0] * 55, "low": [99.0] * 55,
            "close": [100.5] * 55, "volume": [2000.0] * 55, "vol_sma_20": [1000.0] * 55,
            "ema_9": [99.5] * 53 + [100.8, 101.0],
            "ema_26": [100.0] * 55,
            "rsi": [52.0] * 55, "adx": [17.5] * 55, "macd_line": [0.4] * 55, "macd_signal": [0.1] * 55,
        }, index=pd.date_range("2026-12-01 00:00", periods=55, freq="1h", tz="UTC"))
        with patch("indicators.get_dyn_config", return_value={"ADX_THRESHOLD": 15.0, "VOLUME_MULTIPLIER": 1.2, "BODY_RATIO": 0.25}):
            sigs_low_adx = ind.analyze_crossovers(cross_df, symbol="CL/USDT")
            self.assertEqual(sigs_low_adx, [])
            cross_df["adx"] = 21.0
            sigs_ok_adx = ind.analyze_crossovers(cross_df, symbol="CL/USDT")
            self.assertEqual(len(sigs_ok_adx), 1)

        # 4. Pullback tracker enforces ADX >= 20 on commodities & skips lagging 4H block only for Gold 1H
        now_u = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        idx_pb = pd.DatetimeIndex([now_u - timedelta(minutes=45) - timedelta(minutes=60 * i) for i in range(49, -1, -1)])
        rows_pb = [{
            "open": 84.0, "high": 84.5, "low": 83.5, "close": 84.0,
            "volume": 1000.0, "ema_9": 84.2, "ema_26": 83.8, "rsi": 52.0,
            "adx": 16.5, "atr": 0.6, "vol_sma": 800.0, "macd_line": 0.2, "macd_signal": 0.1,
        } for _ in range(50)]
        rows_pb[-2].update({"open": 84.3, "close": 83.95})
        rows_pb[-1].update({"open": 83.95, "close": 84.15, "low": 83.7, "high": 84.2, "volume": 900.0})
        df_cl_pb = pd.DataFrame(rows_pb, index=idx_pb)

        log_pb = []
        class _H(logging.Handler):
            def emit(self, r): log_pb.append(self.format(r))
        h2 = _H()
        pt.logger.addHandler(h2)
        old_l2 = pt.logger.level
        pt.logger.setLevel(logging.INFO)
        try:
            with patch("config.is_weekend_analysis_blocked", return_value=False), \
                 patch("pullback_tracker._compute_indicators", return_value=df_cl_pb), \
                 patch("market_cache.is_commodity_symbol", return_value=True), \
                 patch("market_cache.is_stock_symbol", return_value=False), \
                 patch("market_cache.is_btc_safe_for_altcoins", return_value=(True, "OK")), \
                 patch("pullback_tracker.get_macro_structure", return_value="HL"), \
                 patch("pullback_tracker.get_crossover_context", return_value=(5, 83.5, "10:00")), \
                 patch("pullback_tracker.get_trend_state", return_value="bullish"), \
                 patch("pullback_tracker.is_same_level_retest", return_value=False), \
                 patch("pullback_tracker.is_already_sent", return_value=False), \
                 patch("pullback_tracker.queue_alert", new_callable=AsyncMock, return_value=False) as mq2:
                await pt.check_symbol_pullbacks("CL/USDT", {"1H": df_cl_pb, "4H": df_cl_pb})
                self.assertTrue(any("Weak Trend ADX 16.5 < 20.0" in m for m in log_pb))
                mq2.assert_not_awaited()

            # Gold 1H retest now strictly enforces 4H trend alignment (opposing bearish 4H blocked; aligned bullish 4H allowed)
            df_gold_pb = df_cl_pb.copy()
            df_gold_pb["adx"] = 28.0
            with patch("config.is_weekend_analysis_blocked", return_value=False), \
                 patch("pullback_tracker._compute_indicators", return_value=df_gold_pb), \
                 patch("market_cache.is_commodity_symbol", return_value=True), \
                 patch("market_cache.is_stock_symbol", return_value=False), \
                 patch("market_cache.is_btc_safe_for_altcoins", return_value=(True, "OK")), \
                 patch("pullback_tracker.get_macro_structure", return_value="HL"), \
                 patch("pullback_tracker.get_crossover_context", return_value=(5, 83.5, "10:00")), \
                 patch("pullback_tracker.get_trend_state", return_value="bearish"), \
                 patch("pullback_tracker.is_same_level_retest", return_value=False), \
                 patch("pullback_tracker.is_already_sent", return_value=False), \
                 patch("pullback_tracker.queue_alert", new_callable=AsyncMock, return_value=False) as mq3:
                await pt.check_symbol_pullbacks("XAU/USDT", {"1H": df_gold_pb, "4H": df_gold_pb})
                mq3.assert_not_awaited()
            with patch("config.is_weekend_analysis_blocked", return_value=False), \
                 patch("pullback_tracker._compute_indicators", return_value=df_gold_pb), \
                 patch("market_cache.is_commodity_symbol", return_value=True), \
                 patch("market_cache.is_stock_symbol", return_value=False), \
                 patch("market_cache.is_btc_safe_for_altcoins", return_value=(True, "OK")), \
                 patch("pullback_tracker.get_macro_structure", return_value="HL"), \
                 patch("pullback_tracker.get_crossover_context", return_value=(5, 83.5, "10:00")), \
                 patch("pullback_tracker.get_trend_state", return_value="bullish"), \
                 patch("pullback_tracker.is_same_level_retest", return_value=False), \
                 patch("pullback_tracker.is_already_sent", return_value=False), \
                 patch("pullback_tracker.queue_alert", new_callable=AsyncMock, return_value=False) as mq4:
                await pt.check_symbol_pullbacks("XAU/USDT", {"1H": df_gold_pb, "4H": df_gold_pb})
                mq4.assert_awaited_once()
        finally:
            pt.logger.removeHandler(h2)
            pt.logger.setLevel(old_l2)

    async def test_global_auto_breakeven_115r_multi_account_and_auto_heal_guard(self):
        ex1 = SharkExchangeExecutor("Acc1", "key1_1234567890", "sec1_1234567890", "http://127.0.0.1")
        ex2 = SharkExchangeExecutor("Acc2", "key2_1234567890", "sec2_1234567890", "http://127.0.0.1")
        for ex in (ex1, ex2):
            ex.enabled = True
            ex.leverage = 10
            ex._tp_order_count_cache = {"SOLUSDT": 1}
            ex._known_live_positions = {"SOLUSDT": {"symbol": "SOLUSDT"}}
            ex.extract_order_qty = lambda o: float(o.get("qty") or 0)
            ex.cancel_over_limit_pending_orders = AsyncMock()
            ex.sweep_expired_entry_orders = AsyncMock()
            ex.modify_stop_loss = AsyncMock(return_value=True)
            ex.place_tp_limits = AsyncMock(return_value=True)
            ex.send_alert = AsyncMock()

        def _make_state(extra=None):
            d = {
                "symbol": "SOLUSDT", "side": "BUY", "direction": "BUY",
                "initial_sl": 98.5, "cur_sl": 98.5, "tp1": 102.25,
                "tp1_hit": False, "tp2_hit": False, "status": "OPEN",
                "target_r": 1.5, "unique_key": "1H_EMA26_SupportRetest", "auto_be_r": 0.0,
            }
            if extra:
                d.update(extra)
            return d

        pos_below = {"symbol": "SOLUSDT", "positionType": "LONG", "quantity": "10", "entryPrice": "100.0", "markPrice": "101.20", "liquidationPrice": "90.0"}
        sl_ord_1 = {"symbol": "SOLUSDT", "orderId": "sl1", "type": "STOP_MARKET", "placeType": "POSITION", "subType": "STOP_LOSS", "reduceOnly": True, "stopPrice": "98.5", "stopLossPrice": "98.5", "qty": "10"}
        tp_ord_1 = {"symbol": "SOLUSDT", "orderId": "tp1", "type": "LIMIT", "placeType": "POSITION", "subType": "TAKE_PROFIT", "reduceOnly": True, "price": "102.25", "qty": "10", "curMarketPrice": "101.20"}
        shared_state = _make_state()

        # 1. Trending regime (+0.80R < 0.85R threshold) must NOT arm Auto-BE
        ex1.get_open_positions = AsyncMock(return_value=[pos_below])
        ex1.get_open_orders = AsyncMock(return_value=[sl_ord_1, tp_ord_1])
        with patch("state.get_latest_symbol_state", side_effect=lambda s: shared_state), \
             patch("state.update_latest_shark_state", side_effect=lambda s, u: shared_state.update(u) or True), \
             patch("executor.is_night_maintenance_window", return_value=False), \
             patch("config.is_night_maintenance_window", return_value=False), \
             patch("market_cache.get_symbol_1h_adx_snapshot", return_value=(28.0, 27.5)), \
             patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
             patch("indicators.get_min_sl_percent", return_value=0.010), \
             patch("indicators.get_sl_cap_percent", return_value=0.0175), \
             patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l, liq: sl):
            await ex1.sync_and_manage_live_orders(session=MagicMock())
        ex1.modify_stop_loss.assert_not_awaited()

        # 2. +0.92R (101.38 >= 101.275 Trending 0.85R) arms +0.12% fee-buffered BE (100.12) and Auto-Heal does NOT revert SL
        pos_hit = dict(pos_below, markPrice="101.38")
        tp_ord_hit = dict(tp_ord_1, curMarketPrice="101.38")
        sl_ord_be = dict(sl_ord_1, stopPrice="100.12", stopLossPrice="100.12")
        ex1.get_open_positions = AsyncMock(return_value=[pos_hit])
        ex1.get_open_orders = AsyncMock(side_effect=[[sl_ord_1, tp_ord_hit], [sl_ord_be]])
        with patch("state.get_latest_symbol_state", side_effect=lambda s: shared_state), \
             patch("state.update_latest_shark_state", side_effect=lambda s, u: shared_state.update(u) or True), \
             patch("executor.is_night_maintenance_window", return_value=False), \
             patch("config.is_night_maintenance_window", return_value=False), \
             patch("market_cache.get_symbol_1h_adx_snapshot", return_value=(28.0, 27.5)), \
             patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
             patch("indicators.get_min_sl_percent", return_value=0.010), \
             patch("indicators.get_sl_cap_percent", return_value=0.0175), \
             patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l, liq: sl):
            await ex1.sync_and_manage_live_orders(session=MagicMock())
        self.assertEqual(ex1.modify_stop_loss.await_count, 1)
        self.assertAlmostEqual(ex1.modify_stop_loss.call_args[0][3], 100.12, places=4)
        self.assertIn("+0.85R PROFIT LOCK", ex1.send_alert.call_args[0][0])

        # 3. Account 2 still has live SL=99.0 while shared_state["be_hit"]=True -> Account 2 MUST ALSO arm BE!
        sl_ord_2 = dict(sl_ord_1)
        ex2.get_open_positions = AsyncMock(return_value=[pos_hit])
        ex2.get_open_orders = AsyncMock(side_effect=[[sl_ord_2, tp_ord_hit], [sl_ord_be]])
        with patch("state.get_latest_symbol_state", side_effect=lambda s: shared_state), \
             patch("state.update_latest_shark_state", side_effect=lambda s, u: shared_state.update(u) or True), \
             patch("executor.is_night_maintenance_window", return_value=False), \
             patch("config.is_night_maintenance_window", return_value=False), \
             patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
             patch("indicators.get_min_sl_percent", return_value=0.010), \
             patch("indicators.get_sl_cap_percent", return_value=0.0175), \
             patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l, liq: sl):
            await ex2.sync_and_manage_live_orders(session=MagicMock())
        self.assertEqual(ex2.modify_stop_loss.await_count, 1)
        self.assertAlmostEqual(ex2.modify_stop_loss.call_args[0][3], 100.12, places=4)

        # 4. ETH 15M Tight Squeeze remains exempt (No Auto-BE)
        ex1.modify_stop_loss.reset_mock()
        ex1._tp_sl_heal_lock.clear()
        eth_pos = {"symbol": "ETHUSDT", "positionType": "SHORT", "quantity": "0.1", "entryPrice": "2000.0", "markPrice": "1976.0", "liquidationPrice": "2200.0"}
        eth_sl = {"symbol": "ETHUSDT", "orderId": "esl", "type": "STOP_MARKET", "placeType": "POSITION", "subType": "STOP_LOSS", "reduceOnly": True, "stopPrice": "2020.0", "stopLossPrice": "2020.0", "qty": "0.1"}
        eth_tp = {"symbol": "ETHUSDT", "orderId": "etp", "type": "LIMIT", "placeType": "POSITION", "subType": "TAKE_PROFIT", "reduceOnly": True, "price": "1956.0", "qty": "0.1", "curMarketPrice": "1976.0"}
        eth_state = _make_state({"symbol": "ETHUSDT", "side": "SELL", "direction": "SELL", "initial_sl": 2020.0, "tp1": 1956.0, "target_r": 2.2, "unique_key": "15M_TightSqueeze_SELL_x", "is_eth_tight_squeeze": True})
        ex1._tp_order_count_cache = {"ETHUSDT": 1}
        ex1._known_live_positions = {"ETHUSDT": {"symbol": "ETHUSDT"}}
        ex1.get_open_positions = AsyncMock(return_value=[eth_pos])
        ex1.get_open_orders = AsyncMock(return_value=[eth_sl, eth_tp])
        with patch("state.get_latest_symbol_state", side_effect=lambda s: eth_state), \
             patch("state.update_latest_shark_state", return_value=True), \
             patch("executor.is_night_maintenance_window", return_value=False), \
             patch("config.is_night_maintenance_window", return_value=False), \
             patch("executor.round_price", side_effect=lambda s, p: round(float(p), 2)), \
             patch("indicators.get_min_sl_percent", return_value=0.007), \
             patch("indicators.get_sl_cap_percent", return_value=0.015), \
             patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l, liq: sl):
            await ex1.sync_and_manage_live_orders(session=MagicMock())
        ex1.modify_stop_loss.assert_not_awaited()

        # 5. 2.2R Runaway/Squeeze stays at +1.15R (does not arm at +0.92R, arms at +1.16R)
        ex1.modify_stop_loss.reset_mock()
        ex1._tp_sl_heal_lock.clear()
        sq_state = _make_state({"symbol": "SOLUSDT", "initial_sl": 98.5, "tp1": 103.3, "target_r": 2.2, "unique_key": "15M_RunawayChase_BUY_y"})
        ex1._tp_order_count_cache = {"SOLUSDT": 1}
        ex1._known_live_positions = {"SOLUSDT": {"symbol": "SOLUSDT"}}
        ex1.get_open_positions = AsyncMock(return_value=[dict(pos_below, markPrice="101.38")])
        ex1.get_open_orders = AsyncMock(return_value=[sl_ord_1, dict(tp_ord_1, price="103.3", curMarketPrice="101.38")])
        with patch("state.get_latest_symbol_state", side_effect=lambda s: sq_state), \
             patch("state.update_latest_shark_state", return_value=True), \
             patch("executor.is_night_maintenance_window", return_value=False), \
             patch("config.is_night_maintenance_window", return_value=False), \
             patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
             patch("indicators.get_min_sl_percent", return_value=0.010), \
             patch("indicators.get_sl_cap_percent", return_value=0.0175), \
             patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l, liq: sl):
            await ex1.sync_and_manage_live_orders(session=MagicMock())
        ex1.modify_stop_loss.assert_not_awaited()

    async def test_option_b_2star_1h_4h_bull_long_pipeline(self):
        import market_cache as mc
        import telegram_bot as tb
        import user_prefs as up

        states_1h_4h_bull = {"1H": "bullish", "4H": "bullish", "1D": "bearish", "1W": "bearish"}
        states_1h_1d_bull = {"1H": "bullish", "4H": "bearish", "1D": "bullish", "1W": "bearish"}
        states_1h_4h_bear = {"1H": "bearish", "4H": "bearish", "1D": "bullish", "1W": "bullish"}

        # 1. Helper strict boundaries
        self.assertTrue(mc.is_2star_1h_4h_bull_long("BUY", states_1h_4h_bull, "1H"))
        self.assertFalse(mc.is_2star_1h_4h_bull_long("BUY", states_1h_1d_bull, "1H"))
        self.assertFalse(mc.is_2star_1h_4h_bull_long("SELL", states_1h_4h_bear, "1H"))
        self.assertFalse(mc.is_2star_1h_4h_bull_long("BUY", states_1h_4h_bull, "30M"))
        self.assertFalse(mc.is_2star_1h_4h_bull_long("BUY", states_1h_4h_bull, "4H"))

        # 2. _check_auto_trade_eligibility requires strict 2-star quality (AI >= 72, ADX >= 24, Vol >= 1.0x, MACD bullish),
        # rejecting marginal SOL-like bounces (AI 63, low vol, low ADX, bearish MACD) as well as 2-star SELL & non-4H BUY
        check_elig = _extract_eligibility_fn()
        cand_2s_ok = {
            "symbol": "SOL/USDT", "signal": "BUY", "aligned_count": 2, "rsi": 53.0,
            "adx": 24.0, "volume": 1300.0, "volume_sma": 1000.0, "macd_line": 0.5,
            "macd_signal_val": 0.2, "body_ratio": 0.5, "tf_label": "1H",
            "cross_type": "9/26 EMA Cross", "is_retest": False, "tf_states": states_1h_4h_bull,
            "is_1h_4h_bull_long": True,
        }
        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("config.is_allowed_trading_asset", return_value=True), \
             patch("fetcher.fetch_futures_microstructure_async", new_callable=AsyncMock, return_value={"funding_pct": 0.01}), \
             patch("signal_analyser.analyse_signal", return_value={"score": 74, "verdict": "MODERATE", "components": {}}):
            ok_bull, _ = await check_elig(dict(cand_2s_ok))
            self.assertTrue(ok_bull)

            ok_bull_ret, _ = await check_elig(dict(cand_2s_ok, is_retest=True, cross_type="EMA 9 Support Retest"))
            self.assertTrue(ok_bull_ret)

            ok_low_adx, reason_adx = await check_elig(dict(cand_2s_ok, adx=22.0))
            self.assertFalse(ok_low_adx)
            self.assertIn("ADX", reason_adx)

            ok_low_vol, reason_vol = await check_elig(dict(cand_2s_ok, volume=800.0, volume_sma=1000.0))
            self.assertFalse(ok_low_vol)
            self.assertIn("Volume", reason_vol)

            ok_bad_macd, reason_macd = await check_elig(dict(cand_2s_ok, macd_line=0.1, macd_signal_val=0.3))
            self.assertFalse(ok_bad_macd)
            self.assertIn("MACD", reason_macd)

            ok_gold_2s, _ = await check_elig(dict(cand_2s_ok, symbol="XAU/USDT", volume=None, volume_sma=None))
            self.assertTrue(ok_gold_2s)

            ok_no4h, _ = await check_elig(dict(cand_2s_ok, tf_states=states_1h_1d_bull, is_1h_4h_bull_long=False))
            self.assertFalse(ok_no4h)

            ok_sell2s, _ = await check_elig(dict(cand_2s_ok, signal="SELL", tf_states=states_1h_4h_bear, is_1h_4h_bull_long=False))
            self.assertFalse(ok_sell2s)

            ok_30m2s, _ = await check_elig(dict(cand_2s_ok, tf_label="30M", is_1h_4h_bull_long=False))
            self.assertFalse(ok_30m2s)

        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("config.is_allowed_trading_asset", return_value=True), \
             patch("fetcher.fetch_futures_microstructure_async", new_callable=AsyncMock, return_value={"funding_pct": 0.01}), \
             patch("signal_analyser.analyse_signal", return_value={"score": 63, "verdict": "WEAK", "components": {}}):
            ok_low_ai, _ = await check_elig(dict(cand_2s_ok, is_retest=True, cross_type="EMA 9 Support Retest"))
            self.assertFalse(ok_low_ai)

        # 3. queue_alert & user_prefs allow strict 2-star 1H+4H Bull Long cleanly while rejecting weak 2-star & protecting 4-star-only users
        old_cross = list(tb.BATCH_CROSSOVERS)
        old_recent = dict(tb._RECENT_ALERT_TIMESTAMPS)
        tb.BATCH_CROSSOVERS.clear()
        tb._RECENT_ALERT_TIMESTAMPS.clear()
        try:
            with patch("config.is_weekend_analysis_blocked", return_value=False), \
                 patch("fetcher.fetch_futures_microstructure_async", new_callable=AsyncMock, return_value={"session_info": "London"}), \
                 patch("fetcher.get_market_session_info", return_value="London"):
                q_ok = await tb.queue_alert(
                    "SOL/USDT", "1H", "BUY", 100.0, 98.5, 102.25,
                    states_1h_4h_bull, "9/26 EMA Cross", rsi=52.0, adx=25.0,
                    volume=1600.0, volume_sma=1000.0, macd_line=0.5, macd_signal_val=0.2, body_ratio=0.65,
                )
                self.assertTrue(q_ok)
                self.assertTrue(tb.BATCH_CROSSOVERS[-1]["is_1h_4h_bull_long"])

                q_weak_adx = await tb.queue_alert(
                    "AVAX/USDT", "1H", "BUY", 20.0, 19.5, 20.75,
                    states_1h_4h_bull, "9/26 EMA Cross", rsi=52.0, adx=21.0,
                    volume=1600.0, volume_sma=1000.0, macd_line=0.5, macd_signal_val=0.2, body_ratio=0.65,
                )
                self.assertFalse(q_weak_adx)

                q_weak_vol = await tb.queue_alert(
                    "LINK/USDT", "1H", "BUY", 15.0, 14.5, 15.75,
                    states_1h_4h_bull, "9/26 EMA Cross", rsi=52.0, adx=26.0,
                    volume=800.0, volume_sma=1000.0, macd_line=0.5, macd_signal_val=0.2, body_ratio=0.65,
                )
                self.assertFalse(q_weak_vol)

                q_no4h = await tb.queue_alert(
                    "ADA/USDT", "1H", "BUY", 1.0, 0.985, 1.0225,
                    states_1h_1d_bull, "9/26 EMA Cross", rsi=52.0, adx=25.0,
                )
                self.assertFalse(q_no4h)

                q_sell = await tb.queue_alert(
                    "SOL/USDT", "1H", "SELL", 100.0, 101.5, 97.75,
                    states_1h_4h_bear, "9/26 EMA Cross", rsi=48.0, adx=25.0,
                )
                self.assertFalse(q_sell)
        finally:
            tb.BATCH_CROSSOVERS[:] = old_cross
            tb._RECENT_ALERT_TIMESTAMPS.clear()
            tb._RECENT_ALERT_TIMESTAMPS.update(old_recent)

        alert_sample = {
            "symbol": "SOL/USDT", "tf_label": "1H", "aligned_count": 2,
            "cross_type": "9/26 EMA Cross", "is_1h_4h_bull_long": True,
        }
        with patch("user_prefs.is_user_banned", return_value=False), \
             patch("user_prefs.get_user_prefs", return_value={"enabled": True, "min_stars": 3, "coin_groups": ["core_10"], "signal_types": ["crossover"]}):
            self.assertTrue(up.is_alert_allowed_for_user("123", alert_sample))
        with patch("user_prefs.is_user_banned", return_value=False), \
             patch("user_prefs.get_user_prefs", return_value={"enabled": True, "min_stars": 4, "coin_groups": ["core_10"], "signal_types": ["crossover"]}):
            self.assertFalse(up.is_alert_allowed_for_user("123", alert_sample))

    async def test_gold_rsi_sync_continuation_entry_sl_and_dedup(self):
        import market_cache as mc
        import telegram_bot as tb
        from executor import enforce_sl_above_liquidation, evaluate_continuation_entry_sl_target

        # 1. Canonical Gold 5M/15M RSI bounds synced end-to-end
        self.assertEqual(mc.get_healthy_rsi_bounds("BUY", "5M"), (40.0, 65.0))
        self.assertEqual(mc.get_healthy_rsi_bounds("SELL", "15M"), (35.0, 60.0))
        self.assertEqual(mc.get_healthy_rsi_bounds("BUY", "1H"), (42.0, 62.0))

        old_cross = list(tb.BATCH_CROSSOVERS)
        old_recent = dict(tb._RECENT_ALERT_TIMESTAMPS)
        tb.BATCH_CROSSOVERS.clear()
        tb._RECENT_ALERT_TIMESTAMPS.clear()
        try:
            states_bull = {"1H": "bullish", "4H": "bullish", "1D": "bullish", "1W": "neutral"}
            with patch("config.is_weekend_analysis_blocked", return_value=False), \
                 patch("fetcher.fetch_futures_microstructure_async", new_callable=AsyncMock, return_value={"session_info": "London"}), \
                 patch("fetcher.get_market_session_info", return_value="London"):
                # Unified Commodity 15M+1H rule (no 5M): XAU & NATGAS 15M BUY at RSI 64.0 pass; 5M blocked
                q_gold_15m = await tb.queue_alert(
                    "XAU/USDT", "15M", "BUY", 3650.0, 3630.0, 3680.0,
                    states_bull, "9/26 EMA Cross", rsi=64.0, adx=25.0,
                )
                self.assertTrue(q_gold_15m)
                q_natgas_15m = await tb.queue_alert(
                    "NATGAS/USDT", "15M", "BUY", 3.15, 3.10, 3.25,
                    states_bull, "9/26 EMA Cross", rsi=64.0, adx=25.0,
                )
                self.assertTrue(q_natgas_15m)
                q_gold_5m = await tb.queue_alert(
                    "XAU/USDT", "5M", "BUY", 3650.0, 3630.0, 3680.0,
                    states_bull, "9/26 EMA Cross", rsi=55.0, adx=25.0,
                )
                self.assertFalse(q_gold_5m)
                # Crypto 1H BUY at RSI 64.0 rejected when score <= 77
                with patch("telegram_bot._compute_signal_ai_analysis", return_value={"score": 70, "verdict": "MODERATE", "components": {}}):
                    q_1h_hi = await tb.queue_alert(
                        "SOL/USDT", "1H", "BUY", 100.0, 98.0, 103.0,
                        states_bull, "9/26 EMA Cross", rsi=64.0, adx=25.0,
                    )
                    self.assertFalse(q_1h_hi)
        finally:
            tb.BATCH_CROSSOVERS[:] = old_cross
            tb._RECENT_ALERT_TIMESTAMPS.clear()
            tb._RECENT_ALERT_TIMESTAMPS.update(old_recent)

        check_elig = _extract_eligibility_fn()
        gold_15m_cand = {
            "symbol": "XAU/USDT", "signal": "BUY", "aligned_count": 3, "rsi": 64.0,
            "adx": 25.0, "tf_label": "15M", "cross_type": "9/26 EMA Cross",
            "tf_states": {"1H": "bullish", "4H": "bullish", "1D": "bullish", "1W": "neutral"},
            "analysis": {"score": 72, "verdict": "MODERATE", "components": {}},
        }
        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("config.is_allowed_trading_asset", return_value=True):
            ok_gold, _ = await check_elig(dict(gold_15m_cand))
            self.assertTrue(ok_gold)

        # 2. User continuation SL rule (10x Futures realistic geometry + abstract 2/1/1.5 math):
        # Cost=2.00, SL=1.96 (-2%), New Entry=1.98 (-1% below cost)
        imm_wait, def_wait = evaluate_continuation_entry_sl_target("BUY", 1.96, 1.96, 1.98, 2.00, 1.983, cushion_pct=0.005)
        self.assertIsNone(imm_wait)
        self.assertAlmostEqual(def_wait, 1.98, places=6)

        imm_now, def_now = evaluate_continuation_entry_sl_target("BUY", 1.96, 1.96, 1.98, 2.00, 1.995, cushion_pct=0.005)
        self.assertAlmostEqual(imm_now, 1.98, places=6)
        self.assertIsNone(def_now)

        # Monotonic guard: once SL is already at Cost BE 2.0016, never drop back to 1.98
        imm_be, def_be = evaluate_continuation_entry_sl_target("BUY", 2.0016, 1.96, 1.98, 2.00, 2.05, cushion_pct=0.005)
        self.assertIsNone(imm_be)
        self.assertIsNone(def_be)

        # Partial-loss tighten preserves 1.98 (< Cost 2.00) above 10x liquidation (1.82) when is_trailed=False
        with patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)):
            clamped_198 = enforce_sl_above_liquidation("XRPUSDT", 2.00, 1.98, "BUY", 10.0, exchange_liq_price=1.82, is_trailed=False)
            self.assertAlmostEqual(clamped_198, 1.98, places=4)

        # Deferred 0.50% cushion execution in live 15s monitor + Auto-Heal lock on continuation_trailed
        ex = SharkExchangeExecutor("TestAcc", "test_api_key_123456", "test_api_secret_123456", "http://127.0.0.1")
        ex.enabled = True
        ex.leverage = 10
        ex.send_alert = AsyncMock()
        ex.cancel_over_limit_pending_orders = AsyncMock()
        ex.sweep_expired_entry_orders = AsyncMock()
        ex.modify_stop_loss = AsyncMock(return_value=True)
        ex.place_tp_limits = AsyncMock(return_value=True)
        ex.extract_order_qty = lambda o: float(o.get("qty") or 0)
        ex._tp_order_count_cache = {"XRPUSDT": 1}
        ex._known_live_positions = {"XRPUSDT": {"symbol": "XRPUSDT"}}

        st_cont = {
            "symbol": "XRPUSDT", "side": "BUY", "direction": "BUY", "outcome": "PENDING",
            "initial_sl": 1.96, "cur_sl": 1.96, "tp1": 2.06, "target_r": 1.5,
            "continuation_trailed": True, "continuation_entry_sl": 1.98,
        }
        pos_wait = {"symbol": "XRPUSDT", "positionType": "LONG", "quantity": "10", "entryPrice": "2.00", "markPrice": "1.984", "liquidationPrice": "1.82"}
        sl_ord = {"symbol": "XRPUSDT", "orderId": "sl1", "type": "STOP_MARKET", "placeType": "POSITION", "subType": "STOP_LOSS", "reduceOnly": True, "stopPrice": "1.96", "stopLossPrice": "1.96", "qty": "10"}
        tp_ord = {"symbol": "XRPUSDT", "orderId": "tp1", "type": "LIMIT", "placeType": "POSITION", "subType": "TAKE_PROFIT", "reduceOnly": True, "price": "2.06", "qty": "10", "curMarketPrice": "1.984"}

        # Below 0.50% cushion (1.984 < 1.98 * 1.005 = 1.9899): waits; Auto-Heal ignores tight floor when continuation_trailed=True
        ex.get_open_positions = AsyncMock(return_value=[pos_wait])
        ex.get_open_orders = AsyncMock(return_value=[sl_ord, tp_ord])
        with patch("state.get_latest_symbol_state", side_effect=lambda s: dict(st_cont)), \
             patch("state.update_latest_shark_state", side_effect=lambda s, u: st_cont.update(u) or True), \
             patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
             patch("indicators.get_min_sl_percent", return_value=0.012), \
             patch("indicators.get_sl_cap_percent", return_value=0.025), \
             patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l, liq: sl):
            await ex.sync_and_manage_live_orders(session=MagicMock())
        ex.modify_stop_loss.assert_not_awaited()

        # Clears 0.50% cushion (1.992 >= 1.9899): promotes SL from 1.96 -> 1.98 cleanly (and Auto-Heal won't push 1.98 back to 1.976!)
        pos_go = dict(pos_wait, markPrice="1.992")
        tp_ord_go = dict(tp_ord, curMarketPrice="1.992")
        ex.get_open_positions = AsyncMock(return_value=[pos_go])
        ex.get_open_orders = AsyncMock(side_effect=[[sl_ord, tp_ord_go], [dict(sl_ord, stopPrice="1.98", stopLossPrice="1.98")]])
        with patch("state.get_latest_symbol_state", side_effect=lambda s: dict(st_cont)), \
             patch("state.update_latest_shark_state", side_effect=lambda s, u: st_cont.update(u) or True), \
             patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
             patch("indicators.get_min_sl_percent", return_value=0.012), \
             patch("indicators.get_sl_cap_percent", return_value=0.025), \
             patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l, liq: sl):
            await ex.sync_and_manage_live_orders(session=MagicMock())
        self.assertEqual(ex.modify_stop_loss.await_count, 1)
        self.assertAlmostEqual(ex.modify_stop_loss.call_args[0][3], 1.98, places=4)
        self.assertFalse(ex.modify_stop_loss.call_args.kwargs.get("is_trailed"))

        # 3. Dynamic 4.0% free margin sizing + min ₹500 floor verification
        _, _, _, _, m_usdt_50k, _ = ex.calculate_position_size("SOL/USDT", 100.0, sl_price=98.0, available_margin_inr=50000.0)
        self.assertAlmostEqual(m_usdt_50k * ex.usd_inr_rate, 2000.0, places=2)
        _, _, _, _, m_usdt_floor, _ = ex.calculate_position_size("SOL/USDT", 100.0, sl_price=98.0, available_margin_inr=8000.0)
        self.assertAlmostEqual(m_usdt_floor * ex.usd_inr_rate, 500.0, places=2)

        # 4. Gold 1H alert queue does NOT arm 3h global lockout unless trade executes
        df_gold_1h = _make_retest_df(n=60, tf_minutes=60, age_minutes=48)
        df_gold_4h = _make_retest_df(n=60, tf_minutes=240, age_minutes=210)
        df_gold_15m = _make_retest_df(n=40, tf_minutes=15, age_minutes=10)
        df_gold_30m = _make_retest_df(n=40, tf_minutes=30, age_minutes=20)
        tfs_gold = {"1H": df_gold_1h, "4H": df_gold_4h, "1D": df_gold_4h, "1W": df_gold_4h, "15M": df_gold_15m, "30M": df_gold_30m}
        recorded_cds = []
        with patch("state.is_trading_paused", return_value=(False, 0, "")), \
             patch("config.is_weekend_analysis_blocked", return_value=False), \
             patch("pullback_tracker.is_already_sent", return_value=False), \
             patch("pullback_tracker.is_coin_on_cooldown", return_value=False), \
             patch("pullback_tracker.is_same_level_retest", return_value=False), \
             patch("pullback_tracker.mark_sent"), \
             patch("pullback_tracker.set_coin_cooldown", side_effect=lambda s, tf=None: recorded_cds.append((s, tf))), \
             patch("telegram_bot.queue_alert", new_callable=AsyncMock, return_value=True), \
             patch("indicators.find_liquidity_pool_targets", return_value=(3620.0, (3680.0, 3680.0), (1.5, 1.5), ("1.5R", "1.5R"))):
            await pt.check_symbol_pullbacks("XAU/USDT", tfs_gold)
        self.assertNotIn(("XAU/USDT", None), recorded_cds)

        # 5. Clean Simplifications: BTC 2H +-1.8% threshold, 50% maturity (30m/120m), neutral session=7, unified squeeze RSI
        import signal_analyser as sa
        mc._BTC_PULSE = {
            "btc_15m_dumping": False, "btc_15m_pumping": False,
            "btc_1h_bullish": True, "btc_1h_bearish": False,
            "btc_1h_reclaimed_bull": False, "btc_1h_reclaimed_bear": False,
            "btc_1h_rsi": 52.0, "btc_1h_live_rsi": 52.0,
            "btc_2h_ret": -1.05, "btc_4h_ret": 0.2,
        }
        ok_dip, _ = mc.is_btc_safe_for_altcoins("BUY", "BNB/USDT")
        self.assertTrue(ok_dip)  # Normal -1.05% dip must NOT lock out altcoin BUY
        mc._BTC_PULSE["btc_2h_ret"] = -1.90
        ok_crash, _ = mc.is_btc_safe_for_altcoins("BUY", "BNB/USDT")
        self.assertFalse(ok_crash)

        self.assertEqual(sa._session_score(False)[0], 7)
        self.assertEqual(mc.get_healthy_rsi_bounds("BUY", "1H", setup_kind="squeeze"), (38.0, 80.0))
        self.assertEqual(mc.get_healthy_rsi_bounds("SELL", "1H", setup_kind="squeeze"), (20.0, 62.0))
        sq_cand = {
            "symbol": "SOL/USDT", "signal": "BUY", "aligned_count": 3, "rsi": 40.0,
            "tf_label": "1H", "is_dedicated_squeeze": True,
        }
        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("config.is_allowed_trading_asset", return_value=True):
            ok_sq, _ = await check_elig(dict(sq_cand))
            self.assertTrue(ok_sq)

    async def test_execution_safety_margin_zero_fail_closed_sl_restore_and_close_qty(self):
        from config import AUTO_TRADE_MARGIN_INR
        ex = SharkExchangeExecutor("TestAcc", "test_api_key_123456", "test_api_secret_123456", "http://127.0.0.1")
        ex.send_alert = AsyncMock()
        ex.get_wallet_balance_summary = AsyncMock(return_value="")

        # 1. Default margin_inr matches AUTO_TRADE_MARGIN_INR (₹2,000), not stale ₹1,000
        self.assertEqual(ex.margin_inr, float(AUTO_TRADE_MARGIN_INR))
        self.assertEqual(ex.margin_inr, 2000.0)

        # 2. Explicit 0.0 marginBalance does NOT fall through to walletBalance (50000)
        ex.shark_get = AsyncMock(return_value=(200, {"marginAsset": "INR", "marginBalance": "0", "walletBalance": "50000"}))
        avail_zero = await ex.get_available_margin_inr(MagicMock())
        self.assertEqual(avail_zero, 0.0)

        # 3. Wallet API error returns None and execute_signal_trade fails CLOSED (zero fake deposit alert, zero order)
        ex._positions_cache = (0.0, None)
        ex.get_open_position = AsyncMock(return_value=None)
        ex._last_positions_fetch_ok = True
        ex.has_active_trade_on_exchange = AsyncMock(return_value=False)
        ex.shark_get = AsyncMock(return_value=(500, {"error": "timeout"}))
        ex.shark_post = AsyncMock()
        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("state.is_trading_paused", return_value=(False, 0, "")):
            res_api_fail = await ex.execute_signal_trade(MagicMock(), "SOL/USDT", "BUY", 100.0, 98.0, 103.0, 103.0)
        self.assertEqual(res_api_fail["status"], "skipped")
        self.assertIn("fail-closed", res_api_fail["reason"])
        ex.shark_post.assert_not_awaited()
        ex.send_alert.assert_not_awaited()

        # 4. Concentration Shield (AUTO_TRADE_MAX_MARGIN_PCT=20%): BTC min_lot (~₹2,000) blocked on ₹3,000 free wallet
        ex.get_available_margin_inr = AsyncMock(return_value=3000.0)
        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("state.is_trading_paused", return_value=(False, 0, "")):
            res_conc = await ex.execute_signal_trade(MagicMock(), "BTC/USDT", "BUY", 95000.0, 93500.0, 97250.0, 97250.0)
        self.assertEqual(res_conc["status"], "skipped")
        self.assertIn("concentration cap", res_conc["reason"])
        ex.shark_post.assert_not_awaited()

        # 5. modify_stop_loss restores old SL if new SL + fallback both fail (never leave naked position)
        ex.get_open_orders = AsyncMock(return_value=[{
            "symbol": "SOLUSDT", "orderId": "sl_old", "clientOrderId": "cid_old",
            "type": "STOP_MARKET", "placeType": "POSITION", "subType": "STOP_LOSS",
            "stopLossPrice": "98.5", "stopPrice": "98.5",
        }])
        ex.get_open_position = AsyncMock(return_value={
            "symbol": "SOLUSDT", "positionId": "pos1", "quantity": "2.0",
            "entryPrice": "100.0", "liquidationPrice": "90.0",
        })
        ex.shark_delete = AsyncMock(return_value=(200, {"ok": True}))
        ex.shark_post = AsyncMock(side_effect=[
            (400, {"error": "3011", "message": "activated instantly"}),
            (400, {"error": "3011", "message": "still invalid"}),
            (200, {"orderId": "sl_restored"}),
        ])
        with patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
             patch("executor.round_coin_qty", side_effect=lambda s, q, price=None: float(q)), \
             patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l, liq, is_trailed=False: sl):
            mod_ok = await ex.modify_stop_loss(MagicMock(), "SOLUSDT", "BUY", 101.0, 2.0, is_trailed=True)
        self.assertFalse(mod_ok)
        self.assertEqual(ex.shark_post.await_count, 3)
        self.assertAlmostEqual(ex.shark_post.call_args_list[2][0][2]["stopLossPrice"], 98.5, places=4)

        # 6. close_position_market passes live price to round_coin_qty (keeps 1.6 for TRB @ $40, never clamps to 2)
        # and cancels locking TP limit order to retry on Error 3025
        ex.get_open_position = AsyncMock(return_value={
            "symbol": "TRBUSDT", "positionId": "pos_trb", "positionType": "LONG",
            "quantity": "1.6", "entryPrice": "40.0", "markPrice": "41.0",
        })
        ex.cancel_all_open_orders = AsyncMock(return_value=True)
        ex.get_open_orders = AsyncMock(return_value=[
            {"symbol": "TRBUSDT", "clientOrderId": "tp_lock", "type": "LIMIT", "subType": "TAKE_PROFIT", "placeType": "POSITION"},
            {"symbol": "TRBUSDT", "clientOrderId": "sl_keep", "type": "STOP_MARKET", "subType": "STOP_LOSS", "placeType": "POSITION"},
        ])
        ex.shark_delete = AsyncMock(return_value=(200, {"ok": True}))
        ex.shark_post = AsyncMock(side_effect=[
            (400, {"error": "3025", "message": "exceeds remaining position size"}),
            (200, {"orderId": "closed_trb"}),
        ])
        with patch("asyncio.sleep", new_callable=AsyncMock):
            closed_ok = await ex.close_position_market(MagicMock(), "TRBUSDT", reason="TP1 REVERSAL PROTECTION")
        self.assertTrue(closed_ok)
        self.assertEqual(ex.shark_post.call_args_list[0][0][2]["quantity"], 1.6)
        ex.shark_delete.assert_awaited_once_with(
            ex.shark_delete.call_args[0][0], "/v1/order/delete-order", {"clientOrderId": "tp_lock"}
        )

        # 7. execute_fill_protection emergency SL retry moves away from trigger (BUY *0.997, SELL *1.003),
        # round_price gives 3 decimals for <$10 DOT, and 4%-scaled BE classifier handles ₹19k notional
        from executor import classify_realized_pnl_outcome, round_price as _rp
        self.assertEqual(_rp("DOT/USDT", 3.4567), 3.457)
        self.assertEqual(classify_realized_pnl_outcome(-28.0, entry_price=10.0, qty=19.0, usd_inr_rate=100.0), "BE")
        self.assertEqual(classify_realized_pnl_outcome(-60.0, entry_price=10.0, qty=19.0, usd_inr_rate=100.0), "SL")
        ex_fp = SharkExchangeExecutor("TestAcc", "test_api_key_123456", "test_api_secret_123456", "http://127.0.0.1")
        ex_fp.send_alert = AsyncMock()
        ex_fp.get_wallet_balance_summary = AsyncMock(return_value="")
        ex_fp.get_open_orders = AsyncMock(return_value=[])
        ex_fp.shark_post = AsyncMock(side_effect=[(400, {"error": "3011"}), (200, {"orderId": "sl_safe"}), (200, {"orderId": "tp_ok"})])
        with patch("state.get_latest_symbol_state", return_value={}):
            await ex_fp.execute_fill_protection(MagicMock(), "SOL/USDT", "BUY", "p1", 2.0, sl=100.0, tp1=103.0, tp2=103.0, fill_price=101.5)
        self.assertAlmostEqual(ex_fp.shark_post.call_args_list[1][0][2]["stopLossPrice"], 99.7, places=2)

        # 8. orderId fallback when clientOrderId is omitted in modify_stop_loss and update_trailing_sl_on_tp_hit
        ex_oid = SharkExchangeExecutor("TestAcc", "test_api_key_123456", "test_api_secret_123456", "http://127.0.0.1")
        ex_oid.send_alert = AsyncMock()
        ex_oid.get_open_position = AsyncMock(return_value={
            "symbol": "SOLUSDT", "positionId": "pos_oid", "quantity": "2.0",
            "entryPrice": "100.0", "liquidationPrice": "90.0",
        })
        ex_oid.get_open_orders = AsyncMock(return_value=[{
            "symbol": "SOLUSDT", "orderId": "sl_oid_only",
            "type": "STOP_MARKET", "placeType": "POSITION", "subType": "STOP_LOSS",
            "stopLossPrice": "98.5", "stopPrice": "98.5",
        }])
        ex_oid.shark_delete = AsyncMock(return_value=(200, {"ok": True}))
        ex_oid.shark_post = AsyncMock(return_value=(200, {"orderId": "sl_new_ok"}))
        with patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
             patch("executor.round_coin_qty", side_effect=lambda s, q, price=None: float(q)), \
             patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l, liq, is_trailed=False: sl):
            self.assertTrue(await ex_oid.modify_stop_loss(MagicMock(), "SOLUSDT", "BUY", 100.12, 2.0, is_trailed=True))
        ex_oid.shark_delete.assert_awaited_once_with(
            ex_oid.shark_delete.call_args[0][0], "/v1/order/delete-order", {"orderId": "sl_oid_only"}
        )

        # Full TP1 exit cleanup uses orderId fallback cleanly via shark_delete (no missing cancel_order AttributeError)
        ex_oid.shark_delete.reset_mock()
        ex_oid.get_open_position = AsyncMock(return_value=None)
        ex_oid.get_open_orders = AsyncMock(return_value=[{
            "symbol": "SOLUSDT", "orderId": "sl_rest_oid",
            "type": "STOP_MARKET", "placeType": "POSITION", "subType": "STOP_LOSS",
        }])
        with patch("state.get_latest_symbol_state", return_value={"initial_sl": 98.5, "signal": "BUY", "total_qty": 2.0}), \
             patch("state._load", return_value={}), \
             patch("state._save"):
            await ex_oid.update_trailing_sl_on_tp_hit(MagicMock(), "SOLUSDT", "TP1", 100.0, 102.25, 102.25)
        ex_oid.shark_delete.assert_awaited_once_with(
            ex_oid.shark_delete.call_args[0][0], "/v1/order/delete-order", {"orderId": "sl_rest_oid"}
        )

    async def test_xauusdt_routes_to_binance_futures_and_blocks_oanda_xauusd(self):
        import fetcher
        import web_dashboard as wd

        self.assertIn("XAU/USDT", pt.COMMODITIES)
        self.assertNotIn("XAU/USD", pt.COMMODITIES)

        # Eligibility blocks OANDA XAU/USD while keeping Binance Futures XAU/USDT active
        check_elig = _extract_eligibility_fn()
        base_cand = {
            "symbol": "XAU/USD", "signal": "SELL", "aligned_count": 3, "rsi": 42.0,
            "adx": 26.0, "tf_label": "15M", "cross_type": "EMA 26 Resistance Retest",
            "tf_states": {"1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "neutral"},
            "analysis": {"score": 74, "verdict": "MODERATE", "components": {}},
        }
        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("config.is_allowed_trading_asset", return_value=True):
            ok_usd, reason_usd = await check_elig(dict(base_cand))
            ok_usdt, _ = await check_elig(dict(base_cand, symbol="XAU/USDT"))
        self.assertFalse(ok_usd)
        self.assertIn("OANDA XAU/USD disabled", reason_usd)
        self.assertTrue(ok_usdt)

        class _FakeResp:
            def __init__(self, status, payload):
                self.status = status
                self._payload = payload
            async def json(self):
                return self._payload
            async def __aenter__(self):
                return self
            async def __aexit__(self, exc_type, exc, tb):
                return False

        # Mocked HTTP session: XAU/USDT hits fapi.binance.com first (never OANDA _fetch_spot_gold_sync)
        called_urls = []
        sample_fapi = [
            [1796186700000 + i * 900000, "3607.5", "3611.2", "3606.2", "3609.0", "5230.0", 0, "0", 1, "2500.0"]
            for i in range(6)
        ]
        fake_session = MagicMock()
        def _mock_get(url, **kwargs):
            called_urls.append(url)
            if "fapi.binance.com/fapi/v1/klines" in url:
                return _FakeResp(200, sample_fapi)
            if "bybit.com" in url:
                return _FakeResp(500, {})
            if "fapi.binance.com/fapi/v1/ticker/price" in url:
                return _FakeResp(200, {"symbol": "XAUUSDT", "price": "3616.16"})
            return _FakeResp(400, {})
        fake_session.get = MagicMock(side_effect=_mock_get)

        fetcher._ohlcv_cache.clear()
        with patch("fetcher._fetch_spot_gold_sync", side_effect=AssertionError("Must not call OANDA spot for XAU/USDT")):
            df_xau = await fetcher.fetch_ohlcv_async(fake_session, "XAU/USDT", "15m", 10, asyncio.Semaphore(2))
        self.assertIsNotNone(df_xau)
        self.assertEqual(len(df_xau), 6)
        self.assertAlmostEqual(float(df_xau["close"].iloc[-1]), 3609.0, places=2)
        self.assertTrue(any("fapi.binance.com/fapi/v1/klines?symbol=XAUUSDT" in u for u in called_urls))

        # When Binance FAPI is blocked (451), fallback uses Bybit Linear XAUUSDT (still never OANDA)
        called_urls.clear()
        fetcher._ohlcv_cache.clear()
        sample_bybit = {
            "retCode": 0,
            "result": {
                "list": [
                    [str(1796186700000 + (5 - i) * 900000), "3609.0", "3619.0", "3608.0", "3618.0", "640.0", "2300000"]
                    for i in range(6)
                ]
            },
        }
        def _mock_get_bybit(url, **kwargs):
            called_urls.append(url)
            if "fapi.binance.com" in url:
                return _FakeResp(451, {})
            if "api.bybit.com/v5/market/kline" in url:
                return _FakeResp(200, sample_bybit)
            return _FakeResp(404, {})
        fake_session.get = MagicMock(side_effect=_mock_get_bybit)
        with patch("fetcher._fetch_spot_gold_sync", side_effect=AssertionError("Must not call OANDA fallback")):
            df_bybit = await fetcher.fetch_ohlcv_async(fake_session, "XAU/USDT", "15m", 10, asyncio.Semaphore(2))
        self.assertIsNotNone(df_bybit)
        self.assertTrue(df_bybit.index.is_monotonic_increasing)
        self.assertAlmostEqual(float(df_bybit["close"].iloc[-1]), 3618.0, places=2)

        # Dashboard live price uses Binance Futures XAUUSDT (fapi) instead of Spot XAUTUSDT on Bybit fallback
        wd._live_px_cache.clear()
        live_urls = []
        def _mock_live_get(url, **kwargs):
            live_urls.append(url)
            if "bybit.com" in url:
                return _FakeResp(403, {})
            if "fapi.binance.com/fapi/v1/ticker/price?symbol=XAUUSDT" in url:
                return _FakeResp(200, {"symbol": "XAUUSDT", "price": "3616.16"})
            return _FakeResp(400, {})
        fake_session.get = MagicMock(side_effect=_mock_live_get)
        px = await wd.fetch_live_market_price(fake_session, "XAUUSDT")
        self.assertAlmostEqual(px, 3616.16, places=2)
        self.assertFalse(any("XAUTUSDT" in u for u in live_urls))

    async def test_night_be_profit_lock_and_idle_sync_throttle(self):
        import time
        import indicators as ind
        import web_dashboard as wd

        def _make_exec_with_sl(mark_px, sl_px="98.0"):
            ex = SharkExchangeExecutor("TestAcc", "test_api_key_123456", "test_api_secret_123456", "http://127.0.0.1")
            ex.send_alert = AsyncMock()
            ex.cancel_over_limit_pending_orders = AsyncMock()
            ex.sweep_expired_entry_orders = AsyncMock(return_value=set())
            ex.modify_stop_loss = AsyncMock(return_value=True)
            ex.get_open_positions = AsyncMock(return_value=[{
                "symbol": "SOLUSDT", "positionSide": "LONG", "positionType": "LONG",
                "quantity": "2.0", "entryPrice": "100.0", "markPrice": str(mark_px),
            }])
            ex.get_open_orders = AsyncMock(return_value=[
                {"symbol": "SOLUSDT", "type": "STOP_MARKET", "placeType": "POSITION", "subType": "STOP_LOSS", "stopLossPrice": sl_px, "stopPrice": sl_px},
                {"symbol": "SOLUSDT", "type": "LIMIT", "placeType": "POSITION", "subType": "TAKE_PROFIT", "reduceOnly": True, "price": "103.0"},
            ])
            return ex

        st_entry = {"signal": "BUY", "initial_sl": 98.0, "tp1": 103.0, "tp2": 103.0, "outcome": "PENDING"}

        # 1. Night window at +0.40R (mark=100.80, risk=2.0) -> no Night BE yet
        ex_low = _make_exec_with_sl(100.80)
        with patch("executor.is_night_maintenance_window", return_value=True), \
             patch("state.get_latest_symbol_state", return_value=dict(st_entry)), \
             patch.object(ind, "get_btc_shock_context", return_value={"active": False}), \
             patch.object(wd, "fetch_live_market_price", new_callable=AsyncMock, return_value=100.80):
            await ex_low.sync_and_manage_live_orders(MagicMock())
        ex_low.modify_stop_loss.assert_not_awaited()

        # 2. Daytime window at +0.55R (mark=101.10) -> no Night BE (daytime auto-BE waits for +0.90R)
        ex_day = _make_exec_with_sl(101.10)
        with patch("executor.is_night_maintenance_window", return_value=False), \
             patch("state.get_latest_symbol_state", return_value=dict(st_entry)), \
             patch.object(ind, "get_btc_shock_context", return_value={"active": False}), \
             patch.object(wd, "fetch_live_market_price", new_callable=AsyncMock, return_value=101.10):
            await ex_day.sync_and_manage_live_orders(MagicMock())
        ex_day.modify_stop_loss.assert_not_awaited()

        # 3. Night window at +0.55R (mark=101.10) -> Night Profit-Lock arms BE at Entry + 0.12% (100.12)
        ex_night = _make_exec_with_sl(101.10)
        with patch("executor.is_night_maintenance_window", return_value=True), \
             patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
             patch("state.get_latest_symbol_state", return_value=dict(st_entry)), \
             patch("state.update_latest_shark_state") as m_upd, \
             patch.object(ind, "get_btc_shock_context", return_value={"active": False}), \
             patch.object(wd, "fetch_live_market_price", new_callable=AsyncMock, return_value=101.10):
            await ex_night.sync_and_manage_live_orders(MagicMock())
        ex_night.modify_stop_loss.assert_awaited_once_with(
            ex_night.modify_stop_loss.call_args[0][0], "SOLUSDT", "BUY", 100.12, 2.0, is_trailed=True
        )
        m_upd.assert_called()
        self.assertTrue(any("NIGHT PROFIT-LOCK" in str(c) for c in ex_night.send_alert.call_args_list))

        # 4. Idempotent when SL already at BE (100.12)
        ex_done = _make_exec_with_sl(101.10, sl_px="100.12")
        with patch("executor.is_night_maintenance_window", return_value=True), \
             patch("state.get_latest_symbol_state", return_value=dict(st_entry)), \
             patch.object(ind, "get_btc_shock_context", return_value={"active": False}), \
             patch.object(wd, "fetch_live_market_price", new_callable=AsyncMock, return_value=101.10):
            await ex_done.sync_and_manage_live_orders(MagicMock())
        ex_done.modify_stop_loss.assert_not_awaited()

        # 5. MultiAccountExecutor skips sleeping idle account inside idle_interval while syncing active account
        acc_idle = MagicMock()
        acc_idle.is_configured.return_value = True
        acc_idle._was_idle = True
        acc_idle._last_sync_at = time.monotonic() - 5.0
        acc_idle._last_order_placed_at = time.monotonic() - 120.0
        acc_idle.sync_and_manage_live_orders = AsyncMock()

        acc_active = MagicMock()
        acc_active.is_configured.return_value = True
        acc_active._was_idle = False
        acc_active._last_sync_at = time.monotonic() - 5.0
        acc_active._last_order_placed_at = 0.0
        acc_active.sync_and_manage_live_orders = AsyncMock()

        ma = MultiAccountExecutor.__new__(MultiAccountExecutor)
        ma.accounts = [acc_idle, acc_active]
        ma._max_concurrency = 5
        ma._dispatch_sem = asyncio.Semaphore(5)
        ma.sync_accounts_fill_parity = AsyncMock()
        with patch.dict(os.environ, {"SHARK_IDLE_SYNC_INTERVAL_SECONDS": "20"}):
            await ma.sync_and_manage_live_orders(MagicMock())
        acc_idle.sync_and_manage_live_orders.assert_not_awaited()
        acc_active.sync_and_manage_live_orders.assert_awaited_once()

    async def test_all_commodities_usdt_perps_and_block_legacy_usd(self):
        import fetcher
        import web_dashboard as wd

        self.assertEqual(pt.COMMODITIES, ["XAU/USDT", "NATGAS/USDT", "CL/USDT", "XAG/USDT"])
        for sym_u in pt.COMMODITIES:
            self.assertTrue(sym_u.endswith("/USDT"))

        check_elig = _extract_eligibility_fn()
        base_cand = {
            "symbol": "NATGAS/USDT", "signal": "BUY", "aligned_count": 3, "rsi": 52.0,
            "adx": 26.0, "tf_label": "1H", "cross_type": "EMA 26 Support Retest",
            "tf_states": {"1H": "bullish", "4H": "bullish", "1D": "bullish", "1W": "neutral"},
            "analysis": {"score": 74, "verdict": "MODERATE", "components": {}},
        }
        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("config.is_allowed_trading_asset", return_value=True):
            for legacy_usd in ("XAU/USD", "XAG/USD", "CL/USD", "NATGAS/USD"):
                ok_l, rsn_l = await check_elig(dict(base_cand, symbol=legacy_usd))
                self.assertFalse(ok_l, f"Legacy CFD {legacy_usd} must be blocked")
            for live_usdt in ("XAU/USDT", "XAG/USDT", "CL/USDT", "NATGAS/USDT"):
                ok_u, rsn_u = await check_elig(dict(base_cand, symbol=live_usdt))
                self.assertTrue(ok_u, f"USDT perp {live_usdt} rejected: {rsn_u}")

        class _FakeResp:
            def __init__(self, status, payload):
                self.status = status
                self._payload = payload
            async def json(self):
                return self._payload
            async def __aenter__(self):
                return self
            async def __aexit__(self, exc_type, exc, tb):
                return False

        # NATGAS/USDT fetches Binance FAPI (fallback Bitget USDT-Futures), NEVER OANDA/yfinance _fetch_commodity_sync
        sample_bitget = {
            "code": "00000",
            "data": [
                [str(1796187600000 + i * 3600000), "3.510", "3.540", "3.505", f"{3.515 + i * 0.002:.3f}", "7100.0", "25000.0"]
                for i in range(6)
            ],
        }
        fake_session = MagicMock()
        def _mock_natgas(url, **kwargs):
            if "fapi.binance.com/fapi/v1/klines" in url:
                return _FakeResp(451, {})
            if "api.bitget.com/api/v2/mix/market/candles" in url and "NATGASUSDT" in url:
                return _FakeResp(200, sample_bitget)
            if "api.bitget.com/api/v2/mix/market/ticker" in url and "NATGASUSDT" in url:
                return _FakeResp(200, {"code": "00000", "data": [{"lastPr": "3.527", "markPrice": "3.527"}]})
            return _FakeResp(404, {})
        fake_session.get = MagicMock(side_effect=_mock_natgas)

        fetcher._ohlcv_cache.clear()
        wd._live_px_cache.clear()
        with patch("fetcher._fetch_commodity_sync", side_effect=AssertionError("Must not call OANDA/yfinance for /USDT commodities")):
            df_ng = await fetcher.fetch_ohlcv_async(fake_session, "NATGAS/USDT", "1h", 10, asyncio.Semaphore(2))
            self.assertIsNotNone(df_ng)
            self.assertAlmostEqual(float(df_ng["close"].iloc[-1]), 3.525, places=3)
            px_ng = await wd.fetch_live_market_price(fake_session, "NATGASUSDT")
            self.assertAlmostEqual(px_ng, 3.527, places=3)

    async def test_streamlined_helpers_and_idle_parity_skip(self):
        import numpy as np
        import pandas as pd
        import market_cache as mc
        from executor import (
            SharkExchangeExecutor,
            MultiAccountExecutor,
            _extract_sl_orders,
            _extract_tp_orders,
            _order_sl_price,
        )
        from indicators import _compute_indicators
        from main import _ensure_indicators, _to_utc_dt

        sample_orders = [
            {"type": "LIMIT", "placeType": "ORDER_FORM", "stopLossPrice": "100.5", "side": "SELL"},
            {"type": "STOP_LIMIT", "subType": "STOP_LOSS", "stopLossPrice": "95.2", "side": "SELL"},
            {"type": "LIMIT", "placeType": "POSITION", "reduceOnly": True, "price": "110.0", "side": "SELL"},
        ]
        sl_only = _extract_sl_orders(sample_orders)
        tp_only = _extract_tp_orders(sample_orders, exit_side="SELL")
        self.assertEqual(len(sl_only), 1)
        self.assertAlmostEqual(_order_sl_price(sl_only[0]), 95.2)
        self.assertEqual(len(tp_only), 1)
        self.assertEqual(tp_only[0]["price"], "110.0")

        acc1 = MagicMock(spec=SharkExchangeExecutor)
        acc1.is_configured.return_value = True
        acc1._was_idle = True
        acc1._last_sync_at = 0.0
        acc1._last_order_placed_at = 0.0
        acc1.sync_and_manage_live_orders = AsyncMock()
        acc2 = MagicMock(spec=SharkExchangeExecutor)
        acc2.is_configured.return_value = True
        acc2._was_idle = True
        acc2._last_sync_at = 0.0
        acc2._last_order_placed_at = 0.0
        acc2.sync_and_manage_live_orders = AsyncMock()

        multi = MultiAccountExecutor.__new__(MultiAccountExecutor)
        multi.accounts = [acc1, acc2]
        multi._max_concurrency = 4
        multi._run_bounded = lambda fn, max_retries=1: fn()
        multi.sync_accounts_fill_parity = AsyncMock()

        await multi.sync_and_manage_live_orders(MagicMock())
        multi.sync_accounts_fill_parity.assert_not_awaited()

        acc2._was_idle = False
        await multi.sync_and_manage_live_orders(MagicMock())
        multi.sync_accounts_fill_parity.assert_awaited_once()

        idx = pd.date_range("2026-12-01", periods=60, freq="15min", tz="UTC")
        closes = np.linspace(100.0, 112.0, 60)
        df_ind = _compute_indicators(pd.DataFrame({
            "open": closes - 0.2,
            "high": closes + 0.4,
            "low": closes - 0.4,
            "close": closes,
            "volume": np.linspace(1000.0, 1500.0, 60),
        }, index=idx))
        for col in ("ema_9", "ema_26", "ema_34", "ema_89", "ema_200", "sma_200", "rsi", "atr", "adx"):
            self.assertIn(col, df_ind.columns)
        for dropped in ("ema_21", "sma_50", "tr0", "+dm", "dx"):
            self.assertNotIn(dropped, df_ind.columns)
        self.assertIs(_ensure_indicators(df_ind), df_ind)
        self.assertIsNotNone(_to_utc_dt(idx[-1]).tzinfo)

        mc.MARKET_CACHE.clear()
        mc.update_symbol_cache("BTC/USDT", {"15M": df_ind})
        self.assertIn("15m", mc.MARKET_CACHE["BTC/USDT"]["timeframes"])

    async def test_chaser_cascade_symmetry_and_bottom_reversal_longs(self):
        import numpy as np
        import pandas as pd
        import market_cache as mc
        import main as bot_main
        from signal_analyser import analyse_signal

        # 1. Symmetrical Runaway Chaser validator: cascade momentum vs counter-wick traps
        sell_ai = analyse_signal(
            symbol="BTC/USDT", signal="SELL", rsi=5.6, adx=24.0,
            volume=11000.0, volume_sma=1000.0, macd_line=-400.0, macd_signal_val=-200.0,
            body_ratio=0.87, aligned_count=4, tf_label="15M",
        )
        sell_non_rsi = sell_ai["score"] - sell_ai["components"]["rsi"]
        ok_dump, r_dump = mc.validate_runaway_chase(
            "SELL", 5.6, body_ratio=0.87, upper_wick=0.03, lower_wick=0.10,
            vol_ratio=10.9, adx_1h=24.0, analysis_score=sell_ai["score"], non_rsi_score=sell_non_rsi,
        )
        self.assertTrue(ok_dump, r_dump)

        ok_hammer_trap, _ = mc.validate_runaway_chase(
            "SELL", 18.0, body_ratio=0.52, upper_wick=0.03, lower_wick=0.45,
            vol_ratio=4.0, adx_1h=25.0, analysis_score=sell_ai["score"], non_rsi_score=sell_non_rsi,
        )
        self.assertFalse(ok_hammer_trap, "Must block SELL chase when candle has >35% bottom rejection wick")

        buy_ai = analyse_signal(
            symbol="BTC/USDT", signal="BUY", rsi=84.0, adx=27.0,
            volume=5000.0, volume_sma=1000.0, macd_line=400.0, macd_signal_val=200.0,
            body_ratio=0.82, aligned_count=4, tf_label="15M",
        )
        buy_non_rsi = buy_ai["score"] - buy_ai["components"]["rsi"]
        ok_pump, r_pump = mc.validate_runaway_chase(
            "BUY", 84.0, body_ratio=0.82, upper_wick=0.10, lower_wick=0.08,
            vol_ratio=5.0, adx_1h=27.0, analysis_score=buy_ai["score"], non_rsi_score=buy_non_rsi,
        )
        self.assertTrue(ok_pump, r_pump)

        ok_shoot_trap, _ = mc.validate_runaway_chase(
            "BUY", 84.0, body_ratio=0.52, upper_wick=0.46, lower_wick=0.02,
            vol_ratio=4.0, adx_1h=27.0, analysis_score=buy_ai["score"], non_rsi_score=buy_non_rsi,
        )
        self.assertFalse(ok_shoot_trap, "Must block BUY chase when candle has >35% top shooting-star wick")

        # 2. Eligibility parity check allows extended cascade Runaway Chaser after validation
        check_elig = _extract_eligibility_fn()
        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("config.is_allowed_trading_asset", return_value=True):
            ok_el, r_el = await check_elig({
                "symbol": "ETH/USDT", "signal": "SELL", "aligned_count": 3, "rsi": 5.9,
                "adx": 26.6, "vol_ratio": 7.8, "body_ratio": 0.89,
                "lower_wick_ratio": 0.08, "upper_wick_ratio": 0.03,
                "non_rsi_score": sell_non_rsi, "analysis": sell_ai,
                "funding_pct": 0.01, "tf_label": "15M", "is_runaway_chase": True,
                "tf_states": {"1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "neutral"},
            })
            self.assertTrue(ok_el, r_el)

        # 3. BTC Micro-Gate cascade bypass (oversold SELL / overbought BUY) + Bottom Reversal bypass once 15M stable
        mc._BTC_PULSE = {
            "btc_15m_dumping": False, "btc_15m_pumping": False,
            "btc_1h_bullish": False, "btc_1h_bearish": True,
            "btc_1h_reclaimed_bull": False, "btc_1h_reclaimed_bear": True,
            "btc_1h_rsi": 22.0, "btc_1h_live_rsi": 21.5,
            "btc_2h_ret": -2.1, "btc_4h_ret": -1.5,
        }
        ok_cas_sell, r_cas = mc.is_btc_safe_for_altcoins("SELL", "ETH/USDT", is_cascade_chaser=True)
        self.assertTrue(ok_cas_sell, r_cas)
        ok_bot_buy, r_bot = mc.is_btc_safe_for_altcoins("BUY", "SOL/USDT", is_bottom_reversal=True)
        self.assertTrue(ok_bot_buy, r_bot)

        mc._BTC_PULSE["btc_15m_dumping"] = True
        ok_bot_blocked, _ = mc.is_btc_safe_for_altcoins("BUY", "SOL/USDT", is_bottom_reversal=True)
        self.assertFalse(ok_bot_blocked, "Bottom reversal must still wait when BTC 15M is actively dumping")

        # 4. End-to-end 1H Capitulation Bottom Bear-Trap sweep reclaim on Commodity (XAU/USDT) -> BUY candidate
        now_utc = datetime.now(timezone.utc) - timedelta(minutes=30)
        now_15 = datetime.now(timezone.utc) - timedelta(minutes=5)
        idx_1h = pd.date_range(end=now_utc, periods=60, freq="1h", tz="UTC")
        closes_1h = np.full(60, 106.0)
        opens_1h = np.full(60, 106.3)
        highs_1h = np.full(60, 107.0)
        lows_1h = np.full(60, 99.0)
        vols_1h = np.full(60, 1000.0)
        # Drop from 106 down to ~99.2 range bottom so 1H RSI enters oversold (<35) before sweeping 99.0
        for j in range(44, 58):
            closes_1h[j] = 106.0 - (j - 43) * 0.48
            opens_1h[j] = closes_1h[j] + 0.25
            lows_1h[j] = closes_1h[j] - 0.15
        lows_1h[46:58] = 99.0
        opens_1h[-2], lows_1h[-2], highs_1h[-2], closes_1h[-2], vols_1h[-2] = 98.6, 97.5, 99.7, 99.5, 2200.0
        opens_1h[-1], lows_1h[-1], highs_1h[-1], closes_1h[-1], vols_1h[-1] = 99.5, 99.4, 100.1, 100.0, 900.0
        df_1h = pd.DataFrame({
            "open": opens_1h, "high": highs_1h, "low": lows_1h, "close": closes_1h, "volume": vols_1h,
        }, index=idx_1h)

        idx_15m = pd.date_range(end=now_15, periods=40, freq="15min", tz="UTC")
        df_15m = pd.DataFrame({
            "open": np.full(40, 99.0), "high": np.full(40, 99.4),
            "low": np.full(40, 98.7), "close": np.full(40, 99.1), "volume": np.full(40, 500.0),
        }, index=idx_15m)
        df_15m.iloc[-3, df_15m.columns.get_loc("high")] = 99.4
        df_15m.iloc[-2, df_15m.columns.get_loc("open")] = 99.1
        df_15m.iloc[-2, df_15m.columns.get_loc("high")] = 99.9
        df_15m.iloc[-2, df_15m.columns.get_loc("close")] = 99.7
        df_15m.iloc[-1, df_15m.columns.get_loc("high")] = 100.0

        mc._BTC_PULSE["btc_15m_dumping"] = False
        mc._BTC_PULSE["btc_2h_ret"] = -1.0
        tf_bundle = {"1H": df_1h, "15M": df_15m, "4H": df_1h, "1D": df_1h, "1W": df_1h}
        with patch("config.is_weekend_analysis_blocked", return_value=False), \
             patch("state.is_already_sent", return_value=False), \
             patch("state.mark_sent"), \
             patch("fetcher.fetch_futures_microstructure_async", new=AsyncMock(return_value={"funding_pct": 0.0, "cvd_metrics": {"is_aligned": True}})), \
             patch("telegram_bot.queue_alert", new=AsyncMock(return_value=True)), \
             patch("indicators.analyze_crossovers", return_value=[]):
            res_cands = await bot_main.process_symbol_async(
                MagicMock(), "XAU/USDT", asyncio.Semaphore(2),
                tf_data=tf_bundle, shock_ctx={"active": False},
                tf_states={"15M": "bullish", "1H": "bearish", "4H": "bullish", "1D": "bullish", "1W": "neutral"},
            )
            trap_cands = [x for x in (res_cands or []) if x.get("is_trap_reversal")]
            self.assertTrue(trap_cands, "Expected commodity 1H bottom Bear Trap BUY candidate on sweep + reclaim + 15M CHoCH")
            self.assertEqual(trap_cands[0]["signal"], "BUY")

        # 5. End-to-end 15M Runaway Chase SELL during active BTC Clean Cascade Shock (with RSI < 28)
        idx_1h_dn = pd.date_range(end=now_utc, periods=60, freq="1h", tz="UTC")
        dn_1h = np.linspace(120.0, 96.0, 60)
        df_1h_dn = pd.DataFrame({
            "open": dn_1h + 0.3, "high": dn_1h + 0.6, "low": dn_1h - 0.5, "close": dn_1h, "volume": np.full(60, 1200.0),
        }, index=idx_1h_dn)
        idx_15_dn = pd.date_range(end=now_15, periods=40, freq="15min", tz="UTC")
        closes_rc = np.full(40, 100.0)
        opens_rc = np.full(40, 100.1)
        highs_rc = np.full(40, 100.5)
        lows_rc = np.full(40, 99.6)
        vols_rc = np.full(40, 500.0)
        opens_rc[-2], highs_rc[-2], lows_rc[-2], closes_rc[-2], vols_rc[-2] = 99.7, 99.8, 97.9, 98.0, 3500.0
        opens_rc[-1], highs_rc[-1], lows_rc[-1], closes_rc[-1], vols_rc[-1] = 98.0, 98.1, 97.7, 97.8, 800.0
        df_15_dn = pd.DataFrame({
            "open": opens_rc, "high": highs_rc, "low": lows_rc, "close": closes_rc, "volume": vols_rc,
        }, index=idx_15_dn)
        with patch("config.is_weekend_analysis_blocked", return_value=False), \
             patch("state.is_already_sent", return_value=False), \
             patch("state.is_coin_on_cooldown", return_value=False), \
             patch("state.set_coin_cooldown"), \
             patch("state.mark_sent"), \
             patch("fetcher.fetch_futures_microstructure_async", new=AsyncMock(return_value={"funding_pct": 0.0, "cvd_metrics": {"is_aligned": True}})), \
             patch("telegram_bot.queue_alert", new=AsyncMock(return_value=True)), \
             patch("indicators.analyze_crossovers", return_value=[]):
            rc_res = await bot_main.process_symbol_async(
                MagicMock(), "ETH/USDT", asyncio.Semaphore(2),
                tf_data={"1H": df_1h_dn, "15M": df_15_dn, "4H": df_1h_dn, "1D": df_1h_dn, "1W": df_1h_dn},
                shock_ctx={"active": True, "is_clean_cascade": True, "direction": "SELL"},
                tf_states={"15M": "bearish", "1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "bearish"},
            )
            rc_cands = [x for x in (rc_res or []) if x.get("is_runaway_chase")]
            self.assertTrue(rc_cands, "Expected 15M Runaway Chase SELL during BTC clean cascade shock")
            self.assertEqual(rc_cands[0]["signal"], "SELL")

    async def test_chaser_taker_delta_climax_htf_room_and_orderbook_walls(self):
        """
        Verifies Upgrades 1, 2, 3A & 3B on Runaway Chase:
        1) Trigger-candle taker delta dominance rejects Cautious/counter-delta flips.
        2) Climax volume absorption (high vol + weak body or absorbed delta) rejects chase.
        3) HTF 4H/1D swing pivot clearance blocks shorting/buying right into a nearby wall.
        4) Binance L2 orderbook wall detector blocks nearby heavy bid/ask walls symmetrically.
        5) End-to-end process_symbol_async honors orderbook blocking and attaches delta metadata.
        """
        from unittest.mock import AsyncMock, MagicMock, patch
        import asyncio
        from datetime import datetime, timezone, timedelta
        import numpy as np
        import pandas as pd
        import market_cache as mc
        import fetcher as ft
        import main as bot_main

        # 1. Trigger-candle taker delta dominance in calculate_cvd_metrics + validate_runaway_chase
        idx = pd.date_range(end=datetime.now(timezone.utc) + timedelta(minutes=5), periods=10, freq="15min", tz="UTC")
        df_cvd = pd.DataFrame({
            "open": np.full(10, 100.0),
            "high": np.full(10, 100.5),
            "low": np.full(10, 99.0),
            "close": np.linspace(100.0, 97.5, 10),
            "volume": np.full(10, 1000.0),
            # Prior bars heavy sell (taker_buy = 200 -> -60%), but closed bar [-2] flipped to buyer heavy (650 -> +30%)
            "taker_buy_vol": [200.0] * 8 + [650.0, 500.0],
        }, index=idx)
        m_cautious = ft.calculate_cvd_metrics(df_cvd, signal="SELL", closed_only=True)
        self.assertTrue(m_cautious["has_taker_data"])
        self.assertGreater(m_cautious["delta_pct"], 0.0)

        ok_weak, r_weak = mc.validate_runaway_chase(
            "SELL", rsi=19.0, body_ratio=0.75, lower_wick=0.10, vol_ratio=2.3, adx_1h=28.0,
            analysis_score=70, non_rsi_score=58,
            delta_pct=m_cautious["delta_pct"], has_taker_data=True, cvd_aligned=m_cautious["is_aligned"],
        )
        self.assertFalse(ok_weak, "Positive delta on closed trigger bar must reject SELL chase")
        self.assertIn("delta weak", r_weak)

        ok_dom, _ = mc.validate_runaway_chase(
            "SELL", rsi=19.0, body_ratio=0.75, lower_wick=0.10, vol_ratio=2.3, adx_1h=28.0,
            analysis_score=70, non_rsi_score=58,
            delta_pct=-24.0, has_taker_data=True, cvd_aligned=True,
        )
        self.assertTrue(ok_dom)

        ok_buy_weak, _ = mc.validate_runaway_chase(
            "BUY", rsi=79.0, body_ratio=0.75, upper_wick=0.10, vol_ratio=2.3, adx_1h=28.0,
            analysis_score=70, non_rsi_score=58,
            delta_pct=4.0, has_taker_data=True, cvd_aligned=True,
        )
        self.assertFalse(ok_buy_weak, "Weak +4% delta (< +8%) must reject BUY chase")

        # 2. Climax exhaustion / hidden absorption guard
        ok_climax_body, r_climax_body = mc.validate_runaway_chase(
            "SELL", rsi=21.0, body_ratio=0.55, lower_wick=0.15, vol_ratio=4.6, adx_1h=29.0,
            analysis_score=70, non_rsi_score=58,
        )
        self.assertFalse(ok_climax_body, r_climax_body)
        self.assertIn("climax volume", r_climax_body)

        ok_climax_abs, r_climax_abs = mc.validate_runaway_chase(
            "SELL", rsi=21.0, body_ratio=0.72, lower_wick=0.10, vol_ratio=3.8, adx_1h=29.0,
            analysis_score=70, non_rsi_score=58,
            delta_pct=-9.5, has_taker_data=True, cvd_aligned=True,
        )
        self.assertFalse(ok_climax_abs, r_climax_abs)
        self.assertIn("absorbed", r_climax_abs)

        # 3. HTF 4H/1D pivot clearance check (Upgrade 3A)
        idx_4h = pd.date_range(end=datetime.now(timezone.utc) + timedelta(hours=2), periods=25, freq="4h", tz="UTC")
        lows_4h = np.full(25, 102.0)
        highs_4h = np.full(25, 105.0)
        lows_4h[12] = 99.4   # clear 5-bar pivot low (bars 10..14)
        highs_4h[18] = 108.4 # clear 5-bar pivot high (bars 16..20)
        df_4h = pd.DataFrame({
            "open": np.full(25, 103.0), "high": highs_4h, "low": lows_4h,
            "close": np.full(25, 103.0), "volume": np.full(25, 1000.0),
        }, index=idx_4h)

        room_blk, reason_blk, _ = mc.check_htf_room_to_move("SELL", 99.8, 101.2, {"4H": df_4h}, min_clearance_r=0.85)
        self.assertFalse(room_blk, "Shorting 0.4 above 99.4 4H pivot with 1.4 SL (0.29R room) must block")
        self.assertIn("4H swing support", reason_blk)

        room_broke, _, _ = mc.check_htf_room_to_move("SELL", 98.9, 100.3, {"4H": df_4h}, min_clearance_r=0.85)
        self.assertTrue(room_broke, "Breakdown already below 99.4 4H pivot should be allowed (open air)")

        room_buy_blk, reason_buy_blk, _ = mc.check_htf_room_to_move("BUY", 108.0, 106.5, {"4H": df_4h}, min_clearance_r=0.85)
        self.assertFalse(room_buy_blk, "Longing right below 108.4 4H pivot resistance must block")
        self.assertIn("4H swing resistance", reason_buy_blk)

        # 4. L2 Orderbook wall evaluation (Upgrade 3B)
        normal_bids = [[99.9 - i * 0.1, 100.0] for i in range(25)]  # ~$10k per level
        normal_asks = [[100.1 + i * 0.1, 100.0] for i in range(25)]
        ob_clear = ft.evaluate_orderbook_wall(normal_bids, normal_asks, entry_price=100.0, sl_price=101.5, signal="SELL")
        self.assertTrue(ob_clear["available"])
        self.assertFalse(ob_clear["wall_blocking"])

        wall_bids = list(normal_bids)
        wall_bids[4] = [99.5, 2500.0]  # ~$248k wall (25x median) at 0.33R below entry
        ob_wall = ft.evaluate_orderbook_wall(wall_bids, normal_asks, entry_price=100.0, sl_price=101.5, signal="SELL")
        self.assertTrue(ob_wall["wall_blocking"], ob_wall)
        self.assertIn("Bid Support Wall", ob_wall["reason"])

        wall_asks = list(normal_asks)
        wall_asks[4] = [100.5, 2500.0]  # Ask wall at 0.33R above entry
        ob_ask_wall = ft.evaluate_orderbook_wall(normal_bids, wall_asks, entry_price=100.0, sl_price=98.5, signal="BUY")
        self.assertTrue(ob_ask_wall["wall_blocking"], ob_ask_wall)
        self.assertIn("Ask Resistance Wall", ob_ask_wall["reason"])

        # 5. End-to-end process_symbol_async Runaway Chase respects orderbook block and attaches taker delta
        now_utc = datetime.now(timezone.utc) - timedelta(minutes=30)
        now_15 = datetime.now(timezone.utc) - timedelta(minutes=5)
        idx_1h_dn = pd.date_range(end=now_utc, periods=60, freq="1h", tz="UTC")
        dn_1h = np.linspace(120.0, 96.0, 60)
        df_1h_dn = pd.DataFrame({
            "open": dn_1h + 0.3, "high": dn_1h + 0.6, "low": dn_1h - 0.5, "close": dn_1h, "volume": np.full(60, 1200.0),
        }, index=idx_1h_dn)
        idx_15_dn = pd.date_range(end=now_15, periods=40, freq="15min", tz="UTC")
        closes_rc = np.full(40, 100.0)
        opens_rc = np.full(40, 100.1)
        highs_rc = np.full(40, 100.5)
        lows_rc = np.full(40, 99.6)
        vols_rc = np.full(40, 500.0)
        taker_rc = np.full(40, 220.0)
        opens_rc[-2], highs_rc[-2], lows_rc[-2], closes_rc[-2], vols_rc[-2], taker_rc[-2] = 99.7, 99.8, 97.9, 98.0, 1400.0, 350.0  # 2.8x vol (<3.5 climax), -50% delta
        opens_rc[-1], highs_rc[-1], lows_rc[-1], closes_rc[-1], vols_rc[-1], taker_rc[-1] = 98.0, 98.1, 97.7, 97.8, 800.0, 300.0
        df_15_dn = pd.DataFrame({
            "open": opens_rc, "high": highs_rc, "low": lows_rc, "close": closes_rc,
            "volume": vols_rc, "taker_buy_vol": taker_rc,
        }, index=idx_15_dn)

        mc._BTC_PULSE["btc_15m_pumping"] = False
        mc._BTC_PULSE["btc_15m_dumping"] = True
        with patch("config.is_weekend_analysis_blocked", return_value=False), \
             patch("state.is_already_sent", return_value=False), \
             patch("state.is_coin_on_cooldown", return_value=False), \
             patch("state.set_coin_cooldown"), \
             patch("state.mark_sent"), \
             patch("fetcher.fetch_futures_microstructure_async", new=AsyncMock(return_value={
                 "funding_pct": 0.0,
                 "cvd_metrics": {"is_aligned": True, "has_taker_data": True, "delta_pct": -50.0, "absorption_flag": False},
             })), \
             patch("fetcher.fetch_orderbook_depth_async", new=AsyncMock(return_value={"available": True, "wall_blocking": True, "reason": "Test Bid Wall"})), \
             patch("telegram_bot.queue_alert", new=AsyncMock(return_value=True)), \
             patch("indicators.analyze_crossovers", return_value=[]):
            res_blocked = await bot_main.process_symbol_async(
                MagicMock(), "ETH/USDT", asyncio.Semaphore(2),
                tf_data={"1H": df_1h_dn, "15M": df_15_dn, "4H": df_1h_dn, "1D": df_1h_dn, "1W": df_1h_dn},
                shock_ctx={"active": True, "is_clean_cascade": True, "direction": "SELL"},
                tf_states={"15M": "bearish", "1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "bearish"},
            )
            self.assertFalse([x for x in (res_blocked or []) if x.get("is_runaway_chase")], "Orderbook wall must block Runaway Chase")

        with patch("config.is_weekend_analysis_blocked", return_value=False), \
             patch("state.is_already_sent", return_value=False), \
             patch("state.is_coin_on_cooldown", return_value=False), \
             patch("state.set_coin_cooldown"), \
             patch("state.mark_sent"), \
             patch("fetcher.fetch_futures_microstructure_async", new=AsyncMock(return_value={
                 "funding_pct": 0.0,
                 "cvd_metrics": {"is_aligned": True, "has_taker_data": True, "delta_pct": -50.0, "absorption_flag": False},
             })), \
             patch("fetcher.fetch_orderbook_depth_async", new=AsyncMock(return_value={"available": True, "wall_blocking": False, "reason": "Clear"})), \
             patch("telegram_bot.queue_alert", new=AsyncMock(return_value=True)), \
             patch("indicators.analyze_crossovers", return_value=[]):
            res_pass = await bot_main.process_symbol_async(
                MagicMock(), "ETH/USDT", asyncio.Semaphore(2),
                tf_data={"1H": df_1h_dn, "15M": df_15_dn, "4H": df_1h_dn, "1D": df_1h_dn, "1W": df_1h_dn},
                shock_ctx={"active": True, "is_clean_cascade": True, "direction": "SELL"},
                tf_states={"15M": "bearish", "1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "bearish"},
            )
            pass_cands = [x for x in (res_pass or []) if x.get("is_runaway_chase")]
            self.assertTrue(pass_cands)
            self.assertTrue(pass_cands[0]["has_taker_data"])
            self.assertAlmostEqual(pass_cands[0]["delta_pct"], -50.0)

    async def test_t5_daily_bottom_long_strict_1h4h1d_chaser_and_daily_cache(self):
        """
        Verifies the 3-Engine Final Architecture:
        1) MARKET_CACHE tracks daily_live_rsi, daily_closed_rsi, pdl, low_7d, and in_daily_bottom_zone.
        2) T5 Daily-Oversold (<30) Bottom Reclaim Long triggers on Crypto with Sweep + 1H BullDiv + EMA9 Reclaim + BuyVol,
           while rejecting seller-absorption delta (< -5%), non-oversold 1D RSI, and commodities (XAU/USDT).
        3) process_symbol_async -> T5 BUY candidate + queue_alert (1H RSI 52 allowed up to 62) + Auto-Trade eligibility parity.
        4) Runaway Chase strictly enforces 1H+4H+1D alignment (rejects 4H bullish lag trap) and BTC 1H alignment.
        """
        from unittest.mock import AsyncMock, MagicMock, patch
        import asyncio
        from datetime import datetime, timezone, timedelta
        import numpy as np
        import pandas as pd
        import market_cache as mc
        import telegram_bot as tb
        import main as bot_main

        now_utc = datetime.now(timezone.utc) - timedelta(minutes=30)
        now_15 = datetime.now(timezone.utc) - timedelta(minutes=5)
        idx_1h = pd.date_range(end=now_utc, periods=60, freq="1h", tz="UTC")
        idx_1d = pd.date_range(end=idx_1h[-1].normalize(), periods=30, freq="1D", tz="UTC")

        # Daily bars steadily downtrending so 1D RSI (live & closed) < 30 and PDL / 7D Low = 99.5
        d_closes = np.linspace(140.0, 99.6, 30)
        d_opens = d_closes + 1.0
        d_highs = d_opens + 0.5
        d_lows = np.minimum(d_closes - 0.1, 100.0)
        d_lows[-3:] = [99.5, 99.5, 99.0]
        d_opens[-1], d_highs[-1], d_lows[-1], d_closes[-1] = 100.0, 102.0, 99.0, 101.6
        df_1d_bot = pd.DataFrame({
            "open": d_opens, "high": d_highs, "low": d_lows,
            "close": d_closes, "volume": np.full(30, 50000.0),
        }, index=idx_1d)

        # Rising non-oversold 1D control frame (1D RSI stays well above 30 across 48h)
        d_bull = np.linspace(82.0, 102.0, 30)
        df_1d_flat = pd.DataFrame({
            "open": d_bull - 0.5, "high": d_bull + 1.0, "low": d_bull - 1.0,
            "close": d_bull, "volume": np.full(30, 50000.0),
        }, index=idx_1d)

        # 1H bars (len=60, trigger bar i=58):
        # 39..42 steep selloff to 99.5 (deeply oversold RSI), 43..50 bounce to 102.0 (EMA9 lifts),
        # 51..57 mild drift down + bar 57 sweeps 99.1 (< PDL 99.5 & 12H_Low) with higher 1H RSI,
        # bar 58 reclaims above EMA9 on 1.8x volume and +30% taker delta.
        op = np.full(60, 110.1)
        hi = np.full(60, 110.4)
        lo = np.full(60, 109.7)
        cl = np.full(60, 110.0)
        vol = np.full(60, 1000.0)
        tbv = np.full(60, 520.0)

        dump_seq = [107.0, 104.0, 101.5, 99.8]
        for k, val in enumerate(dump_seq, start=39):
            cl[k] = val
            op[k] = val + 1.5
            hi[k] = op[k] + 0.2
            lo[k] = val - 0.15
        lo[42] = 99.5

        bounce_seq = [100.4, 101.0, 101.4, 101.7, 101.9, 102.0, 101.8, 101.6]
        for k, val in enumerate(bounce_seq, start=43):
            cl[k] = val
            op[k] = val - 0.2
            hi[k] = val + 0.2
            lo[k] = val - 0.4

        drift_seq = [101.3, 101.0, 100.7, 100.4, 100.1, 99.9]
        for k, val in enumerate(drift_seq, start=51):
            cl[k] = val
            op[k] = val + 0.15
            hi[k] = op[k] + 0.1
            lo[k] = val - 0.15

        op[57], hi[57], lo[57], cl[57] = 99.9, 100.0, 99.1, 99.6
        op[58], hi[58], lo[58], cl[58], vol[58], tbv[58] = 99.6, 101.8, 99.4, 101.6, 1800.0, 1170.0
        op[59], hi[59], lo[59], cl[59], vol[59], tbv[59] = 101.6, 101.8, 101.3, 101.5, 600.0, 330.0

        df_1h_t5 = pd.DataFrame({
            "open": op, "high": hi, "low": lo, "close": cl, "volume": vol, "taker_buy_vol": tbv,
        }, index=idx_1h)
        idx_15m = pd.date_range(end=now_15, periods=40, freq="15min", tz="UTC")
        df_15m_t5 = pd.DataFrame({
            "open": np.full(40, 101.4), "high": np.full(40, 101.7),
            "low": np.full(40, 101.2), "close": np.full(40, 101.5), "volume": np.full(40, 500.0),
        }, index=idx_15m)

        old_cache = dict(mc.MARKET_CACHE)
        old_pulse = dict(mc._BTC_PULSE)
        old_cross = list(tb.BATCH_CROSSOVERS)
        old_break = list(tb.BATCH_BREAKOUTS)
        old_recent = dict(tb._RECENT_ALERT_TIMESTAMPS)
        try:
            mc.MARKET_CACHE.clear()
            mc._BTC_PULSE = {
                "btc_15m_dumping": False, "btc_15m_pumping": False,
                "btc_1h_bullish": False, "btc_1h_bearish": True,
                "btc_1h_reclaimed_bull": False, "btc_1h_reclaimed_bear": False,
                "btc_1h_rsi": 28.0, "btc_1h_live_rsi": 27.5,
                "btc_2h_ret": -1.2, "btc_4h_ret": -1.8,
            }

            # 1. MARKET_CACHE daily bottom radar tracking
            tf_t5 = {"15M": df_15m_t5, "1H": df_1h_t5, "4H": df_1h_t5, "1D": df_1d_bot}
            mc.update_symbol_cache("SOL/USDT", tf_t5)
            cached = mc.MARKET_CACHE["SOL/USDT"]
            self.assertTrue(cached["in_daily_bottom_zone"])
            self.assertLess(cached["daily_live_rsi"], 30.0)
            self.assertGreater(cached["pdl"], 0.0)
            self.assertGreater(cached["low_7d"], 0.0)
            snap = mc.summarize_market_regime_snapshot()
            self.assertEqual(snap["daily_oversold_count"], 1)
            self.assertTrue(any("SOL/USDT" in item for item in snap["daily_bottom_coins"]))

            # 2. detect_t5_daily_bottom_long unit verification
            with patch("config.is_allowed_trading_asset", return_value=True):
                sig_t5 = mc.detect_t5_daily_bottom_long("SOL/USDT", tf_t5)
                self.assertIsNotNone(sig_t5, "Expected T5 BUY on 1D<30 + PDL/12H sweep + 1H BullDiv + EMA9 reclaim + BuyVol")
                self.assertEqual(sig_t5["signal"], "BUY")
                self.assertAlmostEqual(sig_t5["target_r"], 5.0)
                self.assertLess(sig_t5["min_1d_rsi_48h"], 30.0)
                self.assertGreater(sig_t5["delta_pct"], 0.0)

                self.assertIsNone(
                    mc.detect_t5_daily_bottom_long("SOL/USDT", tf_t5, delta_pct=-12.0, has_taker_data=True),
                    "T5 must reject heavy seller absorption (< -5% taker delta)",
                )
                self.assertIsNone(
                    mc.detect_t5_daily_bottom_long("SOL/USDT", {**tf_t5, "1D": df_1d_flat}),
                    "T5 must reject when 48h minimum 1D RSI >= 30",
                )
                self.assertIsNone(
                    mc.detect_t5_daily_bottom_long("XAU/USDT", tf_t5),
                    "T5 must stay crypto-only (commodities keep 1H Bear/Bull Trap)",
                )

            # 3. E2E process_symbol_async -> T5 BUY candidate + queue_alert + auto-trade eligibility
            with patch("config.is_weekend_analysis_blocked", return_value=False), \
                 patch("config.is_allowed_trading_asset", return_value=True), \
                 patch("state.is_already_sent", return_value=False), \
                 patch("state.is_coin_on_cooldown", return_value=False), \
                 patch("state.set_coin_cooldown"), \
                 patch("state.mark_sent"), \
                 patch("fetcher.fetch_futures_microstructure_async", new=AsyncMock(return_value={
                     "funding_pct": 0.0,
                     "cvd_metrics": {"is_aligned": True, "has_taker_data": True, "delta_pct": 25.0, "absorption_flag": False},
                 })), \
                 patch("telegram_bot.queue_alert", new=AsyncMock(return_value=True)), \
                 patch("indicators.analyze_crossovers", return_value=[]):
                t5_res = await bot_main.process_symbol_async(
                    MagicMock(), "SOL/USDT", asyncio.Semaphore(2),
                    tf_data={**tf_t5, "1W": df_1d_bot}, shock_ctx={"active": False},
                    tf_states={"15M": "bullish", "1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "bearish"},
                )
                t5_cands = [x for x in (t5_res or []) if x.get("is_t5_bottom_long")]
                self.assertTrue(t5_cands, f"Expected T5 bottom BUY candidate in process_symbol_async, got {t5_res}")
                self.assertEqual(t5_cands[0]["signal"], "BUY")
                self.assertAlmostEqual(t5_cands[0]["target_r"], 2.5)

            tb.BATCH_CROSSOVERS.clear()
            tb.BATCH_BREAKOUTS.clear()
            tb._RECENT_ALERT_TIMESTAMPS.clear()
            states_all_bear = {"15M": "bearish", "1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "bearish"}
            with patch("config.is_allowed_trading_asset", return_value=True), \
                 patch("fetcher.fetch_futures_microstructure_async", new_callable=AsyncMock, return_value={"session_info": "NY"}), \
                 patch("fetcher.get_market_session_info", return_value="NY"):
                q_t5 = await tb.queue_alert(
                    "SOL/USDT", "1H", "BUY", 101.6, 99.0, 106.8,
                    states_all_bear, "1H Bottom Reclaim", rsi=52.0, adx=22.0,
                    volume=1800.0, volume_sma=1000.0, macd_line=-0.4, macd_signal_val=-0.6,
                    body_ratio=0.78, is_t5_bottom_long=True, daily_rsi=26.5, sweep_tag="PDL/12H_Low",
                )
                self.assertTrue(q_t5, "queue_alert must allow T5 daily bottom reclaim even when 1H RSI=52 (<=62)")
                queued = tb.BATCH_CROSSOVERS + tb.BATCH_BREAKOUTS
                self.assertTrue(any(x.get("is_t5_bottom_long") for x in queued))

            check_elig = _extract_eligibility_fn()
            with patch("config.is_night_maintenance_window", return_value=False), \
                 patch("config.is_weekend_trading_blocked", return_value=False), \
                 patch("config.is_allowed_trading_asset", return_value=True):
                ok_t5, r_t5 = await check_elig({
                    "symbol": "SOL/USDT", "signal": "BUY", "aligned_count": 0, "rsi": 52.0,
                    "adx": 22.0, "vol_ratio": 1.8, "body_ratio": 0.78,
                    "has_taker_data": True, "delta_pct": 12.0,
                    "daily_rsi": 26.5, "min_1d_rsi_48h": 24.0,
                    "tf_label": "1H", "cross_type": "1H Bottom Reclaim", "is_t5_bottom_long": True,
                    "tf_states": states_all_bear, "funding_pct": 0.0,
                    "analysis": {"score": 68, "verdict": "MODERATE", "components": {"rsi": 10}},
                    "non_rsi_score": 58,
                })
                self.assertTrue(ok_t5, r_t5)

            # 4. Runaway Chase strict 1H+4H+1D alignment + BTC 1H alignment (no SH4 4H-bullish lag trap)
            idx_1h_dn = pd.date_range(end=now_utc, periods=60, freq="1h", tz="UTC")
            dn_1h = np.linspace(120.0, 96.0, 60)
            df_1h_dn = pd.DataFrame({
                "open": dn_1h + 0.3, "high": dn_1h + 0.6, "low": dn_1h - 0.5, "close": dn_1h, "volume": np.full(60, 1200.0),
            }, index=idx_1h_dn)
            idx_15_dn = pd.date_range(end=now_15, periods=40, freq="15min", tz="UTC")
            closes_rc = np.full(40, 100.0)
            opens_rc = np.full(40, 100.1)
            highs_rc = np.full(40, 100.5)
            lows_rc = np.full(40, 99.6)
            vols_rc = np.full(40, 500.0)
            taker_rc = np.full(40, 220.0)
            opens_rc[-2], highs_rc[-2], lows_rc[-2], closes_rc[-2], vols_rc[-2], taker_rc[-2] = 99.7, 99.8, 97.9, 98.0, 1400.0, 350.0
            opens_rc[-1], highs_rc[-1], lows_rc[-1], closes_rc[-1], vols_rc[-1], taker_rc[-1] = 98.0, 98.1, 97.7, 97.8, 800.0, 300.0
            df_15_dn = pd.DataFrame({
                "open": opens_rc, "high": highs_rc, "low": lows_rc, "close": closes_rc,
                "volume": vols_rc, "taker_buy_vol": taker_rc,
            }, index=idx_15_dn)

            mc._BTC_PULSE["btc_15m_dumping"] = True
            mc._BTC_PULSE["btc_1h_bearish"] = True
            mc._BTC_PULSE["btc_1h_bullish"] = False
            with patch("config.is_weekend_analysis_blocked", return_value=False), \
                 patch("state.is_already_sent", return_value=False), \
                 patch("state.is_coin_on_cooldown", return_value=False), \
                 patch("state.set_coin_cooldown"), \
                 patch("state.mark_sent"), \
                 patch("fetcher.fetch_futures_microstructure_async", new=AsyncMock(return_value={
                     "funding_pct": 0.0,
                     "cvd_metrics": {"is_aligned": True, "has_taker_data": True, "delta_pct": -50.0, "absorption_flag": False},
                 })), \
                 patch("fetcher.fetch_orderbook_depth_async", new=AsyncMock(return_value={"available": True, "wall_blocking": False, "reason": "Clear"})), \
                 patch("telegram_bot.queue_alert", new=AsyncMock(return_value=True)), \
                 patch("indicators.analyze_crossovers", return_value=[]):
                # 4a) 4H lagging bullish must reject SELL Runaway Chase (SH4 lag exception removed)
                res_4h_lag = await bot_main.process_symbol_async(
                    MagicMock(), "ETH/USDT", asyncio.Semaphore(2),
                    tf_data={"1H": df_1h_dn, "15M": df_15_dn, "4H": df_1h_dn, "1D": df_1h_dn, "1W": df_1h_dn},
                    shock_ctx={"active": True, "is_clean_cascade": True, "direction": "SELL"},
                    tf_states={"15M": "bearish", "1H": "bearish", "4H": "bullish", "1D": "bearish", "1W": "bearish"},
                )
                self.assertFalse([x for x in (res_4h_lag or []) if x.get("is_runaway_chase")], "4H bullish must block SELL Runaway Chase")

                # 4b) BTC 1H bullish must reject altcoin SELL Runaway Chase even when alt 1H+4H+1D bearish
                mc._BTC_PULSE["btc_1h_bearish"] = False
                mc._BTC_PULSE["btc_1h_bullish"] = True
                res_btc_opp = await bot_main.process_symbol_async(
                    MagicMock(), "ETH/USDT", asyncio.Semaphore(2),
                    tf_data={"1H": df_1h_dn, "15M": df_15_dn, "4H": df_1h_dn, "1D": df_1h_dn, "1W": df_1h_dn},
                    shock_ctx={"active": True, "is_clean_cascade": True, "direction": "SELL"},
                    tf_states={"15M": "bearish", "1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "bearish"},
                )
                self.assertFalse([x for x in (res_btc_opp or []) if x.get("is_runaway_chase")], "BTC 1H bullish must block SELL Runaway Chase")

                # 4c) Clean Cascade Shock unblocks lagging-1H-ADX/lagging-1D/1.65x-vol/-6.5%-delta cascade while still blocking hammers & calm-market weak setups
                ok_cas_val, r_cas_val = mc.validate_runaway_chase(
                    "SELL", rsi=24.0, body_ratio=0.72, upper_wick=0.05, lower_wick=0.10,
                    vol_ratio=1.65, adx_1h=16.5, adx_15m=24.5, analysis_score=70, non_rsi_score=56,
                    delta_pct=-6.5, has_taker_data=True, cvd_aligned=True, is_clean_cascade=True,
                )
                self.assertTrue(ok_cas_val, r_cas_val)
                ok_calm_blk, _ = mc.validate_runaway_chase(
                    "SELL", rsi=24.0, body_ratio=0.72, upper_wick=0.05, lower_wick=0.10,
                    vol_ratio=1.65, adx_1h=16.5, adx_15m=24.5, analysis_score=70, non_rsi_score=56,
                    delta_pct=-6.5, has_taker_data=True, cvd_aligned=True, is_clean_cascade=False,
                )
                self.assertFalse(ok_calm_blk, "Outside clean cascade, 1.65x vol & 1H ADX 16.5 & -6.5% delta must remain strict")
                ok_cas_ham, _ = mc.validate_runaway_chase(
                    "SELL", rsi=24.0, body_ratio=0.52, upper_wick=0.03, lower_wick=0.45,
                    vol_ratio=2.2, adx_1h=18.0, adx_15m=25.0, analysis_score=70, non_rsi_score=56,
                    delta_pct=-12.0, has_taker_data=True, cvd_aligned=True, is_clean_cascade=True,
                )
                self.assertFalse(ok_cas_ham, "Bottom hammer (>35% lower wick) must stay blocked even during clean cascade")

                mc._BTC_PULSE["btc_1h_bearish"] = True
                mc._BTC_PULSE["btc_1h_bullish"] = False
                # Create 15M clean cascade frame (Vol=1.65x, 15M ADX>=22) + lagging 1H alternating chop-then-drop (1H ADX < 22) + bullish 1D
                closes_1h_lag = np.array([100.0 + (0.9 if (k % 2 == 0) else -0.9) for k in range(60)], dtype=float)
                closes_1h_lag[-4:] = [100.5, 99.8, 99.0, 98.7]
                df_1h_lag = pd.DataFrame({
                    "open": closes_1h_lag + 0.3, "high": closes_1h_lag + 0.6,
                    "low": closes_1h_lag - 0.6, "close": closes_1h_lag, "volume": np.full(60, 1200.0),
                }, index=idx_1h_dn)

                closes_cas = np.full(40, 100.0)
                opens_cas = np.full(40, 100.05)
                highs_cas = np.full(40, 100.4)
                lows_cas = np.full(40, 99.6)
                for k in range(28, 38):
                    closes_cas[k] = 100.0 - (k - 27) * 0.15
                    opens_cas[k] = closes_cas[k] + 0.10
                    highs_cas[k] = opens_cas[k] + 0.08
                    lows_cas[k] = closes_cas[k] - 0.08
                vols_cas = np.full(40, 500.0)
                taker_cas = np.full(40, 225.0)
                opens_cas[-2], highs_cas[-2], lows_cas[-2], closes_cas[-2], vols_cas[-2], taker_cas[-2] = 98.4, 98.5, 96.4, 96.6, 825.0, 385.0
                opens_cas[-1], highs_cas[-1], lows_cas[-1], closes_cas[-1], vols_cas[-1], taker_cas[-1] = 96.6, 96.7, 96.2, 96.4, 700.0, 320.0
                df_15_cas = pd.DataFrame({
                    "open": opens_cas, "high": highs_cas, "low": lows_cas, "close": closes_cas,
                    "volume": vols_cas, "taker_buy_vol": taker_cas,
                }, index=idx_15_dn)

                with patch("fetcher.fetch_futures_microstructure_async", new=AsyncMock(return_value={
                    "funding_pct": 0.0,
                    "cvd_metrics": {"is_aligned": True, "has_taker_data": True, "delta_pct": -6.5, "absorption_flag": False},
                })):
                    res_cas_1d_lag = await bot_main.process_symbol_async(
                        MagicMock(), "SOL/USDT", asyncio.Semaphore(2),
                        tf_data={"1H": df_1h_lag, "15M": df_15_cas, "4H": df_1h_dn, "1D": df_1h_dn, "1W": df_1h_dn},
                        shock_ctx={"active": True, "is_clean_cascade": True, "direction": "SELL"},
                        tf_states={"15M": "bearish", "1H": "bearish", "4H": "bearish", "1D": "bullish", "1W": "bullish"},
                    )
                cas_cands = [x for x in (res_cas_1d_lag or []) if x.get("is_runaway_chase")]
                self.assertTrue(cas_cands, "Clean cascade (1H+4H+BTC 1H aligned, 1H ADX<22 with 15M ADX>=22, 1.65x vol, -6.5% delta) must trigger even when 1D is still bullish")
                self.assertEqual(cas_cands[0]["signal"], "SELL")
                self.assertTrue(cas_cands[0]["is_clean_cascade"])
                self.assertLess(cas_cands[0]["adx_1h"], 22.0)
                self.assertGreaterEqual(cas_cands[0]["adx_15m"], 22.0)

                with patch("config.is_night_maintenance_window", return_value=False), \
                     patch("config.is_weekend_trading_blocked", return_value=False), \
                     patch("config.is_allowed_trading_asset", return_value=True):
                    ok_cas_elig, r_cas_elig = await check_elig(cas_cands[0])
                self.assertTrue(ok_cas_elig, r_cas_elig)

                # 4d) Strong individual runaway outside shock (1H ADX>=28, Vol>=2.0x, Body>=55%) also bypasses lagging 1D when 1H+4H+BTC 1H align
                res_strong_solo = await bot_main.process_symbol_async(
                    MagicMock(), "AVAX/USDT", asyncio.Semaphore(2),
                    tf_data={"1H": df_1h_dn, "15M": df_15_dn, "4H": df_1h_dn, "1D": df_1h_dn, "1W": df_1h_dn},
                    shock_ctx={"active": False},
                    tf_states={"15M": "bearish", "1H": "bearish", "4H": "bearish", "1D": "bullish", "1W": "bullish"},
                )
                self.assertTrue([x for x in (res_strong_solo or []) if x.get("is_runaway_chase")], "Strong 1H ADX>=28 / 2.8x vol breakout aligned with 1H+4H+BTC 1H must not wait on 1D EMA")

                # 4e) Adaptive 4H breakout after >4H flash-crash wick (>=1.0R open room passes; <1.0R double-bottom wall blocks)
                df_15_4h_flash = df_15_dn.copy()
                df_15_4h_flash.iloc[10, df_15_4h_flash.columns.get_loc("low")] = 88.0
                res_4h_open = await bot_main.process_symbol_async(
                    MagicMock(), "LINK/USDT", asyncio.Semaphore(2),
                    tf_data={"1H": df_1h_dn, "15M": df_15_4h_flash, "4H": df_1h_dn, "1D": df_1h_dn, "1W": df_1h_dn},
                    shock_ctx={"active": False},
                    tf_states={"15M": "bearish", "1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "bearish"},
                )
                c_4h_open = [x for x in (res_4h_open or []) if x.get("is_runaway_chase")]
                self.assertTrue(c_4h_open, "4H breakdown with >=1.0R room above stale 8H flash wick must trigger 4H Runaway Chaser")
                self.assertEqual(c_4h_open[0]["breakout_window"], "4H")

                df_15_4h_wall = df_15_dn.copy()
                df_15_4h_wall.iloc[10, df_15_4h_wall.columns.get_loc("low")] = 97.6
                res_4h_wall = await bot_main.process_symbol_async(
                    MagicMock(), "NEAR/USDT", asyncio.Semaphore(2),
                    tf_data={"1H": df_1h_dn, "15M": df_15_4h_wall, "4H": df_1h_dn, "1D": df_1h_dn, "1W": df_1h_dn},
                    shock_ctx={"active": False},
                    tf_states={"15M": "bearish", "1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "bearish"},
                )
                self.assertFalse([x for x in (res_4h_wall or []) if x.get("is_runaway_chase")], "4H breakdown <1.0R above 8H double-bottom floor must block")
        finally:
            mc.MARKET_CACHE.clear()
            mc.MARKET_CACHE.update(old_cache)
            mc._BTC_PULSE = old_pulse
            tb.BATCH_CROSSOVERS[:] = old_cross
            tb.BATCH_BREAKOUTS[:] = old_break
            tb._RECENT_ALERT_TIMESTAMPS.clear()
            tb._RECENT_ALERT_TIMESTAMPS.update(old_recent)

    async def test_t5_shock_exempt_gold_2star_scalp_and_conflict_priority(self):
        """
        Verifies the 3 suffocation & conflict-priority fixes:
        1) T5 Crypto Daily-Bottom Reclaim remains active during BTC Whipsaw Shock (even btc_2h_ret=-4.5% once not 15m dumping).
        2) Gold (XAU/USDT) 5M/15M BUY scalps are eligible under 2-Star (1H+4H Bullish) with AI >= 72 & ADX >= 24;
           Crypto 15M 2-Star stays strictly blocked.
        3) resolve_symbol_direction_conflicts & flush_alerts pick single highest-priority/AI-score direction when engines disagree.
        """
        from unittest.mock import AsyncMock, MagicMock, patch
        import asyncio
        from datetime import datetime, timezone, timedelta
        import numpy as np
        import pandas as pd
        import market_cache as mc
        import telegram_bot as tb
        import main as bot_main

        now_utc = datetime.now(timezone.utc) - timedelta(minutes=30)
        now_15 = datetime.now(timezone.utc) - timedelta(minutes=5)
        idx_1h = pd.date_range(end=now_utc, periods=60, freq="1h", tz="UTC")
        idx_1d = pd.date_range(end=idx_1h[-1].normalize(), periods=30, freq="1D", tz="UTC")
        d_closes = np.linspace(140.0, 99.6, 30)
        d_lows = np.minimum(d_closes - 0.1, 100.0)
        d_lows[-3:] = [99.5, 99.5, 99.0]
        df_1d_bot = pd.DataFrame({
            "open": d_closes + 1.0, "high": d_closes + 1.5, "low": d_lows,
            "close": d_closes, "volume": np.full(30, 50000.0),
        }, index=idx_1d)
        df_1d_bot.iloc[-1] = [100.0, 102.0, 99.0, 101.6, 50000.0]

        op = np.full(60, 110.1)
        hi = np.full(60, 110.4)
        lo = np.full(60, 109.7)
        cl = np.full(60, 110.0)
        vol = np.full(60, 1000.0)
        tbv = np.full(60, 520.0)
        for k, val in enumerate([107.0, 104.0, 101.5, 99.8], start=39):
            cl[k], op[k], hi[k], lo[k] = val, val + 1.5, val + 1.7, val - 0.15
        lo[42] = 99.5
        for k, val in enumerate([100.4, 101.0, 101.4, 101.7, 101.9, 102.0, 101.8, 101.6], start=43):
            cl[k], op[k], hi[k], lo[k] = val, val - 0.2, val + 0.2, val - 0.4
        for k, val in enumerate([101.3, 101.0, 100.7, 100.4, 100.1, 99.9], start=51):
            cl[k], op[k], hi[k], lo[k] = val, val + 0.15, val + 0.25, val - 0.15
        op[57], hi[57], lo[57], cl[57] = 99.9, 100.0, 99.1, 99.6
        op[58], hi[58], lo[58], cl[58], vol[58], tbv[58] = 99.6, 101.8, 99.4, 101.6, 1800.0, 1170.0
        op[59], hi[59], lo[59], cl[59], vol[59], tbv[59] = 101.6, 101.8, 101.3, 101.5, 600.0, 330.0
        df_1h_t5 = pd.DataFrame({
            "open": op, "high": hi, "low": lo, "close": cl, "volume": vol, "taker_buy_vol": tbv,
        }, index=idx_1h)
        idx_15m = pd.date_range(end=now_15, periods=40, freq="15min", tz="UTC")
        df_15m_t5 = pd.DataFrame({
            "open": np.full(40, 101.4), "high": np.full(40, 101.7),
            "low": np.full(40, 101.2), "close": np.full(40, 101.5), "volume": np.full(40, 500.0),
        }, index=idx_15m)

        old_pulse = dict(mc._BTC_PULSE)
        old_cross = list(tb.BATCH_CROSSOVERS)
        old_ret = list(tb.BATCH_RETESTS)
        old_brk = list(tb.BATCH_BREAKOUTS)
        try:
            mc._BTC_PULSE = {
                "btc_15m_dumping": False, "btc_15m_pumping": False,
                "btc_1h_bullish": False, "btc_1h_bearish": True,
                "btc_1h_reclaimed_bull": False, "btc_1h_reclaimed_bear": False,
                "btc_1h_rsi": 16.0, "btc_1h_live_rsi": 19.0,
                "btc_2h_ret": -4.5, "btc_4h_ret": -4.8,
            }

            # 1. T5 triggers cleanly even during Whipsaw Shock (Cascade=False, btc_2h_ret=-4.5%)
            with patch("config.is_weekend_analysis_blocked", return_value=False), \
                 patch("config.is_allowed_trading_asset", return_value=True), \
                 patch("state.is_already_sent", return_value=False), \
                 patch("state.is_coin_on_cooldown", return_value=False), \
                 patch("state.set_coin_cooldown"), \
                 patch("state.mark_sent"), \
                 patch("fetcher.fetch_futures_microstructure_async", new=AsyncMock(return_value={
                     "funding_pct": 0.0,
                     "cvd_metrics": {"is_aligned": True, "has_taker_data": True, "delta_pct": 22.0, "absorption_flag": False},
                 })), \
                 patch("telegram_bot.queue_alert", new=AsyncMock(return_value=True)), \
                 patch("indicators.analyze_crossovers", return_value=[]):
                t5_shock_res = await bot_main.process_symbol_async(
                    MagicMock(), "SOL/USDT", asyncio.Semaphore(2),
                    tf_data={"15M": df_15m_t5, "1H": df_1h_t5, "4H": df_1h_t5, "1D": df_1d_bot, "1W": df_1d_bot},
                    shock_ctx={"active": True, "is_clean_cascade": False, "direction": "SELL"},
                    tf_states={"15M": "bullish", "1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "bearish"},
                )
                self.assertTrue([x for x in (t5_shock_res or []) if x.get("is_t5_bottom_long")], "T5 must stay active during BTC whipsaw shock")

            # 2. Unified 15M+1H Commodity rule (no 5M): XAU & XAG 15M 2-Star BUY (1H+4H Bullish) pass; 5M & Crypto 15M blocked
            st_2s_bull = {"1H": "bullish", "4H": "bullish", "1D": "bearish", "1W": "bearish"}
            self.assertTrue(mc.is_2star_1h_4h_bull_long("BUY", st_2s_bull, "15M", symbol="XAU/USDT"))
            self.assertTrue(mc.is_2star_1h_4h_bull_long("BUY", st_2s_bull, "15M", symbol="XAG/USDT"))
            self.assertFalse(mc.is_2star_1h_4h_bull_long("BUY", st_2s_bull, "5M", symbol="XAU/USDT"))
            self.assertFalse(mc.is_2star_1h_4h_bull_long("BUY", st_2s_bull, "15M", symbol="SOL/USDT"))
            check_elig = _extract_eligibility_fn()
            with patch("config.is_night_maintenance_window", return_value=False), \
                 patch("config.is_weekend_trading_blocked", return_value=False), \
                 patch("config.is_allowed_trading_asset", return_value=True), \
                 patch("signal_analyser.analyse_signal", return_value={"score": 78, "verdict": "HIGH", "components": {}}):
                ok_xau15, r_xau15 = await check_elig({
                    "symbol": "XAU/USDT", "signal": "BUY", "aligned_count": 2, "rsi": 63.0,
                    "adx": 28.9, "volume": 16300.0, "volume_sma": 7290.0,
                    "macd_line": 1.7, "macd_signal_val": 0.7, "body_ratio": 0.72,
                    "tf_label": "15M", "cross_type": "9/26 EMA Cross", "tf_states": st_2s_bull,
                })
                self.assertTrue(ok_xau15, r_xau15)
                ok_sol15, _ = await check_elig({
                    "symbol": "SOL/USDT", "signal": "BUY", "aligned_count": 2, "rsi": 55.0,
                    "adx": 28.0, "volume": 1600.0, "volume_sma": 1000.0,
                    "macd_line": 1.7, "macd_signal_val": 0.7, "body_ratio": 0.72,
                    "tf_label": "15M", "cross_type": "9/26 EMA Cross", "tf_states": st_2s_bull,
                })
                self.assertFalse(ok_sol15)

            # 3. Conflict resolver & flush_alerts priority resolution (LONG vs SHORT)
            st_b = {"1H": "bullish", "4H": "bullish", "1D": "bullish", "1W": "neutral"}
            st_s = {"1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "neutral"}
            sol_t5_buy = {"symbol": "SOL/USDT", "signal": "BUY", "tf_label": "1H", "is_t5_bottom_long": True, "quality_score": 74, "aligned_count": 0, "target_r": 2.0, "tf_states": st_s, "entry": 100.0, "sl": 98.0, "tp": 104.0, "cross_type": "1H Bottom Reclaim"}
            sol_pb_sell = {"symbol": "SOL/USDT", "signal": "SELL", "tf_label": "1H", "is_retest": True, "quality_score": 82, "aligned_count": 3, "target_r": 1.5, "tf_states": st_s, "entry": 100.0, "sl": 102.0, "tp": 97.0, "cross_type": "EMA 9 Resistance Retest"}
            eth_buy = {"symbol": "ETH/USDT", "signal": "BUY", "tf_label": "1H", "quality_score": 84, "aligned_count": 3, "target_r": 1.5, "tf_states": st_b, "entry": 2000.0, "sl": 1970.0, "tp": 2045.0, "cross_type": "9/26 EMA Cross"}
            eth_sell = {"symbol": "ETH/USDT", "signal": "SELL", "tf_label": "1H", "quality_score": 71, "aligned_count": 3, "target_r": 1.5, "tf_states": st_s, "entry": 2000.0, "sl": 2030.0, "tp": 1955.0, "cross_type": "9/26 EMA Cross"}
            xau_a = {"symbol": "XAU/USDT", "signal": "BUY", "tf_label": "15M", "quality_score": 80, "aligned_count": 2, "target_r": 1.5, "tf_states": st_2s_bull, "entry": 3600.0, "sl": 3580.0, "tp": 3630.0, "cross_type": "9/26 EMA Cross"}
            xau_b = {"symbol": "XAU/USD", "signal": "SELL", "tf_label": "1H", "is_trap_reversal": True, "quality_score": 76, "aligned_count": 1, "target_r": 1.5, "tf_states": st_s, "entry": 3600.0, "sl": 3620.0, "tp": 3570.0, "cross_type": "Bull Trap"}

            winners = mc.resolve_symbol_direction_conflicts([sol_pb_sell, sol_t5_buy, eth_sell, eth_buy, xau_a, xau_b], log_conflicts=True)
            win_map = {mc._canon_conflict_symbol(w["symbol"]): w["signal"] for w in winners}
            self.assertEqual(win_map["SOLUSDT"], "BUY")
            self.assertEqual(win_map["ETHUSDT"], "BUY")
            self.assertEqual(win_map["XAUUSDT"], "SELL")

            tb.BATCH_BREAKOUTS[:] = [sol_t5_buy]
            tb.BATCH_CROSSOVERS[:] = [eth_buy, eth_sell]
            tb.BATCH_RETESTS[:] = [sol_pb_sell]
            mock_reg = AsyncMock()
            with patch("config.PAPER_TRADING_ENABLED", True), \
                 patch("telegram_bot.send_text_to_chat", new=AsyncMock()), \
                 patch("telegram_bot._send_chunked_digest", new=AsyncMock()), \
                 patch("filter_bot.dispatch_filtered_alert", new=AsyncMock()), \
                 patch("paper_trader.register_paper_trade", new=mock_reg):
                await tb.flush_alerts()
                dispatched = [(c.args[0]["symbol"], c.args[0]["signal"]) for c in mock_reg.call_args_list]
                self.assertEqual(sorted(dispatched), [("ETH/USDT", "BUY"), ("SOL/USDT", "BUY")])
                self.assertEqual(tb.BATCH_CROSSOVERS, [])
                self.assertEqual(tb.BATCH_RETESTS, [])
                self.assertEqual(tb.BATCH_BREAKOUTS, [])
        finally:
            mc._BTC_PULSE = old_pulse
            tb.BATCH_CROSSOVERS[:] = old_cross
            tb.BATCH_RETESTS[:] = old_ret
            tb.BATCH_BREAKOUTS[:] = old_brk


    async def test_btc_ohlcv_cache_depth_and_top25_crypto_hygiene(self):
        import json
        import time
        import config as cfg
        import fetcher
        import indicators as ind

        old_cache = dict(fetcher._ohlcv_cache)
        old_limits = dict(fetcher._ohlcv_cache_limits)
        old_pairs = list(fetcher._cached_pairs)
        old_pairs_ts = fetcher._last_fetch_time
        old_exinfo = set(fetcher._cached_fapi_crypto_symbols)
        old_exinfo_ts = fetcher._last_fapi_exinfo_time
        try:
            # 1. Small-limit OHLCV cache entry (e.g. 10 rows) must NOT satisfy OHLCV_LIMIT=150 request
            fetcher._ohlcv_cache.clear()
            fetcher._ohlcv_cache_limits.clear()
            idx_10 = pd.date_range("2026-12-03 08:00", periods=10, freq="15min", tz="UTC")
            df_10 = pd.DataFrame({
                "open": [100.0] * 10, "high": [101.0] * 10, "low": [99.0] * 10,
                "close": [100.5] * 10, "volume": [500.0] * 10, "taker_buy_vol": [250.0] * 10,
            }, index=idx_10)
            fetcher._ohlcv_cache["BTC/USDT_15m"] = (df_10, time.time())  # Legacy 2-tuple (10 rows)

            base_ms = int(datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
            klines_150 = [
                [base_ms + i * 900_000, "53000", "53100", "52900", "53050", "1200", 0, 0, 0, "650"]
                for i in range(150)
            ]

            class _FakeResp:
                status = 200
                async def json(self):
                    return klines_150
                async def __aenter__(self):
                    return self
                async def __aexit__(self, *args):
                    return False

            mock_sess = MagicMock()
            mock_sess.get.return_value = _FakeResp()
            sem = asyncio.Semaphore(2)

            res_150 = await fetcher.fetch_ohlcv_async(mock_sess, "BTC/USDT", "15m", cfg.OHLCV_LIMIT, sem)
            self.assertIsNotNone(res_150)
            self.assertEqual(len(res_150), 150)
            self.assertEqual(mock_sess.get.call_count, 1)

            # Requesting 10 rows while 150 rows cached serves sliced 10 without shrinking underlying cache
            res_10 = await fetcher.fetch_ohlcv_async(mock_sess, "BTC/USDT", "15m", 10, sem)
            self.assertEqual(len(res_10), 10)
            self.assertEqual(mock_sess.get.call_count, 1)
            res_150_again = await fetcher.fetch_ohlcv_async(mock_sess, "BTC/USDT", "15m", cfg.OHLCV_LIMIT, sem)
            self.assertEqual(len(res_150_again), 150)
            self.assertEqual(mock_sess.get.call_count, 1)

            # 2. check_btc_volatility_shock requests full OHLCV_LIMIT (never limit=10)
            ind._btc_shock_until = None
            captured_limits = []
            async def _spy_fetch(session, sym, itv, lim, semaphore):
                captured_limits.append(lim)
                return res_150
            with patch("fetcher.fetch_ohlcv_async", new=_spy_fetch):
                await ind.check_btc_volatility_shock(MagicMock(), sem)
            self.assertEqual(captured_limits, [cfg.OHLCV_LIMIT])

            # 2b. Dead-cat bounce (+1.1% green 15m bar, 2.3% range) inside -3.5% 2H crash must NOT mark Dir=BUY Clean Cascade
            #     AND a mild normal volatile bar (0.2% body, 1.6% range, +1.5% 2H drift) must NOT trigger a 30m shock freeze!
            df_normal = res_150.copy()
            for k in range(len(df_normal) - 10, len(df_normal) - 2):
                df_normal.iloc[k, df_normal.columns.get_loc("open")] = 44100.0
                df_normal.iloc[k, df_normal.columns.get_loc("close")] = 44600.0
                df_normal.iloc[k, df_normal.columns.get_loc("high")] = 44700.0
                df_normal.iloc[k, df_normal.columns.get_loc("low")] = 44000.0
            df_normal.iloc[-2, df_normal.columns.get_loc("open")] = 44700.0
            df_normal.iloc[-2, df_normal.columns.get_loc("close")] = 44780.0   # 0.18% move
            df_normal.iloc[-2, df_normal.columns.get_loc("high")] = 45050.0
            df_normal.iloc[-2, df_normal.columns.get_loc("low")] = 44330.0    # 1.61% range (<2.2%)
            ind._btc_shock_until = None
            ind._btc_shock_state.clear()
            with patch("fetcher.fetch_ohlcv_async", new=AsyncMock(return_value=df_normal)):
                is_sh_norm, _ = await ind.check_btc_volatility_shock(MagicMock(), sem)
            self.assertFalse(is_sh_norm, "Normal 1.6% range / 1.5% 2H drift must not lock scanner in shock freeze")

            df_bounce = res_150.copy()
            for k in range(len(df_bounce) - 10, len(df_bounce) - 2):
                df_bounce.iloc[k, df_bounce.columns.get_loc("open")] = 46500.0
                df_bounce.iloc[k, df_bounce.columns.get_loc("close")] = 44740.0
                df_bounce.iloc[k, df_bounce.columns.get_loc("high")] = 46600.0
                df_bounce.iloc[k, df_bounce.columns.get_loc("low")] = 44700.0
            df_bounce.iloc[-2, df_bounce.columns.get_loc("open")] = 44742.0
            df_bounce.iloc[-2, df_bounce.columns.get_loc("close")] = 45214.0  # +1.05% bounce (< 3.8% rolling drop)
            df_bounce.iloc[-2, df_bounce.columns.get_loc("high")] = 45450.0
            df_bounce.iloc[-2, df_bounce.columns.get_loc("low")] = 44420.0    # 2.30% range
            ind._btc_shock_until = None
            ind._btc_shock_state.clear()
            with patch("fetcher.fetch_ohlcv_async", new=AsyncMock(return_value=df_bounce)):
                await ind.check_btc_volatility_shock(MagicMock(), sem)
            s_ctx = ind.get_btc_shock_context()
            ind._btc_shock_until = None
            ind._btc_shock_state.clear()
            self.assertEqual(s_ctx["direction"], "SELL")
            self.assertFalse(s_ctx["is_clean_cascade"])

            # 2c. Live forming 15m flash spike (-1.35% body, 1.95% range on iloc[-1]) triggers Shock immediately mid-bar
            df_live = df_normal.copy()
            df_live.iloc[-1, df_live.columns.get_loc("open")] = 44800.0
            df_live.iloc[-1, df_live.columns.get_loc("close")] = 44195.0  # -1.35% live drop
            df_live.iloc[-1, df_live.columns.get_loc("high")] = 44850.0
            df_live.iloc[-1, df_live.columns.get_loc("low")] = 43980.0    # 1.94% range
            with patch("fetcher.fetch_ohlcv_async", new=AsyncMock(return_value=df_live)):
                is_sh_live, _ = await ind.check_btc_volatility_shock(MagicMock(), sem)
            s_live_ctx = ind.get_btc_shock_context()
            ind._btc_shock_until = None
            ind._btc_shock_state.clear()
            self.assertTrue(is_sh_live)
            self.assertEqual(s_live_ctx["direction"], "SELL")

            # 3. Non-crypto / TradFi / Stablecoin hygiene & Cloud prefix safety
            for bad in ["RWUSD/USDT", "SOXLB/USDT", "NVDAB/USDT", "SKHYNIX/USDT", "ANTB/USDT", "EWY/USDT", "TQQQ/USDT", "SAMSUNG/USDT", "PAXG/USDT", "XAU/USDT", "CL/USDT"]:
                self.assertTrue(fetcher.is_non_crypto_futures_symbol(bad), bad)
            for good in ["BTC/USDT", "SOL/USDT", "AVAX/USDT", "1000PEPE/USDT", "CLOUD/USDT"]:
                self.assertFalse(fetcher.is_non_crypto_futures_symbol(good), good)

            # 4. Futures-first Top-25 + is_allowed_trading_asset parity (even if Vision/TradFi inject garbage)
            fetcher._cached_pairs.clear()
            fetcher._last_fetch_time = 0.0
            fetcher._cached_fapi_crypto_symbols.clear()
            fetcher._last_fapi_exinfo_time = 0.0

            fapi_tickers = [
                {"symbol": "SOXLUSDT", "quoteVolume": "900000000"},
                {"symbol": "XAUUSDT", "quoteVolume": "850000000"},
                {"symbol": "BTCUSDT", "quoteVolume": "800000000"},
                {"symbol": "RWUSDUSDT", "quoteVolume": "750000000"},
                {"symbol": "SKHYNIXUSDT", "quoteVolume": "700000000"},
                {"symbol": "ANTUSDT", "quoteVolume": "650000000"},
                {"symbol": "SOLUSDT", "quoteVolume": "600000000"},
                {"symbol": "1000PEPEUSDT", "quoteVolume": "500000000"},
                {"symbol": "AVAXUSDT", "quoteVolume": "400000000"},
                {"symbol": "CLOUDUSDT", "quoteVolume": "300000000"},
            ]
            fapi_exinfo = {
                "symbols": [
                    {"symbol": "SOXLUSDT", "status": "TRADING", "contractType": "TRADIFI_PERPETUAL", "underlyingType": "EQUITY", "quoteAsset": "USDT"},
                    {"symbol": "XAUUSDT", "status": "TRADING", "contractType": "TRADIFI_PERPETUAL", "underlyingType": "COMMODITY", "quoteAsset": "USDT"},
                    {"symbol": "BTCUSDT", "status": "TRADING", "contractType": "PERPETUAL", "underlyingType": "COIN", "quoteAsset": "USDT"},
                    {"symbol": "SKHYNIXUSDT", "status": "TRADING", "contractType": "TRADIFI_PERPETUAL", "underlyingType": "KR_EQUITY", "quoteAsset": "USDT"},
                    {"symbol": "ANTUSDT", "status": "TRADING", "contractType": "TRADIFI_PERPETUAL", "underlyingType": "EQUITY", "quoteAsset": "USDT"},
                    {"symbol": "SOLUSDT", "status": "TRADING", "contractType": "PERPETUAL", "underlyingType": "COIN", "quoteAsset": "USDT"},
                    {"symbol": "1000PEPEUSDT", "status": "TRADING", "contractType": "PERPETUAL", "underlyingType": "COIN", "quoteAsset": "USDT"},
                    {"symbol": "AVAXUSDT", "status": "TRADING", "contractType": "PERPETUAL", "underlyingType": "COIN", "quoteAsset": "USDT"},
                    {"symbol": "CLOUDUSDT", "status": "TRADING", "contractType": "PERPETUAL", "underlyingType": "COIN", "quoteAsset": "USDT"},
                ]
            }

            class _FakeUrlResp:
                def __init__(self, payload):
                    self._raw = json.dumps(payload).encode("utf-8")
                def read(self):
                    return self._raw
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    return False

            def _fake_urlopen(req, timeout=5):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "fapi.binance.com/fapi/v1/ticker/24hr" in url:
                    return _FakeUrlResp(fapi_tickers)
                if "fapi.binance.com/fapi/v1/exchangeInfo" in url:
                    return _FakeUrlResp(fapi_exinfo)
                raise RuntimeError(f"Unexpected fallback URL {url}")

            with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                top_list = fetcher.get_top_pairs_by_volume(top_n=25)
                self.assertEqual(top_list, ["BTC/USDT", "SOL/USDT", "1000PEPE/USDT", "AVAX/USDT", "CLOUD/USDT"])
                self.assertTrue(cfg.is_allowed_trading_asset("AVAX/USDT"))
                self.assertTrue(cfg.is_allowed_trading_asset("1000PEPE/USDT"))
                self.assertTrue(cfg.is_allowed_trading_asset("PEPE/USDT"))
                self.assertTrue(cfg.is_allowed_trading_asset("CLOUD/USDT"))
                self.assertFalse(cfg.is_allowed_trading_asset("SOXLB/USDT"))
                self.assertFalse(cfg.is_allowed_trading_asset("RWUSD/USDT"))
                self.assertFalse(cfg.is_allowed_trading_asset("SKHYNIX/USDT"))

            # Spot fallback still excludes RWUSD/SOXLB/ANTB when fapi is unreachable
            fetcher._cached_pairs.clear()
            fetcher._last_fetch_time = 0.0
            vision_tickers = [
                {"symbol": "RWUSDUSDT", "quoteVolume": "70000000"},
                {"symbol": "SOXLBUSDT", "quoteVolume": "60000000"},
                {"symbol": "ANTBUSDT", "quoteVolume": "50000000"},
                {"symbol": "AVAXUSDT", "quoteVolume": "40000000"},
            ]
            def _fake_vision_urlopen(req, timeout=5):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "fapi.binance.com" in url:
                    raise TimeoutError("fapi timeout")
                if "data-api.binance.vision" in url:
                    return _FakeUrlResp(vision_tickers)
                raise RuntimeError(url)

            with patch("urllib.request.urlopen", side_effect=_fake_vision_urlopen):
                fb_list = fetcher.get_top_pairs_by_volume(top_n=25)
                self.assertEqual(fb_list, ["AVAX/USDT"])
        finally:
            fetcher._ohlcv_cache.clear()
            fetcher._ohlcv_cache.update(old_cache)
            fetcher._ohlcv_cache_limits.clear()
            fetcher._ohlcv_cache_limits.update(old_limits)
            fetcher._cached_pairs[:] = old_pairs
            fetcher._last_fetch_time = old_pairs_ts
            fetcher._cached_fapi_crypto_symbols.clear()
            fetcher._cached_fapi_crypto_symbols.update(old_exinfo)
            fetcher._last_fapi_exinfo_time = old_exinfo_ts

    async def test_be_shield_preserves_target_tp_without_realign_shrink(self):
        """Regression guard for 1000PEPEUSDT bug: BE shield moving SL to entry must never shrink 2.0R TP to BE noise."""
        ex = SharkExchangeExecutor("TestAcc", "test_api_key_123456", "test_api_secret_123456", "http://127.0.0.1")
        ex.enabled = True
        ex.leverage = 10
        ex._tp_order_count_cache = {"1000PEPEUSDT": 1}
        ex._known_live_positions = {"1000PEPEUSDT": {"symbol": "1000PEPEUSDT"}}
        ex.extract_order_qty = lambda o: float(o.get("qty") or 0)

        pos = {
            "positionId": "pos_pepe_1",
            "symbol": "1000PEPEUSDT", "contractName": "1000PEPEUSDT", "positionType": "LONG",
            "quantity": "57559", "entryPrice": "0.00326", "markPrice": "0.00330", "liquidationPrice": "0.0029",
        }
        sl_ord = {
            "symbol": "1000PEPEUSDT", "orderId": "sl1", "type": "STOP_MARKET",
            "placeType": "POSITION", "subType": "STOP_LOSS", "reduceOnly": True,
            "stopPrice": "0.003203", "stopLossPrice": "0.003203", "qty": "57559",
        }
        tp_ord = {
            "symbol": "1000PEPEUSDT", "orderId": "tp1", "type": "LIMIT",
            "placeType": "POSITION", "subType": "TAKE_PROFIT", "reduceOnly": True,
            "price": "0.003374", "qty": "57559", "curMarketPrice": "0.00330",
        }
        state_entry = {
            "symbol": "1000PEPEUSDT", "side": "BUY", "direction": "BUY",
            "initial_sl": 0.003203, "cur_sl": 0.003203, "tp1": 0.003374,
            "tp1_hit": False, "tp2_hit": False, "status": "OPEN", "target_r": 2.0,
        }

        ex.cancel_over_limit_pending_orders = AsyncMock()
        ex.sweep_expired_entry_orders = AsyncMock()
        ex.get_open_positions = AsyncMock(return_value=[pos])

        async def _mock_orders(*args, **kwargs):
            return [sl_ord, tp_ord]

        async def _mock_mod_sl(session, sym, direction, sl_price, qty, is_trailed=False):
            sl_ord["stopPrice"] = str(sl_price)
            sl_ord["stopLossPrice"] = str(sl_price)
            return True

        ex.get_open_orders = AsyncMock(side_effect=_mock_orders)
        ex.modify_stop_loss = AsyncMock(side_effect=_mock_mod_sl)
        ex.place_tp_limits = AsyncMock(return_value=True)

        def _mock_upd(sym, upd):
            state_entry.update(upd)
            return True

        with patch("state.get_latest_symbol_state", side_effect=lambda s: dict(state_entry)), \
             patch("state.update_latest_shark_state", side_effect=_mock_upd), \
             patch("executor.round_price", side_effect=lambda s, p: round(float(p), 6)), \
             patch("indicators.get_min_sl_percent", return_value=0.012), \
             patch("indicators.get_btc_shock_context", return_value={"active": True, "direction": "SELL"}), \
             patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=0.00330)):
            # Tick 1: Anti-Shock BE triggers -> SL moves to BE 0.003262; TP1=0.003374 MUST stay untouched
            await ex.sync_and_manage_live_orders(session=MagicMock())
            self.assertEqual(ex.modify_stop_loss.call_count, 1)
            self.assertAlmostEqual(float(sl_ord["stopLossPrice"]), 0.003262, places=6)
            ex.place_tp_limits.assert_not_called()

            # Tick 2 (5s later): SL already at BE 0.003262 -> MUST NOT re-trigger 2.0R realignment to 0.003264!
            ex.modify_stop_loss.reset_mock()
            await ex.sync_and_manage_live_orders(session=MagicMock())
            ex.modify_stop_loss.assert_not_called()
            ex.place_tp_limits.assert_not_called()

        # Verify place_tp_limits directly preserves SL=0.003262, initial_sl=0.003203, TP1=0.003374 when BE is armed
        ex2 = SharkExchangeExecutor("TestAcc", "test_api_key_123456", "test_api_secret_123456", "http://127.0.0.1")
        ex2.enabled = True
        ex2.leverage = 10
        ex2.get_open_orders = AsyncMock(return_value=[sl_ord])
        ex2.get_open_position = AsyncMock(return_value=pos)
        ex2.execute_fill_protection = AsyncMock(return_value=True)
        state_be = dict(state_entry)
        with patch("state.get_latest_symbol_state", side_effect=lambda s: dict(state_be)), \
             patch("state.update_latest_shark_state", side_effect=lambda s, u: (state_be.update(u), True)[1]), \
             patch("executor.round_price", side_effect=lambda s, p: round(float(p), 6)):
            await ex2.place_tp_limits(MagicMock(), "1000PEPEUSDT", "BUY", 0.00326, 0.003374, 0.003374, initial_sl=0.003262)
            kwargs_fp = ex2.execute_fill_protection.call_args.kwargs
            self.assertAlmostEqual(kwargs_fp["sl"], 0.003262, places=6)
            self.assertAlmostEqual(kwargs_fp["tp1"], 0.003374, places=6)
            self.assertAlmostEqual(state_be["initial_sl"], 0.003203, places=6)

    async def test_unexecuted_and_cancelled_signals_do_not_starve_auto_trades(self):
        import time as _time
        import state as st
        import pullback_tracker as pt
        import telegram_bot as tb
        import main as bot_main

        old_cache = st._state_cache
        old_recent = dict(tb._RECENT_ALERT_TIMESTAMPS)
        old_retests = list(tb.BATCH_RETESTS)
        st_data = {}
        try:
            st._state_cache = st_data
            tb._RECENT_ALERT_TIMESTAMPS.clear()
            tb.BATCH_RETESTS.clear()

            now_iso = datetime.now(timezone.utc).isoformat()
            old_iso = (datetime.now(timezone.utc) - timedelta(minutes=35)).isoformat()
            c_ts = "2026-12-03 17:45:00+00:00"
            k_unexec = st._make_key("XAU/USDT", "15M_EMA26_SupportRetest", "BUY", c_ts)
            st_data[k_unexec] = {
                "sent_at": old_iso,
                "limit_placed_at": old_iso,
                "entry": 3760.0,
                "sl": 3740.0,
                "tp1": 3790.0,
                "outcome": "PENDING",
                "shark_order_placed": False,
            }
            st_data["COOLDOWN|XAU/USDT|15M"] = old_iso

            # 1. Unexecuted alert does NOT qualify as executed trade and executed_only retest is False
            self.assertFalse(st.has_executed_recent_signal("XAU/USDT", "15M", max_hours=1.0, signal="BUY"))
            self.assertTrue(pt.is_same_level_retest("XAU/USDT", "15M", 3761.0, "BUY", threshold_pct=0.008, max_hours=1.5))
            self.assertFalse(pt.is_same_level_retest("XAU/USDT", "15M", 3761.0, "BUY", threshold_pct=0.008, max_hours=1.5, executed_only=True))

            # 2. CANCELLED_UNFILLED order is ignored by BOTH is_already_sent and is_same_level_retest
            k_canc = st._make_key("NATGAS/USDT", "1H_EMA26_ResistanceRetest", "SELL", c_ts)
            st_data[k_canc] = {
                "sent_at": now_iso,
                "limit_placed_at": now_iso,
                "entry": 4.20,
                "outcome": "CANCELLED_UNFILLED",
                "shark_order_placed": True,
            }
            self.assertFalse(st.is_already_sent("NATGAS/USDT", "1H_EMA26_ResistanceRetest", "SELL", c_ts))
            self.assertFalse(pt.is_same_level_retest("NATGAS/USDT", "1H", 4.20, "SELL", threshold_pct=0.008, max_hours=1.5))

            # 3. check_symbol_pullbacks silently re-evaluates unexecuted pullback when cooldown active,
            # skips duplicate Telegram alert, and populates canonical AI score using prev_row closed metrics.
            df_pb = _make_retest_df(n=60, tf_minutes=15, age_minutes=8)
            df_1h = _make_retest_df(n=60, tf_minutes=60, age_minutes=10)
            import numpy as np
            idx_pb_1h = pd.date_range(end=datetime.now(timezone.utc) - timedelta(minutes=45), periods=40, freq="1h", tz="UTC")
            df_pb = pd.DataFrame({
                "open": np.full(40, 100.0), "high": np.full(40, 101.0),
                "low": np.full(40, 99.0), "close": np.full(40, 100.0), "volume": np.full(40, 1000.0),
            }, index=idx_pb_1h)
            df_pb["ema_9"] = 100.5
            df_pb["ema_26"] = 99.0
            df_pb["rsi"] = 52.0
            df_pb["adx"] = 30.0
            df_pb["vol_sma_20"] = 900.0
            df_pb["macd_line"] = 0.6
            df_pb["macd_signal"] = 0.2
            # prev_row (-2): strong red candle (body ratio 0.80) above EMA 26
            df_pb.iloc[-2, df_pb.columns.get_loc("open")] = 101.8
            df_pb.iloc[-2, df_pb.columns.get_loc("high")] = 101.9
            df_pb.iloc[-2, df_pb.columns.get_loc("low")] = 99.9
            df_pb.iloc[-2, df_pb.columns.get_loc("close")] = 100.2
            # row (-1): pin-bar retest tapping EMA 26 (low 98.8 <= 99.0 <= high 99.3, close within 0.4%, tiny body 0.14)
            df_pb.iloc[-1, df_pb.columns.get_loc("open")] = 99.18
            df_pb.iloc[-1, df_pb.columns.get_loc("low")] = 98.80
            df_pb.iloc[-1, df_pb.columns.get_loc("high")] = 99.35
            df_pb.iloc[-1, df_pb.columns.get_loc("close")] = 99.26
            df_pb.iloc[-1, df_pb.columns.get_loc("volume")] = 1200.0
            tfs = {"15M": df_1h, "1H": df_pb, "4H": df_1h, "1D": df_1h, "1W": df_1h, "30M": df_1h}
            with patch("state._save"), \
                 patch("state.is_trading_paused", return_value=(False, 0, "")), \
                 patch("config.is_weekend_analysis_blocked", return_value=False), \
                 patch("pullback_tracker._compute_indicators", side_effect=lambda d: d), \
                 patch("market_cache.is_commodity_symbol", return_value=True), \
                 patch("market_cache.is_stock_symbol", return_value=False), \
                 patch("market_cache.is_btc_safe_for_altcoins", return_value=(True, "OK")), \
                 patch("pullback_tracker.get_macro_structure", return_value="HH"), \
                 patch("pullback_tracker.get_crossover_context", return_value=(4, 96.0, "10:00")), \
                 patch("pullback_tracker.get_trend_state", return_value="bullish"), \
                 patch("pullback_tracker.is_already_sent", return_value=True), \
                 patch("pullback_tracker.is_coin_on_cooldown", side_effect=lambda sym, tf=None, max_hours=0.25: bool(tf)), \
                 patch("pullback_tracker.find_liquidity_pool_targets", return_value=(3740.0, (3790.0, 3790.0), (1.5, 1.5), ("1.5R", "1.5R"))), \
                 patch("pullback_tracker.queue_alert", new_callable=AsyncMock, return_value=True) as m_q, \
                 patch("pullback_tracker.mark_sent") as m_ms:
                res_silent = await pt.check_symbol_pullbacks("XAU/USDT", tfs)
                self.assertIsInstance(res_silent, list)
                self.assertEqual(len(res_silent), 1)
                self.assertTrue(res_silent[0]["silent_execution_only"])
                self.assertIsNotNone(res_silent[0].get("analysis"))
                self.assertEqual(res_silent[0]["quality_score"], res_silent[0]["analysis"]["score"])
                self.assertGreater(res_silent[0]["body_ratio"], 0.70)  # Uses closed prev_row body (0.80), not pin-bar body (0.14)
                m_q.assert_not_awaited()
                m_ms.assert_not_called()

                # Promote unexecuted candidate to Shark execution -> fresh limit_placed_at + suppressed on next scan
                with patch("state.update_trade_progress") as m_utp, \
                     patch("state._load", return_value=st_data):
                    st.record_shark_order_state("XAU/USDT", "BUY", res_silent[0], total_qty=1.0)
                    st_data[st._make_key("XAU/USDT", res_silent[0]["unique_key"], "BUY", res_silent[0]["candle_ts"])] = {
                        "sent_at": now_iso, "limit_placed_at": now_iso, "entry": res_silent[0]["entry"],
                        "outcome": "PENDING", "shark_order_placed": True,
                    }
                    self.assertGreaterEqual(m_utp.call_count, 1)
                self.assertTrue(st.has_executed_recent_signal("XAU/USDT", "1H", max_hours=1.0, signal="BUY"))
                res_suppressed = await pt.check_symbol_pullbacks("XAU/USDT", tfs)
                self.assertFalse(res_suppressed)

            # 4. notify_signal_rejection stays silent for silent_execution_only retries
            with patch("telegram_bot.send_text_to_chat", new_callable=AsyncMock) as m_dm:
                await bot_main.notify_signal_rejection("XAU/USDT", "BUY", "Score too low", cand={"silent_execution_only": True})
                m_dm.assert_not_awaited()

            # 5. telegram_bot: 15M squeeze/chase cooldown is 1200s (1H is 3600s), rejected queue_alert doesn't poison cooldown,
            #    and release_unfilled_cooldowns clears both persistent & Telegram cooldowns.
            tb._RECENT_ALERT_TIMESTAMPS["XAU/USDT_15M_BUY_squeeze"] = _time.time() - 1300
            self.assertFalse(tb._is_telegram_alert_in_cooldown("XAU/USDT", "15M", "BUY", "15M Squeeze Breakout"))
            tb._RECENT_ALERT_TIMESTAMPS["XAU/USDT_1H_BUY_retest"] = _time.time() - 700
            self.assertTrue(tb._is_telegram_alert_in_cooldown("XAU/USDT", "1H", "BUY", "EMA 26 Support Retest"))

            tb._RECENT_ALERT_TIMESTAMPS.clear()
            with patch("config.is_weekend_analysis_blocked", return_value=False), \
                 patch("fetcher.fetch_futures_microstructure_async", new=AsyncMock(return_value={})), \
                 patch("telegram_bot.send_text_to_chat", new_callable=AsyncMock):
                blocked = await tb.queue_alert(
                    "XAU/USDT", "1H", "BUY", 3760.0, 3740.0, 3790.0,
                    {"1H": "bullish", "4H": "bullish", "1D": "bullish", "1W": "neutral"},
                    cross_type="EMA 26 Support Retest", rsi=72.0, adx=15.0,
                )
                self.assertFalse(blocked)
                self.assertEqual(tb._RECENT_ALERT_TIMESTAMPS, {})  # Never poisoned by rejected alert!
                ok_q = await tb.queue_alert(
                    "XAU/USDT", "1H", "BUY", 3760.0, 3740.0, 3790.0,
                    {"1H": "bullish", "4H": "bullish", "1D": "bullish", "1W": "neutral"},
                    cross_type="EMA 26 Support Retest", rsi=50.0, adx=28.0,
                )
                self.assertTrue(ok_q)
                cd_key = tb._telegram_alert_cooldown_key("XAU/USDT", "1H", "BUY", "EMA 26 Support Retest")
                self.assertEqual(cd_key, "XAUUSDT_1H_BUY_retest")
                self.assertIn(cd_key, tb._RECENT_ALERT_TIMESTAMPS)

            with patch("state._save"):
                st.release_unfilled_cooldowns("XAU/USDT")
            self.assertNotIn(cd_key, tb._RECENT_ALERT_TIMESTAMPS)
            self.assertFalse(tb._is_telegram_alert_in_cooldown("XAU/USDT", "1H", "BUY", "EMA 26 Support Retest"))
            self.assertNotIn("COOLDOWN|XAU/USDT|15M", st_data)
        finally:
            st._state_cache = old_cache
            tb._RECENT_ALERT_TIMESTAMPS.clear()
            tb._RECENT_ALERT_TIMESTAMPS.update(old_recent)
            tb.BATCH_RETESTS[:] = old_retests

    async def test_points_1_2_4_pullback_rsi_weekend_wild_and_cross_proximity(self):
        import config as cfg
        import indicators as ind
        import market_cache as mc

        # ── Point 1 & 2: Pullback bounce exemptions & relaxed oversold continuation bounds ──
        old_pulse = dict(mc._BTC_PULSE)
        old_shock = dict(ind._btc_shock_state)
        old_until = ind._btc_shock_until
        try:
            mc._BTC_PULSE = {
                "btc_15m_dumping": False, "btc_15m_pumping": True,
                "btc_1h_bullish": False, "btc_1h_bearish": True,
                "btc_1h_reclaimed_bull": False, "btc_1h_reclaimed_bear": True,
                "btc_1h_rsi": 25.0, "btc_1h_live_rsi": 25.0,
                "btc_2h_ret": -0.6, "btc_4h_ret": -0.8,
                "btc_1h_range_pct": 0.7, "btc_4h_range_pct": 1.1,
            }
            ind._btc_shock_until = None
            ind._btc_shock_state.update({"until": None, "active": False, "is_clean_cascade": False})

            # Crossovers remain guarded by 15M BTC pump/dump; Pullback retests are exempt from 1-bar 15M bounce
            ok_cross_pump, _ = mc.is_btc_safe_for_altcoins("SELL", "SOL/USDT", is_pullback_retest=False)
            self.assertFalse(ok_cross_pump)
            ok_pb_pump, _ = mc.is_btc_safe_for_altcoins("SELL", "SOL/USDT", is_pullback_retest=True)
            self.assertTrue(ok_pb_pump)

            # BTC 2H velocity >= +1.8% still blocks even pullback SELLs
            mc._BTC_PULSE["btc_2h_ret"] = 1.9
            ok_pb_vel, _ = mc.is_btc_safe_for_altcoins("SELL", "SOL/USDT", is_pullback_retest=True)
            self.assertFalse(ok_pb_vel)
            mc._BTC_PULSE["btc_2h_ret"] = -0.6

            # BTC oversold short block moved from 32 -> 22: RSI 25 allowed, RSI 21 blocked
            mc._BTC_PULSE["btc_15m_pumping"] = False
            ok_rsi25, _ = mc.is_btc_safe_for_altcoins("SELL", "SOL/USDT", is_pullback_retest=False)
            self.assertTrue(ok_rsi25)
            mc._BTC_PULSE["btc_1h_rsi"] = 21.0
            ok_rsi21, _ = mc.is_btc_safe_for_altcoins("SELL", "SOL/USDT", is_pullback_retest=False)
            self.assertFalse(ok_rsi21)
            self.assertEqual(mc.get_healthy_rsi_bounds("SELL", "1H"), (34.0, 58.0))

            # Full pullback_tracker SELL with btc_15m_pumping=True + 15M consecutive higher lows passes up to bars_ago=48,
            # while bars_ago=49 (> 48) stays blocked.
            mc._BTC_PULSE["btc_15m_pumping"] = True
            mc._BTC_PULSE["btc_1h_rsi"] = 28.0
            now_u = datetime.now(timezone.utc).replace(second=0, microsecond=0)
            idx_1h = pd.DatetimeIndex([now_u - timedelta(minutes=45) - timedelta(minutes=60 * i) for i in range(49, -1, -1)])
            rows_1h = [{
                "open": 100.0, "high": 101.0, "low": 98.5, "close": 99.0,
                "volume": 1000.0, "ema_9": 99.5, "ema_26": 101.0, "rsi": 45.0,
                "adx": 28.0, "atr": 1.5, "vol_sma": 800.0, "macd_line": -0.5, "macd_signal": -0.2,
            } for _ in range(50)]
            rows_1h[-2].update({"open": 98.5, "close": 99.3})
            rows_1h[-1].update({"open": 99.2, "high": 99.9, "low": 98.8, "close": 99.1, "volume": 900.0})
            df_sell_1h = pd.DataFrame(rows_1h, index=idx_1h)
            df_sell_30m = df_sell_1h.iloc[-10:].copy()
            idx_15m = pd.date_range(now_u - timedelta(minutes=15 * 19), periods=20, freq="15min", tz="UTC")
            df_sell_15m_hl = pd.DataFrame({
                "open": [98.0 + 0.1 * i for i in range(20)],
                "high": [98.5 + 0.1 * i for i in range(20)],
                "low": [97.5 + 0.15 * i for i in range(20)],
                "close": [98.2 + 0.1 * i for i in range(20)],
                "volume": [400.0] * 20,
            }, index=idx_15m)
            tfs_pb = {"1H": df_sell_1h, "4H": df_sell_1h, "30M": df_sell_30m, "15M": df_sell_15m_hl}

            with patch("config.is_weekend_analysis_blocked", return_value=False), \
                 patch("state.is_trading_paused", return_value=(False, 0, "")), \
                 patch("pullback_tracker._compute_indicators", side_effect=lambda d: d), \
                 patch("market_cache.is_commodity_symbol", return_value=False), \
                 patch("market_cache.is_stock_symbol", return_value=False), \
                 patch("pullback_tracker.get_macro_structure", return_value="LH"), \
                 patch("pullback_tracker.get_trend_state", return_value="bearish"), \
                 patch("pullback_tracker.is_same_level_retest", return_value=False), \
                 patch("pullback_tracker.is_already_sent", return_value=False), \
                 patch("pullback_tracker.is_coin_on_cooldown", return_value=False), \
                 patch("pullback_tracker.has_executed_recent_signal", return_value=False), \
                 patch("pullback_tracker.find_liquidity_pool_targets", return_value=(100.2, (97.0, 95.0), (1.5, 2.5), ("1.5R", "2.5R"))), \
                 patch("signal_analyser.analyse_signal", return_value={"score": 82}), \
                 patch("pullback_tracker.queue_alert", new_callable=AsyncMock, return_value=True) as mq_sell:
                with patch("pullback_tracker.get_crossover_context", return_value=(36, 101.0, "10:00")):
                    res_ok = await pt.check_symbol_pullbacks("SOL/USDT", tfs_pb)
                self.assertTrue(bool(res_ok))
                mq_sell.assert_awaited_once()

                mq_sell.reset_mock()
                with patch("pullback_tracker.get_crossover_context", return_value=(49, 101.0, "10:00")):
                    res_stale = await pt.check_symbol_pullbacks("SOL/USDT", tfs_pb)
                self.assertFalse(res_stale)
                mq_sell.assert_not_awaited()

            # ── Point 4A: Quiet weekends skip BTC/ETH; wild BTC moves unlock BTC/ETH only ──
            mc._BTC_PULSE.update({"btc_2h_ret": 0.4, "btc_4h_ret": -0.6, "btc_1h_range_pct": 0.6, "btc_4h_range_pct": 1.1})
            ind._btc_shock_until = None
            ind._btc_shock_state.update({"until": None, "active": False})
            with patch("config._is_sat_or_sun_utc_or_ist", return_value=True):
                self.assertFalse(mc.is_btc_weekend_wild_move())
                self.assertTrue(cfg.is_weekend_trading_blocked("BTC/USDT"))
                self.assertTrue(cfg.is_weekend_trading_blocked("ETH/USDT"))
                self.assertTrue(cfg.is_weekend_trading_blocked("XAU/USDT"))
                self.assertFalse(cfg.is_weekend_trading_blocked("SOL/USDT"))

                # Trigger wild BTC move via 2H velocity >= 1.8%
                mc._BTC_PULSE["btc_2h_ret"] = -2.1
                self.assertTrue(mc.is_btc_weekend_wild_move())
                self.assertFalse(cfg.is_weekend_trading_blocked("BTC/USDT"))
                self.assertFalse(cfg.is_weekend_trading_blocked("ETH/USDT"))
                self.assertTrue(cfg.is_weekend_trading_blocked("XAU/USDT"))
                self.assertTrue(cfg.is_weekend_trading_blocked("NVDA/USDT"))

                # Trigger wild BTC move via active 15M BTC shock even if 2H ret small
                mc._BTC_PULSE["btc_2h_ret"] = 0.2
                ind._btc_shock_until = datetime.now(timezone.utc) + timedelta(minutes=20)
                ind._btc_shock_state["until"] = ind._btc_shock_until
                self.assertTrue(mc.is_btc_weekend_wild_move())
                self.assertFalse(cfg.is_weekend_trading_blocked("BTC/USDT"))
                self.assertFalse(cfg.is_weekend_trading_blocked("ETH/USDT"))

            # ── Point 4B: Crossover 3.5% EMA 26 proximity (accepts 3.1%, rejects 4.2%) ──
            idx_c = pd.date_range("2026-12-01 00:00", periods=55, freq="1h", tz="UTC")
            df_c31 = pd.DataFrame({
                "open": [100.0] * 55, "high": [103.5] * 55, "low": [99.5] * 55,
                "close": [100.0] * 53 + [103.2, 103.2], "volume": [2000.0] * 55, "vol_sma_20": [1000.0] * 55,
                "ema_9": [99.5] * 53 + [100.8, 101.0], "ema_26": [100.0] * 55,
                "rsi": [54.0] * 55, "adx": [24.0] * 55, "macd_line": [0.4] * 55, "macd_signal": [0.1] * 55,
            }, index=idx_c)
            df_c42 = df_c31.copy()
            df_c42["close"] = [100.0] * 53 + [104.4, 104.4]
            with patch("indicators.get_dyn_config", return_value={"ADX_THRESHOLD": 20.0, "VOLUME_MULTIPLIER": 1.2, "BODY_RATIO": 0.25}):
                self.assertEqual(len(ind.analyze_crossovers(df_c31, symbol="SOL/USDT")), 1)
                self.assertEqual(ind.analyze_crossovers(df_c42, symbol="SOL/USDT"), [])
        finally:
            mc._BTC_PULSE = old_pulse
            ind._btc_shock_state.clear()
            ind._btc_shock_state.update(old_shock)
            ind._btc_shock_until = old_until


class TestTransparentProfitLedgerReconciliation(unittest.TestCase):
    def _make_sample_trades(self, n_win, win_total, n_loss, loss_total, n_be, be_total, start_ts="2026-11-25T10:00:00Z"):
        trades = []
        base_dt = datetime.fromisoformat(start_ts.replace("Z", "+00:00"))
        idx = 0
        for i in range(n_win):
            pnl = round(win_total / n_win, 4) if i < n_win - 1 else round(win_total - round(win_total / n_win, 4) * (n_win - 1), 4)
            trades.append({
                "symbol": f"WIN{i}USDT", "signal": "SELL", "status": "TAKE PROFIT (WIN)",
                "entry": 100.0, "quantity": 1.0, "pnl_inr": pnl, "pnl_usd": pnl / 92.0,
                "closed_at": (base_dt + timedelta(hours=idx)).isoformat().replace("+00:00", "Z"),
            })
            idx += 1
        for i in range(n_loss):
            pnl = -round(loss_total / n_loss, 4) if i < n_loss - 1 else -round(loss_total - round(loss_total / n_loss, 4) * (n_loss - 1), 4)
            trades.append({
                "symbol": f"LOSS{i}USDT", "signal": "SELL", "status": "STOP LOSS HIT",
                "entry": 100.0, "quantity": 1.0, "pnl_inr": pnl, "pnl_usd": pnl / 92.0,
                "closed_at": (base_dt + timedelta(hours=idx)).isoformat().replace("+00:00", "Z"),
            })
            idx += 1
        for i in range(n_be):
            pnl = round(be_total / n_be, 4) if i < n_be - 1 else round(be_total - round(be_total / n_be, 4) * (n_be - 1), 4)
            trades.append({
                "symbol": f"BE{i}USDT", "signal": "BUY", "status": "BREAKEVEN (CTC)",
                "entry": 100.0, "quantity": 1.0, "pnl_inr": pnl, "pnl_usd": pnl / 92.0,
                "closed_at": (base_dt + timedelta(hours=idx)).isoformat().replace("+00:00", "Z"),
            })
            idx += 1
        return trades

    def test_account1_and_account2_transparent_reconciliation_and_isolation(self):
        import tempfile
        import web_dashboard as wd

        with tempfile.TemporaryDirectory() as tmpdir:
            temp_ledger = os.path.join(tmpdir, "shark_accounting_ledger.json")
            with patch.object(wd, "LEDGER_FILE", temp_ledger):
                # ── 1. Account 1 (Main_Account): Futures ₹48,830.94, Funding ₹0, Bank Withdrawn ₹5,365 ──
                # 100 live trades summing to +3544.08 (46W-43L-11BE)
                acc1_live = self._make_sample_trades(46, 7500.00, 43, 3940.00, 11, -15.92)
                s1 = wd._reconcile_shark_account_state(
                    ledger_acc_id="1",
                    live_closed_trades=acc1_live,
                    futures_balance_inr=48830.94,
                    funding_balance_inr=0.0,
                    unrealized_pnl_inr=0.0,
                    usd_inr_rate=92.5,
                    wallet_api_ok=True,
                    funding_api_ok=True,
                )
                self.assertEqual(s1["initial_capital_inr"], 50000.0)
                self.assertAlmostEqual(s1["capital_variance_inr"], -1169.06, places=2)
                self.assertEqual(s1["bank_withdrawn_inr"], 5365.0)
                self.assertAlmostEqual(s1["total_account_value_inr"], 54195.94, places=2)
                self.assertAlmostEqual(s1["net_profit_above_capital_inr"], 4195.94, places=2)
                self.assertAlmostEqual(s1["roi_pct"], 8.39, places=2)
                self.assertEqual(s1["total_executed"], 208)  # 100 live + 8 Nov 22-24 gap + 100 Nov 14-21 batch
                self.assertTrue(s1["pre_archive_included"])
                self.assertAlmostEqual(s1["all_time_closed_pnl_inr"], 7575.90, places=2)

                # ── 2. Account 2 (Anuj Sharma): strict isolation from Account 1 seeds ──
                acc2_live = self._make_sample_trades(45, 5600.00, 43, 3330.00, 12, -22.74)
                s2 = wd._reconcile_shark_account_state(
                    ledger_acc_id="2",
                    live_closed_trades=acc2_live,
                    futures_balance_inr=49981.60,
                    funding_balance_inr=1406.65,
                    unrealized_pnl_inr=0.0,
                    usd_inr_rate=92.5,
                    wallet_api_ok=True,
                    funding_api_ok=True,
                )
                self.assertEqual(s2["bank_withdrawn_inr"], 0.0)
                self.assertAlmostEqual(s2["capital_variance_inr"], -18.40, places=2)
                self.assertAlmostEqual(s2["net_profit_above_capital_inr"], 1388.25, places=2)
                self.assertAlmostEqual(s2["roi_pct"], 2.78, places=2)
                self.assertEqual(s2["total_executed"], 105)  # 100 live + 5 Nov 24 gap trades (+422.84)
                self.assertFalse(s2["pre_archive_included"])
                self.assertAlmostEqual(s2["all_time_closed_pnl_inr"], 2670.10, places=2)

                # ── 3. Auto-detect Funding -> Bank withdrawal AND protect against transient API errors ──
                s2_fail = wd._reconcile_shark_account_state(
                    ledger_acc_id="2",
                    live_closed_trades=acc2_live,
                    futures_balance_inr=0.0,
                    funding_balance_inr=0.0,
                    unrealized_pnl_inr=0.0,
                    usd_inr_rate=92.5,
                    wallet_api_ok=False,
                    funding_api_ok=False,
                )
                self.assertEqual(s2_fail["funding_balance_inr"], 1406.65)
                self.assertEqual(s2_fail["bank_withdrawn_inr"], 0.0)

                s2_wd = wd._reconcile_shark_account_state(
                    ledger_acc_id="2",
                    live_closed_trades=acc2_live,
                    futures_balance_inr=49981.60,
                    funding_balance_inr=406.65,
                    unrealized_pnl_inr=0.0,
                    usd_inr_rate=92.5,
                    wallet_api_ok=True,
                    funding_api_ok=True,
                )
                self.assertAlmostEqual(s2_wd["bank_withdrawn_inr"], 1000.0, places=2)
                self.assertEqual(len(s2_wd["withdrawal_events"]), 1)
                self.assertAlmostEqual(s2_wd["net_profit_above_capital_inr"], 1388.25, places=2)

                # ── 4. SaaS arbitrary tenant (even DB id=1!) starts clean with zero Acc1/Acc2 seed leakage ──
                mock_saas_acc = MagicMock(account_id=1, user_id=1, name="SaaS Customer 1")
                mock_exec = MagicMock(primary=object(), accounts=[])
                saas_key = wd._resolve_ledger_account_id(mock_saas_acc, mock_exec)
                self.assertEqual(saas_key, "saas_1")
                s_saas = wd._reconcile_shark_account_state(
                    ledger_acc_id=saas_key,
                    live_closed_trades=[],
                    futures_balance_inr=50000.0,
                    funding_balance_inr=1200.0,
                    unrealized_pnl_inr=0.0,
                    usd_inr_rate=92.5,
                    wallet_api_ok=True,
                    funding_api_ok=True,
                )
                self.assertEqual(s_saas["initial_capital_inr"], 50000.0)
                self.assertEqual(s_saas["bank_withdrawn_inr"], 0.0)
                self.assertEqual(s_saas["total_executed"], 0)
                self.assertEqual(s_saas["net_profit_above_capital_inr"], 1200.0)

                # ── 5. Paginated pre-cutoff trade avoids double-counting pre_archive_summary ──
                old_paginated = [{
                    "symbol": "OLD1USDT", "signal": "SELL", "status": "TAKE PROFIT (WIN)",
                    "entry": 100.0, "quantity": 1.0, "pnl_inr": 250.0, "pnl_usd": 2.7,
                    "closed_at": "2026-11-20T10:00:00Z",
                }]
                s1_pag = wd._reconcile_shark_account_state(
                    ledger_acc_id="1",
                    live_closed_trades=acc1_live + old_paginated,
                    futures_balance_inr=48830.94,
                    funding_balance_inr=0.0,
                    unrealized_pnl_inr=0.0,
                    usd_inr_rate=92.5,
                    wallet_api_ok=True,
                    funding_api_ok=True,
                )
                self.assertFalse(s1_pag["pre_archive_included"])
                self.assertEqual(s1_pag["total_executed"], 109)  # 100 + 8 gap + 1 old_paginated


class TestMultiAccountWorkerSupport(unittest.TestCase):
    def test_get_shark_accounts_loads_1_to_6_and_telegram_isolation(self):
        import config as cfg
        import telegram_bot as tb
        import web_dashboard as wd
        from executor import executor

        env_patch = {
            "SHARK_ACC1_NAME": "Main_Account",
            "SHARK_ACC1_API_KEY": "key_1_1234567890",
            "SHARK_ACC1_API_SECRET": "sec_1_1234567890",
            "SHARK_ACC1_CHAT_ID": "771305593",
            "SHARK_ACC2_NAME": "Anuj Sharma",
            "SHARK_ACC2_API_KEY": "key_2_1234567890",
            "SHARK_ACC2_API_SECRET": "sec_2_1234567890",
            "SHARK_ACC2_CHAT_ID": "1010973596",
            "SHARK_ACC3_NAME": "Rahul Verma",
            "SHARK_ACC3_API_KEY": "key_3_1234567890",
            "SHARK_ACC3_API_SECRET": "sec_3_1234567890",
            "SHARK_ACC3_CHAT_ID": "3030303030",
            "SHARK_ACC4_NAME": "Amit Patel",
            "SHARK_ACC4_API_KEY": "key_4_1234567890",
            "SHARK_ACC4_API_SECRET": "sec_4_1234567890",
            "SHARK_ACC4_CHAT_ID": "4040404040",
            "SHARK_ACC5_NAME": "Neha Singh",
            "SHARK_ACC5_API_KEY": "key_5_1234567890",
            "SHARK_ACC5_API_SECRET": "sec_5_1234567890",
            "SHARK_ACC5_CHAT_ID": "5050505050",
            "SHARK_ACC6_NAME": "Vikram Rao",
            "SHARK_ACC6_API_KEY": "key_6_1234567890",
            "SHARK_ACC6_API_SECRET": "sec_6_1234567890",
            "SHARK_ACC6_CHAT_ID": "6060606060",
            "SHARK_NEW_ACCS_PROXY_URL": "http://u:p@198.51.100.10:8080",
        }
        with patch.object(cfg, "SHARK_ACC1_API_KEY", ""), patch.object(cfg, "SHARK_ACC1_API_SECRET", ""), \
             patch.object(cfg, "SHARK_ACC2_API_KEY", ""), patch.object(cfg, "SHARK_ACC2_API_SECRET", ""), \
             patch.object(cfg, "SHARK_ACC3_API_KEY", ""), patch.object(cfg, "SHARK_ACC3_API_SECRET", ""), \
             patch.dict(os.environ, env_patch, clear=False):
            accs = cfg.get_shark_accounts()
            self.assertEqual([a["id"] for a in accs], [1, 2, 3, 4, 5, 6])
            self.assertEqual(accs[2]["name"], "Rahul Verma")
            self.assertEqual(accs[5]["name"], "Vikram Rao")
            # Direct Accounts 1 & 2 stay direct (proxy_url=None); Accounts 3..6 use constant proxy
            self.assertIsNone(accs[0]["proxy_url"])
            self.assertIsNone(accs[1]["proxy_url"])
            for idx_p in range(2, 6):
                self.assertEqual(accs[idx_p]["proxy_url"], "http://u:p@198.51.100.10:8080")

        # Verify SharkExchangeExecutor passes proxy= ONLY when proxy_url is set
        acc_direct = SharkExchangeExecutor(name="Acc1", api_key="k1_1234567890", api_secret="s1_1234567890", proxy_url=None)
        acc_proxy = SharkExchangeExecutor(name="Acc3", api_key="k3_1234567890", api_secret="s3_1234567890", proxy_url="http://u:p@198.51.100.10:8080")
        fake_resp = MagicMock(status=200, json=AsyncMock(return_value={}), text=AsyncMock(return_value="{}"))
        fake_cm = MagicMock(__aenter__=AsyncMock(return_value=fake_resp), __aexit__=AsyncMock(return_value=False))
        mock_sess = MagicMock(get=MagicMock(return_value=fake_cm))
        asyncio.run(acc_direct.shark_get(mock_sess, "/v1/positions/OPEN"))
        self.assertNotIn("proxy", mock_sess.get.call_args.kwargs)
        mock_sess.get.reset_mock()
        asyncio.run(acc_proxy.shark_get(mock_sess, "/v1/positions/OPEN"))
        self.assertEqual(mock_sess.get.call_args.kwargs.get("proxy"), "http://u:p@198.51.100.10:8080")

        # Verify Telegram user context & header isolation for Account 3..6
        orig_accounts = list(executor.accounts)
        try:
            mock_accs = [
                MagicMock(name="Main_Account", telegram_chat_id="771305593", is_configured=lambda: True),
                MagicMock(name="Anuj Sharma", telegram_chat_id="1010973596", is_configured=lambda: True),
                MagicMock(name="Rahul Verma", telegram_chat_id="3030303030", is_configured=lambda: True),
                MagicMock(name="Amit Patel", telegram_chat_id="4040404040", is_configured=lambda: True),
            ]
            for idx_m, n_str in enumerate(("Main_Account", "Anuj Sharma", "Rahul Verma", "Amit Patel")):
                mock_accs[idx_m].name = n_str
                mock_accs[idx_m].account_id = None
                mock_accs[idx_m].user_id = None
            executor.accounts = mock_accs

            self.assertEqual(tb.resolve_user_account_context("771305593"), (1, True))
            self.assertEqual(tb.resolve_user_account_context("3030303030"), (3, False))
            self.assertEqual(tb.resolve_user_account_context("4040404040"), (4, False))

            tag3, footer3 = tb._format_account_tag_and_footer(mock_accs[2], 3, False, "front")
            self.assertIn("RAHUL VERMA", tag3)
            self.assertNotIn("ANUJ", tag3)
            self.assertIn("Strict Personal Isolation", footer3)

            kb_adm = tb.get_account_keyboard(acc_idx=3, view="front", is_admin=True)
            btn_texts = [b.text for row in kb_adm.inline_keyboard for b in row]
            self.assertTrue(any("3. Rahul Verma" in t for t in btn_texts))
            self.assertTrue(any("4. Amit Patel" in t for t in btn_texts))

            self.assertEqual(wd._resolve_ledger_account_id(mock_accs[2], executor), "3")
            self.assertEqual(wd._resolve_ledger_account_id(mock_accs[3], executor), "4")
        finally:
            executor.accounts = orig_accounts


class TestFastWithdrawalAndAdminLedger(unittest.IsolatedAsyncioTestCase):
    async def test_fast_futures_bank_sweep_2sync_and_admin_ledger_api(self):
        import json
        import tempfile
        import web_dashboard as wd
        from aiohttp.test_utils import make_mocked_request

        with tempfile.TemporaryDirectory() as tmpdir:
            temp_ledger = os.path.join(tmpdir, "ledger_fast.json")
            with patch.object(wd, "LEDGER_FILE", temp_ledger):
                # 1. Baseline snapshot for Account 3 (₹50,000 Futures, ₹0 Funding)
                s0 = wd._reconcile_shark_account_state(
                    ledger_acc_id="3",
                    live_closed_trades=[],
                    futures_balance_inr=50000.0,
                    funding_balance_inr=0.0,
                    unrealized_pnl_inr=0.0,
                    usd_inr_rate=92.5,
                    fees_paid_inr=10.0,
                )
                self.assertEqual(s0["bank_withdrawn_inr"], 0.0)

                # 2. Drop of ₹400 appears without closed trade yet (delayed SL test) -> held as pending
                s_lag1 = wd._reconcile_shark_account_state(
                    ledger_acc_id="3",
                    live_closed_trades=[],
                    futures_balance_inr=49600.0,
                    funding_balance_inr=0.0,
                    unrealized_pnl_inr=0.0,
                    usd_inr_rate=92.5,
                    fees_paid_inr=10.0,
                )
                self.assertEqual(s_lag1["bank_withdrawn_inr"], 0.0)

                # Next sync (>5s later) returns the -₹400 closed SL -> candidate clears cleanly
                delayed_sl = [{
                    "symbol": "SOLUSDT", "signal": "BUY", "status": "STOP LOSS HIT",
                    "entry": 100.0, "quantity": 1.0, "pnl_inr": -400.0, "pnl_usd": -4.3,
                    "closed_at": "2026-12-08T04:00:00Z",
                }]
                with patch("web_dashboard.time.time", return_value=9999999999.0):
                    s_lag2 = wd._reconcile_shark_account_state(
                        ledger_acc_id="3",
                        live_closed_trades=delayed_sl,
                        futures_balance_inr=49600.0,
                        funding_balance_inr=0.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=92.5,
                        fees_paid_inr=10.0,
                    )
                self.assertEqual(s_lag2["bank_withdrawn_inr"], 0.0)

                # 3. Genuine fast Futures->Funding->Bank withdrawal of ₹1,800 (completed between syncs)
                s_fast1 = wd._reconcile_shark_account_state(
                    ledger_acc_id="3",
                    live_closed_trades=delayed_sl,
                    futures_balance_inr=47800.0,
                    funding_balance_inr=0.0,
                    unrealized_pnl_inr=0.0,
                    usd_inr_rate=92.5,
                    fees_paid_inr=10.0,
                )
                self.assertEqual(s_fast1["bank_withdrawn_inr"], 0.0)

                # Sync N+1 (>5s later) with another +₹300 WIN closed (balance now 48100): still verifies ₹1,800!
                win_after = delayed_sl + [{
                    "symbol": "ETHUSDT", "signal": "BUY", "status": "TAKE PROFIT (WIN)",
                    "entry": 2000.0, "quantity": 0.1, "pnl_inr": 300.0, "pnl_usd": 3.2,
                    "closed_at": "2026-12-08T05:00:00Z",
                }]
                with patch("web_dashboard.time.time", return_value=9999999999.0):
                    s_fast2 = wd._reconcile_shark_account_state(
                        ledger_acc_id="3",
                        live_closed_trades=win_after,
                        futures_balance_inr=48100.0,
                        funding_balance_inr=0.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=92.5,
                        fees_paid_inr=10.0,
                    )
                self.assertAlmostEqual(s_fast2["bank_withdrawn_inr"], 1800.0, places=2)
                self.assertEqual(len(s_fast2["withdrawal_events"]), 1)

                # 4. Protected /api/admin/ledger fail-closed check & valid calibration
                with patch.dict(os.environ, {"ADMIN_API_SECRET": ""}, clear=False):
                    r503 = await wd.api_admin_ledger_handler(make_mocked_request("POST", "/api/admin/ledger"))
                    self.assertEqual(r503.status, 503)

                with patch.dict(os.environ, {"ADMIN_API_SECRET": "sec_worker_123"}):
                    r401 = await wd.api_admin_ledger_handler(
                        make_mocked_request("POST", "/api/admin/ledger", headers={"Authorization": "Bearer wrong"})
                    )
                    self.assertEqual(r401.status, 401)

                    req_ok = make_mocked_request(
                        "POST", "/api/admin/ledger", headers={"Authorization": "Bearer sec_worker_123"}
                    )
                    req_ok.json = AsyncMock(return_value={
                        "ledger_acc_id": "3",
                        "initial_capital_inr": 35000,
                        "add_withdrawal_inr": 500,
                        "note": "Manual HDFC payout",
                    })
                    r200 = await wd.api_admin_ledger_handler(req_ok)
                    self.assertEqual(r200.status, 200)
                    d200 = json.loads(r200.text)["ledger"]
                    self.assertEqual(d200["initial_capital_inr"], 35000.0)
                    self.assertAlmostEqual(d200["bank_withdrawn_inr"], 2300.0, places=2)
                    self.assertEqual(wd.get_all_ledger_summaries()["3"]["bank_withdrawn_inr"], 2300.0)
                    r_tx_unauth = await wd.api_admin_shark_transactions_handler(
                        make_mocked_request("GET", "/api/admin/shark-transactions?account=2")
                    )
                    self.assertEqual(r_tx_unauth.status, 401)

                    # 5. Public Audit /api/live-stats strictly forces Account 1 & hides Anuj/other accounts;
                    #    isolated=1 allows personal view; Admin Bearer + all_accounts=1 exposes all accounts.
                    captured_calls = []

                    async def _fake_payload_builder(sess, account_identifier=None, isolated=False, include_all_accounts=False):
                        captured_calls.append((account_identifier, isolated, include_all_accounts))
                        accs = [{"id": 1, "name": "Main_Account"}, {"id": 2, "name": "Anuj Sharma"}]
                        sel = accs[1] if str(account_identifier) == "2" else accs[0]
                        return {
                            "status": "online",
                            "mode": "REAL LIVE TRADING (SHARK EXCHANGE)",
                            "wallet": {"balance_inr": 48460.82, "bank_withdrawn_inr": 5365.0},
                            "account": {
                                "id": sel["id"],
                                "name": sel["name"],
                                "all_accounts": accs if (include_all_accounts and not isolated) else [sel],
                            },
                        }

                    import config as cfg
                    from executor import executor
                    orig_cfg_exec = executor.is_configured
                    executor.is_configured = lambda: True
                    try:
                        with patch.object(cfg, "PAPER_TRADING_ENABLED", False), \
                             patch.object(wd, "get_real_live_dashboard_payload_async", _fake_payload_builder):
                            # Public /api/live-stats -> Account 1 only, single all_accounts entry
                            r_pub = await wd.api_live_stats_handler(make_mocked_request("GET", "/api/live-stats"))
                            d_pub = json.loads(r_pub.text)
                            self.assertEqual(captured_calls[-1], ("1", False, False))
                            self.assertEqual(d_pub["account"]["id"], 1)
                            self.assertEqual(d_pub["account"]["all_accounts"], [{"id": 1, "name": "Main_Account"}])

                            # Public ?account=2 without isolated/admin -> STILL forced to Account 1!
                            r_spoof = await wd.api_live_stats_handler(make_mocked_request("GET", "/api/live-stats?account=2"))
                            d_spoof = json.loads(r_spoof.text)
                            self.assertEqual(captured_calls[-1], ("1", False, False))
                            self.assertEqual(d_spoof["account"]["id"], 1)

                            # Isolated personal view (/anuj) -> allowed cleanly without listing other accounts
                            r_iso = await wd.api_live_stats_handler(make_mocked_request("GET", "/api/live-stats?account=2&isolated=1"))
                            d_iso = json.loads(r_iso.text)
                            self.assertEqual(captured_calls[-1], ("2", True, False))
                            self.assertEqual(d_iso["account"]["all_accounts"], [{"id": 2, "name": "Anuj Sharma"}])

                            # Admin Bearer + all_accounts=1 -> enumerates ALL worker accounts for /admin
                            r_adm = await wd.api_live_stats_handler(
                                make_mocked_request(
                                    "GET",
                                    "/api/live-stats?account=1&all_accounts=1",
                                    headers={"Authorization": "Bearer sec_worker_123"},
                                )
                            )
                            d_adm = json.loads(r_adm.text)
                            self.assertEqual(captured_calls[-1], ("1", False, True))
                            self.assertEqual(len(d_adm["account"]["all_accounts"]), 2)
                    finally:
                        executor.is_configured = orig_cfg_exec

                    # 6. Worker /anuj client_dashboard.html regression checks (IST times, Profit Factor, wrapped bank payouts)
                    r_w_anuj = await wd.client_dashboard_handler(make_mocked_request("GET", "/anuj"))
                    self.assertEqual(r_w_anuj.status, 200)
                    self.assertIn("ANUJ SHARMA", r_w_anuj.text)
                    self.assertIn("c.time_ist", r_w_anuj.text)
                    self.assertIn('leading-snug break-words" id="recon-withdrawal-events"', r_w_anuj.text)
                    self.assertNotIn('truncate" id="recon-withdrawal-events"', r_w_anuj.text)
                    self.assertIn("kpi-profit-factor", r_w_anuj.text)
                    self.assertIn("kpi-bank-card1", r_w_anuj.text)
                    self.assertIn("Latest ${closed.length} of ${totalExec} Trades", r_w_anuj.text)

                    # 7. Worker Owner Dashboard includes Algo vs Manual comparison tab & /algo-vs-manual route
                    r_w_idx = await wd.index_handler(make_mocked_request("GET", "/algo-vs-manual"))
                    self.assertEqual(r_w_idx.status, 200)
                    self.assertIn("tab-algo-vs-manual", r_w_idx.text)
                    self.assertIn("avm-live-net-profit", r_w_idx.text)
                    self.assertIn("Outperforms Manual Trading", r_w_idx.text)
                    w_routes = {r.resource.canonical for r in wd.setup_web_app().router.routes() if r.resource}
                    self.assertIn("/algo-vs-manual", w_routes)

                    # 8. External Deposit auto-detection & calibration must NEVER inflate Net Profit or ROI
                    s_dep_init = wd._reconcile_shark_account_state(
                        ledger_acc_id="4",
                        live_closed_trades=[],
                        futures_balance_inr=50000.0,
                        funding_balance_inr=0.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=102.0,
                        fees_paid_inr=0.0,
                    )
                    self.assertEqual(s_dep_init["net_profit_above_capital_inr"], 0.0)

                    # Closed profit (+₹500) must NOT look like an external deposit
                    win_dep = [{
                        "symbol": "SOLUSDT", "signal": "BUY", "status": "TAKE PROFIT (WIN)",
                        "entry": 100.0, "quantity": 1.0, "pnl_inr": 500.0, "pnl_usd": 4.9,
                        "closed_at": "2026-12-16T08:00:00Z",
                    }]
                    s_dep_win = wd._reconcile_shark_account_state(
                        ledger_acc_id="4",
                        live_closed_trades=win_dep,
                        futures_balance_inr=50500.0,
                        funding_balance_inr=0.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=102.0,
                        fees_paid_inr=0.0,
                    )
                    self.assertEqual(s_dep_win["external_deposits_inr"], 0.0)
                    self.assertAlmostEqual(s_dep_win["net_profit_above_capital_inr"], 500.0, places=2)

                    # User deposits ₹18,000 externally into Futures -> arms 5s confirmation window, then books deposit
                    s_dep_1 = wd._reconcile_shark_account_state(
                        ledger_acc_id="4",
                        live_closed_trades=win_dep,
                        futures_balance_inr=68500.0,
                        funding_balance_inr=0.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=102.0,
                        fees_paid_inr=0.0,
                    )
                    self.assertEqual(s_dep_1["external_deposits_inr"], 0.0)

                    with patch("web_dashboard.time.time", return_value=9999999999.0):
                        s_dep_2 = wd._reconcile_shark_account_state(
                            ledger_acc_id="4",
                            live_closed_trades=win_dep,
                            futures_balance_inr=68500.0,
                            funding_balance_inr=0.0,
                            unrealized_pnl_inr=0.0,
                            usd_inr_rate=102.0,
                            fees_paid_inr=0.0,
                        )
                    self.assertAlmostEqual(s_dep_2["external_deposits_inr"], 18000.0, places=2)
                    self.assertAlmostEqual(s_dep_2["contributed_capital_inr"], 68000.0, places=2)
                    self.assertAlmostEqual(s_dep_2["net_profit_above_capital_inr"], 500.0, places=2)
                    self.assertAlmostEqual(s_dep_2["capital_variance_inr"], 500.0, places=2)
                    self.assertAlmostEqual(s_dep_2["roi_pct"], 0.74, places=2)
                    self.assertEqual(len(s_dep_2["deposit_events"]), 1)

                    # Internal Futures <-> Funding sweep preserves totals and triggers zero deposit/withdrawal
                    s_dep_int1 = wd._reconcile_shark_account_state(
                        ledger_acc_id="4",
                        live_closed_trades=win_dep,
                        futures_balance_inr=67500.0,
                        funding_balance_inr=1000.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=102.0,
                        fees_paid_inr=0.0,
                    )
                    s_dep_int2 = wd._reconcile_shark_account_state(
                        ledger_acc_id="4",
                        live_closed_trades=win_dep,
                        futures_balance_inr=68500.0,
                        funding_balance_inr=0.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=102.0,
                        fees_paid_inr=0.0,
                    )
                    self.assertAlmostEqual(s_dep_int2["external_deposits_inr"], 18000.0, places=2)
                    self.assertEqual(s_dep_int2["bank_withdrawn_inr"], 0.0)

                    # SaaS portal style EXTERNAL_DEPOSIT payload updates deposits (not bank withdrawals!)
                    req_dep = make_mocked_request(
                        "POST", "/api/admin/ledger", headers={"Authorization": "Bearer sec_worker_123"}
                    )
                    req_dep.json = AsyncMock(return_value={
                        "ledger_acc_id": "4",
                        "add_withdrawal_inr": 2000,
                        "event_kind": "EXTERNAL_DEPOSIT",
                        "note": "Topup UPI",
                    })
                    r_dep = await wd.api_admin_ledger_handler(req_dep)
                    self.assertEqual(r_dep.status, 200)
                    d_dep = json.loads(r_dep.text)["ledger"]
                    self.assertAlmostEqual(d_dep["external_deposits_inr"], 20000.0, places=2)
                    self.assertEqual(d_dep["bank_withdrawn_inr"], 0.0)

                    # Both dashboard pages render Added Deposits fields & fast live 2s auto-sync
                    r_idx_page = await wd.index_handler(make_mocked_request("GET", "/"))
                    self.assertIn("recon-external-deposits", r_idx_page.text)
                    self.assertIn("LIVE_POLL_INTERVAL_SECS = 2", r_idx_page.text)
                    self.assertNotIn("let countdownSecs = 3600", r_idx_page.text)
                    self.assertIn("recon-deposits", r_w_anuj.text)
                    self.assertIn("cal-add-dep", r_w_anuj.text)

                    # 9. Continuous transaction-history archiving (>100 rows), exact concurrent trade+deposit isolation,
                    #    and delayed-tx race disarm without browser hits
                    tx_batch1 = [
                        {"id": 1000 + i, "tradeId": 500 + i, "type": "COMMISSION", "amount": -2.0, "symbol": "SOLUSDT", "time": f"2026-12-16T08:{i // 60:02d}:{i % 60:02d}Z"}
                        for i in range(100)
                    ]
                    s_tx0 = wd._reconcile_shark_account_state(
                        ledger_acc_id="5",
                        live_closed_trades=[],
                        futures_balance_inr=50000.0,
                        funding_balance_inr=0.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=102.0,
                        live_transactions=tx_batch1,
                    )
                    self.assertEqual(s_tx0["archived_tx_count"], 100)
                    self.assertEqual(s_tx0["external_deposits_inr"], 0.0)

                    # Batch 2 pushes past Shark 100-item API limit (+30 unseen tx) + concurrent ₹20,000 external deposit
                    tx_batch2 = tx_batch1[30:] + [
                        {"id": 2000, "tradeId": 700, "type": "REALIZED_PNL", "amount": 300.0, "symbol": "ETHUSDT", "time": "2026-12-16T10:00:00Z"},
                        {"id": 2001, "tradeId": 700, "type": "COMMISSION", "amount": -10.0, "symbol": "ETHUSDT", "time": "2026-12-16T10:00:01Z"},
                        {"id": 2002, "tradeId": 700, "type": "GST_ON_COMMISSION", "amount": -1.8, "symbol": "ETHUSDT", "time": "2026-12-16T10:00:01Z"},
                        {"id": 2003, "tradeId": None, "type": "FUNDING_FEE", "amount": -5.0, "symbol": "ETHUSDT", "time": "2026-12-16T10:00:02Z"},
                    ] + [
                        {"id": 2100 + j, "tradeId": 800 + j, "type": "GST_ON_COMMISSION", "amount": 0.0, "symbol": "SOLUSDT", "time": f"2026-12-16T10:01:{j:02d}Z"}
                        for j in range(26)
                    ]
                    # Balance changes by exact +283.20 trading + +20,000.00 deposit = +20,283.20
                    s_tx_cand = wd._reconcile_shark_account_state(
                        ledger_acc_id="5",
                        live_closed_trades=[],
                        futures_balance_inr=70283.20,
                        funding_balance_inr=0.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=102.0,
                        live_transactions=tx_batch2,
                    )
                    self.assertEqual(s_tx_cand["archived_tx_count"], 130)
                    self.assertEqual(s_tx_cand["external_deposits_inr"], 0.0)

                    with patch("web_dashboard.time.time", return_value=9999999999.0):
                        s_tx_done = wd._reconcile_shark_account_state(
                            ledger_acc_id="5",
                            live_closed_trades=[],
                            futures_balance_inr=70283.20,
                            funding_balance_inr=0.0,
                            unrealized_pnl_inr=0.0,
                            usd_inr_rate=102.0,
                            live_transactions=tx_batch2,
                        )
                    self.assertAlmostEqual(s_tx_done["external_deposits_inr"], 20000.0, places=2)
                    self.assertAlmostEqual(s_tx_done["contributed_capital_inr"], 70000.0, places=2)
                    self.assertAlmostEqual(s_tx_done["net_profit_above_capital_inr"], 283.20, places=2)

                    # Delayed tx arrival race: walletBalance increases +500 before REALIZED_PNL tx appears -> disarms safely!
                    s_race1 = wd._reconcile_shark_account_state(
                        ledger_acc_id="5",
                        live_closed_trades=[],
                        futures_balance_inr=70783.20,
                        funding_balance_inr=0.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=102.0,
                        live_transactions=tx_batch2,
                    )
                    self.assertAlmostEqual(s_race1["external_deposits_inr"], 20000.0, places=2)
                    tx_batch3 = tx_batch2 + [
                        {"id": 2999, "tradeId": 899, "type": "REALIZED_PNL", "amount": 500.0, "symbol": "BTCUSDT", "time": "2026-12-16T10:02:00Z"},
                    ]
                    s_race2 = wd._reconcile_shark_account_state(
                        ledger_acc_id="5",
                        live_closed_trades=[],
                        futures_balance_inr=70783.20,
                        funding_balance_inr=0.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=102.0,
                        live_transactions=tx_batch3,
                    )
                    self.assertAlmostEqual(s_race2["external_deposits_inr"], 20000.0, places=2)
                    self.assertEqual(s_race2["archived_tx_count"], 131)

                    # Background sync_all_ledgers_background_once updates disk ledger continuously without HTTP open
                    mock_bg_acc = MagicMock()
                    mock_bg_acc.name = "Bg_Acc"
                    mock_bg_acc.user_id = None
                    mock_bg_acc.account_id = None
                    mock_bg_acc.is_configured = lambda: True
                    mock_bg_acc._extract_numeric_field = lambda d, keys, default=0.0: float(next((d[k] for k in keys if d.get(k) is not None), default))
                    mock_bg_acc.clean_sym = lambda r: str(r.get("symbol") or "")

                    async def _bg_get(_s, ep, params=None):
                        if "futures-wallet" in ep:
                            return 200, {"walletBalance": "60000.0", "marginBalance": "60000.0", "lockedBalance": "0"}
                        if "funding-wallet" in ep:
                            return 200, {"inrBalance": "0"}
                        if "transaction-history" in ep:
                            return 200, [{"id": 9001, "type": "COMMISSION", "amount": -4.5, "symbol": "ETHUSDT", "time": "2026-12-16T11:00:00Z"}]
                        if "CLOSED" in ep:
                            return 200, []
                        return 404, {}

                    mock_bg_acc.shark_get = AsyncMock(side_effect=_bg_get)
                    mock_bg_acc.send_alert = AsyncMock()
                    with patch.object(executor, "accounts", [mock_bg_acc]):
                        await wd.sync_all_ledgers_background_once(MagicMock(), poll_closed=False)
                    bg_sum = wd.get_all_ledger_summaries()["1"]
                    self.assertEqual(bg_sum["archived_tx_summary"]["total_tx_count"], 1)

                    # Fail-closed guard: when tx_sync_initialized=True & transaction-history fails (live_transactions=None),
                    # wallet jump must NOT advance baseline snapshot so no deposit is ever lost across a transient error!
                    s_fc = wd._reconcile_shark_account_state(
                        ledger_acc_id="5",
                        live_closed_trades=[],
                        futures_balance_inr=73283.20,
                        funding_balance_inr=0.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=102.0,
                        live_transactions=None,
                    )
                    self.assertAlmostEqual(s_fc["external_deposits_inr"], 20000.0, places=2)

                    # Once transaction-history recovers + Funding->Futures 1-tick API skew occurs:
                    # First commit the ₹2,500 deposit via tx-active confirmation (with small ₹150 topup test next)
                    wd._reconcile_shark_account_state(
                        ledger_acc_id="5",
                        live_closed_trades=[],
                        futures_balance_inr=73283.20,
                        funding_balance_inr=0.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=102.0,
                        live_transactions=tx_batch3,
                    )
                    with patch("web_dashboard.time.time", return_value=9999999999.0):
                        s_fc2 = wd._reconcile_shark_account_state(
                            ledger_acc_id="5",
                            live_closed_trades=[],
                            futures_balance_inr=73283.20,
                            funding_balance_inr=0.0,
                            unrealized_pnl_inr=0.0,
                            usd_inr_rate=102.0,
                            live_transactions=tx_batch3,
                        )
                    self.assertAlmostEqual(s_fc2["external_deposits_inr"], 22500.0, places=2)

                    # Small ₹150 deposit (<₹250 legacy floor) STILL detected under exact tx mode!
                    wd._reconcile_shark_account_state(
                        ledger_acc_id="5",
                        live_closed_trades=[],
                        futures_balance_inr=73283.20,
                        funding_balance_inr=150.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=102.0,
                        live_transactions=tx_batch3,
                    )
                    with patch("web_dashboard.time.time", return_value=9999999999.0):
                        s_sm = wd._reconcile_shark_account_state(
                            ledger_acc_id="5",
                            live_closed_trades=[],
                            futures_balance_inr=73283.20,
                            funding_balance_inr=150.0,
                            unrealized_pnl_inr=0.0,
                            usd_inr_rate=102.0,
                            live_transactions=tx_batch3,
                        )
                    self.assertAlmostEqual(s_sm["external_deposits_inr"], 22650.0, places=2)

                    # Funding -> Futures 1-tick API skew race (`funding` drops ₹150 before `futures` reflects it) produces ZERO fake withdrawal/deposit
                    wd._reconcile_shark_account_state(
                        ledger_acc_id="5",
                        live_closed_trades=[],
                        futures_balance_inr=73283.20,
                        funding_balance_inr=0.0,
                        unrealized_pnl_inr=0.0,
                        usd_inr_rate=102.0,
                        live_transactions=tx_batch3,
                    )
                    with patch("web_dashboard.time.time", return_value=9999999999.0):
                        s_skew_ok = wd._reconcile_shark_account_state(
                            ledger_acc_id="5",
                            live_closed_trades=[],
                            futures_balance_inr=73433.20,
                            funding_balance_inr=0.0,
                            unrealized_pnl_inr=0.0,
                            usd_inr_rate=102.0,
                            live_transactions=tx_batch3,
                        )
                    self.assertEqual(s_skew_ok["bank_withdrawn_inr"], 0.0)
                    self.assertAlmostEqual(s_skew_ok["external_deposits_inr"], 22650.0, places=2)

                    # Background sync_all_ledgers_background_once sends Telegram alert on auto-detected deposit
                    fut_bg_val = ["62500.0"]

                    async def _bg_get_dep(_s, ep, params=None):
                        if "futures-wallet" in ep:
                            return 200, {"walletBalance": fut_bg_val[0], "marginBalance": fut_bg_val[0], "lockedBalance": "0"}
                        if "funding-wallet" in ep:
                            return 200, {"inrBalance": "0"}
                        if "transaction-history" in ep:
                            return 200, [{"id": 9001, "type": "COMMISSION", "amount": -4.5, "symbol": "ETHUSDT", "time": "2026-12-16T11:00:00Z"}]
                        return 200, []

                    mock_bg_acc.shark_get = AsyncMock(side_effect=_bg_get_dep)
                    with patch.object(executor, "accounts", [mock_bg_acc]):
                        await wd.sync_all_ledgers_background_once(MagicMock(), poll_closed=False)
                        with patch("web_dashboard.time.time", return_value=9999999999.0):
                            await wd.sync_all_ledgers_background_once(MagicMock(), poll_closed=False)
                    mock_bg_acc.send_alert.assert_awaited()
                    self.assertIn("EXTERNAL DEPOSIT AUTO-DETECTED", str(mock_bg_acc.send_alert.call_args.args[0]))


class TestWorkerSaasFanoutBridge(unittest.IsolatedAsyncioTestCase):
    async def test_schedule_saas_fanout_bridge_posts_when_configured(self):
        import os
        import main as bot_main
        from unittest.mock import patch, MagicMock

        cands = [{"symbol": "ETHUSDT", "signal": "SELL", "entry": 3500.0, "sl": 3560.0, "tp1": 3420.0, "tp2": 3340.0, "extra_ignored": object()}]
        captured = {}

        class _FakeResp:
            status = 200
            async def text(self):
                return '{"ok": true}'
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False

        class _FakeSession:
            def post(self, url, json=None, headers=None, timeout=None):
                captured["url"] = url
                captured["json"] = json
                captured["headers"] = headers
                return _FakeResp()

        with patch.dict(os.environ, {"SAAS_FANOUT_WEBHOOK_URL": "", "ADMIN_API_SECRET": "sec_123"}):
            self.assertIsNone(bot_main.schedule_saas_fanout_bridge(_FakeSession(), cands, {"active": False}))

        with patch.dict(os.environ, {"SAAS_FANOUT_WEBHOOK_URL": "https://alphasniper.up.railway.app/api/internal/saas-fanout", "ADMIN_API_SECRET": "sec_123"}):
            task = bot_main.schedule_saas_fanout_bridge(_FakeSession(), cands, {"active": True, "direction": "SELL"})
            self.assertIsNotNone(task)
            res = await task
            self.assertTrue(res)
            self.assertEqual(captured["url"], "https://alphasniper.up.railway.app/api/internal/saas-fanout")
            self.assertEqual(captured["headers"]["Authorization"], "Bearer sec_123")
            self.assertEqual(captured["json"]["shock_ctx"], {"active": True, "direction": "SELL"})
            self.assertNotIn("extra_ignored", captured["json"]["candidates"][0])
            self.assertEqual(captured["json"]["candidates"][0]["symbol"], "ETHUSDT")


class TestSharkContractPrecisionAndUnsupportedGuard(unittest.IsolatedAsyncioTestCase):
    async def test_xag_two_decimal_precision_3007_retry_and_2303_unsupported_skip(self):
        import executor as ex_mod
        from unittest.mock import AsyncMock, patch

        ex_mod.clear_shark_contract_caches()
        try:
            # 1. XAG / SILVER strictly <= 2 decimals (prevents Shark Error 3007 < 3)
            self.assertEqual(ex_mod.round_price("XAG/USDT", 45.27414), 45.27)
            self.assertEqual(ex_mod.round_price("SILVERUSDT", 45.546), 45.55)

            acc = ex_mod.SharkExchangeExecutor(name="Main_Account", api_key="key_test_123456", api_secret="sec_test_123456")
            acc._invalidate_order_caches = lambda: None
            acc.get_open_position = AsyncMock(return_value=None)
            acc.get_open_positions = AsyncMock(return_value=[])
            acc.get_open_orders = AsyncMock(return_value=[])
            acc.has_active_trade_on_exchange = AsyncMock(return_value=False)
            acc.get_available_margin_inr = AsyncMock(return_value=50000.0)
            acc.send_alert = AsyncMock()
            acc.get_wallet_balance_summary = AsyncMock(return_value="")
            dummy_sess = object()

            # 2. Unsupported contract (2303) in update/leverage skips place-order & caches unsupported
            portal_calls = []

            async def _portal_post(session, endpoint, payload, **kwargs):
                portal_calls.append((endpoint, dict(payload)))
                if endpoint == "/v1/exchange/update/leverage":
                    return 400, {"error": "2303", "message": "Bad request", "details": "Contract pair not found"}
                raise AssertionError(f"Should not call {endpoint} after 2303 contract not found")

            acc.shark_post = _portal_post
            with patch("config.is_weekend_trading_blocked", return_value=False):
                res_p = await acc.execute_signal_trade(
                    dummy_sess, "PORTAL/USDT", "BUY", 0.0175, 0.0172, 0.0182, 0.0185, allow_during_maintenance=True
                )
            self.assertEqual(res_p["status"], "skipped")
            self.assertTrue(res_p.get("unsupported_contract"))
            self.assertTrue(ex_mod.is_unsupported_shark_contract("PORTALUSDT"))
            self.assertEqual(len(portal_calls), 1)

            # Cached multi-account check skips immediately with zero broker API calls
            portal_calls.clear()
            multi = ex_mod.MultiAccountExecutor()
            multi.accounts = [acc]
            with patch("config.is_weekend_trading_blocked", return_value=False):
                res_m = await multi.execute_signal_trade(
                    dummy_sess, "PORTAL/USDT", "BUY", 0.0175, 0.0172, 0.0182, allow_during_maintenance=True
                )
            self.assertEqual(res_m["status"], "skipped")
            self.assertTrue(res_m.get("unsupported_contract"))
            self.assertEqual(len(portal_calls), 0)

            # 3. Runtime 3007 auto-heal ("Price precision should be less than 3") re-rounds to 2 dec & retries
            silver_calls = []

            async def _silver_post(session, endpoint, payload, **kwargs):
                silver_calls.append((endpoint, dict(payload)))
                if endpoint == "/v1/exchange/update/leverage":
                    return 200, {"ok": True}
                if len(silver_calls) == 2:
                    return 400, {"error": "3007", "message": "Bad request", "details": "Price precision should be less than 3"}
                return 200, {"orderId": "ord_3007_ok", "clientOrderId": "cid_3007_ok"}

            acc.shark_post = _silver_post
            with patch("config.is_weekend_trading_blocked", return_value=False):
                res_x = await acc.execute_signal_trade(
                    dummy_sess, "MYNEWCOIN/USDT", "SELL", 5.123, 5.234, 4.956, 4.856, allow_during_maintenance=True
                )
            self.assertEqual(res_x["status"], "success")
            self.assertEqual(silver_calls[1][1]["price"], 5.123)
            self.assertEqual(silver_calls[2][1]["price"], 5.12)
            self.assertEqual(ex_mod.round_price("MYNEWCOINUSDT", 5.678), 5.68)

            # 4. Runtime 3008 ("Quantity precision should be less than 1") & 3010 min lot learning + modify_take_profit restore & clamp
            self.assertEqual(ex_mod.round_price("BZ/USDT", 72.345), 72.34)
            qty_calls = []

            async def _qty_post(session, endpoint, payload, **kwargs):
                qty_calls.append((endpoint, dict(payload)))
                if endpoint == "/v1/exchange/update/leverage":
                    return 200, {"ok": True}
                if len(qty_calls) == 2:
                    return 400, {"error": "3008", "message": "Bad request", "details": "Quantity precision should be less than 1"}
                return 200, {"orderId": "ord_3008_ok", "clientOrderId": "cid_3008_ok"}

            acc.shark_post = _qty_post
            with patch("config.is_weekend_trading_blocked", return_value=False):
                res_q = await acc.execute_signal_trade(
                    dummy_sess, "FILNEW/USDT", "BUY", 50.0, 48.0, 53.0, 55.0, allow_during_maintenance=True
                )
            self.assertEqual(res_q["status"], "success")
            self.assertEqual(qty_calls[2][1]["quantity"], int(round(qty_calls[1][1]["quantity"])))
            self.assertEqual(ex_mod.round_coin_qty("FILNEWUSDT", 4.6, price=50.0), 5)

            # modify_take_profit clamps qty <= actual_qty, heals 3007, and restores old TP if new TP rejected
            acc.get_open_orders = AsyncMock(return_value=[{"placeType": "POSITION", "type": "LIMIT", "side": "SELL", "price": 53.5, "clientOrderId": "tp_old_1"}])
            acc.get_open_position = AsyncMock(return_value={"positionId": "pos1", "quantity": 4.2, "entryPrice": 50.0})
            acc.shark_delete = AsyncMock(return_value=(200, {"ok": True}))
            mtp_calls = []

            async def _mtp_post(session, endpoint, payload, **kwargs):
                mtp_calls.append(dict(payload))
                if payload["price"] != 53.5:
                    return 400, {"error": "3029", "details": "rejected"}
                return 200, {"orderId": "tp_restored_1"}

            acc.shark_post = _mtp_post
            ok_mtp = await acc.modify_take_profit(dummy_sess, "FILNEWUSDT", "BUY", 54.123)
            self.assertFalse(ok_mtp)
            self.assertEqual(len(mtp_calls), 2)
            self.assertLessEqual(mtp_calls[0]["quantity"], 4.2)
            self.assertEqual(mtp_calls[1]["price"], 53.5)

            # 3007 inside modify_stop_loss heals automatically (keeping trailed/liquidation clamp intact)
            acc.get_open_orders = AsyncMock(return_value=[{"placeType": "POSITION", "type": "STOP_MARKET", "stopLossPrice": 3.9, "clientOrderId": "sl_old_1"}])
            acc.get_open_position = AsyncMock(return_value={"positionId": "pos1", "quantity": 4.2, "entryPrice": 4.0})
            sl_calls = []

            async def _sl_3007_post(session, endpoint, payload, **kwargs):
                sl_calls.append(dict(payload))
                if len(sl_calls) == 1:
                    return 400, {"error": "3007", "details": "Price precision should be less than 2"}
                return 200, {"orderId": "sl_ok_1"}

            acc.shark_post = _sl_3007_post
            ok_sl = await acc.modify_stop_loss(dummy_sess, "BRACKTESTUSDT", "BUY", 4.123, 4.2, is_trailed=True)
            self.assertTrue(ok_sl)
            self.assertEqual(sl_calls[0]["stopLossPrice"], 4.123)
            self.assertEqual(sl_calls[1]["stopLossPrice"], 4.1)
        finally:
            ex_mod.clear_shark_contract_caches()


class TestRiskShieldsAndSlotSeparation(unittest.IsolatedAsyncioTestCase):
    async def test_separate_crypto_5_commodity_2_slots_be_breaker_120m_and_post_sl_cooldown(self):
        import executor as ex_mod
        import state as st

        ex = ex_mod.SharkExchangeExecutor("Main", "key_123456", "sec_123456", "http://127.0.0.1")
        ex.get_open_positions = AsyncMock(return_value=[
            {"symbol": "BTCUSDT", "quantity": "0.1", "positionType": "SHORT", "entryPrice": "47000"},
            {"symbol": "ETHUSDT", "quantity": "1.0", "positionType": "SHORT", "entryPrice": "1420"},
            {"symbol": "SOLUSDT", "quantity": "5.0", "positionType": "SHORT", "entryPrice": "60"},
            {"symbol": "UNIUSDT", "quantity": "50", "positionType": "SHORT", "entryPrice": "3.8"},
            {"symbol": "XAUUSDT", "quantity": "0.1", "positionType": "SHORT", "entryPrice": "3780"},
            {"symbol": "CLUSDT", "quantity": "2.0", "positionType": "SHORT", "entryPrice": "82"},
        ])
        ex.get_open_orders = AsyncMock(return_value=[
            {"symbol": "TAOUSDT", "placeType": "ORDER_FORM", "type": "LIMIT", "side": "SELL", "reduceOnly": False},
        ])

        # Crypto bucket has 5 SHORT (4 positions + 1 resting order) -> 6th crypto blocked, commodities excluded!
        c_slot = await ex.get_directional_risk_slots(MagicMock(), signal="SELL", max_at_risk=5, symbol="LINK/USDT")
        self.assertFalse(c_slot["allowed"])
        self.assertEqual(c_slot["at_risk_count"], 5)

        # Commodity bucket has 2 SHORT (XAU + CL) -> 3rd commodity blocked at 2/2; freeing 1 allows commodity even with 5/5 crypto
        m_slot = await ex.get_directional_risk_slots(MagicMock(), signal="SELL", max_at_risk=2, symbol="NATGAS/USDT")
        self.assertFalse(m_slot["allowed"])
        self.assertEqual(m_slot["at_risk_count"], 2)

        ex.get_open_positions = AsyncMock(return_value=[
            {"symbol": "BTCUSDT", "quantity": "0.1", "positionType": "SHORT", "entryPrice": "47000"},
            {"symbol": "ETHUSDT", "quantity": "1.0", "positionType": "SHORT", "entryPrice": "1420"},
            {"symbol": "SOLUSDT", "quantity": "5.0", "positionType": "SHORT", "entryPrice": "60"},
            {"symbol": "UNIUSDT", "quantity": "50", "positionType": "SHORT", "entryPrice": "3.8"},
            {"symbol": "XAUUSDT", "quantity": "0.1", "positionType": "SHORT", "entryPrice": "3780"},
        ])
        m_slot_ok = await ex.get_directional_risk_slots(MagicMock(), signal="SELL", max_at_risk=2, symbol="CLUSDT")
        self.assertTrue(m_slot_ok["allowed"])
        self.assertEqual(m_slot_ok["at_risk_count"], 1)

        # BE exit counts in circuit breaker without resetting; only genuine TP win resets; 5 consecutive -> 120m
        mem = {}
        with patch("state._load", side_effect=lambda: mem), \
             patch("state._save", side_effect=lambda d: mem.update(d)):
            st.record_trade_result(True, "BTC/USDT")
            st.record_trade_result(True, "ETH/USDT")
            # Simulate reconcile BE classification: classify_realized_pnl_outcome == "BE" passes is_sl=True
            st.record_trade_result(True, "SOL/USDT")
            self.assertEqual(st.get_circuit_breaker_status()["consecutive_sl_count"], 3)
            self.assertEqual(st.get_circuit_breaker_status()["total_tp_today"], 0)

            # Genuine TP win resets streak cleanly
            st.record_trade_result(False, "CL/USDT")
            self.assertEqual(st.get_circuit_breaker_status()["consecutive_sl_count"], 0)
            self.assertEqual(st.get_circuit_breaker_status()["total_tp_today"], 1)

            # Post-SL 3h cooldown blocks same direction, allows opposite trend change and T5 setups
            st.set_post_sl_cooldown("UNI/USDT", "SELL")
            check_elig = _extract_eligibility_fn()
            base = {
                "symbol": "UNI/USDT", "signal": "SELL", "aligned_count": 4, "rsi": 45.0,
                "adx": 28.0, "volume": 1500.0, "volume_sma": 1000.0, "macd_line": -0.2,
                "macd_signal_val": -0.1, "body_ratio": 0.6, "tf_label": "1H",
                "cross_type": "EMA 26 Resistance Retest", "is_retest": True,
            }
            with patch("config.is_night_maintenance_window", return_value=False), \
                 patch("config.is_weekend_trading_blocked", return_value=False), \
                 patch("config.is_allowed_trading_asset", return_value=True), \
                 patch("fetcher.fetch_futures_microstructure_async", new_callable=AsyncMock, return_value={"funding_pct": 0.01}):
                ok_same, r_same = await check_elig(dict(base))
                self.assertFalse(ok_same)
                self.assertIn("Post-SL 3h Cooldown", r_same)

                ok_flip, _ = await check_elig(dict(base, signal="BUY", macd_line=0.2, macd_signal_val=0.1))
                self.assertTrue(ok_flip)

                t5_cand = dict(base, is_t5_bottom_long=True, min_1d_rsi_48h=28.0, daily_rsi=31.0, has_taker_data=True, delta_pct=2.0)
                ok_t5, _ = await check_elig(t5_cand)
                self.assertTrue(ok_t5)

    async def test_b10_choppy_adx_sizing_cash_lock_and_cb_integrity(self):
        """Verifies B10: Chop vs Trend 1H ADX detection, 3%/4% margin sizing, +0.75R +0.22% Cash-Lock vs +0.85R +0.12% CTC, and sub-TP CB non-reset."""
        import indicators as ind
        import market_cache as mc
        import state as st
        from executor import SharkExchangeExecutor

        # 1. Exact B10 POST_CHOP_ADX rules
        self.assertTrue(ind.is_choppy_adx_regime(adx1=24.2, adx1_prev=24.5, entry_adx=24.5))   # < 25
        self.assertTrue(ind.is_choppy_adx_regime(adx1=26.2, adx1_prev=26.6, entry_adx=28.0))   # faded > 1.5 under 32
        self.assertTrue(ind.is_choppy_adx_regime(adx1=27.0, adx1_prev=28.2, entry_adx=27.2))   # dropped > 0.8 under 28
        self.assertFalse(ind.is_choppy_adx_regime(adx1=28.5, adx1_prev=28.3, entry_adx=28.0))  # steady trending

        # 2. Sizing: 3.0% margin (Rs 1500) in Chop vs 4.0% (Rs 2000) in Trend on Rs 50,000 wallet
        ex = SharkExchangeExecutor("B10Test", "key1_1234567890", "sec1_1234567890", "http://127.0.0.1")
        ex.enabled = True
        ex.leverage = 10
        ex.extract_order_qty = lambda o: float(o.get("qty") or 0)
        ex._tp_order_count_cache = {"SOLUSDT": 1}
        ex._known_live_positions = {"SOLUSDT": {"symbol": "SOLUSDT"}}
        ex._tp_sl_heal_lock = {}
        ex.cancel_over_limit_pending_orders = AsyncMock()
        ex.sweep_expired_entry_orders = AsyncMock()
        ex.modify_stop_loss = AsyncMock(return_value=True)
        ex.place_tp_limits = AsyncMock(return_value=True)
        ex.send_alert = AsyncMock()

        orig_mc = dict(mc.MARKET_CACHE)
        try:
            mc.MARKET_CACHE["SOL/USDT"] = {"timeframes": {"1H": {"adx": 22.0, "adx_prev": 23.0}}}
            snap = mc.get_symbol_1h_adx_snapshot("SOLUSDT")
            self.assertEqual(snap, (22.0, 23.0))

            _, _, _, _, m_chop, _ = ex.calculate_position_size("SOL/USDT", 100.0, sl_price=98.5, available_margin_inr=50000.0)
            self.assertAlmostEqual(m_chop * ex.usd_inr_rate, 1250.0, places=2)

            mc.MARKET_CACHE["SOL/USDT"] = {"timeframes": {"1H": {"adx": 29.0, "adx_prev": 28.4}}}
            _, _, _, _, m_trend, _ = ex.calculate_position_size("SOL/USDT", 100.0, sl_price=98.5, available_margin_inr=50000.0)
            self.assertAlmostEqual(m_trend * ex.usd_inr_rate, 2000.0, places=2)

            # 3. Dynamic Auto-BE in live monitor: +0.76R (101.14 on entry=100, sl=98.5)
            pos_76 = [{"symbol": "SOLUSDT", "positionType": "LONG", "quantity": "10", "entryPrice": "100.0", "markPrice": "101.14", "liquidationPrice": "90.0"}]
            sl_ord = {"symbol": "SOLUSDT", "orderId": "s1", "type": "STOP_MARKET", "placeType": "POSITION", "subType": "STOP_LOSS", "reduceOnly": True, "stopPrice": "98.5", "stopLossPrice": "98.5", "qty": "10"}
            tp_ord = {"symbol": "SOLUSDT", "orderId": "t1", "type": "LIMIT", "placeType": "POSITION", "subType": "TAKE_PROFIT", "reduceOnly": True, "price": "102.25", "qty": "10", "curMarketPrice": "101.14"}
            st_base = {
                "symbol": "SOLUSDT", "side": "BUY", "direction": "BUY",
                "initial_sl": 98.5, "cur_sl": 98.5, "tp1": 102.25,
                "tp1_hit": False, "tp2_hit": False, "status": "OPEN",
                "target_r": 1.5, "unique_key": "1H_EMA26_SupportRetest", "auto_be_r": 0.0, "entry_adx": 29.0,
            }

            # Trending (29.0 vs 29.0) at +0.76R -> does NOT lock yet (waits for +0.85R)
            ex.get_open_positions = AsyncMock(return_value=pos_76)
            ex.get_open_orders = AsyncMock(return_value=[sl_ord, tp_ord])
            with patch("state.get_latest_symbol_state", side_effect=lambda s: dict(st_base)), \
                 patch("state.update_latest_shark_state", return_value=True), \
                 patch("executor.is_night_maintenance_window", return_value=False), \
                 patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
                 patch("indicators.get_min_sl_percent", return_value=0.010), \
                 patch("indicators.get_sl_cap_percent", return_value=0.0225), \
                 patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l, liq: sl):
                await ex.sync_and_manage_live_orders(session=MagicMock())
            ex.modify_stop_loss.assert_not_awaited()

            # Faded to Choppy post-entry (adx1=27.0 < entry_adx 29.0 - 1.5) at +0.76R -> locks +0.22% Cash-in-Hand (100.22)!
            mc.MARKET_CACHE["SOL/USDT"] = {"timeframes": {"1H": {"adx": 27.0, "adx_prev": 28.0}}}
            st_chop = dict(st_base)
            sl_chop_done = dict(sl_ord, stopPrice="100.22", stopLossPrice="100.22")
            ex.get_open_orders = AsyncMock(side_effect=[[sl_ord, tp_ord], [sl_chop_done]])
            with patch("state.get_latest_symbol_state", side_effect=lambda s: st_chop), \
                 patch("state.update_latest_shark_state", side_effect=lambda s, u: st_chop.update(u) or True), \
                 patch("executor.is_night_maintenance_window", return_value=False), \
                 patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
                 patch("indicators.get_min_sl_percent", return_value=0.010), \
                 patch("indicators.get_sl_cap_percent", return_value=0.0225), \
                 patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l, liq: sl):
                await ex.sync_and_manage_live_orders(session=MagicMock())
            ex.modify_stop_loss.assert_awaited_once()
            self.assertAlmostEqual(ex.modify_stop_loss.call_args[0][3], 100.22, places=4)
            self.assertTrue(st_chop.get("chop_be_locked"))
            self.assertIn("CHOP CASH-LOCK", ex.send_alert.call_args[0][0])

            # 4. Close reconciliation: sub-0.65R chop cash-lock (+Rs 45 on 1R=Rs 300) does NOT reset CB streak
            mem_cb = {}
            ex._tp_sl_heal_lock = {}
            ex._tp_order_count_cache = {"SOLUSDT": 1}
            ex._known_live_positions = {"SOLUSDT": {"symbol": "SOLUSDT"}}
            ex.send_alert.reset_mock()
            ex.get_open_positions = AsyncMock(return_value=[])
            ex.get_open_orders = AsyncMock(return_value=[])
            ex.shark_get = AsyncMock(return_value=(200, [{
                "positionId": "pos_chop_cash_1", "symbol": "SOLUSDT", "positionType": "LONG",
                "entryPrice": "100.0", "quantity": "2.0", "realizedProfitInMarginAsset": "45.0", "realizedProfit": "0.44",
            }]))
            with patch("state._load", side_effect=lambda: mem_cb), \
                 patch("state._save", side_effect=lambda d: mem_cb.update(d)), \
                 patch("state.get_latest_symbol_state", return_value=dict(st_chop, initial_sl=98.5, tp1_hit=False, tp2_hit=False)):
                st.record_trade_result(True, "BTC/USDT")
                st.record_trade_result(True, "ETH/USDT")
                await ex.sync_and_manage_live_orders(session=MagicMock())
                self.assertEqual(st.get_circuit_breaker_status()["consecutive_sl_count"], 3)
                self.assertIn("CHOP CASH-LOCK EXIT", ex.send_alert.call_args[0][0])

            # 5. Secondary account (Account 2) close never mutates global CB/cooldown/state & primary closes PENDING
            ex_sec = SharkExchangeExecutor("Anuj_Acc", "sec_key_123456", "sec_sec_123456", "http://127.0.0.1", is_primary_risk_source=False)
            ex_sec.send_alert = AsyncMock()
            ex_sec._known_live_positions = {"XAGUSDT": {"symbol": "XAGUSDT"}}
            ex_sec.get_open_positions = AsyncMock(return_value=[])
            ex_sec.get_open_orders = AsyncMock(return_value=[])
            ex_sec.shark_get = AsyncMock(return_value=(200, [{
                "positionId": "pos_anuj_sl_1", "symbol": "XAGUSDT", "positionType": "SHORT",
                "entryPrice": "45.29", "quantity": "3.4", "realizedProfitInMarginAsset": "-350.0", "realizedProfit": "-3.4",
            }]))
            mem_sec = {"XAG/USDT|1H|SELL|t1": {"shark_order_placed": True, "outcome": "PENDING", "initial_sl": 45.9}}
            with patch("state._load", side_effect=lambda: mem_sec), \
                 patch("state._save", side_effect=lambda d: mem_sec.update(d)):
                st.record_trade_result(True, "BTC/USDT")
                await ex_sec.sync_and_manage_live_orders(session=MagicMock())
                self.assertEqual(st.get_circuit_breaker_status()["consecutive_sl_count"], 1)
                self.assertEqual(st.get_circuit_breaker_status()["total_sl_today"], 1)
                self.assertFalse(st.is_post_sl_cooldown("XAG/USDT", "SELL")[0])
                self.assertEqual(mem_sec["XAG/USDT|1H|SELL|t1"]["outcome"], "PENDING")
                ex_sec.send_alert.assert_awaited_once()

            ex_pri = SharkExchangeExecutor("Main_Account", "pri_key_123456", "pri_sec_123456", "http://127.0.0.1", is_primary_risk_source=True)
            ex_pri.send_alert = AsyncMock()
            ex_pri._known_live_positions = {"XAGUSDT": {"symbol": "XAGUSDT"}}
            ex_pri.get_open_positions = AsyncMock(return_value=[])
            ex_pri.get_open_orders = AsyncMock(return_value=[])
            ex_pri.shark_get = AsyncMock(return_value=(200, [{
                "positionId": "pos_main_sl_1", "symbol": "XAGUSDT", "positionType": "SHORT",
                "entryPrice": "45.29", "quantity": "4.0", "realizedProfitInMarginAsset": "-275.6", "realizedProfit": "-2.6",
            }]))
            with patch("state._load", side_effect=lambda: mem_sec), \
                 patch("state._save", side_effect=lambda d: mem_sec.update(d)):
                await ex_pri.sync_and_manage_live_orders(session=MagicMock())
                self.assertEqual(st.get_circuit_breaker_status()["consecutive_sl_count"], 2)
                self.assertTrue(st.is_post_sl_cooldown("XAG/USDT", "SELL")[0])
                self.assertEqual(mem_sec["XAG/USDT|1H|SELL|t1"]["outcome"], "SHARK_SL")

            import main as bot_main
            bot_main._AUTO_FILTER_LOG_CACHE.clear()
            with patch.object(bot_main.logger, "info") as m_info, patch.object(bot_main.logger, "debug") as m_dbg:
                c_filt = {"symbol": "NVDAB/USDT", "signal": "SELL", "candle_ts": "2026-12-09T14:00:00"}
                bot_main._log_auto_filter_once(c_filt, "US Stock Token")
                bot_main._log_auto_filter_once(c_filt, "US Stock Token")
                m_info.assert_called_once()
                m_dbg.assert_called_once()

            # 6. BE -> Next-Trail Profit Cut (<0.65R) is CB-neutral (does not +1 SL or falsely reset) & skips 3h cooldown
            from executor import classify_closed_position_risk
            rc_trail = classify_closed_position_risk(
                pnl_inr=80.0, entry_price=100.0, qty=2.0, usd_inr_rate=100.0,
                initial_sl=98.5, is_chop_cash_locked=True, is_continuation_trailed=True,
            )
            self.assertEqual(rc_trail["bucket"], "TRAIL_LOCK")
            self.assertTrue(rc_trail["cb_neutral"])
            self.assertFalse(rc_trail["is_pure_sl"])

            mem_tr = {
                "SOL/USDT|1H|BUY|t2": {
                    "shark_order_placed": True, "outcome": "PENDING",
                    "initial_sl": 98.5, "continuation_trailed": True, "chop_be_locked": True,
                }
            }
            ex_pri.send_alert.reset_mock()
            ex_pri._known_live_positions = {"SOLUSDT": {"symbol": "SOLUSDT"}}
            ex_pri.shark_get = AsyncMock(return_value=(200, [{
                "positionId": "pos_next_trail_1", "symbol": "SOLUSDT", "positionType": "LONG",
                "entryPrice": "100.0", "quantity": "2.0", "realizedProfitInMarginAsset": "80.0", "realizedProfit": "0.80",
            }]))
            with patch("state._load", side_effect=lambda: mem_tr), \
                 patch("state._save", side_effect=lambda d: mem_tr.update(d)):
                st.record_trade_result(True, "BTC/USDT")
                st.record_trade_result(True, "ETH/USDT")
                self.assertEqual(st.get_circuit_breaker_status()["consecutive_sl_count"], 2)
                await ex_pri.sync_and_manage_live_orders(session=MagicMock())
                self.assertEqual(st.get_circuit_breaker_status()["consecutive_sl_count"], 2)
                self.assertEqual(st.get_circuit_breaker_status()["total_sl_today"], 2)
                self.assertFalse(st.is_post_sl_cooldown("SOL/USDT", "BUY")[0])
                self.assertEqual(mem_tr["SOL/USDT|1H|BUY|t2"]["outcome"], "SHARK_TRAIL_LOCK")
                self.assertIn("NEXT-TRAIL PROFIT LOCK CUT", ex_pri.send_alert.call_args[0][0])
        finally:
            mc.MARKET_CACHE.clear()
            mc.MARKET_CACHE.update(orig_mc)


class TestBtc3m15mFullTrailAndNoDirCap(unittest.IsolatedAsyncioTestCase):
    def _build_btc_dfs(self, direction="BUY", vol_mult=1.6):
        now = datetime.now(timezone.utc).replace(second=15, microsecond=0)
        t3_open = now - timedelta(minutes=3)
        idx3 = pd.DatetimeIndex([t3_open - timedelta(minutes=3 * (59 - i)) for i in range(60)])
        idx15 = pd.DatetimeIndex([t3_open - timedelta(minutes=15 * (59 - i)) for i in range(60)])
        idx1h = pd.DatetimeIndex([t3_open - timedelta(minutes=60 * (39 - i)) for i in range(40)])

        if direction == "BUY":
            # Gentle dip then sharp acceleration up so EMA9 crosses EMA26 freshly on iloc[-2]
            c3 = [100200.0 - 10.0 * i for i in range(42)] + [99780.0 - 8.0 * i for i in range(15)] + [99750.0, 100380.0, 100420.0]
            o3 = [c - 40.0 if idx >= 58 else c + 10.0 for idx, c in enumerate(c3)]
            c15 = [99600.0 + 18.0 * i for i in range(60)]
        else:
            c3 = [99800.0 + 10.0 * i for i in range(42)] + [100220.0 + 8.0 * i for i in range(15)] + [100250.0, 99620.0, 99580.0]
            o3 = [c + 40.0 if idx >= 58 else c - 10.0 for idx, c in enumerate(c3)]
            c15 = [100400.0 - 18.0 * i for i in range(60)]

        h3 = [max(o, c) + 25.0 for o, c in zip(o3, c3)]
        l3 = [min(o, c) - 25.0 for o, c in zip(o3, c3)]
        v3 = [100.0] * 58 + [100.0 * vol_mult, 110.0]
        df3 = pd.DataFrame({"open": o3, "high": h3, "low": l3, "close": c3, "volume": v3}, index=idx3)

        h15 = [c + 80.0 for c in c15]
        l15 = [c - 80.0 for c in c15]
        v15 = [500.0] * 60
        df15 = pd.DataFrame({"open": c15, "high": h15, "low": l15, "close": c15, "volume": v15}, index=idx15)

        c1h = [100000.0 + (20.0 * i if direction == "BUY" else -20.0 * i) for i in range(40)]
        df1h = pd.DataFrame({
            "open": c1h,
            "high": [c + 150.0 for c in c1h],
            "low": [c - 150.0 for c in c1h],
            "close": c1h,
            "volume": [2000.0] * 40,
        }, index=idx1h)
        return df3, df15, df1h, now

    def test_is_btc_symbol_and_auto_be_full_trail_params(self):
        from config import is_btc_symbol
        from indicators import resolve_regime_auto_be_params, compute_full_trail_step_sl

        self.assertTrue(is_btc_symbol("BTC/USDT"))
        self.assertTrue(is_btc_symbol("BTCUSDT"))
        self.assertFalse(is_btc_symbol("ETH/USDT"))
        self.assertFalse(is_btc_symbol("BTCST/USDT"))

        # Full trail mode keeps 0.75R / 0.85R BE triggers instead of scaling by 5.0 / 1.5
        self.assertEqual(
            resolve_regime_auto_be_params(5.0, is_choppy=True, explicit_auto_be_r=0.75, is_full_trail=True),
            (0.75, 0.0022),
        )
        self.assertEqual(
            resolve_regime_auto_be_params(5.0, is_choppy=False, explicit_auto_be_r=0.85, is_full_trail=True),
            (0.85, 0.0012),
        )

        from indicators import resolve_full_trail_gap_r
        self.assertAlmostEqual(resolve_full_trail_gap_r(is_choppy=False, is_btc_3m=False), 0.45)
        self.assertAlmostEqual(resolve_full_trail_gap_r(is_choppy=True, is_btc_3m=False), 0.35)
        self.assertAlmostEqual(resolve_full_trail_gap_r(is_choppy=False, is_btc_3m=True), 0.50)
        self.assertAlmostEqual(resolve_full_trail_gap_r(is_choppy=True, is_btc_3m=True), 0.35)

        # Before +1.25R breathing threshold: not armed even after crossing +1.0R (+1.20R stays open)
        sl_none, pk, armed = compute_full_trail_step_sl("BUY", 100000.0, 1000.0, 101200.0, 99000.0, 0.0)
        self.assertIsNone(sl_none)
        self.assertFalse(armed)
        self.assertAlmostEqual(pk, 1.2, places=3)

        # At +1.28R (past +1.25R breathing cushion): arms & locks min 1:1 (+1.02R = 101,020)
        sl_arm, pk, armed = compute_full_trail_step_sl("BUY", 100000.0, 1000.0, 101280.0, 100120.0, pk)
        self.assertTrue(armed)
        self.assertAlmostEqual(sl_arm, 101020.0, places=1)

        # At +2.50R: trails to 2.50 - 0.45 = +2.05R = 102,050
        sl_step, pk, armed = compute_full_trail_step_sl("BUY", 100000.0, 1000.0, 102500.0, sl_arm, pk, already_armed=True)
        self.assertAlmostEqual(sl_step, 102050.0, places=1)

        # Pullback to +2.10R retains peak 2.50 and never moves SL backward
        sl_pb, pk_pb, _ = compute_full_trail_step_sl("BUY", 100000.0, 1000.0, 102100.0, sl_step, pk, already_armed=True)
        self.assertIsNone(sl_pb)
        self.assertAlmostEqual(pk_pb, 2.5, places=3)

        # Tight SL (0.65% on BTC): waits slightly past +1.32R so full +1.02R fits safely >= 0.20% away from mark
        sl_tight_wait, pk_t, armed_t = compute_full_trail_step_sl("BUY", 100000.0, 650.0, 100820.0, 100120.0, 0.0)
        self.assertIsNone(sl_tight_wait)
        self.assertFalse(armed_t)
        sl_tight_lock, pk_t, armed_t = compute_full_trail_step_sl("BUY", 100000.0, 650.0, 100870.0, 100120.0, pk_t)
        self.assertTrue(armed_t)
        self.assertAlmostEqual(sl_tight_lock, 100663.0, places=1)

    def test_evaluate_btc_3m_15m_setup_gates_and_bounds(self):
        from indicators import evaluate_btc_3m_15m_setup, _compute_indicators

        df3_buy, df15_buy, df1h_buy, now = self._build_btc_dfs("BUY", vol_mult=1.8)
        # Ensure exact fresh cross + RSI window [42..62] + ADX >= 20 via controlled precomputed columns
        df3_ind = _compute_indicators(df3_buy)
        df3_ind.iloc[-3, df3_ind.columns.get_loc("ema_9")] = 99990.0
        df3_ind.iloc[-3, df3_ind.columns.get_loc("ema_26")] = 100000.0
        df3_ind.iloc[-2, df3_ind.columns.get_loc("ema_9")] = 100080.0
        df3_ind.iloc[-2, df3_ind.columns.get_loc("ema_26")] = 100010.0
        df3_ind.iloc[-2, df3_ind.columns.get_loc("adx")] = 26.0
        df3_ind.iloc[-2, df3_ind.columns.get_loc("rsi")] = 54.0
        df3_ind.iloc[-2, df3_ind.columns.get_loc("macd_line")] = 45.0
        df3_ind.iloc[-2, df3_ind.columns.get_loc("macd_signal")] = 20.0

        df15_ind = _compute_indicators(df15_buy)
        df15_ind.iloc[-2, df15_ind.columns.get_loc("ema_9")] = 100100.0
        df15_ind.iloc[-2, df15_ind.columns.get_loc("ema_26")] = 99850.0
        df15_ind.iloc[-2, df15_ind.columns.get_loc("atr")] = 250.0

        res = evaluate_btc_3m_15m_setup(df3_ind, df15_ind, df1h_buy, symbol="BTC/USDT", now_utc=now, max_candle_age_secs=None)
        self.assertIsNotNone(res)
        self.assertEqual(res["signal"], "BUY")
        self.assertTrue(res["full_trail_mode"])
        self.assertEqual(res["target_r"], 2.5)
        # Clamped >= 0.65% and <= 1.40% from entry
        sl_dist_pct = abs(res["entry"] - res["sl"]) / res["entry"]
        self.assertGreaterEqual(sl_dist_pct, 0.0064)
        self.assertLessEqual(sl_dist_pct, 0.0141)

        # Low volume fails (<1.2x SMA20)
        df3_lowv = df3_ind.copy()
        df3_lowv.iloc[-2, df3_lowv.columns.get_loc("volume")] = 90.0
        self.assertIsNone(evaluate_btc_3m_15m_setup(df3_lowv, df15_ind, df1h_buy, symbol="BTC/USDT", max_candle_age_secs=None))

        # 15m counter-trend fails
        df15_bear = df15_ind.copy()
        df15_bear.iloc[-2, df15_bear.columns.get_loc("ema_9")] = 99700.0
        self.assertIsNone(evaluate_btc_3m_15m_setup(df3_ind, df15_bear, df1h_buy, symbol="BTC/USDT", max_candle_age_secs=None))

    async def test_btc_no_direction_cap_weekend_block_and_1h_profit_trail(self):
        ex = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex.send_alert = AsyncMock()
        # 5 non-BE SELL alt positions active
        alts = ["ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT"]
        ex.get_open_positions = AsyncMock(return_value=[
            {"symbol": s, "quantity": "10", "positionType": "SHORT", "entryPrice": "100.0"}
            for s in alts
        ])
        ex.get_open_orders = AsyncMock(return_value=[])

        btc_slots = await ex.get_directional_risk_slots(MagicMock(), "SELL", max_at_risk=5, symbol="BTC/USDT")
        self.assertTrue(btc_slots["allowed"])
        ada_slots = await ex.get_directional_risk_slots(MagicMock(), "SELL", max_at_risk=5, symbol="ADA/USDT")
        self.assertFalse(ada_slots["allowed"])

        # Eligibility: weekday BTC 3m passes without 3-Star; weekend strictly blocked
        elig = _extract_eligibility_fn()
        btc_3m_cand = {
            "symbol": "BTC/USDT", "signal": "BUY", "aligned_count": 1, "rsi": 53.0,
            "is_btc_3m_scalp": True, "tf_label": "3M", "entry": 100000.0, "sl": 99200.0,
        }
        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("config._is_sat_or_sun_utc_or_ist", return_value=False), \
             patch("config.is_allowed_trading_asset", return_value=True), \
             patch("state.is_post_sl_cooldown", return_value=(False, 0.0)), \
             patch("fetcher.fetch_futures_microstructure_async", AsyncMock(return_value={"funding_pct": 0.01})):
            ok_wkd, _ = await elig(btc_3m_cand)
            self.assertTrue(ok_wkd)

        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("config._is_sat_or_sun_utc_or_ist", return_value=True), \
             patch("config.is_allowed_trading_asset", return_value=True):
            ok_wknd, rsn = await elig(btc_3m_cand)
            self.assertFalse(ok_wknd)
            self.assertIn("Mon-Fri", rsn)

        # BTC 3M LONG open in profit (+0.60%), confirming 1H LONG arrives -> trails SL into profit & keeps 5R TP cap
        ex.get_open_orders = AsyncMock(return_value=[
            {"symbol": "BTCUSDT", "type": "STOP_MARKET", "placeType": "POSITION", "stopLossPrice": "99200.0"},
            {"symbol": "BTCUSDT", "type": "LIMIT", "placeType": "POSITION", "reduceOnly": True, "price": "104000.0", "side": "SELL"},
        ])
        ex.modify_stop_loss = AsyncMock(return_value=True)
        ex.shark_delete = AsyncMock(return_value=(200, {}))
        ex.shark_post = AsyncMock(return_value=(200, {}))
        ex._tp_sl_heal_lock = {}
        active_pos = {"positionId": "p_btc_1", "symbol": "BTCUSDT", "quantity": "0.02", "entryPrice": "100000.0", "markPrice": "100600.0"}
        mem_st = {"BTC/USDT|3M_BTC_SCALP_BUY|t1": {"shark_order_placed": True, "outcome": "PENDING", "direction": "BUY", "full_trail_mode": True, "tp1": 104000.0, "initial_sl": 99200.0}}
        with patch("state._load", side_effect=lambda: mem_st), \
             patch("state._save", side_effect=lambda d: mem_st.update(d)):
            trailed = await ex.trail_position_on_new_signal(
                MagicMock(), "BTC/USDT", "BUY", active_pos, entry=100400.0, sl=98900.0, tp1=101800.0
            )
            self.assertTrue(trailed)
            ex.modify_stop_loss.assert_awaited_once()
            new_sl_arg = ex.modify_stop_loss.call_args[0][3]
            self.assertGreaterEqual(new_sl_arg, 100120.0)
            # Must NOT shrink 5R TP (104000) down to 101800
            ex.shark_delete.assert_not_awaited()

    async def test_sync_live_orders_btc_full_trail_at_15r(self):
        """Verifies sync_and_manage_live_orders keeps 5R cap and locks +1.0R at +1.5R then trails -0.75R."""
        ex = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex.send_alert = AsyncMock()
        ex.modify_stop_loss = AsyncMock(return_value=True)
        ex.close_position_market = AsyncMock(return_value=True)
        ex.place_tp_limits = AsyncMock(return_value=True)

        mem_st = {
            "BTC/USDT|3M_BTC_SCALP_BUY|t_ft": {
                "shark_order_placed": True,
                "outcome": "PENDING",
                "direction": "BUY",
                "initial_sl": 99000.0,
                "cur_sl": 99000.0,
                "tp1": 105000.0,
                "tp2": 105000.0,
                "tp3": 105000.0,
                "target_r": 5.0,
                "auto_be_r": 0.85,
                "full_trail_mode": True,
                "trail_trigger_r": 1.5,
                "trail_lock_r": 1.0,
                "trail_gap_r": 0.75,
                "limit_filled": True,
            }
        }
        # Step 1: mark reaches +1.60R (101,600) -> must arm +1.0R (101,000) and NOT close at market
        pos_open = [{"positionId": "pos_ft", "symbol": "BTCUSDT", "positionType": "LONG", "entryPrice": "100000.0", "quantity": "0.02", "markPrice": "101600.0"}]
        ords_open = [
            {"symbol": "BTCUSDT", "type": "STOP_MARKET", "placeType": "POSITION", "stopLossPrice": "100120.0"},
            {"symbol": "BTCUSDT", "type": "LIMIT", "placeType": "POSITION", "reduceOnly": True, "price": "105000.0", "side": "SELL", "quantity": "0.02"},
        ]
        ex.get_open_positions = AsyncMock(return_value=pos_open)
        ex.get_open_orders = AsyncMock(return_value=ords_open)

        with patch("state._load", side_effect=lambda: mem_st), \
             patch("state._save", side_effect=lambda d: mem_st.update(d)), \
             patch("web_dashboard.fetch_live_market_price", AsyncMock(return_value=101600.0)), \
             patch("market_cache.get_symbol_1h_adx_snapshot", return_value=(28.0, 27.0)):
            await ex.sync_and_manage_live_orders(session=MagicMock())
            ex.close_position_market.assert_not_awaited()
            ex.modify_stop_loss.assert_awaited()
            locked_sl = ex.modify_stop_loss.call_args[0][3]
            self.assertAlmostEqual(locked_sl, 101000.0, delta=5.0)
            self.assertTrue(mem_st["BTC/USDT|3M_BTC_SCALP_BUY|t_ft"]["full_trail_armed"])

        # Step 2: mark climbs to +2.60R (102,600) -> trails SL to 2.60 - 0.75 = +1.85R (101,850)
        ex.modify_stop_loss.reset_mock()
        ex._tp_sl_heal_lock.pop("BTCUSDT_full_trail", None)
        ords_open[0]["stopLossPrice"] = "101000.0"
        with patch("state._load", side_effect=lambda: mem_st), \
             patch("state._save", side_effect=lambda d: mem_st.update(d)), \
             patch("web_dashboard.fetch_live_market_price", AsyncMock(return_value=102600.0)), \
             patch("market_cache.get_symbol_1h_adx_snapshot", return_value=(28.0, 27.0)):
            await ex.sync_and_manage_live_orders(session=MagicMock())
            trailed_sl = ex.modify_stop_loss.call_args[0][3]
            self.assertAlmostEqual(trailed_sl, 101850.0, delta=5.0)

    async def test_preserve_tp_for_1h_when_3m_arrives_and_force_market_instant_fill(self):
        """Verifies 3M continuation preserves existing 1H 1.5R TP, and force_market=True attaches TP immediately."""
        ex = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex.send_alert = AsyncMock()
        ex.get_open_orders = AsyncMock(return_value=[
            {"symbol": "BTCUSDT", "type": "STOP_MARKET", "placeType": "POSITION", "stopLossPrice": "99000.0"},
            {"symbol": "BTCUSDT", "type": "LIMIT", "placeType": "POSITION", "reduceOnly": True, "price": "101500.0", "side": "SELL"},
        ])
        ex.modify_stop_loss = AsyncMock(return_value=True)
        ex.shark_delete = AsyncMock(return_value=(200, {}))
        ex.shark_post = AsyncMock(return_value=(200, {}))
        ex._tp_sl_heal_lock = {}

        # Case 1: 1H trade open (TP=101500, full_trail_mode=False) and later 3M BUY arrives with preserve_tp=True
        active_1h_pos = {"positionId": "p_1h", "symbol": "BTCUSDT", "quantity": "0.02", "entryPrice": "100000.0", "markPrice": "100700.0"}
        mem_1h = {
            "BTC/USDT|1H_BULL_CROSS|t1h": {
                "shark_order_placed": True,
                "outcome": "PENDING",
                "direction": "BUY",
                "full_trail_mode": False,
                "tp1": 101500.0,
                "initial_sl": 99000.0,
            }
        }
        with patch("state._load", side_effect=lambda: mem_1h), \
             patch("state._save", side_effect=lambda d: mem_1h.update(d)):
            trailed = await ex.trail_position_on_new_signal(
                MagicMock(), "BTC/USDT", "BUY", active_1h_pos,
                entry=100600.0, sl=99400.0, tp1=105000.0, preserve_tp=True,
            )
            self.assertTrue(trailed)
            ex.modify_stop_loss.assert_awaited_once()
            ex.shark_delete.assert_not_awaited()

        # Case 2: force_market=True returns filled_immediately=True, places TP immediately, and marks state limit_filled=True
        from state import record_shark_order_state
        ex2 = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex2.send_alert = AsyncMock()
        ex2.get_wallet_balance_summary = AsyncMock(return_value="")
        ex2._invalidate_order_caches()
        ex2.get_open_position = AsyncMock(return_value=None)
        ex2._last_positions_fetch_ok = True
        ex2.has_active_trade_on_exchange = AsyncMock(return_value=False)
        ex2.get_available_margin_inr = AsyncMock(return_value=50000.0)
        ex2.update_leverage = AsyncMock(return_value=True)
        ex2.place_tp_limits = AsyncMock(return_value=True)
        ex2.shark_post = AsyncMock(return_value=(200, {"data": {"orderId": "ord_mkt_3m", "clientOrderId": "cid_mkt_3m"}}))
        with patch("asyncio.sleep", AsyncMock()), \
             patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("state.is_trading_paused", return_value=(False, 0, "")), \
             patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
             patch("executor.round_coin_qty", side_effect=lambda s, q, price=None: round(float(q), 3)), \
             patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l: sl):
            mkt_res = await ex2.execute_signal_trade(
                MagicMock(), "BTC/USDT", "BUY",
                entry=100000.0, sl=99200.0, tp1=104000.0, tp2=104000.0,
                aligned_count=1, adx=27.0, force_market=True,
            )
        await asyncio.gather(*list(ex2._bg_tasks), return_exceptions=True)
        self.assertEqual(mkt_res.get("status"), "success")
        self.assertTrue(mkt_res.get("filled_immediately"))
        self.assertNotIn("BTCUSDT", ex2._pending_entry_orders)
        ex2.place_tp_limits.assert_awaited_once()

        mem_rec = {"BTC/USDT|3M_BTC_SCALP_BUY|t3": {"shark_order_placed": False, "outcome": "PENDING"}}
        with patch("state._load", side_effect=lambda: mem_rec), \
             patch("state._save", side_effect=lambda d: mem_rec.update(d)):
            sk = record_shark_order_state(
                "BTC/USDT", "BUY",
                {"unique_key": "3M_BTC_SCALP_BUY", "candle_ts": "t3", "entry": 100000.0, "sl": 99200.0, "tp1": 104000.0, "tp2": 104000.0},
                0.02, filled_immediately=True,
            )
            self.assertTrue(mem_rec[sk]["limit_filled"])
            self.assertIn("limit_filled_at", mem_rec[sk])

    async def test_strategy_conflict_tiers_post_elig_dedup_and_btc_runaway_isolation(self):
        """Verifies T5 never overrides HTF Trend crosses, same-dir backups survive scan for post-elig dedup, and BTC skips 15M Runaway."""
        from datetime import datetime, timezone, timedelta
        import numpy as np
        import pandas as pd
        import market_cache as mc
        import main as bot_main

        # 1. Tier hierarchy: Runaway(50) > Squeeze(40) > HTF Cross(30) > T5 Bottom(25) > Retest(20) > 3M/30M(10)
        st_bear = {"1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "neutral"}
        t5_buy = {"symbol": "SOL/USDT", "signal": "BUY", "tf_label": "1H", "is_t5_bottom_long": True, "is_dedicated_squeeze": True, "is_trap_reversal": True, "quality_score": 82, "aligned_count": 4, "target_r": 2.0, "tf_states": st_bear}
        htf_sell = {"symbol": "SOL/USDT", "signal": "SELL", "tf_label": "1H", "quality_score": 72, "aligned_count": 4, "target_r": 1.5, "tf_states": st_bear}
        ret_sell = {"symbol": "SOL/USDT", "signal": "SELL", "tf_label": "1H", "is_retest": True, "quality_score": 88, "aligned_count": 4, "target_r": 1.5, "tf_states": st_bear}

        w_trend = mc.resolve_symbol_direction_conflicts([t5_buy, htf_sell], log_conflicts=True)
        self.assertEqual(len(w_trend), 1)
        self.assertEqual(w_trend[0]["signal"], "SELL")

        w_ret = mc.resolve_symbol_direction_conflicts([ret_sell, t5_buy], log_conflicts=True)
        self.assertEqual(len(w_ret), 1)
        self.assertEqual(w_ret[0]["signal"], "BUY")

        # 2. scan_single_symbol_async preserves both same-dir Runaway(2.2R) + 1H Cross(1.5R) so post-eligibility dedup decides
        rc_buy = {"symbol": "SOL/USDT", "signal": "BUY", "tf_label": "15M", "is_runaway_chase": True, "target_r": 2.2, "aligned_count": 3}
        c1h_buy = {"symbol": "SOL/USDT", "signal": "BUY", "tf_label": "1H", "target_r": 1.5, "aligned_count": 4}
        with patch("config.is_weekend_analysis_blocked", return_value=False), \
             patch("fetcher.fetch_all_timeframes_async", AsyncMock(return_value={"1H": pd.DataFrame(), "4H": pd.DataFrame()})), \
             patch("indicators.get_trend_state", return_value="bullish"), \
             patch.object(bot_main, "process_symbol_async", AsyncMock(return_value=[rc_buy, c1h_buy])):
            scan_out = await bot_main.scan_single_symbol_async(MagicMock(), "SOL/USDT", asyncio.Semaphore(2), shock_ctx={"active": False})
        self.assertIsNotNone(scan_out)
        self.assertEqual(len(scan_out["trades"]), 2)

        # 3. BTC excludes 15M Runaway Chase so 15M Runaway (2.2R limit) cannot shadow BTC 3M (Full Trail @ 1.5R)
        now_15 = datetime.now(timezone.utc) - timedelta(minutes=2)
        now_1h = datetime.now(timezone.utc) - timedelta(minutes=20)
        idx_15 = pd.date_range(end=now_15, periods=40, freq="15min", tz="UTC")
        idx_1h = pd.date_range(end=now_1h, periods=60, freq="1h", tz="UTC")
        dn = np.linspace(105000.0, 98000.0, 60)
        df_1h_btc = pd.DataFrame({"open": dn + 50, "high": dn + 100, "low": dn - 100, "close": dn, "volume": np.full(60, 1200.0)}, index=idx_1h)
        c15 = np.full(40, 100000.0)
        df_15_btc = pd.DataFrame({"open": c15 + 10, "high": c15 + 50, "low": c15 - 50, "close": c15, "volume": np.full(40, 500.0), "taker_buy_vol": np.full(40, 200.0)}, index=idx_15)
        df_15_btc.iloc[-2] = {"open": 99800.0, "high": 99850.0, "low": 97900.0, "close": 98000.0, "volume": 1600.0, "taker_buy_vol": 300.0}
        with patch("config.is_weekend_analysis_blocked", return_value=False), \
             patch("config._is_sat_or_sun_utc_or_ist", return_value=False), \
             patch("fetcher.fetch_futures_microstructure_async", AsyncMock(return_value={"funding_pct": 0.0, "cvd_metrics": {"is_aligned": True}})), \
             patch("fetcher.fetch_orderbook_depth_async", AsyncMock(return_value={"available": True, "wall_blocking": False})), \
             patch("indicators.analyze_crossovers", return_value=[]), \
             patch("indicators.evaluate_btc_3m_15m_setup", return_value=None):
            btc_res = await bot_main.process_symbol_async(
                MagicMock(), "BTC/USDT", asyncio.Semaphore(2),
                tf_data={"15M": df_15_btc, "1H": df_1h_btc, "4H": df_1h_btc, "1D": df_1h_btc, "1W": df_1h_btc},
                shock_ctx={"active": False},
                tf_states={"15M": "bearish", "1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "bearish"},
            )
        self.assertFalse([x for x in (btc_res or []) if x.get("is_runaway_chase")])

        # 4. BTC 3M (<3 stars) flushes cleanly to BOTH EMA Cross Channel and EMA Scanner Channel
        import telegram_bot as tb
        old_cross = list(tb.BATCH_CROSSOVERS)
        try:
            tb.BATCH_CROSSOVERS[:] = [{
                "symbol": "BTC/USDT", "tf_label": "3M", "signal": "BUY",
                "entry": 100000.0, "sl": 99200.0, "tp": 104000.0,
                "tf_states": {"1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "neutral"},
                "cross_type": "⚡ BTC 15M Trend + 3M EMA Cross (Full Trail @ 1.5R)",
                "candle_time": "2026-12-10T01:00:00+00:00", "aligned_count": 0,
                "is_btc_3m_scalp": True,
            }]
            mock_send = AsyncMock()
            with patch("telegram_bot.send_text_to_chat", mock_send), \
                 patch("filter_bot.dispatch_filtered_alert", AsyncMock()), \
                 patch("config.PAPER_TRADING_ENABLED", False):
                await tb.flush_alerts()
            sent_chats = [call.args[0] for call in mock_send.call_args_list]
            self.assertIn("-1004463573705", sent_chats)
            self.assertIn("-1004332146822", sent_chats)
        finally:
            tb.BATCH_CROSSOVERS[:] = old_cross

    async def test_universal_1r_plus_breathing_trail_locks_min_1r_across_regimes(self):
        """Verifies all standard trades arm +1.02R (min 1:1) at +1.25R and adapt breathing gap by 1H ADX regime."""
        ex = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex.send_alert = AsyncMock()
        ex.modify_stop_loss = AsyncMock(return_value=True)
        ex.close_position_market = AsyncMock(return_value=True)
        ex.place_tp_limits = AsyncMock(return_value=True)

        mem_st = {
            "SOL/USDT|1H_EMA_CROSS_BUY|t_uni": {
                "shark_order_placed": True,
                "outcome": "PENDING",
                "direction": "BUY",
                "initial_sl": 98.5,
                "cur_sl": 98.5,
                "tp1": 107.5,
                "tp2": 107.5,
                "tp3": 107.5,
                "target_r": 5.0,
                "full_trail_mode": True,
                "trail_trigger_r": 1.25,
                "trail_lock_r": 1.02,
                "trail_gap_r": 0.0,
                "entry_adx": 28.0,
                "limit_filled": True,
            }
        }
        # Mark = 101.90 (+1.267R on entry=100, risk=1.5) -> locks +1.02R = 101.53
        pos_open = [{"positionId": "pos_u1", "symbol": "SOLUSDT", "positionType": "LONG", "entryPrice": "100.0", "quantity": "2.0", "markPrice": "101.90"}]
        ords_open = [
            {"symbol": "SOLUSDT", "type": "STOP_MARKET", "placeType": "POSITION", "stopLossPrice": "100.12"},
            {"symbol": "SOLUSDT", "type": "LIMIT", "placeType": "POSITION", "reduceOnly": True, "price": "107.5", "side": "SELL", "quantity": "2.0"},
        ]
        ex.get_open_positions = AsyncMock(return_value=pos_open)
        ex.get_open_orders = AsyncMock(return_value=ords_open)

        with patch("state._load", side_effect=lambda: mem_st), \
             patch("state._save", side_effect=lambda d: mem_st.update(d)), \
             patch("web_dashboard.fetch_live_market_price", AsyncMock(return_value=101.90)), \
             patch("market_cache.get_symbol_1h_adx_snapshot", return_value=(28.5, 28.0)):
            await ex.sync_and_manage_live_orders(session=MagicMock())
            ex.modify_stop_loss.assert_awaited()
            self.assertAlmostEqual(ex.modify_stop_loss.call_args[0][3], 101.53, delta=0.02)
            self.assertTrue(mem_st["SOL/USDT|1H_EMA_CROSS_BUY|t_uni"]["full_trail_armed"])

        # Regime shifts choppy (ADX=23.5 < 25) and mark reaches +2.20R (103.30) -> trails at 2.20 - 0.35 = +1.85R (102.775)
        ex.modify_stop_loss.reset_mock()
        ex._tp_sl_heal_lock.pop("SOLUSDT_full_trail", None)
        ords_open[0]["stopLossPrice"] = "101.53"
        pos_open[0]["markPrice"] = "103.30"
        with patch("state._load", side_effect=lambda: mem_st), \
             patch("state._save", side_effect=lambda d: mem_st.update(d)), \
             patch("web_dashboard.fetch_live_market_price", AsyncMock(return_value=103.30)), \
             patch("market_cache.get_symbol_1h_adx_snapshot", return_value=(23.5, 24.5)):
            await ex.sync_and_manage_live_orders(session=MagicMock())
            ex.modify_stop_loss.assert_awaited()
            self.assertAlmostEqual(ex.modify_stop_loss.call_args[0][3], 102.775, delta=0.02)

    async def test_1r_trail_arming_guard_missing_state_tp_preservation_and_3011_fallback(self):
        """Verifies failed SL updates never arm full_trail_armed, 5R TP survives missing state, and 3011 fallback SL syncs."""
        from executor import round_price
        import market_cache as mc
        ex = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex.send_alert = AsyncMock()
        ex.close_position_market = AsyncMock(return_value=True)
        ex.place_tp_limits = AsyncMock(return_value=True)

        mem_st = {
            "SOL/USDT|1H_EMA_CROSS_BUY|t_fail": {
                "shark_order_placed": True,
                "outcome": "PENDING",
                "direction": "BUY",
                "initial_sl": 98.0,
                "cur_sl": 98.0,
                "tp1": 110.0,
                "tp2": 110.0,
                "tp3": 110.0,
                "target_r": 5.0,
                "full_trail_mode": True,
                "entry_adx": 28.0,
            }
        }
        pos_open = [{"positionId": "pos_f1", "symbol": "SOLUSDT", "positionType": "LONG", "entryPrice": "100.0", "quantity": "2.0", "markPrice": "102.6"}]
        ords_open = [
            {"symbol": "SOLUSDT", "type": "STOP_MARKET", "placeType": "POSITION", "stopLossPrice": "98.0"},
            {"symbol": "SOLUSDT", "type": "LIMIT", "placeType": "POSITION", "reduceOnly": True, "price": "110.0", "side": "SELL", "quantity": "2.0"},
        ]
        ex.get_open_positions = AsyncMock(return_value=pos_open)
        ex.get_open_orders = AsyncMock(return_value=ords_open)
        ex.modify_stop_loss = AsyncMock(return_value=False)

        with patch("state._load", side_effect=lambda: mem_st), \
             patch("state._save", side_effect=lambda d: mem_st.update(d)), \
             patch("web_dashboard.fetch_live_market_price", AsyncMock(return_value=102.6)), \
             patch("market_cache.get_symbol_1h_adx_snapshot", return_value=(28.5, 28.0)):
            await ex.sync_and_manage_live_orders(session=MagicMock())
            self.assertFalse(bool(mem_st["SOL/USDT|1H_EMA_CROSS_BUY|t_fail"].get("full_trail_armed")))

        # 3011 fallback updates cur_sl with actual placed fallback_sl
        ex2 = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex2.send_alert = AsyncMock()
        ex2.get_open_positions = AsyncMock(return_value=pos_open)
        ex2.get_open_orders = AsyncMock(return_value=ords_open)
        ex2.get_open_position = AsyncMock(return_value=pos_open[0])
        ex2.shark_delete = AsyncMock(return_value=(200, {}))
        c3011 = {"n": 0}

        async def _post_3011(s, sym, payload, raw_sl=0.0, raw_qty=0.0, **kw):
            c3011["n"] += 1
            if c3011["n"] == 1:
                return 400, {"error": "3011", "message": "activated instantly"}, False, {}
            return 200, {"orderId": "sl_fb"}, True, {"orderId": "sl_fb"}

        ex2._post_order_with_precision_heal = _post_3011
        with patch("state._load", side_effect=lambda: mem_st), \
             patch("state._save", side_effect=lambda d: mem_st.update(d)), \
             patch("web_dashboard.fetch_live_market_price", AsyncMock(return_value=102.6)), \
             patch("market_cache.get_symbol_1h_adx_snapshot", return_value=(28.5, 28.0)):
            await ex2.sync_and_manage_live_orders(session=MagicMock())
            expected_fb = round_price("SOLUSDT", round_price("SOLUSDT", 102.04) * 0.997)
            self.assertAlmostEqual(float(mem_st["SOL/USDT|1H_EMA_CROSS_BUY|t_fail"]["cur_sl"]), float(expected_fb), delta=0.05)

        # Missing state row preserves live 5.0R TP and keeps 1:1+ trail active
        ex3 = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex3.send_alert = AsyncMock()
        ex3.place_tp_limits = AsyncMock()
        ex3.modify_stop_loss = AsyncMock(return_value=True)
        ex3.get_open_positions = AsyncMock(return_value=[{"positionId": "pos_m1", "symbol": "LINKUSDT", "positionType": "LONG", "entryPrice": "100.0", "quantity": "2.0", "markPrice": "102.7"}])
        ex3.get_open_orders = AsyncMock(return_value=[
            {"symbol": "LINKUSDT", "type": "STOP_MARKET", "placeType": "POSITION", "stopLossPrice": "98.0"},
            {"symbol": "LINKUSDT", "type": "LIMIT", "placeType": "POSITION", "reduceOnly": True, "price": "110.0", "side": "SELL", "quantity": "2.0"},
        ])
        with patch("state._load", return_value={}), \
             patch("state._save"), \
             patch.object(mc, "MARKET_CACHE", {}), \
             patch("web_dashboard.fetch_live_market_price", AsyncMock(return_value=102.7)):
            await ex3.sync_and_manage_live_orders(session=MagicMock())
            ex3.place_tp_limits.assert_not_awaited()
            ex3.modify_stop_loss.assert_awaited_once()
            self.assertGreaterEqual(float(ex3.modify_stop_loss.call_args.args[3]), 102.04)

    async def test_alert_rr_format_parity_reachable_tp_and_sl_conviction_fixes(self):
        """Regression tests for BTC R:R format parity, reachable LP/regime TP caps, forming wick SL buffer, and dead-vol/MACD gate."""
        import telegram_bot as tb
        import indicators as ind
        import market_cache as mc

        # 1. queue_alert & _build_single_coin_block never print 1.2R against a 43k/5R or 2.5R target price
        old_cross = list(tb.BATCH_CROSSOVERS)
        old_recent = dict(tb._RECENT_ALERT_TIMESTAMPS)
        tb.BATCH_CROSSOVERS.clear()
        tb._RECENT_ALERT_TIMESTAMPS.clear()
        try:
            states_bear = {"1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "neutral"}
            with patch("config.is_weekend_analysis_blocked", return_value=False), \
                 patch("fetcher.fetch_futures_microstructure_async", new_callable=AsyncMock, return_value={"session_info": "London"}), \
                 patch("fetcher.get_market_session_info", return_value="London"):
                ok_btc = await tb.queue_alert(
                    "BTC/USDT", "1H", "SELL", 46784.8, 47533.4, 44913.3,
                    states_bear, "9/26 EMA Cross", rsi=48.0, adx=28.0,
                    rr=2.5, tp1=44913.3, tp2=44913.3, rr1=1.25, rr2=2.5,
                    full_trail_mode=True, trail_trigger_r=1.25, trail_lock_r=1.02,
                    volume=1800.0, volume_sma=1000.0, macd_line=-12.0, macd_signal_val=-5.0, body_ratio=0.72,
                )
            self.assertTrue(ok_btc)
            saved_alert = tb.BATCH_CROSSOVERS[-1]
            self.assertEqual(saved_alert["rr2"], 2.5)
            self.assertTrue(saved_alert["full_trail_mode"])
            rendered = tb._build_single_coin_block(saved_alert)
            self.assertIn("2.5R", rendered)
            self.assertIn("1:2.5 R:R", rendered)
            self.assertIn("Locks +1.02R (Min 1:1) @ +1.25R", rendered)
            self.assertNotIn("1:1.2 R:R", rendered)

            # Even if caller passes a 5.0R level with stale rr1=1.25, block derives real 5.0R from entry/sl/tp
            stale_block = tb._build_single_coin_block({
                "symbol": "BTC/USDT", "tf_label": "1H", "signal": "SELL",
                "entry": 46784.8, "sl": 47533.4, "tp": 43041.8, "tp1": 43041.8,
                "rr": 1.25, "rr1": 1.25, "rr2": 1.25, "tf_states": states_bear,
                "cross_type": "9/26 EMA Cross",
            })
            self.assertIn("1:5.0 R:R", stale_block)
            self.assertNotIn("1:1.2 R:R", stale_block)
        finally:
            tb.BATCH_CROSSOVERS[:] = old_cross
            tb._RECENT_ALERT_TIMESTAMPS.clear()
            tb._RECENT_ALERT_TIMESTAMPS.update(old_recent)

        # 2. Reachable regime TP caps + forming-wick SL inclusion
        ft_trend = ind.build_full_trail_runner_fields(100.0, 98.0, "BUY", "SOL/USDT", setup_kind="standard", is_choppy=False)
        ft_chop = ind.build_full_trail_runner_fields(100.0, 98.0, "BUY", "SOL/USDT", setup_kind="standard", is_choppy=True)
        ft_brk = ind.build_full_trail_runner_fields(100.0, 98.0, "BUY", "SOL/USDT", setup_kind="breakout", is_choppy=False)
        self.assertEqual(ft_trend["target_r"], 1.8)
        self.assertAlmostEqual(ft_trend["tp1"], 103.6, places=2)
        self.assertEqual(ft_chop["target_r"], 1.6)
        self.assertAlmostEqual(ft_chop["tp1"], 103.2, places=2)
        self.assertEqual(ft_brk["target_r"], 2.5)
        self.assertAlmostEqual(ft_brk["tp1"], 105.0, places=2)

        idx_sl = pd.date_range("2026-12-01 00:00", periods=30, freq="1h", tz="UTC")
        df_sl = pd.DataFrame({
            "open": [100.0] * 30, "high": [100.4] * 30, "low": [99.6] * 30, "close": [100.0] * 30,
            "volume": [1000.0] * 30, "ema_26": [100.0] * 30,
        }, index=idx_sl)
        sl_wick = ind.compute_atr_liquidity_sl(
            df_sl, "SELL", 100.0, 100.2, symbol="SOL/USDT", extra_levels=[101.45]
        )
        self.assertGreater(sl_wick, 101.45)

        # Fix 1: Entry-TF-only SL pool isolation (5M setup ignores distant 1H pool)
        idx_5m = pd.date_range("2026-12-01 00:00", periods=30, freq="5min", tz="UTC")
        df_5m_loc = pd.DataFrame({
            "open": [100.0] * 30, "high": [100.2] * 30, "low": [99.8] * 30, "close": [100.0] * 30,
            "volume": [1000.0] * 30, "ema_26": [100.0] * 30, "atr": [0.35] * 30,
        }, index=idx_5m)
        df_1h_far = pd.DataFrame({
            "open": [100.0] * 60, "high": [100.2] * 60, "low": [99.8] * 60, "close": [100.0] * 60,
            "volume": [1000.0] * 60, "ema_26": [100.0] * 60, "atr": [0.5] * 60,
        }, index=pd.date_range("2026-11-29 00:00", periods=60, freq="1h", tz="UTC"))
        df_1h_far.iloc[-4, df_1h_far.columns.get_loc("high")] = 101.35
        sl_5m_iso, _, _, _ = ind.find_liquidity_pool_targets(
            df_5m_loc, "SELL", 100.0, 100.1, symbol="SOL/USDT", tf_data={"5M": df_5m_loc, "1H": df_1h_far}, tf_label="5M"
        )
        self.assertLess(sl_5m_iso, 101.30)

        # Fix 2: 4H Liquidity Pool TP Front-Run inside [1.35R, 1.8R] + live sync preserves >=1.35R TP
        df_4h_lp = pd.DataFrame({
            "open": [100.0] * 45, "high": [100.5] * 45, "low": [99.5] * 45, "close": [100.0] * 45,
            "volume": [1000.0] * 45, "ema_26": [100.0] * 45, "atr": [1.0] * 45,
        }, index=pd.date_range("2026-11-20 00:00", periods=45, freq="4h", tz="UTC"))
        df_4h_lp.iloc[-10, df_4h_lp.columns.get_loc("high")] = 103.30
        ft_4h_tp = ind.build_full_trail_runner_fields(
            100.0, 98.0, "BUY", "SOL/USDT", setup_kind="standard", is_choppy=False, tf_data={"4H": df_4h_lp}
        )
        self.assertGreaterEqual(ft_4h_tp["target_r"], 1.35)
        self.assertLess(ft_4h_tp["target_r"], 1.8)
        self.assertLess(ft_4h_tp["tp1"], 103.30)

        # 3. Dead-volume + opposed-MACD conviction gate & retest min score 68 block XLM-style traps
        check_elig = _extract_eligibility_fn()
        xlm_trap = {
            "symbol": "XLM/USDT", "signal": "SELL", "aligned_count": 3, "rsi": 48.0,
            "adx": 36.0, "volume": 650.0, "volume_sma": 1000.0, "macd_line": 0.005,
            "macd_signal_val": 0.001, "body_ratio": 0.72, "tf_label": "1D",
            "cross_type": "EMA 26 Resistance Retest", "is_retest": True,
        }
        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("config.is_allowed_trading_asset", return_value=True), \
             patch("fetcher.fetch_futures_microstructure_async", new_callable=AsyncMock, return_value={"funding_pct": 0.0}), \
             patch("signal_analyser.analyse_signal", return_value={"score": 75, "verdict": "MODERATE", "components": {}}):
            ok_xlm, reason_xlm = await check_elig(dict(xlm_trap))
            self.assertFalse(ok_xlm)
            self.assertIn("Weak conviction", reason_xlm)

            # Same retest with aligned MACD (<68 score vs >=68 score) enforces bumped 68 floor
            with patch("signal_analyser.analyse_signal", return_value={"score": 65, "verdict": "MODERATE", "components": {}}):
                ok_65, _ = await check_elig(dict(xlm_trap, macd_line=-0.005, macd_signal_val=-0.001))
                self.assertFalse(ok_65)

        # Commodities exempt from spot volume gate
        self.assertTrue(mc.validate_standard_conviction(xlm_trap, quality_score=75, is_commodity=True)[0])

        # 4. _resolve_target_r & sync_and_manage_live_orders 1.8R/2.5R protection + 1.45R TP preservation
        from executor import _resolve_target_r, classify_closed_position_risk
        self.assertEqual(_resolve_target_r({"full_trail_mode": True}), 1.8)
        self.assertEqual(_resolve_target_r({"unique_key": "3M_BTC_SCALP_BUY_t"}), 2.5)

        ex_25 = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex_25.send_alert = AsyncMock()
        ex_25.place_tp_limits = AsyncMock()
        ex_25.modify_stop_loss = AsyncMock(return_value=True)
        ex_25.get_open_positions = AsyncMock(return_value=[{"positionId": "pos_25", "symbol": "SOLUSDT", "positionType": "LONG", "entryPrice": "100.0", "quantity": "2.0", "markPrice": "102.7"}])
        ex_25.get_open_orders = AsyncMock(return_value=[
            {"symbol": "SOLUSDT", "type": "STOP_MARKET", "placeType": "POSITION", "stopLossPrice": "98.0"},
            {"symbol": "SOLUSDT", "type": "LIMIT", "placeType": "POSITION", "reduceOnly": True, "price": "102.9", "side": "SELL", "quantity": "2.0"},
        ])
        with patch("state._load", return_value={}), \
             patch("state._save"), \
             patch.object(mc, "MARKET_CACHE", {}), \
             patch("web_dashboard.fetch_live_market_price", AsyncMock(return_value=102.7)):
            await ex_25.sync_and_manage_live_orders(session=MagicMock())
            ex_25.modify_stop_loss.assert_awaited_once()
            self.assertGreaterEqual(float(ex_25.modify_stop_loss.call_args.args[3]), 102.04)
            ex_25.place_tp_limits.assert_not_called()

        # 5. Fix 3: Step 2 Mid-Profit Lock (+1.05R -> +0.55R, CB-neutral TRAIL_LOCK)
        sl_mid = ind.compute_mid_profit_lock_sl("BUY", 100.0, 2.0, 102.12, 100.12)
        self.assertIsNotNone(sl_mid)
        self.assertAlmostEqual(sl_mid, 101.10, places=2)
        mem_mid = {
            "SOL/USDT|1H_EMA_CROSS_BUY|t_mid": {
                "shark_order_placed": True, "outcome": "PENDING", "direction": "BUY",
                "initial_sl": 98.0, "cur_sl": 100.12, "tp1": 103.6, "tp2": 103.6,
                "target_r": 1.8, "full_trail_mode": True, "trail_trigger_r": 1.25, "trail_lock_r": 1.02,
                "be_hit": True, "limit_filled": True,
            }
        }
        ex_mid = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex_mid.send_alert = AsyncMock()
        ex_mid.place_tp_limits = AsyncMock()
        ex_mid.modify_stop_loss = AsyncMock(return_value=True)
        ex_mid.get_open_positions = AsyncMock(return_value=[{"positionId": "pos_mid", "symbol": "SOLUSDT", "positionType": "LONG", "entryPrice": "100.0", "quantity": "2.0", "markPrice": "102.12"}])
        ex_mid.get_open_orders = AsyncMock(return_value=[
            {"symbol": "SOLUSDT", "type": "STOP_MARKET", "placeType": "POSITION", "stopLossPrice": "100.12"},
            {"symbol": "SOLUSDT", "type": "LIMIT", "placeType": "POSITION", "reduceOnly": True, "price": "103.6", "side": "SELL", "quantity": "2.0"},
        ])
        with patch("state._load", side_effect=lambda: mem_mid), \
             patch("state._save", side_effect=lambda d: mem_mid.update(d)), \
             patch("market_cache.get_btc_sweep_reversal_context", return_value={"sweep_up": False, "sweep_down": False}), \
             patch("web_dashboard.fetch_live_market_price", AsyncMock(return_value=102.12)):
            await ex_mid.sync_and_manage_live_orders(session=MagicMock())
            ex_mid.modify_stop_loss.assert_awaited_once()
            self.assertAlmostEqual(float(ex_mid.modify_stop_loss.call_args.args[3]), 101.10, delta=0.02)
            self.assertTrue(mem_mid["SOL/USDT|1H_EMA_CROSS_BUY|t_mid"]["continuation_trailed"])
            self.assertFalse(mem_mid["SOL/USDT|1H_EMA_CROSS_BUY|t_mid"]["chop_be_locked"])
        cls_mid = classify_closed_position_risk(
            110.0, entry_price=100.0, qty=1.0, initial_sl=98.0, is_continuation_trailed=True, is_chop_cash_locked=False
        )
        self.assertEqual(cls_mid["bucket"], "TRAIL_LOCK")
        self.assertTrue(cls_mid["cb_neutral"])

        # 6. Fix 4: BTC 15M Liquidity-Sweep Reversal Profit Shield (+0.35R on opposing crypto, exempt XAU)
        df_sw_15m = pd.DataFrame({
            "open": [90200.0] * 30, "high": [90450.0] * 30, "low": [90050.0] * 30,
            "close": [90250.0] * 30, "volume": [1000.0] * 30, "ema_9": [90200.0] * 30, "ema_26": [90220.0] * 30,
        }, index=pd.date_range("2026-12-01 00:00", periods=30, freq="15min", tz="UTC"))
        df_sw_15m.iloc[-2, df_sw_15m.columns.get_loc("open")] = 90080.0
        df_sw_15m.iloc[-2, df_sw_15m.columns.get_loc("low")] = 89700.0
        df_sw_15m.iloc[-2, df_sw_15m.columns.get_loc("high")] = 90200.0
        df_sw_15m.iloc[-2, df_sw_15m.columns.get_loc("close")] = 90160.0
        old_pulse = dict(mc._BTC_PULSE)
        try:
            mc.update_btc_pulse({"15M": df_sw_15m})
            self.assertTrue(mc.get_btc_sweep_reversal_context()["sweep_up"])
        finally:
            mc._BTC_PULSE.clear()
            mc._BTC_PULSE.update(old_pulse)

        mem_sw = {
            "SOL/USDT|1H_EMA_CROSS_SELL|t_sw": {
                "shark_order_placed": True, "outcome": "PENDING", "direction": "SELL",
                "initial_sl": 102.0, "cur_sl": 102.0, "tp1": 96.4, "tp2": 96.4,
                "target_r": 1.8, "full_trail_mode": True, "trail_trigger_r": 1.25, "trail_lock_r": 1.02,
                "limit_filled": True,
            },
            "XAU/USDT|1H_EMA_CROSS_SELL|t_xau": {
                "shark_order_placed": True, "outcome": "PENDING", "direction": "SELL",
                "initial_sl": 3636.0, "cur_sl": 3636.0, "tp1": 3535.2, "tp2": 3535.2,
                "target_r": 1.8, "full_trail_mode": True, "trail_trigger_r": 1.25, "trail_lock_r": 1.02,
                "limit_filled": True,
            },
        }
        ex_sw = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex_sw.send_alert = AsyncMock()
        ex_sw.place_tp_limits = AsyncMock()
        ex_sw.modify_stop_loss = AsyncMock(return_value=True)
        ex_sw.get_open_positions = AsyncMock(return_value=[
            {"positionId": "pos_sol", "symbol": "SOLUSDT", "positionType": "SHORT", "entryPrice": "100.0", "quantity": "2.0", "markPrice": "98.40"},
            {"positionId": "pos_xau", "symbol": "XAUUSDT", "positionType": "SHORT", "entryPrice": "3600.0", "quantity": "0.1", "markPrice": "3571.2"},
        ])
        ex_sw.get_open_orders = AsyncMock(return_value=[
            {"symbol": "SOLUSDT", "type": "STOP_MARKET", "placeType": "POSITION", "stopLossPrice": "102.0"},
            {"symbol": "SOLUSDT", "type": "LIMIT", "placeType": "POSITION", "reduceOnly": True, "price": "96.4", "side": "BUY", "quantity": "2.0"},
            {"symbol": "XAUUSDT", "type": "STOP_MARKET", "placeType": "POSITION", "stopLossPrice": "3636.0"},
            {"symbol": "XAUUSDT", "type": "LIMIT", "placeType": "POSITION", "reduceOnly": True, "price": "3535.2", "side": "BUY", "quantity": "0.1"},
        ])
        async def _mock_live_p(_s, sym_arg):
            return 98.40 if "SOL" in str(sym_arg) else 3571.2
        with patch("state._load", side_effect=lambda: mem_sw), \
             patch("state._save", side_effect=lambda d: mem_sw.update(d)), \
             patch("market_cache.get_btc_sweep_reversal_context", return_value={"sweep_up": True, "sweep_down": False}), \
             patch("web_dashboard.fetch_live_market_price", side_effect=_mock_live_p):
            await ex_sw.sync_and_manage_live_orders(session=MagicMock())
            self.assertEqual(ex_sw.modify_stop_loss.await_count, 1)
            self.assertEqual(ex_sw.modify_stop_loss.call_args.args[1], "SOLUSDT")
            self.assertAlmostEqual(float(ex_sw.modify_stop_loss.call_args.args[3]), 99.30, delta=0.02)

        # 7. Excluded Fix 5 check: Crypto directional cap remains 5 slots untouched
        ex_slots = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex_slots.get_open_positions = AsyncMock(return_value=[
            {"symbol": f"C{i}USDT", "positionType": "LONG", "entryPrice": "100.0"} for i in range(4)
        ])
        ex_slots.get_open_orders = AsyncMock(return_value=[
            {"symbol": f"C{i}USDT", "type": "STOP_MARKET", "placeType": "POSITION", "stopLossPrice": "98.0"} for i in range(4)
        ])
        res_slots = await ex_slots.get_directional_risk_slots(MagicMock(), "BUY", symbol="SOL/USDT")
        self.assertTrue(res_slots["allowed"])
        self.assertEqual(res_slots["max_at_risk"], 5)

    async def test_single_source_r_defaults_place_tp_limits_and_gold_tf_parity(self):
        import tempfile
        import state as st_mod
        from executor import SharkExchangeExecutor, _resolve_target_r
        import indicators as ind

        # 1. No stale 2.2R fallback on Breakout/Squeeze/Runaway in _resolve_target_r
        self.assertEqual(_resolve_target_r({"unique_key": "1H_SqueezeBreakout_BUY_t"}), ind.FULL_TRAIL_BREAKOUT_TARGET_R)
        self.assertEqual(_resolve_target_r({"unique_key": "15M_RunawayChase_SELL_t"}), ind.FULL_TRAIL_BREAKOUT_TARGET_R)
        self.assertEqual(_resolve_target_r({"unique_key": "3M_BTC_SCALP_BUY_t"}), ind.FULL_TRAIL_BREAKOUT_TARGET_R)
        self.assertEqual(_resolve_target_r({"full_trail_mode": True}), ind.FULL_TRAIL_DEFAULT_TARGET_R)

        # 2. place_tp_limits preserves 1.45R LP Front-Run & 2.5R BTC-3M even with empty state (no 1.5R clobber)
        ex_lp = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex_lp.get_open_orders = AsyncMock(return_value=[])
        ex_lp.get_open_position = AsyncMock(return_value={"positionId": "p_lp", "symbol": "SOLUSDT", "positionType": "LONG", "entryPrice": "100.0", "quantity": "2.0"})
        ex_lp.execute_fill_protection = AsyncMock(return_value=True)
        ex_lp.modify_stop_loss = AsyncMock(return_value=True)
        with patch("state.get_latest_symbol_state", return_value={}):
            await ex_lp.place_tp_limits(MagicMock(), "SOLUSDT", "BUY", 100.0, 102.90, 102.90, initial_sl=98.0)
        self.assertAlmostEqual(float(ex_lp.execute_fill_protection.call_args.kwargs["tp1"]), 102.90, places=2)

        ex_btc = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex_btc.get_open_orders = AsyncMock(return_value=[])
        ex_btc.get_open_position = AsyncMock(return_value={"positionId": "p_btc", "symbol": "BTCUSDT", "positionType": "LONG", "entryPrice": "100000.0", "quantity": "0.01"})
        ex_btc.execute_fill_protection = AsyncMock(return_value=True)
        ex_btc.modify_stop_loss = AsyncMock(return_value=True)
        with patch("state.get_latest_symbol_state", return_value={}):
            await ex_btc.place_tp_limits(MagicMock(), "BTCUSDT", "BUY", 100000.0, 102500.0, 102500.0, initial_sl=99000.0, target_r=2.5)
        self.assertAlmostEqual(float(ex_btc.execute_fill_protection.call_args.kwargs["tp1"]), 102500.0, places=1)

        # 3. Gold 1H (0.85%) vs 5M (0.70%) SL floor parity inside place_tp_limits via state tf_label
        ex_au = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex_au.get_open_orders = AsyncMock(return_value=[])
        ex_au.get_open_position = AsyncMock(return_value={"positionId": "p_au", "symbol": "XAUUSDT", "positionType": "LONG", "entryPrice": "3600.0", "quantity": "0.1"})
        ex_au.execute_fill_protection = AsyncMock(return_value=True)
        ex_au.modify_stop_loss = AsyncMock(return_value=True)
        with patch("state.get_latest_symbol_state", return_value={"direction": "BUY", "tf_label": "1H", "initial_sl": 3590.0}), \
             patch("state.update_latest_shark_state"):
            await ex_au.place_tp_limits(MagicMock(), "XAUUSDT", "BUY", 3600.0, 3654.0, 3654.0, initial_sl=3590.0)
        self.assertLessEqual(float(ex_au.execute_fill_protection.call_args.kwargs["sl"]), 3600.0 * (1.0 - 0.0085) + 0.05)

        ex_au.execute_fill_protection.reset_mock()
        with patch("state.get_latest_symbol_state", return_value={"direction": "BUY", "tf_label": "5M", "initial_sl": 3590.0}), \
             patch("state.update_latest_shark_state"):
            await ex_au.place_tp_limits(MagicMock(), "XAUUSDT", "BUY", 3600.0, 3645.0, 3645.0, initial_sl=3590.0)
        self.assertAlmostEqual(float(ex_au.execute_fill_protection.call_args.kwargs["sl"]), 3600.0 * (1.0 - 0.0070), delta=0.05)

        # 4. state.mark_sent never defaults to stale 5.0 (uses 1.8 default or inferred R)
        with tempfile.TemporaryDirectory() as tmpd:
            mem = {}
            with patch.object(st_mod, "_load", side_effect=lambda: dict(mem)), \
                 patch.object(st_mod, "_save", side_effect=lambda d: (mem.clear(), mem.update(d))):
                st_mod.mark_sent("SOL/USDT", "1H_Test", "BUY", "2026-12-11T00:00:00", entry=100.0, sl=98.0, tp1=102.90)
                st_mod.mark_sent("BTC/USDT", "1H_Def", "BUY", "2026-12-11T01:00:00", entry=100.0, sl=98.0)
                k1 = st_mod._make_key("SOL/USDT", "1H_Test", "BUY", "2026-12-11T00:00:00")
                k2 = st_mod._make_key("BTC/USDT", "1H_Def", "BUY", "2026-12-11T01:00:00")
                self.assertAlmostEqual(mem[k1]["target_r"], 1.45, places=2)
                self.assertAlmostEqual(mem[k2]["target_r"], ind.FULL_TRAIL_DEFAULT_TARGET_R, places=2)

        # 5. MultiAccountExecutor.place_tp_limits forwards target_r and tf_label to child accounts
        from executor import MultiAccountExecutor
        multi = MultiAccountExecutor.__new__(MultiAccountExecutor)
        child_acc = MagicMock()
        child_acc.is_configured.return_value = True
        child_acc.get_open_position = AsyncMock(return_value={"positionId": "p_m", "symbol": "XAUUSDT", "quantity": "0.1"})
        child_acc.place_tp_limits = AsyncMock(return_value=True)
        multi.accounts = [child_acc]
        ok_multi = await multi.place_tp_limits(
            MagicMock(), "XAUUSDT", "BUY", 3600.0, 3654.0, 3654.0,
            initial_sl=3569.4, target_r=1.8, tf_label="1H",
        )
        self.assertTrue(ok_multi)
        self.assertEqual(child_acc.place_tp_limits.call_args.kwargs["target_r"], 1.8)
        self.assertEqual(child_acc.place_tp_limits.call_args.kwargs["tf_label"], "1H")

        # 6. Cold-cache sync uses state is_choppy_entry fallback when live ADX snapshot is None
        ex_ch = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex_ch.get_open_orders = AsyncMock(return_value=[
            {"symbol": "SOLUSDT", "orderId": "sl1", "placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": 98.0, "quantity": 1.0},
            {"symbol": "SOLUSDT", "orderId": "tp1", "placeType": "POSITION", "type": "LIMIT", "side": "SELL", "price": 103.6, "quantity": 1.0},
        ])
        ex_ch.get_open_positions = AsyncMock(return_value=[
            {"positionId": "p_ch", "symbol": "SOLUSDT", "positionType": "LONG", "entryPrice": "100.0", "markPrice": "101.60", "quantity": "1.0"}
        ])
        ex_ch.sweep_expired_entry_orders = AsyncMock(return_value=None)
        ex_ch.modify_stop_loss = AsyncMock(return_value=True)
        ex_ch.send_alert = AsyncMock()
        st_ch = {
            "entry": 100.0, "initial_sl": 98.0, "cur_sl": 98.0, "tp1": 103.6,
            "direction": "BUY", "target_r": 1.8, "full_trail_mode": True,
            "trail_trigger_r": 1.25, "trail_lock_r": 1.02, "is_choppy_entry": True,
        }
        with patch("state.get_latest_symbol_state", return_value=st_ch), \
             patch("state.update_latest_shark_state"), \
             patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=101.60)), \
             patch("market_cache.get_symbol_1h_adx_snapshot", return_value=(None, None)), \
             patch("market_cache.get_btc_sweep_reversal_context", return_value={}), \
             patch("market_cache.is_commodity_symbol", return_value=False), \
             patch("market_cache.is_stock_symbol", return_value=False):
            await ex_ch.sync_and_manage_live_orders(MagicMock())
        # +0.80R arms CHOP CASH-LOCK (0.75R -> 100.22) ONLY when cold ADX cache falls back to is_choppy_entry=True
        self.assertTrue(ex_ch.modify_stop_loss.called)
        self.assertGreaterEqual(float(ex_ch.modify_stop_loss.call_args.args[3]), 100.20)

    async def test_pre_tp_dead_trade_stagnation_shield(self):
        from datetime import datetime, timedelta, timezone
        from executor import SharkExchangeExecutor
        from indicators import compute_pre_tp_stagnation_sl

        # 1. Fresh 1H trade (< 12 bars = 720m) or strong rising ADX or peak >= +0.35R -> None
        self.assertIsNone(compute_pre_tp_stagnation_sl("BUY", 100.0, 2.0, 100.0, 98.0, age_minutes=300, peak_r=0.1, tf_label="1H", adx1=20.0))
        self.assertIsNone(compute_pre_tp_stagnation_sl("BUY", 100.0, 2.0, 100.0, 98.0, age_minutes=780, peak_r=0.1, tf_label="1H", adx1=29.0, adx1_prev=28.0, entry_adx=27.0))
        self.assertIsNone(compute_pre_tp_stagnation_sl("BUY", 100.0, 2.0, 100.0, 98.0, age_minutes=780, peak_r=0.40, tf_label="1H", adx1=21.0))

        # 2. Stagnant 1H BUY (13h, peak +0.15R < +0.35R, ADX 21 < 25) -> tightens SL to -0.35R (99.30)
        sl_buy = compute_pre_tp_stagnation_sl("BUY", 100.0, 2.0, 100.0, 98.0, age_minutes=780, peak_r=0.15, tf_label="1H", adx1=21.0)
        self.assertAlmostEqual(sl_buy, 99.30, places=2)

        # 3. Stagnant 15M SELL (4h = 16 bars, mark=+0.20R) -> tightens SL to +0.05R (99.90)
        sl_sell = compute_pre_tp_stagnation_sl("SELL", 100.0, 2.0, 99.60, 102.0, age_minutes=240, peak_r=0.20, tf_label="15M", adx1=27.0, adx1_prev=28.0)
        self.assertAlmostEqual(sl_sell, 99.90, places=2)

        # 4. Live sync_and_manage_live_orders applies stagnation shield cleanly once
        opened_13h = (datetime.now(timezone.utc) - timedelta(hours=13)).isoformat()
        ex = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex.get_open_orders = AsyncMock(return_value=[
            {"symbol": "SOLUSDT", "orderId": "sl1", "placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": 98.0, "quantity": 1.0},
            {"symbol": "SOLUSDT", "orderId": "tp1", "placeType": "POSITION", "type": "LIMIT", "side": "SELL", "price": 103.6, "quantity": 1.0},
        ])
        ex.get_open_positions = AsyncMock(return_value=[
            {"positionId": "p_st", "symbol": "SOLUSDT", "positionType": "LONG", "entryPrice": "100.0", "markPrice": "100.0", "quantity": "1.0", "createdAt": opened_13h}
        ])
        ex.sweep_expired_entry_orders = AsyncMock(return_value=None)
        ex.modify_stop_loss = AsyncMock(return_value=True)
        ex.send_alert = AsyncMock()
        st_dead = {"entry": 100.0, "initial_sl": 98.0, "cur_sl": 98.0, "tp1": 103.6, "direction": "BUY", "target_r": 1.8, "tf_label": "1H"}
        with patch("state.get_latest_symbol_state", return_value=st_dead), \
             patch("state.update_latest_shark_state"), \
             patch("market_cache.get_symbol_1h_adx_snapshot", return_value=(22.0, 24.0)), \
             patch("market_cache.get_btc_sweep_reversal_context", return_value={}), \
             patch("market_cache.is_commodity_symbol", return_value=False), \
             patch("market_cache.is_stock_symbol", return_value=False):
            await ex.sync_and_manage_live_orders(MagicMock())
        self.assertTrue(ex.modify_stop_loss.called)
        self.assertAlmostEqual(float(ex.modify_stop_loss.call_args.args[3]), 99.30, places=2)
        self.assertIn("SOLUSDT_stagnation_done", ex._tp_sl_heal_lock)

    async def test_failed_breakout_early_cut_and_pre_be_btc_sweep_tightener(self):
        from datetime import datetime, timedelta, timezone
        import market_cache as mc
        from executor import SharkExchangeExecutor
        from indicators import compute_failed_breakout_early_cut_sl

        # 1. Failed-Breakout Early Cut helper guards (<2 bars -> None; 2-bar wrong-side EMA26 reclaim -> -0.45R)
        self.assertIsNone(compute_failed_breakout_early_cut_sl("BUY", 100.0, 2.0, 99.4, 98.0, age_minutes=60, tf_label="1H", two_bar_below_ema26=True))
        sl_fb = compute_failed_breakout_early_cut_sl("BUY", 100.0, 2.0, 99.4, 98.0, age_minutes=130, tf_label="1H", two_bar_below_ema26=True)
        self.assertAlmostEqual(sl_fb, 99.10, places=2)
        sl_fb_sell = compute_failed_breakout_early_cut_sl("SELL", 100.0, 2.0, 100.6, 102.0, age_minutes=35, tf_label="15M", two_bar_above_ema26=True)
        self.assertAlmostEqual(sl_fb_sell, 100.90, places=2)

        # 2. Live sync: 2-bar EMA26 reclaim tightens losing SOL BUY to -0.45R (99.10)
        opened_3h = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        ex = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex.get_open_orders = AsyncMock(return_value=[
            {"symbol": "SOLUSDT", "orderId": "sl1", "placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": 98.0, "quantity": 1.0},
            {"symbol": "SOLUSDT", "orderId": "tp1", "placeType": "POSITION", "type": "LIMIT", "side": "SELL", "price": 103.6, "quantity": 1.0},
        ])
        ex.get_open_positions = AsyncMock(return_value=[
            {"positionId": "p_fb", "symbol": "SOLUSDT", "positionType": "LONG", "entryPrice": "100.0", "markPrice": "99.4", "quantity": "1.0", "createdAt": opened_3h}
        ])
        ex.sweep_expired_entry_orders = AsyncMock(return_value=None)
        ex.modify_stop_loss = AsyncMock(return_value=True)
        ex.send_alert = AsyncMock()
        orig_mc = dict(mc.MARKET_CACHE)
        try:
            mc.MARKET_CACHE["SOL/USDT"] = {"timeframes": {"1H": {"adx": 28.0, "adx_prev": 28.0, "two_bar_below_ema26": True, "two_bar_above_ema26": False}}}
            st_fb = {"entry": 100.0, "initial_sl": 98.0, "cur_sl": 98.0, "tp1": 103.6, "direction": "BUY", "target_r": 1.8, "tf_label": "1H"}
            with patch("state.get_latest_symbol_state", return_value=st_fb), \
                 patch("state.update_latest_shark_state"), \
                 patch("market_cache.get_btc_sweep_reversal_context", return_value={}), \
                 patch("market_cache.is_commodity_symbol", return_value=False), \
                 patch("market_cache.is_stock_symbol", return_value=False):
                await ex.sync_and_manage_live_orders(MagicMock())
            self.assertTrue(ex.modify_stop_loss.called)
            self.assertAlmostEqual(float(ex.modify_stop_loss.call_args.args[3]), 99.10, places=2)
            self.assertIn("SOLUSDT_failed_reclaim_done", ex._tp_sl_heal_lock)

            # 3. Normal trades keep breathing room without BTC sweep; during BTC 15M sweep/breakout,
            #    < +0.40R stays open, >= +0.40R (+0.30%+ green) locks +0.12% CTC BE, +0.75R locks +0.35R, +0.90R locks +0.55R
            df_brk_15m = pd.DataFrame({
                "open": [44700.0] * 16, "high": [44845.0] * 16, "low": [44480.0] * 16,
                "close": [44650.0] * 16, "volume": [1000.0] * 16, "ema_9": [44700.0] * 16, "ema_26": [44750.0] * 16,
            }, index=pd.date_range("2026-12-18 02:30", periods=16, freq="15min", tz="UTC"))
            df_brk_15m.iloc[-2, df_brk_15m.columns.get_loc("open")] = 44519.96
            df_brk_15m.iloc[-2, df_brk_15m.columns.get_loc("low")] = 44517.17
            df_brk_15m.iloc[-2, df_brk_15m.columns.get_loc("high")] = 44896.14
            df_brk_15m.iloc[-2, df_brk_15m.columns.get_loc("close")] = 44816.09
            old_pulse_sw = dict(mc._BTC_PULSE)
            try:
                mc.update_btc_pulse({"15M": df_brk_15m})
                self.assertTrue(mc.get_btc_sweep_reversal_context()["sweep_up"])
            finally:
                mc._BTC_PULSE.clear()
                mc._BTC_PULSE.update(old_pulse_sw)

            for mark_px, ctx in (
                (100.90, {"sweep_down": False, "sweep_up": False}),
                (101.20, {"sweep_down": False, "sweep_up": False}),
                (100.50, {"sweep_down": True, "sweep_up": False}),
            ):
                ex_hold = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
                ex_hold.get_open_orders = AsyncMock(return_value=[
                    {"symbol": "ETHUSDT", "orderId": "sl1", "placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": 98.0, "quantity": 1.0},
                    {"symbol": "ETHUSDT", "orderId": "tp1", "placeType": "POSITION", "type": "LIMIT", "side": "SELL", "price": 103.6, "quantity": 1.0},
                ])
                ex_hold.get_open_positions = AsyncMock(return_value=[
                    {"positionId": "p_sw", "symbol": "ETHUSDT", "positionType": "LONG", "entryPrice": "100.0", "markPrice": str(mark_px), "quantity": "1.0"}
                ])
                ex_hold.sweep_expired_entry_orders = AsyncMock(return_value=None)
                ex_hold.modify_stop_loss = AsyncMock(return_value=True)
                ex_hold.send_alert = AsyncMock()
                st_hold = {"entry": 100.0, "initial_sl": 98.0, "cur_sl": 98.0, "tp1": 103.6, "direction": "BUY", "target_r": 1.8, "full_trail_mode": True}
                with patch("state.get_latest_symbol_state", return_value=st_hold), \
                     patch("state.update_latest_shark_state"), \
                     patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=mark_px)), \
                     patch("market_cache.get_btc_sweep_reversal_context", return_value=ctx), \
                     patch("market_cache.is_commodity_symbol", return_value=False), \
                     patch("market_cache.is_stock_symbol", return_value=False):
                    await ex_hold.sync_and_manage_live_orders(MagicMock())
                self.assertFalse(ex_hold.modify_stop_loss.called)

            for mark_px, exp_sl in ((100.90, 100.12), (101.56, 100.70), (101.90, 101.10)):
                ex_sw = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
                ex_sw.get_open_orders = AsyncMock(return_value=[
                    {"symbol": "ETHUSDT", "orderId": "sl1", "placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": 98.0, "quantity": 1.0},
                    {"symbol": "ETHUSDT", "orderId": "tp1", "placeType": "POSITION", "type": "LIMIT", "side": "SELL", "price": 103.6, "quantity": 1.0},
                ])
                ex_sw.get_open_positions = AsyncMock(return_value=[
                    {"positionId": "p_sw", "symbol": "ETHUSDT", "positionType": "LONG", "entryPrice": "100.0", "markPrice": str(mark_px), "quantity": "1.0"}
                ])
                ex_sw.sweep_expired_entry_orders = AsyncMock(return_value=None)
                ex_sw.modify_stop_loss = AsyncMock(return_value=True)
                ex_sw.send_alert = AsyncMock()
                st_sw = {"entry": 100.0, "initial_sl": 98.0, "cur_sl": 98.0, "tp1": 103.6, "direction": "BUY", "target_r": 1.8, "full_trail_mode": True}
                with patch("state.get_latest_symbol_state", return_value=st_sw), \
                     patch("state.update_latest_shark_state"), \
                     patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=mark_px)), \
                     patch("market_cache.get_btc_sweep_reversal_context", return_value={"sweep_down": True, "sweep_up": False}), \
                     patch("market_cache.is_commodity_symbol", return_value=False), \
                     patch("market_cache.is_stock_symbol", return_value=False):
                    await ex_sw.sync_and_manage_live_orders(MagicMock())
                self.assertTrue(ex_sw.modify_stop_loss.called)
                self.assertAlmostEqual(float(ex_sw.modify_stop_loss.call_args.args[3]), exp_sl, places=2)

            # DOGEUSDT SHORT peak +0.53R during BTC sweep_up locks +0.12% CTC BE even if mark dipped to 0.04560 (+0.44% green)
            ex_doge = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
            ex_doge.get_open_orders = AsyncMock(return_value=[
                {"symbol": "DOGEUSDT", "orderId": "sl_d", "placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": 0.0465, "quantity": 2871},
                {"symbol": "DOGEUSDT", "orderId": "tp_d", "placeType": "POSITION", "type": "LIMIT", "side": "BUY", "price": 0.0445, "quantity": 2871},
            ])
            ex_doge.get_open_positions = AsyncMock(return_value=[
                {"positionId": "p_doge", "symbol": "DOGEUSDT", "positionType": "SHORT", "entryPrice": "0.0458", "markPrice": "0.0456", "quantity": "2871"}
            ])
            ex_doge.sweep_expired_entry_orders = AsyncMock(return_value=None)
            ex_doge.modify_stop_loss = AsyncMock(return_value=True)
            ex_doge.send_alert = AsyncMock()
            st_doge_sw = {"entry": 0.0458, "initial_sl": 0.0465, "cur_sl": 0.0465, "tp1": 0.0445, "direction": "SELL", "target_r": 1.8, "full_trail_mode": True, "full_trail_peak_r": 0.53}
            mc.MARKET_CACHE["DOGEUSDT"] = {"price_precision": 4, "qty_precision": 0, "min_qty": 1.0, "min_notional": 5.0}
            with patch("state.get_latest_symbol_state", return_value=st_doge_sw), \
                 patch("state.update_latest_shark_state"), \
                 patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=0.0456)), \
                 patch("market_cache.get_btc_sweep_reversal_context", return_value={"sweep_down": False, "sweep_up": True}), \
                 patch("market_cache.is_commodity_symbol", return_value=False), \
                 patch("market_cache.is_stock_symbol", return_value=False):
                await ex_doge.sync_and_manage_live_orders(MagicMock())
            ex_doge.modify_stop_loss.assert_awaited_once()
            self.assertAlmostEqual(float(ex_doge.modify_stop_loss.call_args.args[3]), 0.0457, places=4)

            # 4. Silent exchange auto-cancel detector marks CANCELLED_EXCHANGE and clears slot
            import time
            ex_c = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
            ex_c._pending_entry_orders["HYPEUSDT"] = {"orderId": "ord_hyp", "placed_at": time.time() - 40.0, "price": 64.16, "side": "BUY"}
            ex_c._session_active_symbols["HYPEUSDT"] = time.time() - 40.0
            ex_c.get_open_positions = AsyncMock(return_value=[])
            ex_c.get_open_orders = AsyncMock(return_value=[])
            ex_c.send_alert = AsyncMock()
            with patch("state.get_latest_symbol_state", return_value={"outcome": "PENDING", "limit_filled": False}), \
                 patch("state.update_latest_shark_state") as mock_upd, \
                 patch("state.release_unfilled_cooldowns") as mock_rel:
                await ex_c.sync_and_manage_live_orders(MagicMock())
            self.assertNotIn("HYPEUSDT", ex_c._pending_entry_orders)
            mock_upd.assert_called_with("HYPEUSDT", {"outcome": "CANCELLED_EXCHANGE"})
            mock_rel.assert_called_with("HYPEUSDT")
            self.assertTrue(ex_c.send_alert.called)

            # 5. Pre-Night Purge Buffer (00:15-00:30 IST), RunawayChase LIMIT, Async REJECTED,
            #    _market_placing/_expected_trade_meta race shield, & multi-account direction isolation
            import ast
            from datetime import datetime, timezone
            from config import is_pre_night_purge_window, is_night_maintenance_window

            # 5a. Pre-Night Purge helper window checks (UTC <-> IST +05:30)
            self.assertFalse(is_pre_night_purge_window(datetime(2026, 12, 15, 18, 44, tzinfo=timezone.utc)))  # 00:14 IST
            self.assertTrue(is_pre_night_purge_window(datetime(2026, 12, 15, 18, 46, tzinfo=timezone.utc)))   # 00:16 IST
            self.assertTrue(is_pre_night_purge_window(datetime(2026, 12, 15, 18, 57, tzinfo=timezone.utc)))   # 00:27 IST
            self.assertFalse(is_pre_night_purge_window(datetime(2026, 12, 15, 19, 0, tzinfo=timezone.utc)))   # 00:30 IST
            self.assertTrue(is_night_maintenance_window(datetime(2026, 12, 15, 19, 0, tzinfo=timezone.utc)))

            # 5b. 15M_RunawayChase uses LIMIT (no force_market: True) while 3M_BTC_SCALP keeps force_market: True
            with open("main.py", "r", encoding="utf-8") as mf:
                main_src = mf.read()
            tree_m = ast.parse(main_src)
            rc_has_fm = None
            btc3m_has_fm = None
            for node in ast.walk(tree_m):
                if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "rc_candidate" for t in node.targets) and isinstance(node.value, ast.Dict):
                    keys = [getattr(k, "value", None) for k in node.value.keys]
                    rc_has_fm = ("force_market" in keys)
                elif isinstance(node, ast.Dict):
                    kv = {getattr(k, "value", None): v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant)}
                    if isinstance(kv.get("is_btc_3m_scalp"), ast.Constant) and kv["is_btc_3m_scalp"].value is True and "force_market" in kv:
                        btc3m_has_fm = bool(getattr(kv["force_market"], "value", False))
            self.assertIs(rc_has_fm, False)
            self.assertIs(btc3m_has_fm, True)

            # 5c. Pre-purge window blocks LIMIT (force_market=False) without touching shark_post
            ex_pp = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
            ex_pp.shark_post = AsyncMock()
            with patch("config.is_night_maintenance_window", return_value=False), \
                 patch("config.is_pre_night_purge_window", return_value=True), \
                 patch("config.is_weekend_trading_blocked", return_value=False), \
                 patch("state.is_trading_paused", return_value=(False, 0, "")):
                res_pp = await ex_pp.execute_signal_trade(MagicMock(), "BTC/USDT", "SELL", 45679.0, 46200.0, 44900.0, 44900.0, force_market=False)
            self.assertEqual(res_pp["status"], "skipped")
            self.assertIn("Pre-Night Purge Buffer", res_pp["reason"])
            ex_pp.shark_post.assert_not_awaited()

            # 5d. Async matching-engine REJECTED (HYPEUSDT case) fails fast and clears slot
            ex_rj = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
            ex_rj.get_open_position = AsyncMock(return_value=None)
            ex_rj._last_positions_fetch_ok = True
            ex_rj.has_active_trade_on_exchange = AsyncMock(return_value=False)
            ex_rj.get_available_margin_inr = AsyncMock(return_value=50000.0)
            ex_rj.update_leverage = AsyncMock(return_value=True)
            ex_rj.send_alert = AsyncMock()
            ex_rj.shark_post = AsyncMock(return_value=(200, {"data": {"orderId": "67302279", "clientOrderId": "cid_hype_rj"}}))
            ex_rj.shark_get = AsyncMock(return_value=(200, {"status": "REJECTED", "executedQty": "0"}))
            with patch("config.is_night_maintenance_window", return_value=False), \
                 patch("config.is_pre_night_purge_window", return_value=False), \
                 patch("config.is_weekend_trading_blocked", return_value=False), \
                 patch("state.is_trading_paused", return_value=(False, 0, "")), \
                 patch("executor.round_price", side_effect=lambda s, p: round(float(p), 3)), \
                 patch("executor.round_coin_qty", side_effect=lambda s, q, price=None: round(float(q), 2)), \
                 patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l: sl):
                res_rj = await ex_rj.execute_signal_trade(
                    MagicMock(), "HYPE/USDT", "BUY", 64.16, 63.13, 66.22, 66.22,
                    target_r=2.0, unique_key="15M_Squeeze_BUY_1",
                )
            self.assertEqual(res_rj["status"], "error")
            self.assertIn("REJECTED", res_rj["reason"])
            self.assertNotIn("HYPEUSDT", ex_rj._pending_entry_orders)
            self.assertNotIn("HYPEUSDT", ex_rj._session_active_symbols)
            self.assertTrue(any("REJECTED BY EXCHANGE" in str(c) for c in ex_rj.send_alert.call_args_list))

            # 5e. _expected_trade_meta beats stale disk 5.0R state and _market_placing lock skips premature heal
            ex_race = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
            ex_race._expected_trade_meta["XRPUSDT"] = {
                "entry": 0.7381, "entry_price": 0.7381, "initial_sl": 0.7499, "cur_sl": 0.7499,
                "tp1": 0.7145, "tp2": 0.7145, "tp3": 0.7145, "direction": "SELL", "signal": "SELL",
                "target_r": 2.0, "full_trail_mode": True, "unique_key": "NEW_2R_XRP", "placed_ts": time.time(),
            }
            stale_disk = {"direction": "SELL", "entry": 0.6900, "initial_sl": 0.7000, "tp1": 0.6400, "target_r": 5.0, "unique_key": "OLD_5R_XRP"}
            with patch("state.get_latest_symbol_state", return_value=stale_disk):
                resolved = ex_race._load_direction_matched_state("XRPUSDT", "SELL")
            self.assertIsNotNone(resolved)
            self.assertAlmostEqual(float(resolved["target_r"]), 2.0, places=2)
            self.assertEqual(resolved["unique_key"], "NEW_2R_XRP")

            ex_race._tp_sl_heal_lock["XRPUSDT_market_placing"] = time.time()
            ex_race.get_open_positions = AsyncMock(return_value=[{"positionId": "p_xrp", "symbol": "XRPUSDT", "positionType": "SHORT", "entryPrice": "0.7381", "quantity": "220"}])
            ex_race.get_open_orders = AsyncMock(return_value=[])
            ex_race.sweep_expired_entry_orders = AsyncMock(return_value=None)
            ex_race.place_tp_limits = AsyncMock()
            ex_race.modify_stop_loss = AsyncMock()
            with patch("state.get_latest_symbol_state", return_value=stale_disk):
                await ex_race.sync_and_manage_live_orders(MagicMock())
            ex_race.place_tp_limits.assert_not_awaited()

            # 5f. Account 2 manually flipped BUY must ignore Main's global SELL state (no 3011 SL 0.7499 leak)
            ex_a2 = SharkExchangeExecutor("Anuj Sharma", "key12345678", "sec12345678", "http://127.0.0.1", is_primary_risk_source=False)
            ex_a2.get_open_positions = AsyncMock(return_value=[
                {"positionId": "p_anuj_long", "symbol": "XRPUSDT", "positionType": "LONG", "entryPrice": "0.7365", "markPrice": "0.7390", "quantity": "165"}
            ])
            ex_a2.get_open_orders = AsyncMock(return_value=[
                {"symbol": "XRPUSDT", "orderId": "sl_a2", "placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": 0.7280, "quantity": 165}
            ])
            ex_a2.sweep_expired_entry_orders = AsyncMock(return_value=None)
            ex_a2.place_tp_limits = AsyncMock(return_value=True)
            ex_a2.modify_stop_loss = AsyncMock(return_value=True)
            ex_a2.send_alert = AsyncMock()
            main_sell_state = {"direction": "SELL", "signal": "SELL", "entry": 0.7381, "initial_sl": 0.7499, "cur_sl": 0.7499, "tp1": 0.7145, "target_r": 2.0}
            with patch("state.get_latest_symbol_state", return_value=main_sell_state), \
                 patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=0.7390)), \
                 patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)), \
                 patch("executor.enforce_sl_above_liquidation", side_effect=lambda s, e, sl, d, l, liq: sl):
                await ex_a2.sync_and_manage_live_orders(MagicMock())
            ex_a2.place_tp_limits.assert_awaited()
            self.assertAlmostEqual(float(ex_a2.place_tp_limits.call_args.kwargs["initial_sl"]), 0.7280, places=4)
            self.assertGreater(float(ex_a2.place_tp_limits.call_args.args[4]), 0.7365)
            self.assertTrue(any("DIRECTION MISMATCH" in str(c) for c in ex_a2.send_alert.call_args_list))

            # 5g. Live external ANDROID reverse flip (SHORT -> LONG) & Cross-Account Split alerts (rate-limited)
            from executor import MultiAccountExecutor
            ex_flip = SharkExchangeExecutor("Anuj Sharma", "key12345678", "sec12345678", "http://127.0.0.1", is_primary_risk_source=False)
            ex_flip._known_live_positions["XRPUSDT"] = {"positionId": "p_x", "symbol": "XRPUSDT", "positionType": "SHORT", "entryPrice": "0.7381", "quantity": "165"}
            ex_flip.get_open_positions = AsyncMock(return_value=[
                {"positionId": "p_x", "symbol": "XRPUSDT", "positionType": "LONG", "entryPrice": "0.7365", "markPrice": "0.7390", "quantity": "165"}
            ])
            ex_flip.get_open_orders = AsyncMock(return_value=[
                {"symbol": "XRPUSDT", "orderId": "sl_f", "placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": 0.7280, "quantity": 165},
                {"symbol": "XRPUSDT", "orderId": "tp_f", "placeType": "POSITION", "type": "LIMIT", "side": "SELL", "price": 0.7495, "quantity": 165},
            ])
            ex_flip.sweep_expired_entry_orders = AsyncMock(return_value=None)
            ex_flip.shark_get = AsyncMock(return_value=(200, [
                {"id": 67339267, "symbol": "XRPUSDT", "side": "BUY", "type": "MARKET", "subType": "PRIMARY", "status": "FILLED", "executedQty": "330", "avgPrice": "0.7365", "deviceType": "ANDROID"}
            ]))
            ex_flip.send_alert = AsyncMock()
            with patch("state.get_latest_symbol_state", return_value={}), \
                 patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=0.7390)), \
                 patch("executor.round_price", side_effect=lambda s, p: round(float(p), 4)):
                await ex_flip.sync_and_manage_live_orders(MagicMock())
                await ex_flip.sync_and_manage_live_orders(MagicMock())
            self.assertEqual(ex_flip.send_alert.await_count, 1)
            flip_msg = str(ex_flip.send_alert.call_args.args[0])
            self.assertIn("DIRECTION MISMATCH", flip_msg)
            self.assertIn("67339267", flip_msg)
            self.assertIn("device=ANDROID", flip_msg)

            me_split = MultiAccountExecutor.__new__(MultiAccountExecutor)
            acc_m = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
            acc_m._known_live_positions = {"XRPUSDT": {"positionType": "SHORT", "quantity": 220, "entryPrice": 0.7381}}
            acc_m.send_alert = AsyncMock()
            acc_p = SharkExchangeExecutor("Anuj Sharma", "key12345678", "sec12345678", "http://127.0.0.1", is_primary_risk_source=False)
            acc_p._known_live_positions = {"XRPUSDT": {"positionType": "LONG", "quantity": 165, "entryPrice": 0.7365}}
            await me_split._check_cross_account_direction_split([acc_m, acc_p])
            await me_split._check_cross_account_direction_split([acc_m, acc_p])
            self.assertEqual(acc_m.send_alert.await_count, 1)
            split_msg = str(acc_m.send_alert.call_args.args[0])
            self.assertIn("CROSS-ACCOUNT DIRECTION SPLIT", split_msg)
            self.assertIn("Main_Account", split_msg)
            self.assertIn("Anuj Sharma", split_msg)

            # 5h. Partner accidental opposite flip is auto-closed when session + close_position_market active,
            #     and MultiAccountExecutor.execute_signal_trade blocks opposite signal if any account holds the other side
            acc_m2 = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
            acc_m2._known_live_positions = {"XRPUSDT": {"positionType": "SHORT", "quantity": 220, "entryPrice": 0.7381}}
            acc_m2.send_alert = AsyncMock()
            acc_m2.execute_signal_trade = AsyncMock()
            acc_p2 = SharkExchangeExecutor("Anuj Sharma", "key12345678", "sec12345678", "http://127.0.0.1", is_primary_risk_source=False)
            acc_p2._known_live_positions = {"XRPUSDT": {"positionType": "LONG", "quantity": 165, "entryPrice": 0.7365}}
            acc_p2.close_position_market = AsyncMock(return_value=True)
            me_ac = MultiAccountExecutor.__new__(MultiAccountExecutor)
            me_ac.accounts = [acc_m2, acc_p2]
            me_ac._max_concurrency = 5
            me_ac._parity_synced_pos_ids = set()
            with patch("state.get_latest_symbol_state", return_value={"direction": "SELL", "outcome": "PENDING"}):
                await me_ac._check_cross_account_direction_split([acc_m2, acc_p2], session=MagicMock())
            acc_p2.close_position_market.assert_awaited_once()
            self.assertNotIn("XRPUSDT", acc_p2._known_live_positions)
            self.assertIn("Auto-Closed Partner Flip", str(acc_m2.send_alert.call_args.args[0]))

            # If Main still holds SHORT XRPUSDT and Anuj is now flat, an incoming BUY signal MUST be skipped across ALL accounts
            acc_p2.execute_signal_trade = AsyncMock()
            with patch("config.is_night_maintenance_window", return_value=False), \
                 patch("config.is_pre_night_purge_window", return_value=False):
                res_opp = await me_ac.execute_signal_trade(MagicMock(), "XRP/USDT", "BUY", 0.74, 0.728, 0.76)
            self.assertEqual(res_opp["status"], "skipped")
            self.assertIn("Cross-account opposite-direction shield", res_opp["reason"])
            acc_m2.execute_signal_trade.assert_not_awaited()
            acc_p2.execute_signal_trade.assert_not_awaited()
        finally:
            mc.MARKET_CACHE.clear()
            mc.MARKET_CACHE.update(orig_mc)


class TestPostMergeExecutionFixes(unittest.IsolatedAsyncioTestCase):
    async def test_filled_pending_entry_never_emits_false_cancel_or_pops_meta(self):
        import time
        from executor import SharkExchangeExecutor

        # 1. Order status FILLED -> clears _pending_entry_orders ONLY, preserves _expected_trade_meta & state, no cancel alert
        ex_f = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex_f._pending_entry_orders["CLUSDT"] = {
            "orderId": "67410507", "clientOrderId": "cid_cl_1",
            "placed_at": time.time() - 40.0, "price": 76.32, "side": "SELL",
        }
        ex_f._expected_trade_meta["CLUSDT"] = {"direction": "SELL", "initial_sl": 77.47, "tp1": 74.02, "placed_ts": time.time()}
        ex_f._session_active_symbols["CLUSDT"] = time.time() - 40.0
        ex_f.get_open_positions = AsyncMock(return_value=[])
        ex_f.get_open_orders = AsyncMock(return_value=[])
        ex_f.shark_get = AsyncMock(return_value=(200, {"data": {"orderId": "67410507", "status": "FILLED"}}))
        ex_f.send_alert = AsyncMock()
        with patch("state.get_latest_symbol_state", return_value={"outcome": "PENDING", "limit_filled": False}), \
             patch("state.update_latest_shark_state") as mock_upd, \
             patch("state.release_unfilled_cooldowns") as mock_rel:
            await ex_f.sync_and_manage_live_orders(MagicMock())
        self.assertNotIn("CLUSDT", ex_f._pending_entry_orders)
        self.assertIn("CLUSDT", ex_f._expected_trade_meta)
        mock_upd.assert_not_called()
        mock_rel.assert_not_called()
        ex_f.send_alert.assert_not_awaited()

        # 2. Order status OPEN -> keeps _pending_entry_orders & _expected_trade_meta untouched
        ex_o = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        ex_o._pending_entry_orders["CLUSDT"] = {
            "orderId": "67410508", "clientOrderId": "cid_cl_2",
            "placed_at": time.time() - 40.0, "price": 76.32, "side": "SELL",
        }
        ex_o._expected_trade_meta["CLUSDT"] = {"direction": "SELL", "initial_sl": 77.47, "tp1": 74.02, "placed_ts": time.time()}
        ex_o.get_open_positions = AsyncMock(return_value=[])
        ex_o.get_open_orders = AsyncMock(return_value=[])
        ex_o.shark_get = AsyncMock(return_value=(200, {"data": {"orderId": "67410508", "status": "OPEN"}}))
        ex_o.send_alert = AsyncMock()
        with patch("state.update_latest_shark_state") as mock_upd2:
            await ex_o.sync_and_manage_live_orders(MagicMock())
        self.assertIn("CLUSDT", ex_o._pending_entry_orders)
        self.assertIn("CLUSDT", ex_o._expected_trade_meta)
        mock_upd2.assert_not_called()
        ex_o.send_alert.assert_not_awaited()

    async def test_closed_prior_state_never_reused_by_direction_matched_state(self):
        from executor import SharkExchangeExecutor

        ex = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        for closed_st in (
            {"direction": "SELL", "outcome": "LOSS", "initial_sl": 82.9, "tp1": 79.9},
            {"direction": "SELL", "outcome": "CANCELLED_EXCHANGE", "initial_sl": 82.9, "tp1": 79.9},
            {"direction": "SELL", "outcome": "WIN", "initial_sl": 82.9, "tp1": 79.9},
            {"direction": "SELL", "status": "closed", "initial_sl": 82.9, "tp1": 79.9},
        ):
            with patch("state.get_latest_symbol_state", return_value=closed_st):
                self.assertIsNone(ex._load_direction_matched_state("CLUSDT", "SELL"))

        active_st = {"direction": "SELL", "outcome": "PENDING", "initial_sl": 77.47, "tp1": 66.49}
        with patch("state.get_latest_symbol_state", return_value=active_st):
            self.assertEqual(ex._load_direction_matched_state("CLUSDT", "SELL"), active_st)

    async def test_tp1_reversal_protection_ignores_unprofitable_or_recalculated_tp1(self):
        import time
        import market_cache as mc
        from executor import SharkExchangeExecutor

        orig_mc = dict(mc.MARKET_CACHE)
        try:
            mc.MARKET_CACHE["CLUSDT"] = {"price_precision": 2, "qty_precision": 1, "min_qty": 0.1, "min_notional": 5.0}
            # 1. Wrong-side / unprofitable stale TP1 (79.90 on SELL @ 76.32) must NEVER trigger TP1 REVERSAL PROTECTION
            ex1 = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
            ex1._known_live_positions = {"CLUSDT": {"positionId": "p1", "symbol": "CLUSDT", "positionType": "SHORT", "quantity": 1.0, "entryPrice": 76.32}}
            ex1._tp_touch_timer["CLUSDT"] = time.time() - 25.0
            ex1._tp_touch_target["CLUSDT"] = 79.90
            ex1.get_open_positions = AsyncMock(return_value=[{
                "positionId": "p1", "symbol": "CLUSDT", "positionType": "SHORT",
                "quantity": 1.0, "entryPrice": 76.32, "markPrice": 76.31,
            }])
            ex1.get_open_orders = AsyncMock(return_value=[
                {"placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "symbol": "CLUSDT", "side": "BUY", "stopLossPrice": 77.47, "quantity": 1.0},
                {"placeType": "POSITION", "type": "LIMIT", "subType": "TAKE_PROFIT", "symbol": "CLUSDT", "side": "BUY", "price": 66.49, "quantity": 1.0},
            ])
            ex1.sweep_expired_entry_orders = AsyncMock(return_value=None)
            ex1.close_position_market = AsyncMock(return_value=True)
            with patch("state.get_latest_symbol_state", return_value={"direction": "SELL", "outcome": "PENDING", "entry": 76.32, "initial_sl": 77.47, "tp1": 66.49}), \
                 patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=76.31)):
                await ex1.sync_and_manage_live_orders(MagicMock())
            ex1.close_position_market.assert_not_awaited()
            self.assertNotIn("CLUSDT", ex1._tp_touch_timer)

            # 2. Genuine profitable reversal after TP1 touch DOES trigger TP1 REVERSAL PROTECTION
            ex2 = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
            ex2._known_live_positions = {"CLUSDT": {"positionId": "p2", "symbol": "CLUSDT", "positionType": "SHORT", "quantity": 1.0, "entryPrice": 76.32}}
            ex2._tp_touch_timer["CLUSDT"] = time.time() - 25.0
            ex2._tp_touch_target["CLUSDT"] = 66.49
            ex2.get_open_positions = AsyncMock(return_value=[{
                "positionId": "p2", "symbol": "CLUSDT", "positionType": "SHORT",
                "quantity": 1.0, "entryPrice": 76.32, "markPrice": 68.00,
            }])
            ex2.get_open_orders = AsyncMock(return_value=[
                {"placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "symbol": "CLUSDT", "side": "BUY", "stopLossPrice": 77.47, "quantity": 1.0},
                {"placeType": "POSITION", "type": "LIMIT", "subType": "TAKE_PROFIT", "symbol": "CLUSDT", "side": "BUY", "price": 66.49, "quantity": 1.0},
            ])
            ex2.sweep_expired_entry_orders = AsyncMock(return_value=None)
            ex2.close_position_market = AsyncMock(return_value=True)
            with patch("state.get_latest_symbol_state", return_value={"direction": "SELL", "outcome": "PENDING", "entry": 76.32, "initial_sl": 77.47, "tp1": 66.49}), \
                 patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=68.00)):
                await ex2.sync_and_manage_live_orders(MagicMock())
            ex2.close_position_market.assert_awaited_once()
        finally:
            mc.MARKET_CACHE.clear()
            mc.MARKET_CACHE.update(orig_mc)

    async def test_execute_fill_protection_skips_duplicate_sl_when_valid_prefetched_exists(self):
        import market_cache as mc
        from executor import SharkExchangeExecutor

        orig_mc = dict(mc.MARKET_CACHE)
        try:
            mc.MARKET_CACHE["XAUUSDT"] = {"price_precision": 2, "qty_precision": 2, "min_qty": 0.01, "min_notional": 5.0}
            ex = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
            ex.shark_get = AsyncMock(return_value=(200, []))
            ex.shark_delete = AsyncMock(return_value=(200, {}))
            ex.shark_post = AsyncMock(return_value=(200, {"data": {"orderId": "tp_1"}}))
            ex.send_alert = AsyncMock()
            existing_orders = [
                {"placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "symbol": "XAUUSDT", "side": "BUY", "stopLossPrice": 4650.0, "quantity": 0.08}
            ]
            with patch("state.get_latest_symbol_state", return_value={"tp1": 4500.0}):
                await ex.execute_fill_protection(
                    MagicMock(), "XAUUSDT", "SELL", "pos_xau", 0.08,
                    sl=4650.0, tp1=4500.0, tp2=4500.0, fill_price=4600.0,
                    prefetched_open_orders=existing_orders,
                )
            posted_types = [c.args[2].get("type") for c in ex.shark_post.call_args_list]
            self.assertNotIn("STOP_MARKET", posted_types)
            self.assertIn("LIMIT", posted_types)
        finally:
            mc.MARKET_CACHE.clear()
            mc.MARKET_CACHE.update(orig_mc)


class TestAnujManualCloseMirror(unittest.IsolatedAsyncioTestCase):
    async def test_anuj_manual_close_mirrors_one_way_to_main_only_and_ignores_sl_tp_bot_closes(self):
        import market_cache as mc
        from executor import MultiAccountExecutor, SharkExchangeExecutor

        orig_mc = dict(mc.MARKET_CACHE)
        import state as st_mod
        orig_st_cache = st_mod._state_cache
        st_mod._state_cache = {}
        p_st_load = patch("state._load", return_value={})
        p_st_save = patch("state._save")
        p_st_load.start()
        p_st_save.start()
        try:
            for sym_k, p_prec, q_prec in (("CLUSDT", 2, 1), ("SOLUSDT", 2, 2), ("BNBUSDT", 2, 2), ("ETHUSDT", 2, 3), ("XRPUSDT", 4, 0)):
                mc.MARKET_CACHE[sym_k] = {"price_precision": p_prec, "qty_precision": q_prec, "min_qty": 0.1, "min_notional": 5.0}

            def _make_coord(main_acc, anuj_acc, extra_accs=None):
                me = MultiAccountExecutor.__new__(MultiAccountExecutor)
                me.accounts = [main_acc, anuj_acc] + list(extra_accs or [])
                me._parity_synced_pos_ids = set()
                me._parity_retry_ts = {}
                me._mirrored_manual_close_ids = set()
                me._dispatch_sem = None
                me.sync_accounts_fill_parity = AsyncMock()
                return me

            def _make_acc(name, is_primary, user_id=None, account_id=None):
                acc = SharkExchangeExecutor(
                    name, "key12345678", "sec12345678", "http://127.0.0.1",
                    is_primary_risk_source=is_primary,
                )
                acc.user_id = user_id
                acc.account_id = account_id
                acc.get_open_orders = AsyncMock(return_value=[])
                acc.sweep_expired_entry_orders = AsyncMock(return_value=None)
                acc.send_alert = AsyncMock()
                return acc

            # 0. Default OFF (User Directive): Anuj manual close MUST NOT monitor or close Main_Account
            acc_m0 = _make_acc("Main_Account", True)
            acc_m0._known_live_positions = {"CLUSDT": {"positionId": "pm_cl0", "symbol": "CLUSDT", "positionType": "SHORT", "quantity": 3.4, "entryPrice": 76.32}}
            acc_m0.get_open_positions = AsyncMock(return_value=[{"positionId": "pm_cl0", "symbol": "CLUSDT", "positionType": "SHORT", "quantity": 3.4, "entryPrice": 76.32, "markPrice": 75.80}])
            acc_m0.get_open_orders = AsyncMock(return_value=[])
            acc_m0.close_position_market = AsyncMock(return_value=True)

            acc_a0 = _make_acc("Anuj Sharma", False)
            acc_a0._known_live_positions = {"CLUSDT": {"positionId": "pa_cl0", "symbol": "CLUSDT", "positionType": "SHORT", "quantity": 2.5, "entryPrice": 76.32}}
            acc_a0.get_open_positions = AsyncMock(return_value=[])
            acc_a0.shark_get = AsyncMock(return_value=(200, [{"id": "man_cl_0", "symbol": "CLUSDT", "side": "BUY", "type": "MARKET", "status": "FILLED", "deviceType": "ANDROID"}]))
            me0 = _make_coord(acc_m0, acc_a0)
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MIRROR_ANUJ_MANUAL_CLOSE_TO_MAIN", None)
                with patch("state.get_latest_symbol_state", return_value={"direction": "SELL", "outcome": "PENDING", "entry": 76.32}), \
                     patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=75.80)):
                    await me0.sync_and_manage_live_orders(MagicMock())
            self.assertFalse(acc_a0._monitor_manual_close)
            acc_m0.close_position_market.assert_not_awaited()

            # 1. Explicit opt-in: Anuj manually closes CLUSDT SHORT -> Main closes when env=true
            with patch.dict(os.environ, {"MIRROR_ANUJ_MANUAL_CLOSE_TO_MAIN": "true"}):
                acc_m1 = _make_acc("Main_Account", True)
                acc_m1._known_live_positions = {"CLUSDT": {"positionId": "pm_cl", "symbol": "CLUSDT", "positionType": "SHORT", "quantity": 3.4, "entryPrice": 76.32}}
                acc_m1.get_open_positions = AsyncMock(return_value=[{"positionId": "pm_cl", "symbol": "CLUSDT", "positionType": "SHORT", "quantity": 3.4, "entryPrice": 76.32, "markPrice": 75.80}])
                acc_m1.get_open_position = AsyncMock(return_value={"positionId": "pm_cl", "symbol": "CLUSDT", "positionType": "SHORT", "quantity": 3.4, "entryPrice": 76.32, "markPrice": 75.80})
                acc_m1.get_open_orders = AsyncMock(return_value=[
                    {"placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "symbol": "CLUSDT", "side": "BUY", "stopLossPrice": 77.47, "quantity": 3.4},
                    {"placeType": "POSITION", "type": "LIMIT", "subType": "TAKE_PROFIT", "symbol": "CLUSDT", "side": "BUY", "price": 73.90, "quantity": 3.4},
                ])
                acc_m1.close_position_market = AsyncMock(return_value=True)

                acc_a1 = _make_acc("Anuj Sharma", False)
                acc_a1._known_live_positions = {"CLUSDT": {"positionId": "pa_cl", "symbol": "CLUSDT", "positionType": "SHORT", "quantity": 2.5, "entryPrice": 76.32}}
                acc_a1.get_open_positions = AsyncMock(return_value=[])
                acc_a1.shark_get = AsyncMock(side_effect=lambda _s, ep, params=None: (
                    (200, [{"positionId": "pa_cl", "symbol": "CLUSDT", "positionType": "SHORT", "entryPrice": 76.32, "quantity": 2.5, "realizedProfitInMarginAsset": 115.0, "realizedProfit": 1.25}])
                    if "CLOSED" in ep
                    else (200, [{"id": "man_cl_901", "symbol": "CLUSDT", "side": "BUY", "type": "MARKET", "placeType": "POSITION", "subType": "PRIMARY", "status": "FILLED", "deviceType": "ANDROID", "avgPrice": "75.80"}])
                ))
                acc_a1.close_position_market = AsyncMock(return_value=True)

                me1 = _make_coord(acc_m1, acc_a1)
                with patch("state.get_latest_symbol_state", return_value={"direction": "SELL", "outcome": "PENDING", "entry": 76.32, "initial_sl": 77.47, "tp1": 73.90}), \
                     patch("state.update_latest_shark_state") as mock_upd, \
                     patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=75.80)):
                    await me1.sync_and_manage_live_orders(MagicMock())
                    self.assertNotIn("CLUSDT", acc_m1._known_live_positions)
                    acc_m1.get_open_positions.return_value = []
                    # 2nd sync cycle must NOT duplicate mirror close
                    await me1.sync_and_manage_live_orders(MagicMock())
                acc_m1.close_position_market.assert_awaited_once()
                self.assertEqual(acc_m1.close_position_market.call_args.args[1], "CLUSDT")
                self.assertIn("MIRROR ANUJ MANUAL CLOSE", acc_m1.close_position_market.call_args.kwargs["reason"])
                self.assertTrue(any(c.args == ("CLUSDT", {"outcome": "MANUAL_CLOSE", "manual_mirror_source": "Anuj Sharma"}) for c in mock_upd.call_args_list))

                # 2. Strictly ONE-WAY ("only jab wo kare"): Main manually closes SOLUSDT -> Anuj MUST stay open!
                acc_m2 = _make_acc("Main_Account", True)
                acc_m2._known_live_positions = {"SOLUSDT": {"positionId": "pm_sol", "symbol": "SOLUSDT", "positionType": "SHORT", "quantity": 3.0, "entryPrice": 90.0}}
                acc_m2.get_open_positions = AsyncMock(return_value=[])
                acc_m2.shark_get = AsyncMock(side_effect=lambda _s, ep, params=None: (
                    (200, [{"positionId": "pm_sol", "symbol": "SOLUSDT", "positionType": "SHORT", "entryPrice": 90.0, "quantity": 3.0, "realizedProfitInMarginAsset": 40.0, "realizedProfit": 0.45}])
                    if "CLOSED" in ep
                    else (200, [{"id": "man_main_902", "symbol": "SOLUSDT", "side": "BUY", "type": "MARKET", "placeType": "POSITION", "status": "FILLED", "deviceType": "ANDROID", "avgPrice": "89.8"}])
                ))
                acc_m2.close_position_market = AsyncMock(return_value=True)

                acc_a2 = _make_acc("Anuj Sharma", False)
                acc_a2._known_live_positions = {"SOLUSDT": {"positionId": "pa_sol", "symbol": "SOLUSDT", "positionType": "SHORT", "quantity": 2.0, "entryPrice": 90.0}}
                acc_a2.get_open_positions = AsyncMock(return_value=[{"positionId": "pa_sol", "symbol": "SOLUSDT", "positionType": "SHORT", "quantity": 2.0, "entryPrice": 90.0, "markPrice": 89.8}])
                acc_a2.get_open_orders = AsyncMock(return_value=[
                    {"placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "symbol": "SOLUSDT", "side": "BUY", "stopLossPrice": 91.5, "quantity": 2.0},
                    {"placeType": "POSITION", "type": "LIMIT", "subType": "TAKE_PROFIT", "symbol": "SOLUSDT", "side": "BUY", "price": 87.0, "quantity": 2.0},
                ])
                acc_a2.close_position_market = AsyncMock(return_value=True)

                me2 = _make_coord(acc_m2, acc_a2)
                with patch("state.get_latest_symbol_state", return_value={"direction": "SELL", "outcome": "PENDING", "entry": 90.0, "initial_sl": 91.5, "tp1": 87.0}), \
                     patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=89.8)):
                    await me2.sync_and_manage_live_orders(MagicMock())
                acc_a2.close_position_market.assert_not_awaited()
                self.assertIn("SOLUSDT", acc_a2._known_live_positions)

                # 3. Anuj SL hit, TP1 LIMIT hit, and Bot close_position_market MUST NOT close Main_Account
                for case_label, sym_t, order_hist in (
                    ("SL_HIT", "BNBUSDT", [{"id": "sl_bnb", "symbol": "BNBUSDT", "side": "BUY", "type": "STOP_MARKET", "subType": "STOP_LOSS", "linkType": "ORDER_SL", "status": "FILLED"}]),
                    ("TP_HIT", "ETHUSDT", [{"id": "tp_eth", "symbol": "ETHUSDT", "side": "BUY", "type": "LIMIT", "placeType": "POSITION", "subType": "TAKE_PROFIT", "linkType": "ORDER_TP", "status": "FILLED"}]),
                ):
                    acc_m_ig = _make_acc("Main_Account", True)
                    acc_m_ig._known_live_positions = {sym_t: {"positionId": f"pm_{sym_t}", "symbol": sym_t, "positionType": "SHORT", "quantity": 1.0, "entryPrice": 100.0}}
                    acc_m_ig.get_open_positions = AsyncMock(return_value=[{"positionId": f"pm_{sym_t}", "symbol": sym_t, "positionType": "SHORT", "quantity": 1.0, "entryPrice": 100.0, "markPrice": 100.0}])
                    acc_m_ig.get_open_orders = AsyncMock(return_value=[
                        {"placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "symbol": sym_t, "side": "BUY", "stopLossPrice": 102.0, "quantity": 1.0},
                        {"placeType": "POSITION", "type": "LIMIT", "subType": "TAKE_PROFIT", "symbol": sym_t, "side": "BUY", "price": 95.0, "quantity": 1.0},
                    ])
                    acc_m_ig.close_position_market = AsyncMock(return_value=True)

                    acc_a_ig = _make_acc("Anuj Sharma", False)
                    acc_a_ig._known_live_positions = {sym_t: {"positionId": f"pa_{sym_t}", "symbol": sym_t, "positionType": "SHORT", "quantity": 1.0, "entryPrice": 100.0}}
                    acc_a_ig.get_open_positions = AsyncMock(return_value=[])
                    acc_a_ig.shark_get = AsyncMock(side_effect=lambda _s, ep, params=None, rows=order_hist, s_k=sym_t: (
                        (200, [{"positionId": f"pa_{s_k}", "symbol": s_k, "positionType": "SHORT", "entryPrice": 100.0, "quantity": 1.0, "realizedProfitInMarginAsset": -50.0, "realizedProfit": -0.5}])
                        if "CLOSED" in ep
                        else (200, rows)
                    ))

                    me_ig = _make_coord(acc_m_ig, acc_a_ig)
                    with patch("state.get_latest_symbol_state", return_value={"direction": "SELL", "outcome": "PENDING", "entry": 100.0, "initial_sl": 102.0, "tp1": 95.0}), \
                         patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=100.0)):
                        await me_ig.sync_and_manage_live_orders(MagicMock())
                    acc_m_ig.close_position_market.assert_not_awaited()

                # 4. Bot-initiated close_position_market on Anuj (tracks posId + orderId + sym ts) never triggers mirror;
                #    and Main_Account close_position_market logs dedicated MIRRORED ANUJ MANUAL CLOSE alert
                acc_a_bot = _make_acc("Anuj Sharma", False)
                acc_a_bot.get_open_position = AsyncMock(return_value={"positionId": "pa_bot_1", "symbol": "BNBUSDT", "positionType": "SHORT", "quantity": 1.0, "entryPrice": 440.0, "markPrice": 438.0})
                acc_a_bot.cancel_all_open_orders = AsyncMock(return_value=True)
                acc_a_bot.shark_post = AsyncMock(return_value=(200, {"data": {"orderId": "bot_ord_99", "clientOrderId": "bot_cid_99"}}))
                ok_bot = await acc_a_bot.close_position_market(MagicMock(), "BNBUSDT", reason="12-HR STALE")
                self.assertTrue(ok_bot)
                ev_bot, concl_bot = acc_a_bot._classify_manual_close_event(
                    "BNBUSDT", {"positionId": "pa_bot_1", "positionType": "SHORT", "quantity": 1.0}, [], None,
                    [{"id": "bot_ord_99", "symbol": "BNBUSDT", "side": "BUY", "type": "MARKET", "status": "FILLED"}],
                )
                self.assertIsNone(ev_bot)
                self.assertTrue(concl_bot)

                acc_m_msg = _make_acc("Main_Account", True)
                acc_m_msg.get_open_position = AsyncMock(return_value={"positionId": "pm_msg", "symbol": "CLUSDT", "positionType": "SHORT", "quantity": 3.4, "entryPrice": 76.32, "markPrice": 75.80})
                acc_m_msg.cancel_all_open_orders = AsyncMock(return_value=True)
                acc_m_msg.shark_post = AsyncMock(return_value=(200, {"data": {"orderId": "m_cls_1"}}))
                await acc_m_msg.close_position_market(MagicMock(), "CLUSDT", reason="MIRROR ANUJ MANUAL CLOSE (Anuj Sharma #man_cl_901 MARKET)")
                self.assertIn("MIRRORED ANUJ MANUAL CLOSE", str(acc_m_msg.send_alert.call_args.args[0]))

                # 5. Delayed /v1/order/order-history sync lag resolves on tick 2 probe; opposite direction & Acc3 are ignored
                acc_m_lag = _make_acc("Main_Account", True)
                acc_m_lag._known_live_positions = {"CLUSDT": {"positionId": "pm_lag", "symbol": "CLUSDT", "positionType": "SHORT", "quantity": 3.0, "entryPrice": 76.32}}
                acc_m_lag.get_open_positions = AsyncMock(return_value=[{"positionId": "pm_lag", "symbol": "CLUSDT", "positionType": "SHORT", "quantity": 3.0, "entryPrice": 76.32, "markPrice": 75.90}])
                acc_m_lag.get_open_position = AsyncMock(return_value={"positionId": "pm_lag", "symbol": "CLUSDT", "positionType": "SHORT", "quantity": 3.0, "entryPrice": 76.32, "markPrice": 75.90})
                acc_m_lag.get_open_orders = AsyncMock(return_value=[
                    {"placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "symbol": "CLUSDT", "side": "BUY", "stopLossPrice": 77.47, "quantity": 3.0},
                    {"placeType": "POSITION", "type": "LIMIT", "subType": "TAKE_PROFIT", "symbol": "CLUSDT", "side": "BUY", "price": 73.90, "quantity": 3.0},
                ])
                acc_m_lag.close_position_market = AsyncMock(return_value=True)

                acc_a_lag = _make_acc("Anuj Sharma", False)
                acc_a_lag._known_live_positions = {"CLUSDT": {"positionId": "pa_lag", "symbol": "CLUSDT", "positionType": "SHORT", "quantity": 2.0, "entryPrice": 76.32}}
                acc_a_lag.get_open_positions = AsyncMock(return_value=[])
                hist_calls = [0]

                def _lag_shark_get(_s, ep, params=None):
                    if "CLOSED" in ep:
                        return 200, []
                    hist_calls[0] += 1
                    if hist_calls[0] == 1:
                        return 200, []  # Tick 1 lag: order history hasn't synced yet
                    return 200, [{"id": "man_lag_999", "symbol": "CLUSDT", "side": "BUY", "type": "MARKET", "status": "FILLED", "deviceType": "WEB", "avgPrice": "75.90"}]

                acc_a_lag.shark_get = AsyncMock(side_effect=_lag_shark_get)
                acc3 = _make_acc("Other_User_3", False)
                me_lag = _make_coord(acc_m_lag, acc_a_lag, extra_accs=[acc3])
                with patch("state.get_latest_symbol_state", return_value={"direction": "SELL", "outcome": "PENDING", "entry": 76.32, "initial_sl": 77.47, "tp1": 73.90}), \
                     patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=75.90)):
                    await me_lag.sync_and_manage_live_orders(MagicMock())
                    acc_m_lag.close_position_market.assert_not_awaited()
                    self.assertIn("CLUSDT", acc_a_lag._manual_close_probe_queue)
                    await me_lag.sync_and_manage_live_orders(MagicMock())
                acc_m_lag.close_position_market.assert_awaited_once()
                self.assertFalse(acc3._monitor_manual_close)
        finally:
            p_st_load.stop()
            p_st_save.stop()
            st_mod._state_cache = orig_st_cache
            mc.MARKET_CACHE.clear()
            mc.MARKET_CACHE.update(orig_mc)


class TestSharkPaginatedAuditAndCalibration(unittest.IsolatedAsyncioTestCase):
    async def test_paginated_history_closed_merge_and_replace_events(self):
        import web_dashboard
        import tempfile
        from executor import SharkExchangeExecutor

        acc = SharkExchangeExecutor("Main_Account", "k12345678", "s12345678", "http://127.0.0.1", is_primary_risk_source=True)
        # 1. _fetch_paginated_shark_history_async overlaps boundary ms (-1ms) & follows nextTimestamp without missing sibling rows
        pages = [
            (200, {
                "data": [
                    {"id": "t1", "time": "2026-11-14T18:00:00.000Z", "amount": 100.0},
                    {"id": "t2", "time": "2026-11-15T10:00:00.000Z", "amount": -10.0},
                ],
                "nextTimestamp": 1794736800001,  # simulates Shark jumping past sibling at exact 10:00:00.000Z
            }),
            (200, {
                "data": [
                    {"id": "t2", "time": "2026-11-15T10:00:00.000Z", "amount": -10.0},
                    {"id": "t2b_sibling", "time": "2026-11-15T10:00:00.000Z", "amount": -1.8},
                    {"id": "t3", "time": "2026-11-15T10:05:00.000Z", "amount": 55.0},
                ],
                "nextTimestamp": None,
            }),
        ]
        seen_starts = []

        async def _fake_shark_get(_s, ep, params=None):
            if "transaction-history" in ep:
                s_val = int((params or {}).get("startTimestamp", 0))
                seen_starts.append(s_val)
                if s_val <= 1794679200000:
                    return pages[0]
                if s_val <= 1794736800000:
                    return pages[1]
                # If caller blindly used nextTimestamp=1794736800001, t2b_sibling would be missed!
                return 200, {"data": [pages[1][1]["data"][2]], "nextTimestamp": None}
            if ep == "/v1/positions/CLOSED" and params and "startTimestamp" in params:
                return 200, {
                    "data": [
                        {
                            "id": 9001,
                            "contractPair": "ETHUSDT",
                            "positionType": "SHORT",
                            "entryPrice": 2000.0,
                            "quantity": 0.1,
                            "realizedProfitInMarginAsset": 125.0,
                            "realizedProfit": 1.25,
                            "updatedAt": "2026-11-28T10:00:00.000Z",
                        },
                        {
                            "id": 9002,
                            "contractPair": "WLFIUSDT",
                            "positionType": "LONG",
                            "entryPrice": 0.15,
                            "quantity": 1000.0,
                            "realizedProfitInMarginAsset": 340.5,
                            "realizedProfit": 3.40,
                            "updatedAt": 1794740000000,  # epoch ms (~2026-11-15 UTC)
                        },
                    ],
                    "nextTimestamp": None,
                }
            # Unpaginated latest window (95+ items so backfill runs)
            latest_rows = [
                {
                    "positionId": 9001,
                    "symbol": "ETHUSDT",
                    "positionType": "SHORT",
                    "entryPrice": 2000.0,
                    "quantity": 0.1,
                    "realizedProfitInMarginAsset": 125.0,
                    "realizedProfit": 1.25,
                    "updatedAt": "2026-11-28T10:00:00.000Z",
                }
            ]
            for k_i in range(95):
                latest_rows.append({
                    "positionId": 10000 + k_i,
                    "symbol": "SOLUSDT",
                    "positionType": "SHORT",
                    "entryPrice": 150.0,
                    "quantity": 1.0,
                    "realizedProfitInMarginAsset": 10.0,
                    "realizedProfit": 0.1,
                    "updatedAt": f"2026-12-{(k_i // 24) + 1:02d}T{k_i % 24:02d}:00:00.000Z",
                })
            return 200, latest_rows

        acc.shark_get = _fake_shark_get
        st_tx, rows_tx = await web_dashboard._fetch_paginated_shark_history_async(
            acc, MagicMock(), "/v1/user-data/transaction-history", 1794679200000, 1797400000000
        )
        self.assertEqual(st_tx, 200)
        self.assertEqual([r["id"] for r in rows_tx], ["t1", "t2", "t2b_sibling", "t3"])
        self.assertTrue(len(seen_starts) == 2 and seen_starts[1] < 1794736800001)

        # 2. _fetch_closed_positions_with_pagination_async merges contractPair + epoch ms without duplicates
        web_dashboard._closed_pagination_cache.clear()
        st_cl, merged_cl = await web_dashboard._fetch_closed_positions_with_pagination_async(acc, MagicMock())
        self.assertEqual(st_cl, 200)
        # 96 unique from unpaginated (9001 + 95 SOL) + 1 new historical (9002 WLFIUSDT) = 97
        self.assertEqual(len(merged_cl), 97)
        formatted, _ = web_dashboard._format_closed_trades_from_raw(acc, st_cl, merged_cl, 100.0)
        wlfi_rows = [t for t in formatted if t["symbol"] == "WLFIUSDT"]
        self.assertEqual(len(wlfi_rows), 1)
        self.assertTrue(wlfi_rows[0]["closed_at"].startswith("2026-11-"))

        # 3. calibrate_account_ledger replace_withdrawal_events / replace_deposit_events
        with tempfile.TemporaryDirectory() as tmpd:
            ledger_p = os.path.join(tmpd, "ledger.json")
            with patch.object(web_dashboard, "LEDGER_FILE", ledger_p):
                summary = web_dashboard.calibrate_account_ledger(
                    ledger_acc_id="1",
                    replace_withdrawal_events=[
                        {"date": "2026-11-29", "amount_inr": 3328.0, "note": "Verified Withdrawal - BANK"},
                        {"date": "2026-12-06", "amount_inr": 2037.0, "note": "Verified Withdrawal - BANK"},
                    ],
                    replace_deposit_events=[
                        {"date": "2026-12-09", "amount_inr": 2500.0, "note": "Verified Deposit - UPI"},
                        {"date": "2026-12-15", "amount_inr": 20000.0, "note": "Verified Deposit - UPI"},
                    ],
                )
                self.assertEqual(summary["bank_withdrawn_inr"], 5365.0)
                self.assertEqual(summary["external_deposits_inr"], 22500.0)
                self.assertEqual(len(summary["withdrawal_events"]), 2)
                self.assertEqual(len(summary["deposit_events"]), 2)

                # 4. _extract_history_row_ms prefers createdAt on /CLOSED & _ensure_full_tx_archive_async backfills >=95 tx
                closed_out_of_order = {
                    "createdAt": "2026-11-14T17:22:59.598Z",
                    "updatedAt": "2026-11-15T11:16:14.608Z",
                }
                ms_c = web_dashboard._extract_history_row_ms(closed_out_of_order, prefer_created=True)
                ms_u = web_dashboard._extract_history_row_ms(closed_out_of_order, prefer_created=False)
                self.assertLess(ms_c, ms_u)

                async def _tx_backfill_get(_s, ep, params=None):
                    if "transaction-history" in ep:
                        if params and "startTimestamp" in params:
                            rows_b = [
                                {"id": 5000 + i, "type": "COMMISSION", "amount": -2.0, "time": f"2026-12-0{(i % 9) + 1}T10:00:{i % 60:02d}.000Z"}
                                for i in range(110)
                            ]
                            rows_b.append({"id": 5999, "type": "REALIZED_PNL", "amount": 500.0, "time": "2026-12-10T10:00:00.000Z"})
                            rows_b.append({"id": 6000, "type": "GST_ON_FUNDING_FEE", "amount": -5.0, "time": "2026-12-10T11:00:00.000Z"})
                            return 200, {"data": rows_b, "nextTimestamp": None}
                        if params and "endTimestamp" in params:
                            return 200, {"data": [{"id": 5000, "type": "COMMISSION", "amount": -2.0, "time": "2026-12-01T10:00:00.000Z"}]}
                        return 200, [{"id": 5001 + j, "type": "COMMISSION", "amount": -2.0, "time": "2026-12-10T10:00:00.000Z"} for j in range(100)]
                    return 200, []

                acc.shark_get = _tx_backfill_get
                web_dashboard._tx_full_backfill_cache.clear()
                web_dashboard._tx_pagination_cache.clear()
                st_cu, cu_rows = await web_dashboard._fetch_transaction_history_with_catchup_async(acc, MagicMock(), {"999999"})
                self.assertEqual(st_cu, 200)
                self.assertEqual(len(cu_rows), 101)
                ran_bf = await web_dashboard._ensure_full_tx_archive_async(acc, MagicMock(), "1", cu_rows)
                self.assertTrue(ran_bf)
                sums_after = web_dashboard.get_all_ledger_summaries()["1"]
                self.assertEqual(sums_after["archived_tx_summary"]["total_tx_count"], 112)
                self.assertAlmostEqual(sums_after["archived_tx_summary"]["realized_pnl_inr"], 500.0, places=2)
                self.assertAlmostEqual(sums_after["archived_tx_summary"]["commission_inr"], -220.0, places=2)
                self.assertAlmostEqual(sums_after["archived_tx_summary"]["gst_inr"], -5.0, places=2)

                # 5. Backfill position_id onto stored trades + compute cashflow-adjusted drawdown
                import json as _json
                with open(ledger_p, "r", encoding="utf-8") as lf:
                    raw_l = _json.load(lf)
                t_nov15 = {
                    "symbol": "BTCUSDT",
                    "signal": "BUY",
                    "status": "TAKE PROFIT (WIN)",
                    "entry": 90000.0,
                    "quantity": 0.01,
                    "pnl_inr": 500.0,
                    "pnl_usd": 5.0,
                    "closed_at": "2026-11-15T10:00:00.000Z",
                }
                t_old = {
                    "symbol": "SOLUSDT",
                    "signal": "BUY",
                    "status": "STOP LOSS HIT",
                    "entry": 100.0,
                    "quantity": 1.0,
                    "pnl_inr": -1000.0,
                    "pnl_usd": -10.0,
                    "closed_at": "2026-12-08T10:00:00.000Z",
                }
                raw_l["accounts"]["1"]["closed_trades"] = {
                    web_dashboard._closed_trade_dedup_key(t_nov15): dict(t_nov15),
                    web_dashboard._closed_trade_dedup_key(t_old): dict(t_old),
                }
                with open(ledger_p, "w", encoding="utf-8") as lf:
                    _json.dump(raw_l, lf)
                t_with_id = dict(t_old, position_id="pos-uuid-9001", time_ist="08 Dec 15:30 IST")
                dd_sum = web_dashboard._reconcile_shark_account_state(
                    ledger_acc_id="1",
                    live_closed_trades=[t_with_id],
                    futures_balance_inr=67135.0,
                    funding_balance_inr=0.0,
                    unrealized_pnl_inr=0.0,
                    usd_inr_rate=100.0,
                    wallet_api_ok=True,
                    funding_api_ok=True,
                )
                self.assertTrue(dd_sum["drawdown_complete"])
                self.assertGreaterEqual(dd_sum["max_drawdown_inr"], 1000.0)
                self.assertEqual(len(dd_sum["equity_curve"]), 14)
                sol_rows = [t for t in dd_sum["all_trades"] if t.get("symbol") == "SOLUSDT" and abs(float(t.get("pnl_inr") or 0) + 1000.0) < 0.01]
                self.assertEqual(sol_rows[0]["position_id"], "pos-uuid-9001")

                # 6. /audit route registered in worker web app
                app_routes = {r.resource.canonical for r in web_dashboard.setup_web_app().router.routes()}
                self.assertIn("/audit", app_routes)


class TestSecondaryAccountRiskAndAutoHeal(unittest.IsolatedAsyncioTestCase):
    async def test_secondary_be_risk_step_never_collapses_after_primary_close(self):
        from datetime import datetime, timedelta, timezone
        import market_cache as mc
        from executor import SharkExchangeExecutor

        opened_iso = (datetime.now(timezone.utc) - timedelta(minutes=70)).isoformat()
        closed_shared = {
            "symbol": "ENAUSDT",
            "direction": "BUY",
            "signal": "BUY",
            "outcome": "SHARK_TRAIL_LOCK",
            "shark_order_placed": True,
            "entry": 0.1041,
            "initial_sl": 0.1024,
            "cur_sl": 0.1024,
            "tp1": 0.1070,
            "tp2": 0.1070,
            "target_r": 2.0,
            "full_trail_mode": True,
            "is_choppy_entry": True,
            "entry_adx": 16.8,
            "tf_label": "15M",
            "unique_key": "15M_RunawayChase_BUY_test",
            "limit_placed_at": opened_iso,
            "tp1_hit": True,
            "be_hit": True,
        }
        acc2 = SharkExchangeExecutor("Anuj Sharma", "anuj_live_key_12345", "anuj_live_sec_12345", "http://127.0.0.1", is_primary_risk_source=False)
        self.assertTrue(acc2.is_configured())
        acc2.sweep_expired_entry_orders = AsyncMock(return_value=None)
        acc2.modify_stop_loss = AsyncMock(return_value=True)
        acc2.place_tp_limits = AsyncMock(return_value=True)
        acc2.send_alert = AsyncMock()
        acc2._tp_order_count_cache["ENAUSDT"] = 1
        acc2._known_live_positions["ENAUSDT"] = {"symbol": "ENAUSDT", "positionId": "p_ena_2"}
        acc2.get_open_positions = AsyncMock(return_value=[{
            "positionId": "p_ena_2",
            "symbol": "ENAUSDT",
            "positionType": "LONG",
            "entryPrice": "0.10392",
            "markPrice": "0.1051",
            "quantity": "1162.0",
            "createdAt": opened_iso,
        }])
        sl_be_ord = {"symbol": "ENAUSDT", "orderId": "sl_be", "placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": "0.1041", "quantity": "1162.0"}
        tp_ord = {"symbol": "ENAUSDT", "orderId": "tp_ena", "placeType": "POSITION", "type": "LIMIT", "reduceOnly": True, "side": "SELL", "price": "0.1070", "quantity": "1162.0", "curMarketPrice": "0.1051"}
        acc2.get_open_orders = AsyncMock(return_value=[sl_be_ord, tp_ord])

        orig_mc = dict(mc.MARKET_CACHE)
        try:
            mc.MARKET_CACHE["ENA/USDT"] = {"timeframes": {"1H": {"adx": 16.8, "adx_prev": 17.5}}}
            with patch("state.get_latest_symbol_state", return_value=closed_shared), \
                 patch("state.update_latest_shark_state") as mock_upd, \
                 patch("executor.is_night_maintenance_window", return_value=False), \
                 patch("config.is_night_maintenance_window", return_value=False), \
                 patch("market_cache.get_btc_sweep_reversal_context", return_value={}), \
                 patch("market_cache.is_commodity_symbol", return_value=False), \
                 patch("market_cache.is_stock_symbol", return_value=False), \
                 patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=0.1051)):
                # Cold restart after Primary closed: Secondary MUST recover initial_sl=0.1024 (+0.78R, not +6.56R)
                await acc2.sync_and_manage_live_orders(MagicMock())
            self.assertEqual(acc2.get_open_orders.await_count, 1)
            acc2.modify_stop_loss.assert_not_awaited()
            mock_upd.assert_not_called()
            self.assertAlmostEqual(acc2._initial_risk_cache["ENAUSDT"]["initial_sl"], 0.1024, places=4)
            self.assertAlmostEqual(acc2._full_trail_peak_cache["ENAUSDT"], 0.776, delta=0.05)

            # Even with empty global state and no cache, BE SL (0.1041) must NEVER become be_risk_step (0.00018)
            acc2._initial_risk_cache.clear()
            acc2._full_trail_peak_cache.clear()
            acc2.modify_stop_loss.reset_mock()
            with patch("state.get_latest_symbol_state", return_value={}), \
                 patch("executor.is_night_maintenance_window", return_value=False), \
                 patch("config.is_night_maintenance_window", return_value=False), \
                 patch("market_cache.get_btc_sweep_reversal_context", return_value={}), \
                 patch("market_cache.is_commodity_symbol", return_value=False), \
                 patch("market_cache.is_stock_symbol", return_value=False), \
                 patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=0.1051)):
                await acc2.sync_and_manage_live_orders(MagicMock())
            acc2.modify_stop_loss.assert_not_awaited()
            self.assertLess(acc2._full_trail_peak_cache["ENAUSDT"], 1.0)
        finally:
            mc.MARKET_CACHE.clear()
            mc.MARKET_CACHE.update(orig_mc)

    async def test_auto_heal_never_widens_failed_breakout_or_stagnation_cuts(self):
        from datetime import datetime, timedelta, timezone
        import market_cache as mc
        from executor import SharkExchangeExecutor

        opened_3h = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        ex2 = SharkExchangeExecutor("Anuj Sharma", "anuj_live_key_12345", "anuj_live_sec_12345", "http://127.0.0.1", is_primary_risk_source=False)
        self.assertTrue(ex2.is_configured())
        ex2.sweep_expired_entry_orders = AsyncMock(return_value=None)
        ex2.modify_stop_loss = AsyncMock(return_value=True)
        ex2.place_tp_limits = AsyncMock(return_value=True)
        ex2.send_alert = AsyncMock()
        ex2._tp_order_count_cache["XAUUSDT"] = 1
        ex2._known_live_positions["XAUUSDT"] = {"symbol": "XAUUSDT", "positionId": "p_xau_2"}
        ex2._tp_sl_heal_lock["XAUUSDT_failed_reclaim_done"] = 9999999999.0
        ex2.get_open_positions = AsyncMock(return_value=[{
            "positionId": "p_xau_2",
            "symbol": "XAUUSDT",
            "positionType": "SHORT",
            "entryPrice": "3668.69",
            "markPrice": "3685.0",
            "quantity": "0.054",
            "createdAt": opened_3h,
        }])
        ex2.get_open_orders = AsyncMock(return_value=[
            {"symbol": "XAUUSDT", "orderId": "sl_fb", "placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": "3688.36", "quantity": "0.054"},
            {"symbol": "XAUUSDT", "orderId": "tp_xau", "placeType": "POSITION", "type": "LIMIT", "reduceOnly": True, "side": "BUY", "price": "3612.57", "quantity": "0.054"},
        ])
        st_xau = {
            "direction": "SELL", "outcome": "PENDING", "shark_order_placed": True,
            "entry": 3668.69, "initial_sl": 3699.87, "cur_sl": 3699.87, "tp1": 3612.57,
            "target_r": 1.8, "full_trail_mode": True, "tf_label": "1H",
        }
        orig_mc = dict(mc.MARKET_CACHE)
        try:
            mc.MARKET_CACHE["XAU/USDT"] = {"timeframes": {"1H": {"adx": 24.0, "adx_prev": 23.5}}}
            with patch("state.get_latest_symbol_state", return_value=st_xau), \
                 patch("executor.is_night_maintenance_window", return_value=False), \
                 patch("config.is_night_maintenance_window", return_value=False), \
                 patch("indicators.get_min_sl_percent", return_value=0.0085), \
                 patch("indicators.get_sl_cap_percent", return_value=0.015), \
                 patch("market_cache.is_commodity_symbol", return_value=True), \
                 patch("market_cache.is_stock_symbol", return_value=False), \
                 patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=3685.0)):
                await ex2.sync_and_manage_live_orders(MagicMock())
            self.assertEqual(ex2.get_open_orders.await_count, 1)
            ex2.modify_stop_loss.assert_not_awaited()

            # Positive control without early-cut lock: un-protected tight SL WOULD trigger AUTO-HEAL to 3699.87
            ex2._tp_sl_heal_lock.pop("XAUUSDT_failed_reclaim_done", None)
            with patch("state.get_latest_symbol_state", return_value=st_xau), \
                 patch("executor.is_night_maintenance_window", return_value=False), \
                 patch("config.is_night_maintenance_window", return_value=False), \
                 patch("indicators.get_min_sl_percent", return_value=0.0085), \
                 patch("indicators.get_sl_cap_percent", return_value=0.015), \
                 patch("market_cache.is_commodity_symbol", return_value=True), \
                 patch("market_cache.is_stock_symbol", return_value=False), \
                 patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=3685.0)):
                await ex2.sync_and_manage_live_orders(MagicMock())
            ex2.modify_stop_loss.assert_awaited_once()
            self.assertAlmostEqual(float(ex2.modify_stop_loss.call_args.args[3]), 3699.87, places=2)
        finally:
            mc.MARKET_CACHE.clear()
            mc.MARKET_CACHE.update(orig_mc)


class TestStrictAuditFixes(unittest.IsolatedAsyncioTestCase):
    async def test_1000x_state_overwrite_after_mark_sent_and_self_heal(self):
        import tempfile
        import state as st_mod

        orig_file = st_mod.STATE_FILE
        with tempfile.TemporaryDirectory() as tmp:
            st_mod.STATE_FILE = os.path.join(tmp, "signal_state_test.json")
            try:
                cand = {
                    "unique_key": "1H_T1",
                    "candle_ts": "2026-12-17T01:00:00",
                    "entry": 0.00000381,
                    "sl": 0.00000375,
                    "tp": 0.00000401,
                    "tp1": 0.00000401,
                    "tp2": 0.00000401,
                    "tf_label": "1H",
                    "target_r": 2.0,
                    "full_trail_mode": True,
                }
                st_mod.mark_sent(
                    "PEPE/USDT", cand["unique_key"], "BUY", cand["candle_ts"],
                    entry=cand["entry"], sl=cand["sl"], tp=cand["tp"], tp1=cand["tp1"], tp2=cand["tp2"],
                )
                pre = st_mod.get_latest_symbol_state("1000PEPEUSDT")
                self.assertFalse(pre["shark_order_placed"])

                st_mod.record_shark_order_state(
                    "PEPE/USDT", "BUY", cand, 5000.0, filled_immediately=True,
                    executed_res={"entry": 0.00381, "sl": 0.00375, "tp1": 0.00401, "tp2": 0.00401},
                )
                after = st_mod.get_latest_symbol_state("1000PEPEUSDT")
                self.assertTrue(after["shark_order_placed"])
                self.assertAlmostEqual(after["entry"], 0.00381, places=6)
                self.assertAlmostEqual(after["initial_sl"], 0.00375, places=6)
                self.assertAlmostEqual(after["cur_sl"], 0.00375, places=6)
                self.assertAlmostEqual(after["tp1"], 0.00401, places=6)

                # Legacy unscaled entry crossing threshold boundary (0.00049 -> 0.00051) self-heals uniformly
                st_mod._save({})
                st_mod.mark_sent(
                    "PEPE/USDT", "1H_T2", "BUY", "2026-12-17T02:00:00",
                    entry=0.00049, sl=0.00048, tp1=0.00051, tp2=0.00051,
                )
                healed = st_mod.get_latest_symbol_state("1000PEPEUSDT")
                self.assertAlmostEqual(healed["entry"], 0.49, places=4)
                self.assertAlmostEqual(healed["initial_sl"], 0.48, places=4)
                self.assertAlmostEqual(healed["tp1"], 0.51, places=4)
            finally:
                st_mod.STATE_FILE = orig_file

    async def test_precision_and_sl_bounds_no_substring_collision(self):
        from config import to_binance_futures_symbol
        from executor import round_price, round_coin_qty, get_exchange_min_qty
        from indicators import get_min_sl_percent, get_sl_cap_percent

        self.assertEqual(round_price("RAYSOLUSDT", 0.6123), 0.6123)
        self.assertEqual(round_coin_qty("RAYSOLUSDT", 123.45, 0.61), 123)
        self.assertEqual(get_exchange_min_qty("RAYSOLUSDT"), 1.0)
        self.assertEqual(round_price("SOLUSDT", 123.456), 123.46)
        self.assertEqual(round_coin_qty("SOLUSDT", 1.234, 123.45), 1.23)
        self.assertEqual(get_exchange_min_qty("SOLUSDT"), 0.1)

        self.assertEqual(round_price("CRCLUSDT", 1.234), 1.234)
        self.assertEqual(round_price("CLUSDT", 74.123), 74.12)
        self.assertAlmostEqual(get_min_sl_percent("CRCLUSDT"), 0.0110, places=5)
        self.assertAlmostEqual(get_min_sl_percent("RAYSOLUSDT"), 0.0110, places=5)
        self.assertAlmostEqual(get_min_sl_percent("CLUSDT"), 0.0075, places=5)
        self.assertAlmostEqual(get_sl_cap_percent("CRCLUSDT"), 0.0160, places=5)
        self.assertEqual(to_binance_futures_symbol("PEPE/USDT"), "1000PEPEUSDT")
        self.assertEqual(to_binance_futures_symbol("RAYSOL/USDT"), "RAYUSDT")

    async def test_fetch_live_market_price_scaling_and_orderbook_depth(self):
        import web_dashboard as wd
        import fetcher

        class _FakeResp:
            def __init__(self, status, data):
                self.status = status
                self._data = data

            async def json(self):
                return self._data

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        called_urls = []

        class _FakeSess:
            def get(self, url, **kwargs):
                called_urls.append(url)
                if "api.bybit.com" in url:
                    return _FakeResp(404, {})
                if "data-api.binance.vision" in url:
                    return _FakeResp(200, {"price": "0.00000381"})
                if "fapi.binance.com/fapi/v1/depth" in url:
                    bids = [[f"{0.00380 - i * 0.00001:.5f}", "10000"] for i in range(1, 8)]
                    asks = [[f"{0.00382 + i * 0.00001:.5f}", "10000"] for i in range(1, 8)]
                    return _FakeResp(200, {"bids": bids, "asks": asks})
                return _FakeResp(404, {})

        wd._live_px_cache.clear()
        fetcher._orderbook_cache.clear()
        sess = _FakeSess()
        px_pepe = await wd.fetch_live_market_price(sess, "PEPE/USDT")
        self.assertAlmostEqual(px_pepe, 0.00381, places=6)
        self.assertTrue(any("symbol=1000PEPEUSDT" in u for u in called_urls))

        called_urls.clear()
        await wd.fetch_live_market_price(sess, "1MBABYDOGEUSDT")
        self.assertTrue(any("symbol=1000000BABYDOGEUSDT" in u for u in called_urls))

        called_urls.clear()
        ob = await fetcher.fetch_orderbook_depth_async(sess, "PEPE/USDT", 0.00000381, 0.00000375, signal="BUY")
        self.assertTrue(any("fapi/v1/depth?symbol=1000PEPEUSDT" in u for u in called_urls))
        self.assertTrue(ob.get("available"))

    async def test_auto_heal_respects_persisted_early_cut_across_restart(self):
        from datetime import datetime, timedelta, timezone
        import market_cache as mc
        from executor import SharkExchangeExecutor

        opened_3h = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        ex_restart = SharkExchangeExecutor("Main_Account", "main_live_key_12345", "main_live_sec_12345", "http://127.0.0.1", is_primary_risk_source=True)
        ex_restart.sweep_expired_entry_orders = AsyncMock(return_value=None)
        ex_restart.modify_stop_loss = AsyncMock(return_value=True)
        ex_restart.place_tp_limits = AsyncMock(return_value=True)
        ex_restart.send_alert = AsyncMock()
        ex_restart._tp_order_count_cache["XAUUSDT"] = 1
        ex_restart._known_live_positions["XAUUSDT"] = {"symbol": "XAUUSDT", "positionId": "p_xau_rst"}
        ex_restart.get_open_positions = AsyncMock(return_value=[{
            "positionId": "p_xau_rst",
            "symbol": "XAUUSDT",
            "positionType": "SHORT",
            "entryPrice": "3668.69",
            "markPrice": "3685.0",
            "quantity": "0.054",
            "createdAt": opened_3h,
        }])
        ex_restart.get_open_orders = AsyncMock(return_value=[
            {"symbol": "XAUUSDT", "orderId": "sl_fb", "placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": "3688.36", "quantity": "0.054"},
            {"symbol": "XAUUSDT", "orderId": "tp_xau", "placeType": "POSITION", "type": "LIMIT", "reduceOnly": True, "side": "BUY", "price": "3612.57", "quantity": "0.054"},
        ])
        st_persisted = {
            "direction": "SELL", "outcome": "PENDING", "shark_order_placed": True,
            "entry": 3668.69, "initial_sl": 3699.87, "cur_sl": 3688.36, "tp1": 3612.57,
            "early_cut_locked": True, "target_r": 1.8, "full_trail_mode": True, "tf_label": "1H",
        }
        orig_mc = dict(mc.MARKET_CACHE)
        try:
            mc.MARKET_CACHE["XAU/USDT"] = {"timeframes": {"1H": {"adx": 24.0, "adx_prev": 23.5}}}
            with patch("state.get_latest_symbol_state", return_value=st_persisted), \
                 patch("executor.is_night_maintenance_window", return_value=False), \
                 patch("config.is_night_maintenance_window", return_value=False), \
                 patch("indicators.get_min_sl_percent", return_value=0.0085), \
                 patch("indicators.get_sl_cap_percent", return_value=0.015), \
                 patch("market_cache.is_commodity_symbol", return_value=True), \
                 patch("market_cache.is_stock_symbol", return_value=False), \
                 patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=3685.0)):
                await ex_restart.sync_and_manage_live_orders(MagicMock())
            ex_restart.modify_stop_loss.assert_not_awaited()
        finally:
            mc.MARKET_CACHE.clear()
            mc.MARKET_CACHE.update(orig_mc)

    async def test_dashboard_active_position_direction_tp2_leverage(self):
        import tempfile
        import web_dashboard as wd
        import executor as ex_mod

        fake_acc = ex_mod.SharkExchangeExecutor("Main_Account", "k_test_1234567", "s_test_1234567", is_primary_risk_source=True)
        fake_acc.leverage = 20
        fake_acc.usd_inr_rate = 102.0
        fake_acc.get_open_positions = AsyncMock(return_value=[{
            "contractName": "BTCUSDT", "positionType": "LONG", "quantity": "0.01",
            "entryPrice": "95000", "leverage": 20, "createdAt": "2026-12-17T01:00:00Z",
        }])
        fake_acc.get_open_orders = AsyncMock(return_value=[
            {"contractName": "BTCUSDT", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopPrice": "94100"},
            {"contractName": "BTCUSDT", "type": "LIMIT", "placeType": "POSITION", "reduceOnly": True, "price": "97500"},
        ])
        fake_acc.shark_get = AsyncMock(return_value=(200, []))

        stale_closed_short = {"direction": "SELL", "outcome": "SHARK_SL", "cur_sl": 96200, "tp1": 92000, "tp2": 91000}
        with tempfile.TemporaryDirectory() as tmp:
            orig_ledger = wd.LEDGER_FILE
            wd.LEDGER_FILE = os.path.join(tmp, "ledger.json")
            wd._last_real_stats_cache.clear()
            try:
                with patch.object(ex_mod.executor, "accounts", [fake_acc]), \
                     patch.object(ex_mod.executor, "get_account", return_value=fake_acc), \
                     patch.object(wd, "_fetch_wallet_and_funding_async", AsyncMock(return_value={
                         "st": 200, "raw_total": 50000.0, "raw_avail": 45000.0, "raw_locked": 5000.0,
                         "wallet_api_ok": True, "funding_balance": 0.0, "funding_api_ok": True,
                     })), \
                     patch.object(wd, "_ensure_full_tx_archive_async", AsyncMock(return_value=False)), \
                     patch.object(wd, "_fetch_transaction_history_with_catchup_async", AsyncMock(return_value=(200, []))), \
                     patch.object(wd, "_fetch_closed_positions_with_pagination_async", AsyncMock(return_value=(200, []))), \
                     patch.object(wd, "fetch_live_market_price", AsyncMock(return_value=95950.0)), \
                     patch("state.get_latest_symbol_state", return_value=stale_closed_short):
                    payload = await wd.get_real_live_dashboard_payload_async(MagicMock(), account_identifier="1")
                self.assertEqual(len(payload["active_positions"]), 1)
                pos0 = payload["active_positions"][0]
                self.assertEqual(pos0["current_sl"], 94100.0)
                self.assertEqual(pos0["tp1"], 97500.0)
                self.assertEqual(pos0["tp2"], 97500.0)
                self.assertEqual(pos0["leverage"], 20)
                self.assertAlmostEqual(pos0["pnl_pct"], 20.0, places=2)
            finally:
                wd.LEDGER_FILE = orig_ledger
                wd._last_real_stats_cache.clear()


class TestAsyncRejectRecoveryAndBbo(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from executor import clear_shark_contract_caches
        clear_shark_contract_caches()

    def tearDown(self):
        from executor import clear_shark_contract_caches
        clear_shark_contract_caches()

    async def test_shark_exchange_info_precache_blocks_unlisted_initusdt(self):
        import aiohttp
        from executor import (
            SharkExchangeExecutor,
            MultiAccountExecutor,
            refresh_shark_supported_contracts,
            is_unsupported_shark_contract,
        )

        listed = [{"name": sym, "status": "TRADING"} for sym in (
            "BTCUSDT", "ETHUSDT", "SOLUSDT", "ADAUSDT", "UNIUSDT",
            "ENAUSDT", "1000PEPEUSDT", "TAOUSDT", "LINKUSDT", "XAUUSDT",
        )]

        class _FakeResp:
            def __init__(self, status, data):
                self.status = status
                self._data = data

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def json(self, content_type=None):
                return self._data

        async with aiohttp.ClientSession() as real_sess:
            with patch.object(aiohttp.ClientSession, "get", return_value=_FakeResp(200, {"contracts": listed})):
                ok = await refresh_shark_supported_contracts(real_sess, force=True)

        self.assertTrue(ok)
        self.assertFalse(is_unsupported_shark_contract("BTCUSDT"))
        self.assertTrue(is_unsupported_shark_contract("INITUSDT"))

        acc = SharkExchangeExecutor("Main_Account", "k_main_123456", "s_main_123456", is_primary_risk_source=True)
        acc.update_leverage = AsyncMock()
        acc.shark_post = AsyncMock()
        multi = MultiAccountExecutor()
        multi.accounts = [acc]
        res = await multi.execute_signal_trade(
            MagicMock(), "INIT/USDT", "BUY", 0.42, 0.40, 0.46, 0.48,
            is_runaway_chase=True,
        )
        self.assertEqual(res["status"], "skipped")
        self.assertTrue(res.get("unsupported_contract"))
        acc.update_leverage.assert_not_awaited()
        acc.shark_post.assert_not_awaited()

    async def test_multi_account_chase_bbo_anchoring_and_slippage_skip(self):
        from executor import SharkExchangeExecutor, MultiAccountExecutor

        submitted_prices = {}

        def _make_acc(name):
            acc = SharkExchangeExecutor(name, f"k_{name}_12345", f"s_{name}_12345", is_primary_risk_source=(name == "Main_Account"))
            acc.usd_inr_rate = 95.0
            acc.get_open_position = AsyncMock(return_value=None)
            acc._last_positions_fetch_ok = True
            acc.has_active_trade_on_exchange = AsyncMock(return_value=False)
            acc.get_available_margin_inr = AsyncMock(return_value=50000.0)
            acc.get_wallet_balance_summary = AsyncMock(return_value="")
            acc.update_leverage = AsyncMock(return_value=True)
            acc.send_alert = AsyncMock()

            async def _fake_post(session, endpoint, payload, **kwargs):
                if endpoint == "/v1/order/place-order":
                    submitted_prices[name] = (payload.get("type"), float(payload.get("price") or 0.0))
                    return 201, {"orderId": f"ord_{name}", "clientOrderId": f"cid_{name}", "status": "NEW"}
                return 200, {}

            acc.shark_post = AsyncMock(side_effect=_fake_post)
            acc.shark_get = AsyncMock(return_value=(200, {"status": "NEW", "executedQty": "0"}))
            return acc

        acc1 = _make_acc("Main_Account")
        acc2 = _make_acc("Anuj Sharma")
        # 1000PEPE signal 3.9e-06 -> 0.0039 Shark; Shark ask=0.003905 (+0.128% <= 0.35%) -> anchor 0.003905*1.0008
        acc1.get_shark_bbo = AsyncMock(return_value=(0.003904, 0.003905))
        multi = MultiAccountExecutor()
        multi.accounts = [acc1, acc2]

        with patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_pre_night_purge_window", return_value=False), \
             patch("state.is_trading_paused", return_value=(False, 0, "")):
            res_ok = await multi.execute_signal_trade(
                MagicMock(), "PEPE/USDT", "BUY", 3.9e-06, 3.8e-06, 4.1e-06, 4.2e-06,
                is_runaway_chase=True,
            )

        self.assertEqual(res_ok["status"], "success")
        self.assertEqual(submitted_prices["Main_Account"][0], "LIMIT")
        self.assertEqual(submitted_prices["Main_Account"][1], submitted_prices["Anuj Sharma"][1])
        self.assertGreaterEqual(submitted_prices["Main_Account"][1], 0.003905)

        # Excessive drift (+0.60% > +0.35% cap) skips cleanly without placing orders
        submitted_prices.clear()
        acc1.get_shark_bbo = AsyncMock(return_value=(0.003922, 0.003924))
        with patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_pre_night_purge_window", return_value=False):
            res_skip = await multi.execute_signal_trade(
                MagicMock(), "PEPE/USDT", "BUY", 3.9e-06, 3.8e-06, 4.1e-06, 4.2e-06,
                is_runaway_chase=True,
            )
        self.assertEqual(res_skip["status"], "skipped")
        self.assertEqual(submitted_prices, {})

    async def test_async_reject_recovery_via_market_and_hard_refusal_guard(self):
        from executor import SharkExchangeExecutor

        # Pure evaluation checks first (hard refusal, drift cap, R:R guard)
        can_hard, _, msg_hard = SharkExchangeExecutor._evaluate_async_reject_recovery(
            side="BUY", order_price=0.395, sl_price=0.388, tp1_price=0.408,
            best_bid=0.3952, best_ask=0.3954, remark="Insufficient margin for position",
            is_runaway_chase=True,
        )
        self.assertFalse(can_hard)
        self.assertIn("Hard broker refusal", msg_hard)

        can_drift, _, _ = SharkExchangeExecutor._evaluate_async_reject_recovery(
            side="BUY", order_price=0.395, sl_price=0.388, tp1_price=0.408,
            best_bid=0.3968, best_ask=0.3970, remark="",
            is_runaway_chase=True,
        )
        self.assertFalse(can_drift)

        can_wide_spread, _, _ = SharkExchangeExecutor._evaluate_async_reject_recovery(
            side="BUY", order_price=0.395, sl_price=0.388, tp1_price=0.408,
            best_bid=0.3920, best_ask=0.3952, remark="",
            is_runaway_chase=True,
        )
        self.assertFalse(can_wide_spread)

        # Full async REJECTED -> safe MARKET recovery flow for ADA/USDT
        acc = SharkExchangeExecutor("Main_Account", "k_ada_123456", "s_ada_123456", is_primary_risk_source=True)
        acc.usd_inr_rate = 95.0
        acc.get_open_position = AsyncMock(return_value=None)
        acc._last_positions_fetch_ok = True
        acc.has_active_trade_on_exchange = AsyncMock(return_value=False)
        acc.get_available_margin_inr = AsyncMock(return_value=50000.0)
        acc.get_wallet_balance_summary = AsyncMock(return_value="")
        acc.update_leverage = AsyncMock(return_value=True)
        acc.place_tp_limits = AsyncMock(return_value=True)
        acc.send_alert = AsyncMock()
        acc.get_shark_bbo = AsyncMock(return_value=(0.3952, 0.3955))

        placed_payloads = []

        async def _fake_post(session, endpoint, payload, **kwargs):
            if endpoint == "/v1/order/place-order":
                placed_payloads.append(dict(payload))
                if payload.get("type") == "LIMIT":
                    return 201, {"orderId": "ord_ada_limit_1", "clientOrderId": "cid_ada_limit_1", "status": "NEW"}
                return 201, {"orderId": "ord_ada_mkt_2", "clientOrderId": "cid_ada_mkt_2", "status": "FILLED", "avgPrice": "0.3955"}
            return 200, {}

        acc.shark_post = AsyncMock(side_effect=_fake_post)
        acc.shark_get = AsyncMock(return_value=(200, {"status": "REJECTED", "executedQty": "0"}))

        with patch("config.is_weekend_trading_blocked", return_value=False), \
             patch("config.is_night_maintenance_window", return_value=False), \
             patch("config.is_pre_night_purge_window", return_value=False), \
             patch("state.is_trading_paused", return_value=(False, 0, "")), \
             patch("asyncio.sleep", AsyncMock()):
            res = await acc.execute_signal_trade(
                MagicMock(), "ADA/USDT", "BUY", 0.395, 0.388, 0.408, 0.415,
                is_runaway_chase=True, _bbo_pre_anchored=True,
            )

        self.assertEqual(res["status"], "success")
        self.assertTrue(res.get("recovered_from_async_reject"))
        self.assertTrue(res.get("filled_immediately"))
        self.assertEqual([p.get("type") for p in placed_payloads], ["LIMIT", "MARKET"])
        self.assertGreater(float(placed_payloads[1].get("stopLossPrice") or 0.0), 0.0)
        acc.place_tp_limits.assert_awaited()

    async def test_notify_rejection_pepe_scaling_and_state_cleanup(self):
        import main as bot_main
        import state as st

        sent_msgs = []

        async def _cap_send(chat_id, msg, **kwargs):
            sent_msgs.append(msg)
            return True

        with patch("telegram_bot.send_text_to_chat", side_effect=_cap_send):
            await bot_main.notify_signal_rejection(
                "PEPE/USDT",
                "BUY",
                "Shark Broker: test rejection notice",
                cand={"entry": 3.9e-06, "sl": 3.8e-06, "tp1": 4.1e-06, "candle_ts": 987654321},
            )

        self.assertEqual(len(sent_msgs), 1)
        self.assertIn("0.0039", sent_msgs[0])
        self.assertIn("1000PEPEUSDT", sent_msgs[0])
        self.assertNotIn("3.9e-06", sent_msgs[0])

        # Verify outcome update & cooldown cleanup helper work cleanly in isolated state file
        import tempfile
        orig_sf = st.STATE_FILE
        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                st.STATE_FILE = os.path.join(tmp_dir, "test_signal_state.json")
                test_key = st._make_key("ADA/USDT", "rc_test", "BUY", "999888777")
                st.mark_sent("ADA/USDT", "rc_test", "BUY", "999888777", entry=0.395, sl=0.388, tp1=0.408, tp2=0.415)
                st.update_trade_outcome(test_key, "REJECTED_EXCHANGE")
                st.release_unfilled_cooldowns("ADA/USDT")
                saved = st._load().get(test_key, {})
                self.assertEqual(saved.get("outcome"), "REJECTED_EXCHANGE")
        finally:
            st.STATE_FILE = orig_sf

    async def test_auth_stream_loop_handshake_and_bbo_retry(self):
        import json as _json
        import aiohttp
        from executor import SharkExchangeExecutor

        acc = SharkExchangeExecutor("Main_Account", "k_ws_123456", "s_ws_123456", is_primary_risk_source=True)
        acc.shark_post = AsyncMock(return_value=(201, {"listenKey": "lk_test_1"}))
        sent_frames = []

        class _FakeMsg:
            def __init__(self, data):
                self.type = aiohttp.WSMsgType.TEXT
                self.data = data

        class _FakeWS:
            def __init__(self):
                self._frames = [
                    _FakeMsg('0{"sid":"abc"}'),
                    _FakeMsg('40/auth-stream/lk_test_1,{"pid":"1"}'),
                    _FakeMsg('42/auth-stream/lk_test_1,' + _json.dumps(["orderFailed", {
                        "clientOrderId": "cid_ws_1",
                        "symbol": "1000PEPEUSDT",
                        "status": "REJECTED",
                        "remark": "Insufficient margin",
                    }])),
                ]

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def send_str(self, s):
                sent_frames.append(s)

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._frames:
                    return self._frames.pop(0)
                acc.__dict__["_auth_stream_stop"] = True
                raise StopAsyncIteration

        acc.__dict__["_auth_stream_stop"] = False
        with patch.object(aiohttp.ClientSession, "ws_connect", return_value=_FakeWS()):
            await acc._auth_stream_loop()

        self.assertIn("40/auth-stream/lk_test_1,", sent_frames)
        self.assertEqual(acc._consume_order_failed_remark("cid_ws_1"), "Insufficient margin")

        # Verify get_shark_bbo retries once on transient HTTP error/empty book
        class _FakeDepthResp:
            def __init__(self, status, data):
                self.status = status
                self._data = data

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def json(self, content_type=None):
                return self._data

        depth_responses = [
            _FakeDepthResp(429, {}),
            _FakeDepthResp(200, {"data": {"b": [["0.003801", "100"]], "a": [["0.003805", "100"]]}}),
        ]
        async with aiohttp.ClientSession() as real_sess:
            with patch.object(aiohttp.ClientSession, "get", side_effect=depth_responses), \
                 patch("asyncio.sleep", AsyncMock()):
                bbo = await acc.get_shark_bbo(real_sess, "1000PEPEUSDT")
        self.assertEqual(bbo, (0.003801, 0.003805))


class TestRetestGuardAndTpDedup(unittest.IsolatedAsyncioTestCase):
    async def test_pullback_rejects_deep_pierce_without_body_or_15m_ema_cut(self):
        import pandas as pd
        from datetime import datetime, timedelta, timezone
        import pullback_tracker as pt
        import state as st

        def _build_frames(last_open, last_high, last_low, last_close, df15_closes):
            base_t = datetime(2026, 12, 17, 0, 0, 0, tzinfo=timezone.utc)
            rows_1h = []
            # Bars 0..5 bearish, bars 6..34 bullish (29 bars <= 48 trend-age cap)
            for i in range(35):
                is_bull = i >= 6
                rows_1h.append({
                    "timestamp": int((base_t + timedelta(hours=i)).timestamp() * 1000),
                    "open": 41.00 if i < 34 else last_open,
                    "high": 41.50 if i < 34 else last_high,
                    "low": 40.90 if i < 34 else last_low,
                    "close": 41.10 if i < 34 else last_close,
                    "volume": 1000.0 if i < 34 else 1600.0,
                    "ema_9": 40.80 if not is_bull else 41.45,
                    "ema_26": 41.07,
                    "adx": 28.0,
                    "rsi": 50.0,
                    "atr": 0.45,
                })
            df_1h = pd.DataFrame(rows_1h)
            df_4h = pd.DataFrame([
                {
                    "timestamp": int((base_t + timedelta(hours=4 * i)).timestamp() * 1000),
                    "open": 40.0 + 0.04 * i, "high": 40.5 + 0.04 * i,
                    "low": 39.8 + 0.04 * i, "close": 40.1 + 0.04 * i,
                    "volume": 2000.0, "ema_9": 41.30, "ema_26": 40.90, "adx": 27.0, "rsi": 55.0, "atr": 0.8,
                }
                for i in range(55)
            ])
            df_30m = pd.DataFrame([
                {
                    "timestamp": int((base_t + timedelta(minutes=30 * i)).timestamp() * 1000),
                    "open": 41.05, "high": 41.30, "low": 41.00, "close": 41.20,
                    "volume": 800.0, "ema_9": 41.18, "ema_26": 41.07, "adx": 26.0, "rsi": 52.0, "atr": 0.25,
                }
                for i in range(35)
            ])
            df_15m = pd.DataFrame([
                {
                    "timestamp": int((base_t + timedelta(minutes=15 * i)).timestamp() * 1000),
                    "open": df15_closes[i], "high": df15_closes[i] + 0.1,
                    "low": df15_closes[i] - 0.1, "close": df15_closes[i],
                    "volume": 400.0, "adx": 26.0, "rsi": 50.0, "atr": 0.18,
                }
                for i in range(len(df15_closes))
            ])
            return {"1H": df_1h, "4H": df_4h, "1D": df_4h.copy(), "1W": df_4h.copy(), "30M": df_30m, "15M": df_15m}

        bull_15m = [41.0 + i * 0.01 for i in range(35)]
        bear_cut_15m = [41.6 - (0.01 * i) for i in range(33)] + [40.80, 40.90]

        with patch("state.is_trading_paused", return_value=(False, 0, "")), \
             patch("state._load", return_value={}), \
             patch("pullback_tracker.is_coin_on_cooldown", return_value=False), \
             patch("pullback_tracker.set_coin_cooldown"), \
             patch("pullback_tracker.queue_alert", AsyncMock(return_value=True)), \
             patch("pullback_tracker.find_liquidity_pool_targets", return_value=(40.40, (42.4, 43.0), (1.8, 2.5), ("LP1", "LP2"))), \
             patch("market_cache.evaluate_rsi_and_ai_gate", return_value=(True, False, "")):
            # 1. Deep pierce + green close above EMA26 + aligned 15M -> PASSES
            tf_ok = _build_frames(40.98, 41.38, 40.77, 41.20, bull_15m)
            cands_ok = await pt.check_symbol_pullbacks("LTC/USDT", tf_ok)
            self.assertTrue(isinstance(cands_ok, list) and len(cands_ok) >= 1)

            # 2. LTC-style deep pierce (< 0.9955 * EMA26) with red/flat close (41.12 <= 41.15) -> REJECTED
            tf_bad_body = _build_frames(41.15, 41.35, 40.77, 41.12, bull_15m)
            cands_bad_body = await pt.check_symbol_pullbacks("LTC/USDT", tf_bad_body)
            self.assertFalse(cands_bad_body)

            # 3. Closed 15M actively cutting bearish below 1H EMA26 -> REJECTED
            tf_bad_15m = _build_frames(40.98, 41.38, 40.77, 41.20, bear_cut_15m)
            cands_bad_15m = await pt.check_symbol_pullbacks("LTC/USDT", tf_bad_15m)
            self.assertFalse(cands_bad_15m)

    async def test_state_unique_key_and_sweeper_cancels_failed_1h_retest_on_close(self):
        import tempfile
        import pandas as pd
        from datetime import datetime, timedelta, timezone
        import state as st
        import executor as ex_mod
        from executor import SharkExchangeExecutor

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                base = datetime(2026, 12, 18, 1, 0, 10, tzinfo=timezone.utc)
                return base.astimezone(tz) if tz is not None else base.replace(tzinfo=None)

        orig_sf = st.STATE_FILE
        orig_cache = st._state_cache
        with tempfile.TemporaryDirectory() as tmpd:
            st.STATE_FILE = os.path.join(tmpd, "sweeper_state.json")
            st._state_cache = None
            try:
                st.mark_sent(
                    "LTC/USDT", "1H_EMA26_SupportRetest", "BUY", "2026-12-18 00:00:00+00:00",
                    entry=41.07, sl=40.41, tp1=42.26, tp2=42.26, limit_expire_mins=45.0,
                )
                loaded = st.get_latest_symbol_state("LTCUSDT")
                self.assertEqual(loaded.get("unique_key"), "1H_EMA26_SupportRetest")

                ex = SharkExchangeExecutor("Main_Account", "test_key_1234567", "test_sec_1234567", "http://127.0.0.1")
                ex.send_alert = AsyncMock()
                ex.shark_delete = AsyncMock(return_value=(200, {"status": "CANCELLED"}))
                ord_created_ms = str(int(datetime(2026, 12, 18, 0, 46, 24, tzinfo=timezone.utc).timestamp() * 1000))
                ex.get_open_orders = AsyncMock(return_value=[{
                    "symbol": "LTCUSDT", "type": "LIMIT", "placeType": "ORDER_FORM",
                    "reduceOnly": False, "side": "BUY", "clientOrderId": "cid_ltc_retest", "createdAt": ord_created_ms,
                }])

                t_start = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
                rows_bad = [
                    {
                        "timestamp": int((t_start + timedelta(hours=i)).timestamp() * 1000),
                        "open": 41.10 if i < 33 else 41.08,
                        "high": 41.25 if i < 33 else 41.38,
                        "low": 41.00 if i < 33 else 40.77,
                        "close": 41.07,
                        "volume": 1000.0,
                    }
                    for i in range(34)  # index 33 = 2026-12-18 00:00:00+00:00
                ]
                df_bad = pd.DataFrame(rows_bad)

                with patch("executor.datetime", _FixedDatetime), \
                     patch("executor.is_night_maintenance_window", return_value=False), \
                     patch("fetcher.fetch_ohlcv_async", AsyncMock(return_value=df_bad)):
                    swept = await ex.sweep_expired_entry_orders(session=MagicMock(), max_minutes=60.0)
                self.assertIn("cid_ltc_retest", swept)
                ex.shark_delete.assert_awaited_once_with(
                    ex.shark_delete.call_args[0][0], "/v1/order/delete-order", {"clientOrderId": "cid_ltc_retest"}
                )

                # Valid closed 1H candle (green bounce well above EMA26) stays open
                ex.shark_delete.reset_mock()
                ex._tp_sl_heal_lock.clear()
                rows_good = list(rows_bad)
                rows_good[-1] = {
                    "timestamp": int(datetime(2026, 12, 18, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000),
                    "open": 40.95, "high": 41.38, "low": 40.90, "close": 41.30, "volume": 1200.0,
                }
                df_good = pd.DataFrame(rows_good)
                with patch("executor.datetime", _FixedDatetime), \
                     patch("executor.is_night_maintenance_window", return_value=False), \
                     patch("fetcher.fetch_ohlcv_async", AsyncMock(return_value=df_good)):
                    swept_good = await ex.sweep_expired_entry_orders(session=MagicMock(), max_minutes=60.0)
                self.assertEqual(len(swept_good), 0)
                ex.shark_delete.assert_not_awaited()
            finally:
                st.STATE_FILE = orig_sf
                st._state_cache = orig_cache

    async def test_tp_place_lock_no_retry_and_sync_duplicate_tp_cleanup(self):
        import market_cache as mc
        from executor import SharkExchangeExecutor

        orig_mc = dict(mc.MARKET_CACHE)
        try:
            mc.MARKET_CACHE["DOGEUSDT"] = {"price_precision": 4, "qty_precision": 0, "min_qty": 1.0, "min_notional": 5.0}
            mc.MARKET_CACHE["SOLUSDT"] = {"price_precision": 2, "qty_precision": 1, "min_qty": 0.1, "min_notional": 5.0}

            # 1. Per-symbol lock serializes concurrent place_tp_limits calls so only 1 TP LIMIT is posted
            ex_lock = SharkExchangeExecutor("Anuj Sharma", "key_anuj_123456", "sec_anuj_123456", "http://127.0.0.1")
            ex_lock.send_alert = AsyncMock()
            ex_lock.get_wallet_balance_summary = AsyncMock(return_value="")
            live_orders_store = []
            posted_tp_calls = []

            async def _get_open_pos(_s, sym):
                return {"positionId": "pos_sol", "symbol": "SOLUSDT", "positionType": "LONG", "quantity": "2.0", "entryPrice": "100.0"}

            async def _get_open_ords(_s, symbol=None):
                return list(live_orders_store)

            async def _place_post(_s, endpoint, payload, _retry_on_exc=True, **_kw):
                if endpoint == "/v1/order/place-order":
                    await asyncio.sleep(0.02)
                    if payload.get("type") == "LIMIT":
                        posted_tp_calls.append((dict(payload), _retry_on_exc))
                        live_orders_store.append({
                            "orderId": f"tp_{len(posted_tp_calls)}", "placeType": "POSITION",
                            "type": "LIMIT", "side": payload.get("side"), "symbol": payload.get("symbol"),
                            "reduceOnly": True, "price": payload.get("price"), "quantity": payload.get("quantity"),
                        })
                    elif payload.get("type") == "STOP_MARKET":
                        live_orders_store.append({
                            "orderId": "sl_1", "placeType": "POSITION", "type": "STOP_MARKET",
                            "subType": "STOP_LOSS", "symbol": payload.get("symbol"),
                            "stopLossPrice": payload.get("stopLossPrice"), "quantity": payload.get("quantity"),
                        })
                    return 200, {"data": {"orderId": "ok_1"}}
                return 200, {}

            ex_lock.get_open_position = AsyncMock(side_effect=_get_open_pos)
            ex_lock.get_open_orders = AsyncMock(side_effect=_get_open_ords)
            ex_lock.shark_post = AsyncMock(side_effect=_place_post)
            ex_lock.shark_delete = AsyncMock(return_value=(200, {}))
            with patch("state.get_latest_symbol_state", return_value={}):
                await asyncio.gather(
                    ex_lock.place_tp_limits(MagicMock(), "SOLUSDT", "BUY", 100.0, 104.0, 104.0, initial_sl=98.0),
                    ex_lock.place_tp_limits(MagicMock(), "SOLUSDT", "BUY", 100.0, 104.0, 104.0, initial_sl=98.0),
                )
            self.assertEqual(len(posted_tp_calls), 1)
            self.assertFalse(posted_tp_calls[0][1])

            # 2. Timeout / 500 on tp1_payload skips retry_on_exc and skips emergency_tp when live TP is already present
            ex_em = SharkExchangeExecutor("Anuj Sharma", "key_anuj_123456", "sec_anuj_123456", "http://127.0.0.1")
            ex_em.send_alert = AsyncMock()
            ex_em.get_wallet_balance_summary = AsyncMock(return_value="")
            em_posts = []

            async def _em_post(_s, endpoint, payload, _retry_on_exc=True, **_kw):
                em_posts.append((payload.get("type"), _retry_on_exc))
                if payload.get("type") == "LIMIT":
                    return 500, "simulated read timeout after exchange accept"
                return 200, {"data": {"orderId": "sl_em_1"}}

            ex_em.shark_post = AsyncMock(side_effect=_em_post)
            ex_em.get_open_orders = AsyncMock(side_effect=[
                [],
                [{
                    "orderId": "tp_landed", "placeType": "POSITION", "type": "LIMIT", "side": "SELL",
                    "symbol": "SOLUSDT", "reduceOnly": True, "price": 104.0, "quantity": 2.0,
                }],
            ])
            with patch("state.get_latest_symbol_state", return_value={}):
                await ex_em.execute_fill_protection(
                    MagicMock(), "SOLUSDT", "BUY", "pos_sol", 2.0, sl=98.0, tp1=104.0, tp2=104.0, fill_price=100.0
                )
            tp_em_attempts = [p for p in em_posts if p[0] == "LIMIT"]
            self.assertEqual(len(tp_em_attempts), 1)
            self.assertFalse(tp_em_attempts[0][1])

            # 3. sync_and_manage_live_orders cancels duplicate DOGEUSDT TP (keeps oldest 68017045, cancels 68017047)
            ex_sync = SharkExchangeExecutor("Anuj Sharma", "key_anuj_123456", "sec_anuj_123456", "http://127.0.0.1")
            ex_sync.enabled = True
            ex_sync.leverage = 10
            ex_sync.send_alert = AsyncMock()
            ex_sync.sweep_expired_entry_orders = AsyncMock(return_value=set())
            ex_sync.place_tp_limits = AsyncMock(return_value=True)
            ex_sync.modify_stop_loss = AsyncMock(return_value=True)
            ex_sync.shark_delete = AsyncMock(return_value=(200, {"status": "CANCELLED"}))
            ex_sync._tp_order_count_cache["DOGEUSDT"] = 1
            ex_sync._known_live_positions["DOGEUSDT"] = {"symbol": "DOGEUSDT", "positionId": "pos_doge"}
            ex_sync.get_open_positions = AsyncMock(return_value=[{
                "positionId": "pos_doge", "symbol": "DOGEUSDT", "positionType": "SHORT",
                "quantity": "4425", "entryPrice": "0.0458", "markPrice": "0.04586", "liquidationPrice": "0.0550",
            }])
            ex_sync.get_open_orders = AsyncMock(return_value=[
                {"symbol": "DOGEUSDT", "orderId": "68017044", "type": "STOP_MARKET", "placeType": "POSITION", "subType": "STOP_LOSS", "side": "BUY", "stopLossPrice": "0.0465", "quantity": "4425"},
                {"symbol": "DOGEUSDT", "orderId": "68017045", "type": "LIMIT", "placeType": "POSITION", "subType": "PRIMARY", "reduceOnly": True, "side": "BUY", "price": "0.0445", "quantity": "4425", "createTime": "2026-12-18T03:01:14.783Z"},
                {"symbol": "DOGEUSDT", "orderId": "68017047", "type": "LIMIT", "placeType": "POSITION", "subType": "PRIMARY", "reduceOnly": True, "side": "BUY", "price": "0.0445", "quantity": "4425", "createTime": "2026-12-18T03:01:14.927Z"},
            ])
            st_doge = {
                "direction": "SELL", "outcome": "PENDING", "entry": 0.0458,
                "initial_sl": 0.0465, "cur_sl": 0.0465, "tp1": 0.0445, "target_r": 1.85,
            }
            with patch("state.get_latest_symbol_state", return_value=st_doge), \
                 patch("executor.is_night_maintenance_window", return_value=False), \
                 patch("config.is_night_maintenance_window", return_value=False), \
                 patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=0.04586)):
                await ex_sync.sync_and_manage_live_orders(MagicMock())
            ex_sync.shark_delete.assert_awaited_once_with(
                ex_sync.shark_delete.call_args[0][0], "/v1/order/delete-order", {"orderId": "68017047"}
            )
            ex_sync.place_tp_limits.assert_not_awaited()
            self.assertEqual(ex_sync._tp_order_count_cache["DOGEUSDT"], 1)
        finally:
            mc.MARKET_CACHE.clear()
            mc.MARKET_CACHE.update(orig_mc)

    async def test_sl_lock_timeout_precheck_duplicate_sl_purge_and_oversized_tp_resize(self):
        import market_cache as mc
        from executor import SharkExchangeExecutor

        orig_mc = dict(mc.MARKET_CACHE)
        try:
            mc.MARKET_CACHE["DOGEUSDT"] = {"price_precision": 4, "qty_precision": 0, "min_qty": 1.0, "min_notional": 5.0}

            # 1. Concurrent modify_stop_loss calls serialize under _sl_place_locks and pass _retry_on_exc=False
            ex_sl = SharkExchangeExecutor("Anuj Sharma", "key_anuj_123456", "sec_anuj_123456", "http://127.0.0.1")
            ex_sl.send_alert = AsyncMock()
            sl_store = [{
                "orderId": "sl_orig", "symbol": "DOGEUSDT", "type": "STOP_MARKET",
                "placeType": "POSITION", "subType": "STOP_LOSS", "side": "BUY",
                "stopLossPrice": "0.0468", "quantity": "2213",
            }]
            sl_posts = []

            async def _sl_ords(_s, symbol=None):
                return list(sl_store)

            async def _sl_pos(_s, sym):
                return {"positionId": "pos_doge", "symbol": "DOGEUSDT", "positionType": "SHORT", "quantity": "2213", "entryPrice": "0.0458"}

            async def _sl_del(_s, endpoint, payload):
                await asyncio.sleep(0.01)
                oid = payload.get("orderId")
                sl_store[:] = [o for o in sl_store if str(o.get("orderId")) != str(oid)]
                return 200, {"status": "CANCELLED"}

            async def _sl_post(_s, endpoint, payload, _retry_on_exc=True, **_kw):
                await asyncio.sleep(0.02)
                if endpoint == "/v1/order/place-order" and payload.get("type") == "STOP_MARKET":
                    sl_posts.append((dict(payload), _retry_on_exc))
                    sl_store.append({
                        "orderId": f"sl_new_{len(sl_posts)}", "symbol": "DOGEUSDT", "type": "STOP_MARKET",
                        "placeType": "POSITION", "subType": "STOP_LOSS", "side": "BUY",
                        "stopLossPrice": str(payload.get("stopLossPrice")), "quantity": str(payload.get("quantity")),
                    })
                return 200, {"data": {"orderId": "sl_new_1"}}

            ex_sl.get_open_orders = AsyncMock(side_effect=_sl_ords)
            ex_sl.get_open_position = AsyncMock(side_effect=_sl_pos)
            ex_sl.shark_delete = AsyncMock(side_effect=_sl_del)
            ex_sl.shark_post = AsyncMock(side_effect=_sl_post)

            res_a, res_b = await asyncio.gather(
                ex_sl.modify_stop_loss(MagicMock(), "DOGEUSDT", "SELL", 0.0465, 2213),
                ex_sl.modify_stop_loss(MagicMock(), "DOGEUSDT", "SELL", 0.0465, 2213),
            )
            self.assertTrue(res_a and res_b)
            self.assertEqual(len(sl_posts), 1)
            self.assertFalse(sl_posts[0][1])

            # 2. execute_fill_protection skips SL retry if initial POST timed out (500) AFTER SL landed on exchange
            ex_fp_sl = SharkExchangeExecutor("Anuj Sharma", "key_anuj_123456", "sec_anuj_123456", "http://127.0.0.1")
            ex_fp_sl.send_alert = AsyncMock()
            ex_fp_sl.get_wallet_balance_summary = AsyncMock(return_value="")
            fp_sl_posts = []

            async def _fp_sl_post(_s, endpoint, payload, _retry_on_exc=True, **_kw):
                fp_sl_posts.append((payload.get("type"), _retry_on_exc))
                if payload.get("type") == "STOP_MARKET":
                    return 500, "simulated socket timeout after accept"
                return 200, {"data": {"orderId": "tp_ok_sltest"}}

            ex_fp_sl.shark_post = AsyncMock(side_effect=_fp_sl_post)
            ex_fp_sl.get_open_orders = AsyncMock(side_effect=[
                [{"orderId": "sl_landed", "symbol": "DOGEUSDT", "type": "STOP_MARKET", "placeType": "POSITION", "subType": "STOP_LOSS", "stopLossPrice": "0.0465", "quantity": "2213"}],
                [],
            ])
            with patch("state.get_latest_symbol_state", return_value={}):
                await ex_fp_sl.execute_fill_protection(
                    MagicMock(), "DOGEUSDT", "SELL", "pos_doge", 2213,
                    sl=0.0465, tp1=0.0445, tp2=0.0445, fill_price=0.0458,
                )
            sl_fp_attempts = [p for p in fp_sl_posts if p[0] == "STOP_MARKET"]
            self.assertEqual(len(sl_fp_attempts), 1)
            self.assertFalse(sl_fp_attempts[0][1])

            # 3. sync_and_manage_live_orders purges duplicate SL immediately AND resizes single oversized TP
            ex_dup_sl = SharkExchangeExecutor("Anuj Sharma", "key_anuj_123456", "sec_anuj_123456", "http://127.0.0.1")
            ex_dup_sl.enabled = True
            ex_dup_sl.leverage = 10
            ex_dup_sl.send_alert = AsyncMock()
            ex_dup_sl.sweep_expired_entry_orders = AsyncMock(return_value=set())
            ex_dup_sl.modify_stop_loss = AsyncMock(return_value=True)
            ex_dup_sl.place_tp_limits = AsyncMock(return_value=True)
            ex_dup_sl.shark_delete = AsyncMock(return_value=(200, {"status": "CANCELLED"}))
            ex_dup_sl._tp_order_count_cache["DOGEUSDT"] = 1
            ex_dup_sl._known_live_positions["DOGEUSDT"] = {"symbol": "DOGEUSDT", "positionId": "pos_doge"}
            ex_dup_sl.get_open_positions = AsyncMock(return_value=[{
                "positionId": "pos_doge", "symbol": "DOGEUSDT", "positionType": "SHORT",
                "quantity": "2213", "entryPrice": "0.0458", "markPrice": "0.04575", "liquidationPrice": "0.0550",
            }])
            ex_dup_sl.get_open_orders = AsyncMock(return_value=[
                {"symbol": "DOGEUSDT", "orderId": "68035447", "type": "STOP_MARKET", "placeType": "POSITION", "subType": "STOP_LOSS", "side": "BUY", "stopLossPrice": "0.0465", "quantity": "2213", "createTime": "2026-12-18T04:49:00.000Z"},
                {"symbol": "DOGEUSDT", "orderId": "68035499", "type": "STOP_MARKET", "placeType": "POSITION", "subType": "STOP_LOSS", "side": "BUY", "stopLossPrice": "0.0465", "quantity": "2213", "createTime": "2026-12-18T04:49:00.150Z"},
                {"symbol": "DOGEUSDT", "orderId": "68035432", "type": "LIMIT", "placeType": "POSITION", "subType": "PRIMARY", "reduceOnly": True, "side": "BUY", "price": "0.0445", "quantity": "4425"},
            ])
            st_doge = {
                "direction": "SELL", "outcome": "PENDING", "entry": 0.0458,
                "initial_sl": 0.0465, "cur_sl": 0.0465, "tp1": 0.0445, "target_r": 1.85,
            }
            with patch("state.get_latest_symbol_state", return_value=st_doge), \
                 patch("executor.is_night_maintenance_window", return_value=False), \
                 patch("config.is_night_maintenance_window", return_value=False), \
                 patch("web_dashboard.fetch_live_market_price", new=AsyncMock(return_value=0.04575)):
                await ex_dup_sl.sync_and_manage_live_orders(MagicMock())

            ex_dup_sl.shark_delete.assert_awaited_once_with(
                ex_dup_sl.shark_delete.call_args[0][0], "/v1/order/delete-order", {"orderId": "68035499"}
            )
            ex_dup_sl.modify_stop_loss.assert_not_awaited()
            ex_dup_sl.place_tp_limits.assert_awaited_once()
            self.assertAlmostEqual(float(ex_dup_sl.place_tp_limits.call_args.args[4]), 0.0445, places=4)
        finally:
            mc.MARKET_CACHE.clear()
            mc.MARKET_CACHE.update(orig_mc)

    async def test_watchdog_api_blindness_naked_sl_breach_orphan_sweep_and_hourly_card(self):
        """
        Verifies 24/7 watchdogs & reporting:
        1) API blindness streak alerts on 12th consecutive failed fetch and resets on recovery.
        2) Naked SL heal failure executes emergency market close if mark price already breached safe SL;
           otherwise schedules a fast 5s retry and triggers critical alert.
        3) Orphan entry order sweeper cancels UNFILLED limits after state already closed OR >=85% TP move.
        4) Hourly lookout card exposes SL_MISSING / DUP_TP(2) instead of masking missing SL via state,
           and reports healthy SL+TP+API status when brackets match position qty.
        """
        import time
        from datetime import datetime, timezone
        import executor as ex_mod
        import market_cache as mc
        import telegram_bot as tg_mod

        orig_mc = dict(mc.MARKET_CACHE)
        try:
            mc.MARKET_CACHE["BTCUSDT"] = {"price_precision": 1, "qty_precision": 3, "min_qty": 0.001, "min_notional": 5.0}
            mc.MARKET_CACHE["ETHUSDT"] = {"price_precision": 2, "qty_precision": 3, "min_qty": 0.001, "min_notional": 5.0}
            mc.MARKET_CACHE["DOGEUSDT"] = {"price_precision": 4, "qty_precision": 0, "min_qty": 1.0, "min_notional": 5.0}

            # 1. API Blindness Watchdog (12 consecutive failed sync cycles -> critical alert; healthy tick resets)
            ex_api = SharkExchangeExecutor("Main_Account", "key_main_123456", "sec_main_123456", "http://127.0.0.1")
            ex_api.enabled = True
            ex_api.send_alert = AsyncMock()
            ex_api._alert_critical_worker_error = AsyncMock()
            ex_api.sweep_expired_entry_orders = AsyncMock(return_value=set())
            api_healthy = {"ok": False}

            async def _api_pos(_s):
                ex_api._last_positions_fetch_ok = api_healthy["ok"]
                return []

            async def _api_ord(_s):
                ex_api._last_orders_fetch_ok = api_healthy["ok"]
                return []

            ex_api.get_open_positions = AsyncMock(side_effect=_api_pos)
            ex_api.get_open_orders = AsyncMock(side_effect=_api_ord)

            with patch("state._load", return_value={}), patch("state._save"):
                for _ in range(11):
                    await ex_api.sync_and_manage_live_orders(MagicMock())
                self.assertEqual(ex_api._consec_api_fail_count, 11)
                ex_api._alert_critical_worker_error.assert_not_awaited()

                await ex_api.sync_and_manage_live_orders(MagicMock())
                self.assertEqual(ex_api._consec_api_fail_count, 12)
                ex_api._alert_critical_worker_error.assert_awaited_once()
                self.assertEqual(ex_api._alert_critical_worker_error.call_args.args[0], "api_blind_Main_Account")

                api_healthy["ok"] = True
                await ex_api.sync_and_manage_live_orders(MagicMock())
                self.assertEqual(ex_api._consec_api_fail_count, 0)

            # 2a. Naked SL missing + mark price breached safe_sl -> immediate emergency market exit
            ex_brk = SharkExchangeExecutor("Main_Account", "key_main_123456", "sec_main_123456", "http://127.0.0.1")
            ex_brk.enabled = True
            ex_brk.leverage = 10
            ex_brk.send_alert = AsyncMock()
            ex_brk._alert_critical_worker_error = AsyncMock()
            ex_brk.sweep_expired_entry_orders = AsyncMock(return_value=set())
            ex_brk.modify_stop_loss = AsyncMock(return_value=False)
            ex_brk._has_live_sl_on_exchange = AsyncMock(return_value=None)
            ex_brk.place_tp_limits = AsyncMock(return_value=True)
            ex_brk.close_position_market = AsyncMock(return_value=True)
            ex_brk._known_live_positions["BTCUSDT"] = {"symbol": "BTCUSDT", "positionId": "pos_btc"}
            ex_brk._tp_order_count_cache["BTCUSDT"] = 1

            async def _brk_pos(_s):
                ex_brk._last_positions_fetch_ok = True
                return [{
                    "positionId": "pos_btc", "symbol": "BTCUSDT", "positionType": "LONG",
                    "quantity": "0.1", "entryPrice": "90000.0", "markPrice": "88000.0", "liquidationPrice": "81000.0",
                }]

            async def _brk_ord(_s):
                ex_brk._last_orders_fetch_ok = True
                return [{
                    "symbol": "BTCUSDT", "orderId": "tp_btc_1", "type": "LIMIT", "placeType": "POSITION",
                    "subType": "PRIMARY", "reduceOnly": True, "side": "SELL", "price": "92000.0", "quantity": "0.1",
                }]

            ex_brk.get_open_positions = AsyncMock(side_effect=_brk_pos)
            ex_brk.get_open_orders = AsyncMock(side_effect=_brk_ord)
            st_btc = {
                "direction": "BUY", "outcome": "PENDING", "entry": 90000.0,
                "initial_sl": 89000.0, "cur_sl": 89000.0, "tp1": 92000.0, "target_r": 2.0,
                "unique_key": "15M_Test", "shark_order_placed": True,
            }
            btc_state_dict = {"BTC/USDT|15M_Test|BUY|2026-12-18T04:00:00Z": dict(st_btc)}
            with patch("state._load", return_value=btc_state_dict), patch("state._save"):
                await ex_brk.sync_and_manage_live_orders(MagicMock())

            ex_brk.modify_stop_loss.assert_awaited_once()
            ex_brk.close_position_market.assert_awaited_once()
            self.assertEqual(ex_brk.close_position_market.call_args.kwargs.get("reason"), "UNPROTECTED_SL_BREACHED_EMERGENCY_EXIT")
            ex_brk._alert_critical_worker_error.assert_awaited()

            # 2b. Naked SL heal fails while price has NOT breached safe_sl -> fast 5s retry + critical alert
            ex_retry = SharkExchangeExecutor("Main_Account", "key_main_123456", "sec_main_123456", "http://127.0.0.1")
            ex_retry.enabled = True
            ex_retry.leverage = 10
            ex_retry.send_alert = AsyncMock()
            ex_retry._alert_critical_worker_error = AsyncMock()
            ex_retry.sweep_expired_entry_orders = AsyncMock(return_value=set())
            ex_retry.modify_stop_loss = AsyncMock(return_value=False)
            ex_retry._has_live_sl_on_exchange = AsyncMock(return_value=None)
            ex_retry.place_tp_limits = AsyncMock(return_value=True)
            ex_retry.close_position_market = AsyncMock(return_value=True)
            ex_retry._known_live_positions["BTCUSDT"] = {"symbol": "BTCUSDT", "positionId": "pos_btc"}
            ex_retry._tp_order_count_cache["BTCUSDT"] = 1

            async def _retry_pos(_s):
                ex_retry._last_positions_fetch_ok = True
                return [{
                    "positionId": "pos_btc", "symbol": "BTCUSDT", "positionType": "LONG",
                    "quantity": "0.1", "entryPrice": "90000.0", "markPrice": "90100.0", "liquidationPrice": "81000.0",
                }]

            async def _retry_ord(_s):
                ex_retry._last_orders_fetch_ok = True
                return [{
                    "symbol": "BTCUSDT", "orderId": "tp_btc_1", "type": "LIMIT", "placeType": "POSITION",
                    "subType": "PRIMARY", "reduceOnly": True, "side": "SELL", "price": "92000.0", "quantity": "0.1",
                }]

            ex_retry.get_open_positions = AsyncMock(side_effect=_retry_pos)
            ex_retry.get_open_orders = AsyncMock(side_effect=_retry_ord)
            btc_retry_dict = {"BTC/USDT|15M_Test|BUY|2026-12-18T04:00:00Z": dict(st_btc)}
            with patch("state._load", return_value=btc_retry_dict), patch("state._save"):
                await ex_retry.sync_and_manage_live_orders(MagicMock())

            ex_retry.close_position_market.assert_not_awaited()
            ex_retry._alert_critical_worker_error.assert_awaited()
            self.assertLess(ex_retry._tp_sl_heal_lock.get("BTCUSDT_sl", 0.0), time.time() - 5.0)

            # 3. Orphan entry sweeper cancels finished-trade limit AND >=85%-target-reached limit
            ex_sw = SharkExchangeExecutor("Main_Account", "key_main_123456", "sec_main_123456", "http://127.0.0.1")
            ex_sw.send_alert = AsyncMock()
            ex_sw.shark_delete = AsyncMock(return_value=(200, {"status": "CANCELLED"}))
            now_ts = time.time()
            ord_iso = datetime.fromtimestamp(now_ts - 120, tz=timezone.utc).isoformat()
            closed_iso = datetime.fromtimestamp(now_ts - 60, tz=timezone.utc).isoformat()
            pre_orders = [
                {
                    "orderId": "ord_orphan_btc", "symbol": "BTCUSDT", "type": "LIMIT",
                    "placeType": "ORDER_FORM", "side": "BUY", "price": "90000", "curMarketPrice": "90050",
                    "quantity": "0.1", "createTime": ord_iso,
                },
                {
                    "orderId": "ord_stale_eth", "symbol": "ETHUSDT", "type": "LIMIT",
                    "placeType": "ORDER_FORM", "side": "BUY", "price": "3000", "curMarketPrice": "3090",
                    "quantity": "1.0", "createTime": ord_iso,
                },
            ]
            sw_state = {
                "BTC/USDT|15M_Test|BUY|2026-12-18T04:00:00Z": {
                    "direction": "BUY", "outcome": "SHARK_SL", "entry": 90000.0,
                    "tp1": 92000.0, "closed_at": closed_iso, "sent_at": ord_iso, "shark_order_placed": True,
                },
                "ETH/USDT|15M_Test|BUY|2026-12-18T04:00:00Z": {
                    "direction": "BUY", "outcome": "PENDING", "entry": 3000.0,
                    "tp1": 3100.0, "sent_at": ord_iso, "shark_order_placed": True,
                },
            }
            with patch("state._load", return_value=sw_state), patch("state._save"):
                cancelled_syms = await ex_sw.sweep_expired_entry_orders(MagicMock(), max_minutes=30.0, pre_fetched_orders=pre_orders)
            del_ids = {c.args[2].get("orderId") for c in ex_sw.shark_delete.call_args_list}
            self.assertEqual(del_ids, {"ord_orphan_btc", "ord_stale_eth"})
            self.assertIsInstance(cancelled_syms, set)

            # 4. Hourly Lookout Cards show real SL_MISSING / DUP_TP(2) vs Healthy SL+TP+API status
            ex_admin = SharkExchangeExecutor("Main_Account", "key_main_123456", "sec_main_123456", "http://127.0.0.1", telegram_chat_id="100", is_primary_risk_source=True)
            ex_client = SharkExchangeExecutor("Anuj Sharma", "key_anuj_123456", "sec_anuj_123456", "http://127.0.0.1", telegram_chat_id="200", is_primary_risk_source=False)
            ex_admin.enabled = True
            ex_client.enabled = True

            async def _adm_pos(_s):
                ex_admin._last_positions_fetch_ok = True
                return [{
                    "positionId": "pos_a", "symbol": "DOGEUSDT", "positionType": "SHORT",
                    "quantity": "2871", "entryPrice": "0.0458", "markPrice": "0.0457", "marginAmount": "1405.12",
                }]

            async def _adm_ord(_s):
                ex_admin._last_orders_fetch_ok = True
                # Missing SL intentionally + 2 duplicate TPs -> must report SL_MISSING and DUP_TP(2)
                return [
                    {"symbol": "DOGEUSDT", "orderId": "tp_a1", "type": "LIMIT", "placeType": "POSITION", "subType": "PRIMARY", "reduceOnly": True, "side": "BUY", "price": "0.0445", "quantity": "1435"},
                    {"symbol": "DOGEUSDT", "orderId": "tp_a2", "type": "LIMIT", "placeType": "POSITION", "subType": "PRIMARY", "reduceOnly": True, "side": "BUY", "price": "0.0445", "quantity": "1436"},
                ]

            async def _cli_pos(_s):
                ex_client._last_positions_fetch_ok = True
                return [{
                    "positionId": "pos_c", "symbol": "DOGEUSDT", "positionType": "SHORT",
                    "quantity": "2213", "entryPrice": "0.0458", "markPrice": "0.0457", "marginAmount": "1083.09",
                }]

            async def _cli_ord(_s):
                ex_client._last_orders_fetch_ok = True
                return [
                    {"symbol": "DOGEUSDT", "orderId": "sl_c1", "type": "STOP_MARKET", "placeType": "POSITION", "subType": "STOP_LOSS", "side": "BUY", "stopLossPrice": "0.0465", "quantity": "2213"},
                    {"symbol": "DOGEUSDT", "orderId": "tp_c1", "type": "LIMIT", "placeType": "POSITION", "subType": "PRIMARY", "reduceOnly": True, "side": "BUY", "price": "0.0445", "quantity": "2213"},
                ]

            ex_admin.get_open_positions = AsyncMock(side_effect=_adm_pos)
            ex_admin.get_open_orders = AsyncMock(side_effect=_adm_ord)
            ex_admin.get_wallet_balance_details = AsyncMock(return_value={"total": 70000.0, "free": 68000.0, "locked": 2000.0})
            ex_client.get_open_positions = AsyncMock(side_effect=_cli_pos)
            ex_client.get_open_orders = AsyncMock(side_effect=_cli_ord)
            ex_client.get_wallet_balance_details = AsyncMock(return_value={"total": 54000.0, "free": 52400.0, "locked": 1600.0})

            card_state = {
                "DOGE/USDT|15M_Test|SELL|2026-12-18T04:00:00Z": {
                    "direction": "SELL", "outcome": "PENDING", "entry": 0.0458,
                    "initial_sl": 0.0465, "cur_sl": 0.0465, "tp1": 0.0445, "target_r": 1.85,
                    "shark_order_placed": True,
                }
            }
            ex_admin.is_configured = lambda: True
            ex_client.is_configured = lambda: True
            with patch.object(ex_mod.executor, "accounts", [ex_admin, ex_client]), \
                 patch("web_dashboard.fetch_live_market_price", AsyncMock(return_value=0.0457)), \
                 patch("state._load", return_value=card_state):
                admin_msg, client_msgs = await tg_mod.build_hourly_live_lookout_cards(MagicMock(), "11:00 AM IST")

            self.assertIn("SL_MISSING", admin_msg)
            self.assertIn("DUP_TP(2)", admin_msg)
            client_map = dict(client_msgs)
            self.assertIn("200", client_map)
            self.assertIn("System Health:</b> ✅ API, Orders, SL &amp; TP All Healthy", client_map["200"])
            self.assertIn("1 SL + 1 TP Live (Qty Match)", client_map["200"])

            # 5. execute_signal_trade distinguishes API verification failure from duplicate order shield
            ex_api_chk = SharkExchangeExecutor("Main_Account", "key_main_123456", "sec_main_123456", "http://127.0.0.1")
            ex_api_chk.enabled = True
            ex_api_chk.send_alert = AsyncMock()
            ex_api_chk.get_open_position = AsyncMock(return_value=None)
            ex_api_chk.get_open_orders = AsyncMock(side_effect=lambda *_a, **_kw: (setattr(ex_api_chk, "_last_orders_fetch_ok", False) or []))
            async def _ok_pos_then_fail(_s):
                ex_api_chk._last_positions_fetch_ok = True
                return []
            ex_api_chk.get_open_positions = AsyncMock(side_effect=_ok_pos_then_fail)
            with patch("executor.refresh_shark_supported_contracts", AsyncMock()), \
                 patch("executor.is_unsupported_shark_contract", return_value=False), \
                 patch("config.is_night_maintenance_window", return_value=False), \
                 patch("config.is_weekend_trading_blocked", return_value=False), \
                 patch("config.is_pre_night_purge_window", return_value=False), \
                 patch("state.is_trading_paused", return_value=(False, 0, "")):
                res_api_fail = await ex_api_chk.execute_signal_trade(MagicMock(), "NATGAS/USDT", "SELL", 3.151, 3.19, 3.09, 3.09)
            self.assertEqual(res_api_fail["status"], "skipped")
            self.assertIn("API verification failed", res_api_fail["reason"])
        finally:
            mc.MARKET_CACHE.clear()
            mc.MARKET_CACHE.update(orig_mc)


class TestUnifiedSLProtectionPlan(unittest.TestCase):
    def test_priority_ranking_early_cut_suppression_and_peak_persistence(self):
        import indicators

        # 1. BUY: Auto-BE (+0.12% = 100.12) outranks Anti-Shock BE (+0.05% = 100.05),
        #    and early-cut rules stay suppressed while a BE/profit trigger is active.
        plan_buy = indicators.evaluate_sl_protection_plan(
            direction="BUY",
            entry_price=100.0,
            risk_step=1.0,
            mark_price=100.90,
            live_sl_price=99.0,
            age_minutes=120.0,
            shock_ctx={"active": True, "direction": "SELL"},
            reclaim_snap={"two_bar_below_ema26": True, "two_bar_above_ema26": False},
            state_entry={"target_r": 1.5},
        )
        rules_buy = [c["rule"] for c in plan_buy["candidates"]]
        self.assertGreaterEqual(len(rules_buy), 2)
        self.assertEqual(rules_buy[0], "auto_be")
        self.assertAlmostEqual(plan_buy["candidates"][0]["target_sl"], 100.12, places=4)
        self.assertIn("shock_be", rules_buy)
        self.assertAlmostEqual(
            next(c["target_sl"] for c in plan_buy["candidates"] if c["rule"] == "shock_be"),
            100.05,
            places=4,
        )
        self.assertNotIn("failed_breakout", rules_buy)
        self.assertNotIn("stagnation", rules_buy)

        # 2. SELL symmetry: lowest target_sl (99.88) outranks shock_be (99.95).
        plan_sell = indicators.evaluate_sl_protection_plan(
            direction="SELL",
            entry_price=100.0,
            risk_step=1.0,
            mark_price=99.10,
            live_sl_price=101.0,
            shock_ctx={"active": True, "direction": "BUY"},
            state_entry={"target_r": 1.5},
        )
        self.assertEqual(plan_sell["candidates"][0]["rule"], "auto_be")
        self.assertAlmostEqual(plan_sell["candidates"][0]["target_sl"], 99.88, places=4)

        # 3. Full Trail outranks Mid-Lock and BTC Sweep when runner exceeds 1.8R.
        plan_runner = indicators.evaluate_sl_protection_plan(
            direction="BUY",
            entry_price=100.0,
            risk_step=1.0,
            mark_price=102.0,
            live_sl_price=99.0,
            is_btc_or_eth=True,
            sweep_ctx={"sweep_up": False, "sweep_down": True},
            state_entry={"full_trail_mode": True, "target_r": 1.8},
        )
        rules_runner = [c["rule"] for c in plan_runner["candidates"]]
        self.assertEqual(rules_runner[0], "full_trail")
        self.assertIn("mid_lock", rules_runner)
        self.assertIn("btc_sweep", rules_runner)
        self.assertGreater(
            plan_runner["candidates"][0]["target_sl"],
            next(c["target_sl"] for c in plan_runner["candidates"] if c["rule"] == "btc_sweep"),
        )

        # 4. Monotonic peak persistence threshold (+0.15R step once >= 0.35R or armed).
        peak_jump = indicators.evaluate_sl_protection_plan(
            direction="BUY",
            entry_price=100.0,
            risk_step=1.0,
            mark_price=100.40,
            live_sl_price=99.0,
            peak_r_cached=0.20,
        )
        self.assertTrue(peak_jump["persist_peak"])
        self.assertAlmostEqual(peak_jump["new_peak_r"], 0.40, places=4)

        peak_small = indicators.evaluate_sl_protection_plan(
            direction="BUY",
            entry_price=100.0,
            risk_step=1.0,
            mark_price=100.45,
            live_sl_price=99.0,
            peak_r_cached=0.40,
        )
        self.assertFalse(peak_small["persist_peak"])
        self.assertAlmostEqual(peak_small["new_peak_r"], 0.45, places=4)


class TestPhase2ModularRefactor(unittest.IsolatedAsyncioTestCase):
    async def test_scanner_engines_exports_and_eligibility_delegation(self):
        import scanner_engines

        for fn_name in (
            "evaluate_1h_squeeze_and_t5_engine",
            "evaluate_15m_runaway_chase_setup",
            "evaluate_eth_15m_tight_squeeze_engine",
            "evaluate_ema_crossover_engine",
            "dispatch_btc_3m_scalp_alert",
            "evaluate_auto_trade_eligibility",
        ):
            self.assertTrue(callable(getattr(scanner_engines, fn_name, None)))

        check_elig = _extract_eligibility_fn()
        with patch("config.is_night_maintenance_window", return_value=True):
            ok, reason = await check_elig({"symbol": "BTC/USDT", "signal": "BUY", "aligned_count": 4})
        self.assertFalse(ok)
        self.assertIn("Night Maintenance", reason)

    async def test_executor_decomposed_sync_substeps_behave_deterministically(self):
        ex = SharkExchangeExecutor("Main_Account", "key12345678", "sec12345678", "http://127.0.0.1")
        for m_name in (
            "_reconcile_pending_entry_orders",
            "_process_closed_positions_sync",
            "_manage_maker_tp_fallback_and_hits",
            "_heal_position_sl_and_tp_brackets",
        ):
            self.assertTrue(callable(getattr(ex, m_name, None)))

        # Verify _manage_maker_tp_fallback_and_hits triggers 30s Market Fallback and signals caller continue (True)
        ex._tp_touch_timer["BTCUSDT"] = 0.0
        ex._tp_touch_target["BTCUSDT"] = 105.0
        ex.close_position_market = AsyncMock(return_value=True)
        ex.update_trailing_sl_on_tp_hit = AsyncMock()
        ex.place_tp_limits = AsyncMock(return_value=True)
        with patch.object(ex, "_can_mutate_global_state", return_value=False):
            closed_early = await ex._manage_maker_tp_fallback_and_hits(
                MagicMock(), "BTCUSDT", "BUY", 100.0, 0.5, 0.5, 0.0, 105.2, 105.0,
                True, 1.5, 1, 1, 0, {"tp1_hit": False},
            )
        self.assertTrue(closed_early)
        ex.close_position_market.assert_awaited_once()
        self.assertNotIn("BTCUSDT", ex._tp_touch_timer)

    async def test_closed_candle_freshness_uses_close_time_and_mid_hour_engines(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock, MagicMock, patch
        import asyncio
        import numpy as np
        import pandas as pd
        import market_cache as mc
        import scanner_engines as se

        fixed_now = datetime(2026, 12, 18, 8, 37, 20, tzinfo=timezone.utc)
        ok_1h, age_1h = se.is_closed_candle_fresh(
            datetime(2026, 12, 18, 7, 0, 0, tzinfo=timezone.utc),
            tf_seconds=3600, max_after_close_seconds=3660, now_utc=fixed_now,
        )
        self.assertTrue(ok_1h)
        self.assertAlmostEqual(age_1h, 2240.0, delta=1.0)

        stale_1h, _ = se.is_closed_candle_fresh(
            datetime(2026, 12, 18, 6, 0, 0, tzinfo=timezone.utc),
            tf_seconds=3600, max_after_close_seconds=3660, now_utc=fixed_now,
        )
        self.assertFalse(stale_1h)

        unclosed_1h, _ = se.is_closed_candle_fresh(
            datetime(2026, 12, 18, 8, 0, 0, tzinfo=timezone.utc),
            tf_seconds=3600, max_after_close_seconds=3660, now_utc=fixed_now,
        )
        self.assertFalse(unclosed_1h)

        ok_15m, age_15m = se.is_closed_candle_fresh(
            datetime(2026, 12, 18, 8, 15, 0, tzinfo=timezone.utc),
            tf_seconds=900, max_after_close_seconds=960, now_utc=fixed_now,
        )
        self.assertTrue(ok_15m)
        self.assertAlmostEqual(age_15m, 440.0, delta=1.0)

        stale_15m, _ = se.is_closed_candle_fresh(
            datetime(2026, 12, 18, 8, 0, 0, tzinfo=timezone.utc),
            tf_seconds=900, max_after_close_seconds=960, now_utc=fixed_now,
        )
        self.assertFalse(stale_15m)

        # Realistic exchange OHLCV bars: 1H closed 37m ago (open 97m ago), 15M closed 8m ago (open 23m ago)
        now_real = datetime.now(timezone.utc)
        idx_1h = pd.date_range(end=now_real - timedelta(minutes=37), periods=60, freq="1h", tz="UTC")
        idx_15m = pd.date_range(end=now_real - timedelta(minutes=8), periods=40, freq="15min", tz="UTC")

        closes_1h = np.full(60, 106.0)
        opens_1h = np.full(60, 106.3)
        highs_1h = np.full(60, 107.0)
        lows_1h = np.full(60, 99.0)
        vols_1h = np.full(60, 1000.0)
        for j in range(44, 58):
            closes_1h[j] = 106.0 - (j - 43) * 0.48
            opens_1h[j] = closes_1h[j] + 0.25
            lows_1h[j] = closes_1h[j] - 0.15
        lows_1h[46:58] = 99.0
        opens_1h[-2], lows_1h[-2], highs_1h[-2], closes_1h[-2], vols_1h[-2] = 98.6, 97.5, 99.7, 99.5, 2200.0
        opens_1h[-1], lows_1h[-1], highs_1h[-1], closes_1h[-1], vols_1h[-1] = 99.5, 99.4, 100.1, 100.0, 900.0
        df_1h_trap = pd.DataFrame({
            "open": opens_1h, "high": highs_1h, "low": lows_1h, "close": closes_1h, "volume": vols_1h,
        }, index=idx_1h)
        df_15m_choch = pd.DataFrame({
            "open": np.full(40, 99.0), "high": np.full(40, 99.4),
            "low": np.full(40, 98.7), "close": np.full(40, 99.1), "volume": np.full(40, 500.0),
        }, index=idx_15m)
        df_15m_choch.iloc[-3, df_15m_choch.columns.get_loc("high")] = 99.4
        df_15m_choch.iloc[-2, df_15m_choch.columns.get_loc("open")] = 99.1
        df_15m_choch.iloc[-2, df_15m_choch.columns.get_loc("high")] = 99.9
        df_15m_choch.iloc[-2, df_15m_choch.columns.get_loc("close")] = 99.7
        df_15m_choch.iloc[-1, df_15m_choch.columns.get_loc("high")] = 100.0

        dn_1h = np.linspace(120.0, 96.0, 60)
        df_1h_dn = pd.DataFrame({
            "open": dn_1h + 0.3, "high": dn_1h + 0.6, "low": dn_1h - 0.5, "close": dn_1h, "volume": np.full(60, 1200.0),
        }, index=idx_1h)
        closes_rc = np.full(40, 100.0)
        opens_rc = np.full(40, 100.1)
        highs_rc = np.full(40, 100.5)
        lows_rc = np.full(40, 99.6)
        vols_rc = np.full(40, 500.0)
        taker_rc = np.full(40, 220.0)
        opens_rc[-2], highs_rc[-2], lows_rc[-2], closes_rc[-2], vols_rc[-2], taker_rc[-2] = 99.7, 99.8, 97.9, 98.0, 1400.0, 350.0
        opens_rc[-1], highs_rc[-1], lows_rc[-1], closes_rc[-1], vols_rc[-1], taker_rc[-1] = 98.0, 98.1, 97.7, 97.8, 800.0, 300.0
        df_15_dn = pd.DataFrame({
            "open": opens_rc, "high": highs_rc, "low": lows_rc, "close": closes_rc,
            "volume": vols_rc, "taker_buy_vol": taker_rc,
        }, index=idx_15m)

        old_pulse = dict(mc._BTC_PULSE)
        try:
            import main as bot_main
            mc._BTC_PULSE.update({"btc_15m_pumping": False, "btc_15m_dumping": True, "btc_1h_bearish": True, "btc_2h_ret": -1.0})
            with patch("config.is_weekend_analysis_blocked", return_value=False), \
                 patch("state.is_already_sent", return_value=False), \
                 patch("state.is_coin_on_cooldown", return_value=False), \
                 patch("state.set_coin_cooldown"), \
                 patch("state.mark_sent"), \
                 patch("fetcher.fetch_futures_microstructure_async", new=AsyncMock(return_value={
                     "funding_pct": 0.0,
                     "cvd_metrics": {"is_aligned": True, "has_taker_data": True, "delta_pct": -50.0, "absorption_flag": False},
                 })), \
                 patch("fetcher.fetch_orderbook_depth_async", new=AsyncMock(return_value={"available": True, "wall_blocking": False, "reason": "Clear"})), \
                 patch("telegram_bot.queue_alert", new=AsyncMock(return_value=True)), \
                 patch("indicators.analyze_crossovers", return_value=[]):
                res_trap = await bot_main.process_symbol_async(
                    MagicMock(), "XAU/USDT", asyncio.Semaphore(2),
                    tf_data={"1H": df_1h_trap, "15M": df_15m_choch, "4H": df_1h_trap, "1D": df_1h_trap, "1W": df_1h_trap},
                    shock_ctx={"active": False},
                    tf_states={"15M": "bullish", "1H": "bearish", "4H": "bullish", "1D": "bullish", "1W": "neutral"},
                )
                trap_cands = [x for x in (res_trap or []) if x.get("is_trap_reversal")]
                self.assertTrue(trap_cands, res_trap)

                res_rc = await bot_main.process_symbol_async(
                    MagicMock(), "ETH/USDT", asyncio.Semaphore(2),
                    tf_data={"1H": df_1h_dn, "15M": df_15_dn, "4H": df_1h_dn, "1D": df_1h_dn, "1W": df_1h_dn},
                    shock_ctx={"active": True, "is_clean_cascade": True, "direction": "SELL"},
                    tf_states={"15M": "bearish", "1H": "bearish", "4H": "bearish", "1D": "bearish", "1W": "bearish"},
                )
                rc_cands = [x for x in (res_rc or []) if x.get("is_runaway_chase")]
                self.assertTrue(rc_cands, res_rc)
        finally:
            mc._BTC_PULSE.clear()
            mc._BTC_PULSE.update(old_pulse)


class TestFreshAuditFixes(unittest.IsolatedAsyncioTestCase):
    async def test_audit_security_fetcher_config_state_and_admin_auth(self):
        import os
        import tempfile
        from datetime import datetime, timezone
        from unittest.mock import AsyncMock, MagicMock, patch
        from aiohttp.test_utils import make_mocked_request
        import numpy as np
        import pandas as pd

        import config as cfg
        import fetcher as ft
        import indicators as ind
        import state as st
        import telegram_bot as tb
        import web_dashboard as wd

        self.assertFalse(cfg.is_allowed_trading_asset("CRCL/USDT"))
        self.assertFalse(cfg.is_allowed_trading_asset("CRCLB/USDT"))
        self.assertTrue(cfg.is_allowed_trading_asset("CL/USDT"))
        self.assertEqual(cfg.to_shark_symbol("BABBUSDT"), "BABUSDT")
        with patch("config._is_sat_or_sun_utc_or_ist", return_value=True):
            self.assertFalse(cfg.is_weekend_analysis_blocked("CLV/USDT"))
            self.assertTrue(cfg.is_weekend_analysis_blocked("CL/USDT"))

        idx_15 = pd.date_range("2026-12-18 07:00", periods=10, freq="15min", tz="UTC")
        idx_1h = pd.date_range("2026-12-18 00:00", periods=10, freq="1h", tz="UTC")
        df_nan = pd.DataFrame({
            "open": np.full(10, 100.0), "high": np.full(10, 101.0),
            "low": np.full(10, 99.0), "close": np.full(10, 100.5),
            "volume": np.full(10, 500.0), "taker_buy_vol": np.full(10, float("nan")),
        }, index=idx_15)
        cvd_fb = ft.calculate_cvd_metrics(df_nan, signal="BUY", closed_only=True)
        self.assertFalse(cvd_fb["has_taker_data"])
        self.assertTrue(cvd_fb["is_aligned"])

        df_1h_cvd = pd.DataFrame({
            "open": np.full(10, 100.0), "high": np.full(10, 101.0),
            "low": np.full(10, 99.0), "close": np.full(10, 100.5),
            "volume": np.full(10, 1000.0), "taker_buy_vol": np.full(10, 900.0),
        }, index=idx_1h)
        df_15_cvd = pd.DataFrame({
            "open": np.full(10, 100.0), "high": np.full(10, 101.0),
            "low": np.full(10, 99.0), "close": np.full(10, 100.5),
            "volume": np.full(10, 1000.0), "taker_buy_vol": np.full(10, 100.0),
        }, index=idx_15)
        ft._microstructure_cache.clear()
        fake_sess = MagicMock()
        fake_sess.get.side_effect = RuntimeError("offline")
        m_1h = await ft.fetch_futures_microstructure_async(fake_sess, "SOL/USDT", "BUY", df=df_1h_cvd, closed_only=True)
        m_15 = await ft.fetch_futures_microstructure_async(fake_sess, "SOL/USDT", "BUY", df=df_15_cvd, closed_only=True)
        self.assertGreater(m_1h["cvd_metrics"]["delta_pct"], 0.0)
        self.assertLess(m_15["cvd_metrics"]["delta_pct"], 0.0)

        df_flat = pd.DataFrame({
            "open": np.full(30, 100.0), "high": np.full(30, 100.0),
            "low": np.full(30, 100.0), "close": np.full(30, 100.0),
            "volume": np.full(30, 100.0),
        }, index=pd.date_range("2026-12-18 00:00", periods=30, freq="1h", tz="UTC"))
        ind_flat = ind._compute_indicators(df_flat.copy())
        self.assertAlmostEqual(float(ind_flat["rsi"].iloc[-1]), 50.0, places=4)
        self.assertEqual(tb._format_time("18-Dec 14:30 IST"), "18-Dec 14:30 IST")

        old_state = st._state_cache
        old_state_file = st.STATE_FILE
        try:
            with tempfile.TemporaryDirectory() as tmpd:
                st.STATE_FILE = os.path.join(tmpd, "sig_state.json")
                naive_recent = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                st._state_cache = {
                    "COOLDOWN|SOL/USDT|1H": naive_recent,
                    "SOL/USDT|1H_EMACross|BUY|2026-12-18T08:00:00+00:00": {"outcome": "PENDING"},
                }
                st._save()
                self.assertTrue(st.is_coin_on_cooldown("SOL/USDT", "1H", max_hours=1.0))
                self.assertFalse(st.is_already_sent("SOL/USDT", "1H_EMACross", "BUY", ""))
        finally:
            st._state_cache = old_state
            st.STATE_FILE = old_state_file

        with patch.dict(os.environ, {"ADMIN_API_SECRET": "sec_worker_123"}):
            for fn in (wd.api_test_account_handler, wd.api_demo_order_handler, wd.api_sync_positions_handler):
                resp = await fn(make_mocked_request("GET", "/api/admin-check"))
                self.assertEqual(resp.status, 401)

        # 15m vs 15M MARKET_CACHE lookup in get_symbol_tf_ema26_reclaim_snapshot & normalize_timeframe_tokens
        import market_cache as mc_reclaim
        prev_cache = dict(mc_reclaim.MARKET_CACHE)
        try:
            mc_reclaim.MARKET_CACHE["SOL/USDT"] = {
                "timeframes": {
                    "15m": {"two_bar_above_ema26": True, "two_bar_below_ema26": False},
                    "1H": {"two_bar_above_ema26": False, "two_bar_below_ema26": True},
                }
            }
            snap_15m = mc_reclaim.get_symbol_tf_ema26_reclaim_snapshot("SOLUSDT", tf_label="15M")
            self.assertEqual(snap_15m, {"two_bar_below_ema26": False, "two_bar_above_ema26": True})
            snap_15min = mc_reclaim.get_symbol_tf_ema26_reclaim_snapshot("SOLUSDT", tf_label="15min")
            self.assertEqual(snap_15min, {"two_bar_below_ema26": False, "two_bar_above_ema26": True})
            self.assertEqual(mc_reclaim.normalize_timeframe_tokens(["15M1H"]), ["15m", "1H"])
        finally:
            mc_reclaim.MARKET_CACHE.clear()
            mc_reclaim.MARKET_CACHE.update(prev_cache)


class TestStreamlinedMicroFeatures(unittest.TestCase):
    """Regression coverage for streamlined config/cache/state/executor/admin micro-features."""

    def test_config_and_symbol_guards(self):
        import config as cfg
        import market_cache as mc
        import fetcher as ft

        self.assertEqual(cfg.normalize_trade_side("LONG"), "BUY")
        self.assertEqual(cfg.normalize_trade_side("short"), "SELL")
        self.assertEqual(cfg.canon_tf_label("15min"), "15M")
        self.assertEqual(cfg.canon_tf_label("60m"), "1H")
        self.assertEqual(cfg.extract_base_asset("1000PEPEUSDT", strip_multiplier=True), "PEPE")
        self.assertIsInstance(cfg.is_weekend_trading_blocked(), bool)
        from unittest.mock import patch as _patch_wk
        with _patch_wk("config._is_sat_or_sun_utc_or_ist", return_value=False):
            self.assertFalse(cfg.is_weekend_trading_blocked("BTCUSDT"))
        self.assertFalse(cfg.is_allowed_trading_asset("AAPL/USDT"))
        self.assertFalse(cfg.is_allowed_trading_asset("PAXG/USDT"))
        self.assertTrue(cfg.is_allowed_trading_asset("XAU/USDT"))
        self.assertTrue(cfg.is_allowed_trading_asset("SOLUSDT"))

        # BAT / BAND must not match BA (Boeing); AUDIO must not match AUD fiat
        self.assertFalse(mc.is_stock_symbol("BAT/USDT"))
        self.assertFalse(mc.is_stock_symbol("BAND/USDT"))
        self.assertTrue(mc.is_stock_symbol("TSLA/USDT"))
        self.assertFalse(ft.is_non_crypto_futures_symbol("AUDIO/USDT"))
        self.assertTrue(ft.is_non_crypto_futures_symbol("AUD/USDT"))

        # Word-boundary TF normalization stops '24H' -> '4H' false match
        self.assertEqual(mc.normalize_timeframe_tokens(["24H", "15M1H"]), ["15m", "1H"])

    def test_nan_guards_and_btc_pulse_isolation(self):
        import signal_analyser as sa
        import market_cache as mc
        import numpy as np
        import pandas as pd
        from config import is_btc_symbol

        score_r, lbl_r = sa._rsi_score(float("nan"), "BUY")
        self.assertEqual(lbl_r, "RSI: N/A")
        self.assertEqual(score_r, 10)
        score_m, lbl_m = sa._macd_score(float("nan"), 1.0, "BUY")
        self.assertEqual(lbl_m, "MACD: N/A")

        self.assertFalse(is_btc_symbol("WBTC/USDT"))
        self.assertTrue(is_btc_symbol("BTCUSDT"))

        prev_cache = dict(mc.MARKET_CACHE)
        prev_pulse = dict(mc._BTC_PULSE)
        try:
            idx = pd.date_range("2026-12-18 00:00", periods=30, freq="1h", tz="UTC")
            df = pd.DataFrame({
                "open": np.linspace(100, 105, 30),
                "high": np.linspace(101, 106, 30),
                "low": np.linspace(99, 104, 30),
                "close": np.linspace(100, 105, 30),
                "volume": np.full(30, 100.0),
            }, index=idx)
            mc._BTC_PULSE.clear()
            mc._BTC_PULSE["sentinel"] = True
            mc.update_symbol_cache("WBTC/USDT", {"1H": df})
            self.assertEqual(mc._BTC_PULSE, {"sentinel": True})
        finally:
            mc.MARKET_CACHE.clear()
            mc.MARKET_CACHE.update(prev_cache)
            mc._BTC_PULSE.clear()
            mc._BTC_PULSE.update(prev_pulse)

    def test_state_normalization_and_reentry(self):
        import tempfile
        import state as st

        old_state = st._state_cache
        old_state_file = st.STATE_FILE
        try:
            with tempfile.TemporaryDirectory() as tmpd:
                st.STATE_FILE = os.path.join(tmpd, "sig_state.json")
                st._state_cache = {}
                st.mark_sent(
                    "BTCUSDT",
                    "1H",
                    "LONG",
                    "2026-12-18T10:00:00+00:00",
                    entry=100.0,
                    sl=95.0,
                    tp=110.0,
                )
                saved = st._load()
                self.assertEqual(len(saved), 1)
                rec = next(iter(saved.values()))
                self.assertGreater(float(rec.get("tp1", 0.0)), 100.0)

                st.set_post_sl_cooldown("1000PEPE/USDT", "BUY")
                on_cd, rem_m = st.is_post_sl_cooldown("PEPEUSDT", "LONG")
                self.assertTrue(on_cd)
                self.assertGreater(rem_m, 0.0)

                cand = {
                    "unique_key": "1H_EMACross",
                    "candle_ts": "2026-12-18T11:00:00+00:00",
                    "entry": 100.0,
                    "sl": 95.0,
                    "tp1": 110.0,
                    "tp2": 115.0,
                    "tp3": 120.0,
                    "tf": "1H",
                }
                k1 = st.record_shark_order_state("SOLUSDT", "BUY", cand, total_qty=1.0, filled_immediately=True)
                st_map = st._load()
                st_map[k1]["outcome"] = "SHARK_WIN"
                st_map[k1]["sent_at"] = "2026-12-18T10:00:00+00:00"
                st._save(st_map)
                k_reentry = st.record_shark_order_state("SOLUSDT", "BUY", cand, total_qty=2.0, filled_immediately=True)
                self.assertEqual(k1, k_reentry)
                self.assertEqual(st._load()[k_reentry]["outcome"], "PENDING")
                self.assertEqual(float(st._load()[k_reentry]["total_qty"]), 2.0)
                cand_next = dict(cand, candle_ts="2026-12-18T12:00:00+00:00")
                k2 = st.record_shark_order_state("SOLUSDT", "BUY", cand_next, total_qty=3.0, filled_immediately=True)
                self.assertNotEqual(k1, k2)
                self.assertEqual(st._load()[k2]["outcome"], "PENDING")
        finally:
            st._state_cache = old_state
            st.STATE_FILE = old_state_file

    def test_executor_indicators_and_telegram_helpers(self):
        import executor as ex
        import indicators as ind
        import telegram_bot as tb
        import pandas as pd
        import numpy as np

        self.assertAlmostEqual(ex._order_sl_price({"triggerPrice": "123.45"}), 123.45, places=4)
        self.assertAlmostEqual(ex._order_tp_price({"limitPrice": "234.50"}), 234.50, places=4)
        us_sec = ex.SharkExchangeExecutor._parse_any_ts_sec(1760000000000000)
        self.assertAlmostEqual(us_sec, 1760000000.0, places=2)

        idx = pd.date_range("2026-12-18 00:00", periods=40, freq="1h", tz="UTC")
        closes = np.concatenate([np.full(25, 100.0), np.linspace(100.0, 120.0, 15)])
        df_40 = pd.DataFrame({
            "open": closes,
            "high": closes * 1.01,
            "low": closes * 0.99,
            "close": closes,
            "volume": np.full(40, 500.0),
        }, index=idx)
        df_40 = ind._compute_indicators(df_40)
        cross_t = ind.find_last_crossover_time(df_40, "BUY", "9/26 EMA Cross")
        self.assertNotEqual(cross_t, "Unknown")
        self.assertEqual(ind.find_last_crossover_time(df_40.iloc[:15], "BUY"), "Unknown")

        plan = ind.evaluate_sl_protection_plan(
            direction="BUY",
            entry_price=100.0,
            risk_step=2.0,
            mark_price=102.0,
            live_sl_price=98.0,
            shock_ctx={"active": True, "direction": "SELL"},
            lock_ages={"_shock_be": 999.0},
        )
        shock_cands = [c for c in plan.get("candidates", []) if c.get("rule") == "shock_be"]
        self.assertEqual(len(shock_cands), 1)
        self.assertTrue(shock_cands[0]["state_updates"].get("be_hit"))

        sk_5m = tb._get_sort_key({"tf_label": "5M", "tf_states": {"1H": "bullish"}, "signal": "LONG"})
        sk_3m = tb._get_sort_key({"tf_label": "3M", "tf_states": {"1H": "bullish"}, "signal": "LONG"})
        self.assertLess(sk_5m, sk_3m)

    def test_channel_ban_persistence_and_admin_panel(self):
        import tempfile
        import channel_manager as cm
        import admin_panel as ap
        import user_prefs as up

        old_banned_file = cm.CHANNEL_BANNED_FILE
        old_banned_cache = cm._banned_cache
        old_alpha_banned = up.BANNED_FILE
        try:
            with tempfile.TemporaryDirectory() as tmpd:
                cm.CHANNEL_BANNED_FILE = os.path.join(tmpd, "channel_banned.json")
                cm._banned_cache = None
                up.BANNED_FILE = os.path.join(tmpd, "alpha_banned.json")
                cm.record_channel_ban("-1004332146822", "998877", username="tester", first_name="Tester")
                banned_all = cm.get_banned_channel_users()
                self.assertIn("998877", banned_all)
                msg, _kb = ap.build_banned_users_overview()
                self.assertIn("998877", msg)
                self.assertIn("EMA Scanner", msg)
                cm.remove_channel_ban("-1004332146822", "998877")
                self.assertNotIn("998877", cm.get_banned_channel_users())
        finally:
            cm.CHANNEL_BANNED_FILE = old_banned_file
            cm._banned_cache = old_banned_cache
            up.BANNED_FILE = old_alpha_banned


if __name__ == "__main__":
    unittest.main()
