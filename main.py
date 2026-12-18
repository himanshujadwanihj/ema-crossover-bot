import pandas as pd
import asyncio
import aiohttp
import logging
import os
import time
import warnings
from typing import Optional
# BUG #12 FIX: Suppress pandas/yfinance FutureWarning spam that clutters Railway logs
warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=pd.errors.PerformanceWarning if hasattr(pd.errors, 'PerformanceWarning') else FutureWarning)
BOT_START_TIME = time.time()
import json
import zoneinfo
from datetime import datetime, timezone, timedelta
from config import validate_config, SCAN_INTERVAL_MINUTES, TIMEFRAMES, MAX_PAIRS, clean_contract_symbol, TELEGRAM_CHAT_ID, TIMEZONE
from fetcher import get_top_pairs_by_volume, fetch_all_timeframes_async, fetch_ohlcv_async
from indicators import analyze_crossovers, get_trend_state, _compute_indicators, get_macro_structure, find_last_crossover_time, check_btc_volatility_shock
from state import (
    is_already_sent, mark_sent, get_all_signals, get_pending_trades, update_trade_outcome, 
    update_trade_progress, update_trade_sl, _parse_iso_dt, clear_all_cooldowns, clear_all_pending_backlogs,
    is_coin_on_cooldown, set_coin_cooldown, _make_key,
    get_last_trade_activity_ts, record_trade_activity_ts,
    get_last_inactivity_notice_ts, set_last_inactivity_notice_ts,
)
from telegram_bot import (
    send_startup_message, send_text_alert, format_price, queue_alert, flush_alerts, 
    start_telegram_bot_service, stop_telegram_bot_service, send_text_to_chat,
    send_market_inactivity_notice,
)
from executor import executor, round_price
from pullback_tracker import check_symbol_pullbacks, WATCHLIST, SPECIAL_LIST
from market_cache import update_symbol_cache

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("main")


def _to_utc_dt(ts):
    dt = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
    if hasattr(dt, "tzinfo"):
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    return pd.to_datetime(dt, utc=True)


def _ensure_indicators(df: pd.DataFrame) -> pd.DataFrame:
    if df is not None and "adx" in df.columns and "ema_26" in df.columns:
        return df
    return _compute_indicators(df)


async def run_startup_reconciliation(session: aiohttp.ClientSession, semaphore: asyncio.Semaphore):
    """
    1-Minute Startup Reconciliation & Offline Audit:
    When bot resumes after being stopped:
    1. Audits all pending/active paper positions and resting orders to see what happened offline.
    2. Checks for hits (TP1, TP2, TP3, SL) and 30-min expirations.
    3. Reconciles wallet balance, locked profits, and fees.
    4. Logs detailed breakdown and sends an admin notification.
    5. Waits the remaining time of 60 seconds for full order book and market data stabilization before scanning.
    """
    start_recon = time.time()
    logger.info("=" * 65)
    logger.info("🔄 BOT RESUMED: Starting 60-Second Offline Audit & Reconciliation...")
    logger.info("=" * 65)
    
    # 1. Resolve pending trades & paper wallet (ONLY if paper trading is enabled)
    from config import PAPER_TRADING_ENABLED
    from paper_trader import evaluate_paper_trades_async, load_wallet
    
    if PAPER_TRADING_ENABLED:
        w_before = load_wallet()
        active_before = len(w_before.get("active_positions", []))
        resting_before = len(w_before.get("resting_orders", []))
        closed_before = len(w_before.get("closed_trades", []))
        
        await resolve_pending_trades_async(session, semaphore)
        await evaluate_paper_trades_async(session, semaphore)
        
        w_after = load_wallet()
        active_after = len(w_after.get("active_positions", []))
        resting_after = len(w_after.get("resting_orders", []))
        closed_after = len(w_after.get("closed_trades", []))
        newly_closed = closed_after - closed_before
        
        logger.info(f"📊 RECONCILIATION AUDIT (PAPER):")
        logger.info(f"   • Active Positions: {active_before} -> {active_after}")
        logger.info(f"   • Current Balance:  ₹{w_after.get('balance', 0):,.2f} INR")
    else:
        # Hard purge any leftover paper state from persistent disk
        load_wallet()
        active_after = 0
        newly_closed = 0
    
    # Send one clean Telegram admin notification about the reconciliation
    try:
        from telegram_bot import send_text_to_chat
        from config import TELEGRAM_CHAT_ID
        import zoneinfo
        admin_chat = TELEGRAM_CHAT_ID or "771305593"
        time_str_recon = datetime.now(zoneinfo.ZoneInfo('Asia/Kolkata')).strftime('%d %b %Y, %I:%M %p IST')
        
        if PAPER_TRADING_ENABLED:
            recon_msg = (
                "🔄 <b>BOT RE-ACTIVATED & RECONCILED</b>\n\n"
                f"• Time: <b>{time_str_recon}</b>\n"
                f"• Mode: <b>PAPER TRADING (SIMULATION)</b>\n"
                f"• Active Positions: <b>{active_after}</b>\n"
                f"• Closed/Expired while offline: <b>{newly_closed}</b>\n"
                f"• Live Paper Balance: <b>₹{w_after.get('balance', 0):,.2f} INR</b>\n\n"
                "⏳ <i>Warming up feeds... Fresh live market scan starting in a few seconds.</i>"
            )
        else:
            from executor import executor
            shark_bal = await executor.get_wallet_balance_summary(session) if executor.is_configured() else ""
            pos_list = await executor.get_open_positions(session) if executor.is_configured() else []
            # Seed last real trade timestamp from live/closed Shark history so restarts preserve quiet-market timer
            try:
                latest_exch_ts = get_last_trade_activity_ts()
                for op in (pos_list or []):
                    for f_ts in ("updatedAt", "createdAt"):
                        dt_op = _parse_iso_dt(op.get(f_ts))
                        if dt_op and dt_op.timestamp() > latest_exch_ts:
                            latest_exch_ts = dt_op.timestamp()
                if executor.is_configured():
                    st_cl, closed_raw = await executor.primary.shark_get(session, "/v1/positions/CLOSED")
                    if st_cl == 200 and isinstance(closed_raw, list):
                        for cp in closed_raw[:15]:
                            for f_ts in ("createdAt", "updatedAt"):
                                dt_cp = _parse_iso_dt(cp.get(f_ts))
                                if dt_cp and dt_cp.timestamp() > latest_exch_ts:
                                    latest_exch_ts = dt_cp.timestamp()
                record_trade_activity_ts(latest_exch_ts if latest_exch_ts > 0 else BOT_START_TIME)
            except Exception as e_seed:
                logger.debug(f"Could not seed last trade activity timestamp: {e_seed}")
            recon_msg = (
                "🔄 <b>BOT RE-ACTIVATED & RECONCILED</b>\n\n"
                f"• Time: <b>{time_str_recon}</b>\n"
                f"• Mode: 🟢 <b>REAL LIVE TRADING (SHARK EXCHANGE)</b>\n"
                f"• Live Broker Positions: <b>{len(pos_list)}</b>\n"
                f"{shark_bal}\n\n"
                "⏳ <i>100% Target Engine Online. Zero paper simulation active.</i>"
            )
        await send_text_to_chat(admin_chat, recon_msg)
    except Exception as e_tg:
        logger.warning(f"Could not dispatch reconciliation Telegram alert: {e_tg}")


    # Ensure full 60 seconds warm-up before kicking off the first scan
    elapsed = time.time() - start_recon
    remain_sleep = max(0, 60.0 - elapsed)
    if remain_sleep > 0:
        logger.info(f"⏳ Market warm-up in progress ({remain_sleep:.1f}s remaining). Waiting before initial live scan...")
        await asyncio.sleep(remain_sleep)
    
    logger.info("✅ 60-Second Reconciliation Complete. Initiating Fresh Live Scan...")


async def resolve_pending_trades_async(session: aiohttp.ClientSession, semaphore: asyncio.Semaphore):
    # NOTE: evaluate_paper_trades_async is called by tp_monitor_worker every 5s.
    # Do NOT call it here again to avoid double-evaluation race conditions (Bug #4 fix).
    pending = get_pending_trades()
    if not pending:
        return
        
    for key, data in pending.items():
        try:
            parts = key.split("|")
            if len(parts) < 4: continue
            symbol = parts[0]
            direction = parts[2]
            
            from executor import is_us_stock_token
            if is_us_stock_token(symbol):
                update_trade_outcome(key, "SIGNAL_ONLY_US_STOCK")
                continue
            if symbol in ("XAU/USD", "XAG/USD", "CL/USD", "NATGAS/USD", "BZ/USD"):
                update_trade_outcome(key, "LEGACY_CFD_EXPIRED")
                continue
            # Filled live Shark trades are settled solely by Shark Exchange REST/order state, not Binance candle wicks
            if data.get("shark_order_placed") and data.get("limit_filled"):
                continue
            
            entry = data.get("entry")
            sl = data.get("sl")
            initial_sl = data.get("initial_sl") or sl
            tp = data.get("tp")
            tp1 = data.get("tp1") or tp
            tp2 = data.get("tp2") or data.get("tp3") or tp
            tp3 = tp2  # Backward compat alias
            if not entry or not sl or not tp1:
                update_trade_outcome(key, "INVALID")
                continue
                
            df = await fetch_ohlcv_async(session, symbol, "1h", 150, semaphore)
            if df is None or df.empty:
                continue
                
            sent_at_str = data.get("sent_at")
            if not sent_at_str: continue
            sent_at = _parse_iso_dt(sent_at_str)
            if not sent_at: continue
            
            limit_placed_at_str = data.get("limit_placed_at") or sent_at_str
            limit_placed_at = _parse_iso_dt(limit_placed_at_str) or sent_at

            # Use trade-specific limit expiry (45m for ETH 15M Tight Squeeze, 30m default elsewhere)
            limit_expire_mins = float(data.get("limit_expire_mins") or 30.0)
            limit_cutoff = limit_placed_at + timedelta(minutes=limit_expire_mins)

            limit_filled = data.get("limit_filled", False)
            limit_filled_at_str = data.get("limit_filled_at")
            limit_filled_at_dt = _parse_iso_dt(limit_filled_at_str) if limit_filled_at_str else None

            after_signal = df[df.index > sent_at]
            if after_signal.empty:
                continue
                
            risk = abs(entry - initial_sl)
            if risk == 0: risk = entry * 0.01

            raw_tp1 = float(data.get("tp1")) if data.get("tp1") is not None else None
            raw_tp2 = float(data.get("tp2") or data.get("tp3")) if (data.get("tp2") is not None or data.get("tp3") is not None) else None

            if direction == "BUY":
                tp1 = raw_tp1 if (raw_tp1 and raw_tp1 > entry) else (entry + 1.5 * risk)
                tp2 = raw_tp2 if (raw_tp2 and raw_tp2 >= tp1) else tp1
                tp3 = tp2
            else:
                tp1 = raw_tp1 if (raw_tp1 and raw_tp1 < entry) else (entry - 1.5 * risk)
                tp2 = raw_tp2 if (raw_tp2 and raw_tp2 <= tp1) else tp1
                tp3 = tp2

            tp1_hit = data.get("tp1_hit", False)
            tp2_hit = data.get("tp2_hit", False)
            tp1_hit_at_str = data.get("tp1_hit_at")
            tp1_hit_at_dt = _parse_iso_dt(tp1_hit_at_str) if tp1_hit_at_str else None
            tp2_hit_at_str = data.get("tp2_hit_at")
            tp2_hit_at_dt = _parse_iso_dt(tp2_hit_at_str) if tp2_hit_at_str else None

            shark_order_placed = data.get("shark_order_placed", False)
            outcome = None
            final_price = initial_sl
            now_utc = datetime.now(timezone.utc)

            # REAL-TIME CLOCK 30-MIN EXPIRY CHECK (Does not wait for 1H candle to close!)
            def _pos_has_qty(p_obj):
                return bool(p_obj) and any(
                    abs(float(p_obj.get(k) or 0)) > 0
                    for k in ("quantity", "holdQty", "positionAmount", "amount", "size", "volume", "openQty", "posQty")
                )

            if not limit_filled:
                has_pos = False
                if shark_order_placed:
                    from executor import executor
                    pos = await executor.get_open_position(session, symbol)
                    if _pos_has_qty(pos):
                        has_pos = True
                        limit_filled = True
                        update_trade_progress(key, limit_filled=True, limit_filled_at=now_utc.isoformat())
                        # CRITICAL FIX: Place TPs immediately on restart-detected fill
                        # (candle loop will skip fill-check since limit_filled=True — TPs must be placed HERE)
                        if tp1 and tp2:
                            from executor import executor as _exec_tp
                            await _exec_tp.place_tp_limits(session, symbol, direction, entry, tp1, tp2, initial_sl=initial_sl)

                if not has_pos and now_utc > limit_cutoff:
                    outcome = "CANCELLED_UNFILLED"
                    from executor import executor as _exec
                    await _exec.cancel_all_open_orders(session, symbol)
                    update_trade_outcome(key, outcome)
                    from state import release_unfilled_cooldowns
                    release_unfilled_cooldowns(symbol)
                    continue

            for row in after_signal.itertuples(index=True):
                candle_dt = _to_utc_dt(row.Index)
                
                # Rule 1: Limit Order Fill Check (Candle fill ONLY for paper; live orders checked above via Shark API)
                if not limit_filled:
                    candle_touched = (not shark_order_placed) and (
                        (direction == "BUY" and row.low <= entry and candle_dt <= limit_cutoff)
                        or (direction == "SELL" and row.high >= entry and candle_dt <= limit_cutoff)
                    )
                    if candle_touched:
                        limit_filled = True
                        limit_filled_at_dt = candle_dt
                        limit_filled_at_str = candle_dt.isoformat()
                        update_trade_progress(key, limit_filled=True, limit_filled_at=limit_filled_at_str)
                    elif candle_dt > limit_cutoff:
                        outcome = "CANCELLED_UNFILLED"
                        if shark_order_placed:
                            from executor import executor as _exec
                            await _exec.cancel_all_open_orders(session, symbol)
                        break
                    else:
                        continue

                # Rule 4: 18-Hour Time-Based Expiration Gate (Paper simulation only; Shark live uses authoritative 20H timeout)
                fill_dt = limit_filled_at_dt or limit_placed_at
                expire_cutoff = fill_dt + timedelta(hours=18)
                if (not shark_order_placed) and candle_dt > expire_cutoff:
                    if tp2_hit:
                        outcome = "TP2_EXIT"
                    elif tp1_hit:
                        outcome = "BREAKEVEN"
                    else:
                        outcome = "EXPIRED_TIME"
                    final_price = row.close
                    break

                # For live Shark Exchange trades, do NOT simulate TP hits from Binance candle wicks.
                # Outcomes & Telegram alerts are strictly driven by actual Shark Exchange order fills.
                if shark_order_placed:
                    continue

                # Rule 3: Multi-Stage Partial Profit & Trailing SL Check (+0.4R Profit-Lock Engine)
                risk_dist = abs(entry - initial_sl) if (initial_sl and initial_sl != entry) else (entry * 0.015)
                profit_lock_sl = (entry + 0.40 * risk_dist) if direction == "BUY" else (entry - 0.40 * risk_dist)

                if tp2_hit and tp2_hit_at_dt is not None and candle_dt >= tp2_hit_at_dt:
                    cur_sl = tp1
                elif tp1_hit and tp1_hit_at_dt is not None and candle_dt >= tp1_hit_at_dt:
                    cur_sl = profit_lock_sl
                else:
                    cur_sl = data.get("cur_sl") or initial_sl

                if direction == "BUY":
                    # 1. Stop-Loss / Trailed SL Hit FIRST
                    if row.low <= cur_sl:
                        outcome = "TP2_EXIT" if tp2_hit else ("PROFIT_LOCK_WIN" if tp1_hit else "LOSS")
                        final_price = cur_sl
                        break

                    # 2. Check TP1 Hit (Unified 100% Full Exit at TP1)
                    if not tp1_hit and row.high >= tp1:
                        tp1_hit = True
                        tp2_hit = True
                        tp1_hit_at_dt = candle_dt
                        tp1_hit_at_str = tp1_hit_at_dt.isoformat()
                        update_trade_progress(key, tp1_hit=True, tp2_hit=True, new_sl=tp1, tp1_hit_at=tp1_hit_at_str, tp2_hit_at=tp1_hit_at_str)
                        outcome = "WIN"
                        final_price = tp1
                        break

                elif direction == "SELL":
                    # 1. Stop-Loss / Trailed SL Hit FIRST
                    if row.high >= cur_sl:
                        outcome = "TP2_EXIT" if tp2_hit else ("PROFIT_LOCK_WIN" if tp1_hit else "LOSS")
                        final_price = cur_sl
                        break

                    # 2. Check TP1 Hit (Unified 100% Full Exit at TP1)
                    if not tp1_hit and row.low <= tp1:
                        tp1_hit = True
                        tp2_hit = True
                        tp1_hit_at_dt = candle_dt
                        tp1_hit_at_str = tp1_hit_at_dt.isoformat()
                        update_trade_progress(key, tp1_hit=True, tp2_hit=True, new_sl=tp1, tp1_hit_at=tp1_hit_at_str, tp2_hit_at=tp1_hit_at_str)
                        outcome = "WIN"
                        final_price = tp1
                        break

            if not limit_filled and now_utc > limit_cutoff:
                outcome = "CANCELLED_UNFILLED"
                final_price = entry
                        
            if outcome:
                update_trade_outcome(key, outcome)
                if outcome == "CANCELLED_UNFILLED":
                    from state import release_unfilled_cooldowns
                    release_unfilled_cooldowns(symbol)
                # RISK CIRCUIT BREAKER: Only track if live auto-trading is NOT active.
                # (When live trading is active, executor.py is the 100% authoritative real broker source).
                from config import AUTO_TRADING_ENABLED
                if not AUTO_TRADING_ENABLED:
                    if outcome in ("SL", "LOSS"):
                        from state import record_trade_result, set_post_sl_cooldown
                        set_post_sl_cooldown(symbol, direction)
                        cb_trig, cb_st = record_trade_result(is_sl=True, symbol=symbol, pause_minutes=120, max_consecutive_sl=5)
                        if cb_trig:
                            from telegram_bot import send_circuit_breaker_alert
                            await send_circuit_breaker_alert(cb_st["paused_until"], cb_st["consecutive_sl_count"], symbol, pause_minutes=120)
                    elif outcome in ("WIN", "TP1", "TP2", "TP3"):
                        from state import record_trade_result
                        record_trade_result(is_sl=False, symbol=symbol)
                # Disabled cancel_all_open_orders: Shark natively cleans up POSITION-attached orders on close.
                # Note: Win & Loss outcome summary alerts and scoreboards disabled per user directive.
                # Only Crossover Signal Alert and Entry Hit Alert remain active.
        except Exception as e:
            logger.error(f"Error resolving {key}: {e}")

async def process_symbol_async(session, symbol, semaphore, tf_data=None, shock_ctx=None, tf_states=None, active_btc_pos_dir=None):
    try:
        from state import is_already_sent, mark_sent
        from pullback_tracker import SPECIAL_LIST
        from market_cache import is_commodity_symbol, is_stock_symbol
        in_crypto_shock = bool(
            shock_ctx and shock_ctx.get("active")
            and not is_commodity_symbol(symbol) and not is_stock_symbol(symbol)
        )
        
        if tf_data is None:
            tf_data = await fetch_all_timeframes_async(session, symbol, semaphore)
        if not tf_data: return 0

        # Weekend Analysis Suppression: Commodities & US Equities closed Sat/Sun; BTC & ETH analyze 7 days/week.
        from config import is_weekend_analysis_blocked, is_btc_symbol, is_btc_or_eth_symbol, is_eth_symbol
        if is_weekend_analysis_blocked(symbol):
            logger.info(f"WEEKEND ANALYSIS PAUSED: {symbol} skipped — commodities and US stocks closed on Saturday/Sunday.")
            return 0

        if tf_states is None:
            from telegram_bot import TF_ORDER
            tf_states = {l: get_trend_state(tf_data.get(l)) for l in TF_ORDER}
            
        signals_sent = 0
        sq_candidate = None

        macro_struct = "Unknown"
        if "1D" in tf_data:
            from indicators import get_macro_structure
            macro_struct = get_macro_structure(tf_data["1D"])
            
        from scanner_engines import (
            evaluate_1h_squeeze_and_t5_engine,
            evaluate_15m_runaway_chase_setup,
            evaluate_eth_15m_tight_squeeze_engine,
            evaluate_ema_crossover_engine,
            dispatch_btc_3m_scalp_alert,
        )

        # -- 0. DEDICATED SQUEEZE & T5 BOTTOM RECLAIM ENGINE (Completely decoupled from EMA Crossovers) --
        df_1h = tf_data.get("1H") if tf_data.get("1H") is not None else tf_data.get("1h")
        sq_candidate = await evaluate_1h_squeeze_and_t5_engine(
            session, symbol, df_1h, tf_data, tf_states, macro_struct, in_crypto_shock
        )

        # -- 0B. 15M 8H/4H-BREAKOUT RUNAWAY CHASE ENGINE (Wide 1H ATR SL, 2.2R) --
        rc_candidate = None
        df_15m_rc = tf_data.get("15M") if tf_data.get("15M") is not None else tf_data.get("15m")
        rc_meta = await evaluate_15m_runaway_chase_setup(
            session, symbol, df_1h, df_15m_rc, tf_data, tf_states, macro_struct, in_crypto_shock, shock_ctx
        )
        if rc_meta:
            rc_candidate = {
                "symbol": symbol,
                "is_runaway_chase": True,
                "is_30m_early": False,
                "tf_states": tf_states,
                "tf_label": "15M",
                **rc_meta,
            }

        # -- 0C. ETH-ONLY 15M TIGHT 12H SQUEEZE ENGINE (ETH_E7b: 45m Pullback Limit, 2.2R, No Auto-BE) --
        eth_15m_sq_cand = await evaluate_eth_15m_tight_squeeze_engine(
            session, symbol, df_15m_rc, tf_data, tf_states, macro_struct, in_crypto_shock, bool(sq_candidate)
        )

        # -- 1. EMA CROSSOVER ENGINE --
        all_crossover_candidates = []
        sq_alert_dir = None
        if sq_candidate:
            all_crossover_candidates.append(sq_candidate)
            if not sq_candidate.get("is_t5_bottom_long"):
                sq_alert_dir = str(sq_candidate.get("signal") or "").upper()
        if rc_candidate:
            all_crossover_candidates.append(rc_candidate)
        if eth_15m_sq_cand:
            all_crossover_candidates.append(eth_15m_sq_cand)

        all_crossover_candidates.extend(
            await evaluate_ema_crossover_engine(
                symbol,
                tf_data,
                tf_states,
                macro_struct,
                in_crypto_shock,
                active_btc_pos_dir=active_btc_pos_dir,
                sq_alert_dir=sq_alert_dir,
                record_quiet_event=record_quiet_scan_event,
            )
        )

        # -- 0D. BTC-ONLY 15M-TREND + 3M-CROSSOVER FULL-TRAIL ENGINE --
        if is_btc_symbol(symbol) and (not in_crypto_shock):
            try:
                from config import _is_sat_or_sun_utc_or_ist
                from indicators import evaluate_btc_3m_15m_setup
                if not _is_sat_or_sun_utc_or_ist():
                    df_3m_btc = tf_data.get("3M") if tf_data.get("3M") is not None else tf_data.get("3m")
                    df_15m_btc = tf_data.get("15M") if tf_data.get("15M") is not None else tf_data.get("15m")
                    df_1h_btc = tf_data.get("1H") if tf_data.get("1H") is not None else tf_data.get("1h")
                    res_3m = evaluate_btc_3m_15m_setup(df_3m_btc, df_15m_btc, df_1h=df_1h_btc, symbol=symbol)
                    if res_3m:
                        meta_3m = await dispatch_btc_3m_scalp_alert(
                            symbol, res_3m, df_3m_btc, tf_data, tf_states, macro_struct, all_crossover_candidates
                        )
                        if meta_3m:
                            all_crossover_candidates.append({
                                **res_3m,
                                "tp": res_3m["tp1"],
                                "aligned_count": meta_3m["aligned_count"],
                                "is_3_htf_aligned": meta_3m["is_3_htf_aligned"],
                                "is_special": meta_3m["is_special"],
                                "is_btc_3m_scalp": True,
                                "force_market": True,
                                "tf_label": "3M",
                                "tf_states": tf_states,
                                "unique_key": meta_3m["unique_key"],
                                "cross_type": meta_3m["cross_type"],
                                "rr2": res_3m["target_r"],
                            })
            except Exception as e_btc3m:
                logger.warning(f"BTC 15m+3m engine error for {symbol}: {e_btc3m}", exc_info=True)

        return all_crossover_candidates if all_crossover_candidates else None
    except Exception as e:
        logger.error(f"Error processing {symbol}: {e}")
        return None

async def scan_single_symbol_async(session, symbol, semaphore, shock_ctx=None):
    try:
        tf_data = await fetch_all_timeframes_async(session, symbol, semaphore)
        if not tf_data:
            return None

        # Pre-compute indicators once per fetched timeframe so downstream engines reuse the enriched DataFrames
        for k_tf, df_raw in list(tf_data.items()):
            if k_tf != "1H_raw" and isinstance(df_raw, pd.DataFrame) and len(df_raw) >= 5:
                tf_data[k_tf] = _compute_indicators(df_raw)
        if "1H" in tf_data:
            tf_data["1H_raw"] = tf_data["1H"]

        from indicators import get_trend_state
        from telegram_bot import TF_ORDER
        from market_cache import is_commodity_symbol, is_stock_symbol
        from config import is_weekend_analysis_blocked
        in_crypto_shock = bool(
            shock_ctx and shock_ctx.get("active")
            and not is_commodity_symbol(symbol) and not is_stock_symbol(symbol)
        )
        tf_states = {l: get_trend_state(tf_data.get(l)) for l in TF_ORDER}
        clean_sym = symbol.upper()
        is_super = any(m in clean_sym for m in ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "XAU", "GOLD"])
        weekend_blocked = is_weekend_analysis_blocked(symbol)

        # Run coiling radar, pullback scan, and crossover scan concurrently so radar API latency never delays trade signals
        async def _eval_radar():
            if in_crypto_shock or weekend_blocked:
                return None
            try:
                df_1h = tf_data.get("1H") if tf_data.get("1H") is not None else tf_data.get("1h")
                if df_1h is not None and len(df_1h) >= 25:
                    from fetcher import fetch_futures_microstructure_async
                    micro_radar = await fetch_futures_microstructure_async(session, symbol, signal=None, df=df_1h)
                    from indicators import evaluate_watchlist_coiling_candidate
                    eval_res = evaluate_watchlist_coiling_candidate(symbol, df_1h, micro_radar, tf_states, tf_label="1H", tf_data=tf_data)
                    if eval_res.get("eligible"):
                        logger.info(f"🎯 Verified 1H Watchlist Coiling Candidate: {symbol} ({eval_res['direction']}) | Score: {eval_res.get('coiling_score')} | Comp: {eval_res.get('compression_pct')}%")
                        return eval_res
            except Exception as e_rad:
                logger.debug(f"Watchlist coiling evaluation error for {symbol}: {e_rad}")
            return None

        # Update in-memory market cache for instant Telegram filtering
        try:
            from market_cache import update_symbol_cache
            update_symbol_cache(symbol, tf_data)
        except Exception as e:
            logger.debug(f"Cache update error for {symbol}: {e}")

        # WEEKEND SCANNING LOGIC (User Directive):
        # - BTC, ETH, Commodities, US Stock Tokens: BLOCKED on weekends
        # - All Binance Futures Altcoins: Fresh Crossovers
        # - Top Altcoins & Watchlist Coins: Fresh Crossovers AND Retests!
        from config import _is_sat_or_sun_utc_or_ist
        is_weekend = _is_sat_or_sun_utc_or_ist()

        from pullback_tracker import WATCHLIST, TOP_COINS, TOP_25_ALTS, ADDITIONAL_ALTS, check_symbol_pullbacks
        retest_allowed_coins = set(TOP_COINS + TOP_25_ALTS + ADDITIONAL_ALTS + WATCHLIST)
        is_retest_eligible = (not in_crypto_shock) and ((symbol in retest_allowed_coins) if is_weekend else True) and (not weekend_blocked)

        active_btc_pos_dir = None
        from config import is_btc_symbol as _is_btc_scan
        if _is_btc_scan(symbol):
            try:
                from executor import executor as _exec_btc
                if _exec_btc.is_configured():
                    _btc_p = await _exec_btc.get_open_position(session, symbol)
                    if _btc_p and abs(float(_btc_p.get("quantity") or _btc_p.get("positionAmount") or _btc_p.get("holdQty") or _btc_p.get("amount") or _btc_p.get("size") or 0)) > 0:
                        _raw_bd = str(_btc_p.get("positionType") or _btc_p.get("positionSide") or _btc_p.get("side") or "").upper()
                        active_btc_pos_dir = "BUY" if _raw_bd in ("LONG", "BUY") else "SELL"
            except Exception:
                pass

        async def _eval_pullbacks():
            if not is_retest_eligible:
                return None
            return await check_symbol_pullbacks(symbol, tf_data, session=session, active_btc_pos_dir=active_btc_pos_dir)

        radar_cand, retest_cand, crossover_cands = await asyncio.gather(
            _eval_radar(),
            _eval_pullbacks(),
            process_symbol_async(session, symbol, semaphore, tf_data=tf_data, shock_ctx=shock_ctx, tf_states=tf_states, active_btc_pos_dir=active_btc_pos_dir),
        )

        # Build unified trades list: deduplicate by (contract_symbol, direction) keeping highest-priority setup
        raw_cands = []
        if isinstance(crossover_cands, list):
            raw_cands.extend(crossover_cands)
        elif isinstance(crossover_cands, dict):
            raw_cands.append(crossover_cands)  # Backward compat
        if isinstance(retest_cand, list):
            raw_cands.extend(retest_cand)
        elif isinstance(retest_cand, dict):
            raw_cands.append(retest_cand)

        if active_btc_pos_dir and _is_btc_scan(symbol):
            for _it in raw_cands:
                if isinstance(_it, dict) and str(_it.get("tf_label") or "").upper() in ("1H", "1HR", "60M") and str(_it.get("signal") or "").upper() == active_btc_pos_dir:
                    _it["is_btc_continuation_trail"] = True

        # Preserve all same-symbol / same-direction candidates through scan so post-eligibility ranking
        # keeps valid HTF trend backups if a higher-RR breakout/squeeze setup fails eligibility filters.
        trade_cands = [item for item in raw_cands if isinstance(item, dict)]

        return {
            "trades": trade_cands,   # List of all candidates for this symbol
            "radar": radar_cand
        }
    except Exception as e:
        logger.error(f"Error scanning {symbol}: {e}")
        return None



# ─────────────────────────────────────────────────────────────────────────────
# SHARK-NATIVE TP MONITOR  (BULLETPROOF v2)
# Runs every 15s. Detects TP fills by counting remaining LIMIT reduceOnly orders.
# Key safety guarantees:
#   1. First-run seeds cache from LIVE data → zero false triggers on restart
#   2. Only fires trailing SL on genuine count DROP (prev→current transition)
#   3. Handles 3→1 jump (two TPs hit while bot was restarting)
#   4. Auto-heals missing TPs inline if position still open
#   5. SL check: if SL missing after TP1 hit, places it at CTC immediately
# ─────────────────────────────────────────────────────────────────────────────

_rejection_notified_cache = {}
INACTIVITY_NOTICE_INTERVAL_SECS = 9000  # 2.5 hours (2-3h quiet-market threshold)

_QUIET_SCAN_STATS = {
    "scans_completed": 0,
    "pairs_scanned": 0,
    "rejection_counts": {},
    "recent_samples": [],
}


def reset_quiet_scan_stats() -> None:
    _QUIET_SCAN_STATS["scans_completed"] = 0
    _QUIET_SCAN_STATS["rejection_counts"] = {}
    _QUIET_SCAN_STATS["recent_samples"] = []


def _categorize_rejection_reason(reason: str) -> str:
    rl = str(reason or "").lower()
    if "star" in rl or "confluence" in rl:
        return "low_stars"
    if "rsi" in rl or "score" in rl or "ai quality" in rl:
        return "rsi_or_score"
    if "micro-gate" in rl:
        return "btc_gate"
    if "shock" in rl:
        return "btc_shock"
    if "funding" in rl or "crowded" in rl:
        return "funding_shield"
    if "circuit breaker" in rl:
        return "circuit_breaker"
    if "directional limit" in rl or "already exists" in rl or "cap" in rl:
        return "risk_cap"
    return "other"


def record_quiet_scan_event(reason: str, sample: str = None) -> None:
    cat = _categorize_rejection_reason(reason)
    counts = _QUIET_SCAN_STATS["rejection_counts"]
    counts[cat] = int(counts.get(cat, 0)) + 1
    if sample:
        clean_s = str(sample).strip()
        samples = _QUIET_SCAN_STATS["recent_samples"]
        if clean_s and clean_s not in samples:
            samples.append(clean_s)
            if len(samples) > 4:
                del samples[0]


async def maybe_dispatch_inactivity_notice(
    session: aiohttp.ClientSession = None,
    now_ts: float = None,
    boot_ts: float = None,
    threshold_secs: float = INACTIVITY_NOTICE_INTERVAL_SECS,
) -> bool:
    """
    Shares a clear live market-condition update with users if no new trade has executed
    for > 2.5 hours (2-3h quiet threshold), repeating at most once every 2.5 hours.
    Skipped during Night Maintenance Window and first 120s boot warm-up.
    """
    from config import AUTO_TRADING_ENABLED, PAPER_TRADING_ENABLED, is_night_maintenance_window

    if not AUTO_TRADING_ENABLED or PAPER_TRADING_ENABLED:
        return False

    cur_ts = float(now_ts if now_ts is not None else time.time())
    cur_dt = datetime.fromtimestamp(cur_ts, tz=timezone.utc)
    if is_night_maintenance_window(cur_dt):
        return False

    start_ts = float(boot_ts if boot_ts is not None else BOT_START_TIME)
    if (cur_ts - start_ts) < 120.0:
        return False

    last_trade_ts = get_last_trade_activity_ts()
    ref_trade_ts = last_trade_ts if last_trade_ts > 0.0 else start_ts
    idle_secs = cur_ts - ref_trade_ts
    if idle_secs < threshold_secs:
        return False

    last_notice_ts = get_last_inactivity_notice_ts()
    if (cur_ts - last_notice_ts) < threshold_secs:
        return False

    open_pos_cnt = 0
    if session is not None and executor.is_configured():
        try:
            open_pos = await executor.get_open_positions(session)
            open_pos_cnt = len(open_pos) if isinstance(open_pos, list) else 0
        except Exception:
            open_pos_cnt = 0

    diag = {
        "idle_secs": idle_secs,
        "scans_completed": _QUIET_SCAN_STATS.get("scans_completed", 0),
        "pairs_scanned": _QUIET_SCAN_STATS.get("pairs_scanned", 0),
        "active_open_positions": open_pos_cnt,
        "rejection_counts": dict(_QUIET_SCAN_STATS.get("rejection_counts") or {}),
        "recent_samples": list(_QUIET_SCAN_STATS.get("recent_samples") or []),
    }
    try:
        delivered = await send_market_inactivity_notice(diag)
        if delivered:
            set_last_inactivity_notice_ts(cur_ts)
            reset_quiet_scan_stats()
            return True
    except Exception as e_inact:
        logger.warning(f"Failed sending market inactivity notice: {e_inact}")
    return False


async def notify_signal_rejection(symbol: str, signal: str, reason: str, cand: dict = None):
    """Notifies the user reliably via Telegram when a signal is rejected/filtered from Shark execution."""
    import html as _html
    cand = cand or {}
    uniq_k = str(cand.get("unique_key") or "signal")
    c_ts = str(cand.get("candle_ts") or "")
    stars = cand.get("aligned_count", 0)
    rsi_val = cand.get("rsi")
    entry_p = cand.get("entry")
    tf_lbl = str(cand.get("tf_label") or "")
    setup_lbl = str(cand.get("cross_type") or "")

    reason_str = str(reason or "Unspecified rejection reason")
    record_quiet_scan_event(reason_str, f"{symbol} {tf_lbl} {signal}".strip())
    if cand.get("silent_execution_only"):
        return
    dedup_key = f"{symbol}_{signal}_{uniq_k}_{c_ts}_{reason_str[:35]}"
    now_ts = time.time()

    # Prune old cache (> 2 hours)
    for k, ts in list(_rejection_notified_cache.items()):
        if now_ts - ts > 7200:
            _rejection_notified_cache.pop(k, None)

    if dedup_key in _rejection_notified_cache and (now_ts - _rejection_notified_cache[dedup_key] < 1800):
        return  # Deduplicated within 30 minutes

    safe_sym = _html.escape(str(symbol), quote=False)
    safe_sig = _html.escape(str(signal).upper(), quote=False)
    safe_reason = _html.escape(reason_str, quote=False)
    safe_setup = _html.escape(f"{setup_lbl} ({tf_lbl})".strip(), quote=False) if (setup_lbl or tf_lbl) else ""

    stars_str = f"{stars}/4 Stars" if stars > 0 else "Signal"
    rsi_str = f" | 📊 <b>RSI:</b> <code>{float(rsi_val):.1f}</code>" if rsi_val is not None else ""
    funding_val = cand.get("funding_pct")
    funding_str = f" | ⚡ <b>Funding:</b> <code>{funding_val:+.4f}%</code>" if funding_val is not None else ""
    if entry_p:
        try:
            from executor import to_shark_symbol, get_symbol_price_multiplier
            from telegram_bot import format_price
            sh_disp_sym = to_shark_symbol(symbol)
            disp_mult = get_symbol_price_multiplier(sh_disp_sym, float(entry_p))
            disp_val = float(entry_p) * disp_mult
            fmt_entry = format_price(disp_val, symbol=sh_disp_sym)
            disp_text = f"{fmt_entry} ({sh_disp_sym})" if disp_mult != 1.0 else fmt_entry
        except Exception:
            disp_text = str(entry_p)
        entry_str = f"\n🎯 <b>Signal Entry:</b> <code>{_html.escape(disp_text, quote=False)}</code>"
    else:
        entry_str = ""
    setup_line = f"\n📐 <b>Setup:</b> {safe_setup}" if safe_setup else ""

    score_val = cand.get("quality_score") or (cand.get("analysis") or {}).get("score")
    score_verdict = (cand.get("analysis") or {}).get("verdict")
    comps = (cand.get("analysis") or {}).get("components") or {}

    score_block = ""
    if score_val is not None:
        safe_verdict = _html.escape(str(score_verdict or ""), quote=False)
        comp_lines = ""
        if comps:
            comp_lines = (
                f"\n📊 <b>Score Breakdown:</b>\n"
                f"  • HTF Trend: <code>{comps.get('htf', 0)}/20</code> | RSI: <code>{comps.get('rsi', 0)}/20</code>\n"
                f"  • Volume Surge: <code>{comps.get('volume', 0)}/15</code> | ADX Trend: <code>{comps.get('adx', 0)}/15</code>\n"
                f"  • MACD: <code>{comps.get('macd', 0)}/10</code> | Candle Body: <code>{comps.get('body', 0)}/10</code>\n"
                f"  • Session: <code>{comps.get('session', 0)}/10</code>"
            )
        score_block = f"\n🧠 <b>AI Quality Score:</b> <code>{score_val}/100</code> ({safe_verdict}){comp_lines}"

    rl = reason_str.lower()
    if "maintenance" in rl:
        footer_note = "🌙 <i>Night Maintenance Window (12:30 AM–05:30 AM IST) active — zero new trades executed.</i>"
    elif "circuit breaker" in rl or "weekend" in rl:
        footer_note = "🛡️ <i>Scheduled risk protection pause active — capital preserved.</i>"
    elif "shark broker" in rl or "partial" in rl or "margin" in rl:
        footer_note = "⚠️ <i>Broker/Account execution error reported above — check account margin or order state.</i>"
    elif "already exists" in rl or "directional limit" in rl:
        footer_note = "🛡️ <i>Portfolio risk shield prevented duplicate or over-concentrated exposure.</i>"
    else:
        footer_note = "💡 <i>Low-probability or weak score setup filtered out to prevent unnecessary SL loss.</i>"

    msg = (
        f"🛡️ <b>SHARK AUTO-TRADE REJECTION NOTICE</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🪙 <b>Pair:</b> <code>{safe_sym}</code> [<b>{safe_sig}</b>]{setup_line}\n"
        f"⭐ <b>Confluence:</b> {stars_str}{rsi_str}{funding_str}{entry_str}{score_block}\n"
        f"🚫 <b>Execution Status:</b> Not Executed on Broker\n"
        f"📋 <b>Exact Reason:</b> {safe_reason}\n\n"
        f"{footer_note}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━"
    )
    try:
        from telegram_bot import send_text_to_chat
        from config import TELEGRAM_CHAT_ID
        target = str(TELEGRAM_CHAT_ID or "771305593").strip()
        sent = await send_text_to_chat(target, msg)
        if sent is not None:
            _rejection_notified_cache[dedup_key] = now_ts
            logger.info(f"Dispatched trade rejection notice for {symbol} [{signal}]: {reason_str}")
        else:
            logger.error(f"Telegram returned None dispatching rejection notice for {symbol} [{signal}]")
    except Exception as e_ntf:
        logger.error(f"Error dispatching rejection notice for {symbol}: {e_ntf}", exc_info=True)

_AUTO_FILTER_LOG_CACHE: dict[tuple, float] = {}


def _log_auto_filter_once(cand: dict, reason: str) -> None:
    """Logs auto-trade candidate filtering at INFO once per candle/reason window; repeats go to DEBUG."""
    sym = str(cand.get("symbol") or "")
    sig = str(cand.get("signal") or "")
    cts = str(cand.get("candle_ts") or "")
    key = (sym, sig, cts, str(reason or ""))
    now_t = time.time()
    if len(_AUTO_FILTER_LOG_CACHE) > 500:
        cutoff = now_t - 1800.0
        for k in [k0 for k0, ts in _AUTO_FILTER_LOG_CACHE.items() if ts < cutoff]:
            _AUTO_FILTER_LOG_CACHE.pop(k, None)
    if (now_t - _AUTO_FILTER_LOG_CACHE.get(key, 0.0)) >= 1800.0:
        _AUTO_FILTER_LOG_CACHE[key] = now_t
        logger.info(f"Auto-trade filtered candidate {sym} [{sig}]: {reason}")
    else:
        logger.debug(f"Auto-trade filtered candidate {sym} [{sig}]: {reason}")


_SAAS_CAND_FIELDS = (
    "symbol", "signal", "entry", "sl", "tp1", "tp2", "aligned_count",
    "adx", "entry_adx_1h", "is_choppy_entry", "is_runaway_chase", "is_special",
    "unique_key", "candle_ts", "quality_score", "auto_be_r", "atr_pct", "limit_expire_mins",
    "full_trail_mode", "trail_trigger_r", "trail_lock_r", "trail_gap_r", "target_r",
    "force_market", "is_btc_3m_scalp", "is_btc_continuation_trail", "tf_label",
)


def _serialize_saas_candidate(cand: dict) -> dict:
    return {k: cand[k] for k in _SAAS_CAND_FIELDS if k in cand}


async def _post_saas_fanout_async(session: aiohttp.ClientSession, url: str, secret: str, payload: dict) -> bool:
    try:
        async with session.post(
            url,
            json=payload,
            headers={"Authorization": f"Bearer {secret}"},
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            if resp.status >= 400:
                body = (await resp.text())[:200]
                logger.warning(f"SaaS fanout bridge HTTP {resp.status}: {body}")
                return False
            return True
    except Exception as e_fn:
        logger.warning(f"SaaS fanout bridge error: {e_fn}")
        return False


def schedule_saas_fanout_bridge(session: aiohttp.ClientSession, top_candidates: list, shock_ctx: Optional[dict] = None) -> Optional[asyncio.Task]:
    """Non-blocking fire-and-forget bridge forwarding ranked candidates to alphasniper-web SaaS tenants."""
    url = (os.getenv("SAAS_FANOUT_WEBHOOK_URL") or "").strip()
    secret = (os.getenv("ADMIN_API_SECRET") or "").strip()
    if not url or not secret or not top_candidates or session is None:
        return None
    payload = {
        "candidates": [_serialize_saas_candidate(c) for c in top_candidates if isinstance(c, dict)],
        "shock_ctx": dict(shock_ctx or {}),
    }
    return asyncio.create_task(_post_saas_fanout_async(session, url, secret, payload))


async def main_loop():
    validate_config()
    from state import clear_all_pending_backlogs
    purged_count = clear_all_pending_backlogs()
    logger.info("Preserving active signal cooldowns across startup to prevent duplicate alert spam.")
    
    # Start Telegram Interactive Bot Service (commands & interactive button filters)
    from telegram_bot import start_telegram_bot_service, stop_telegram_bot_service
    await start_telegram_bot_service()

    # Start AlphaCryptoSignals Dedicated Filter Bot Service
    try:
        from filter_bot import start_filter_bot_service
        await start_filter_bot_service()
    except Exception as e_fbot:
        logger.error(f"Failed to start filter_bot_service: {e_fbot}")
    

    # Start Live Web Dashboard & API server if PORT environment variable is provided
    port_env = os.getenv('PORT')
    if port_env:
        try:
            from web_dashboard import setup_web_app
            from aiohttp import web
            web_app = setup_web_app()
            runner = web.AppRunner(web_app)
            await runner.setup()
            site = web.TCPSite(runner, '0.0.0.0', int(port_env))
            await site.start()
            logger.info(f'AlphaSniper Live Web Dashboard & API server started on port {port_env}!')
        except Exception as e_port:
            logger.warning(f'Could not bind Web Dashboard to PORT {port_env}: {e_port}')
    semaphore = asyncio.Semaphore(20)
    
    ist_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
    now_ist_boot = datetime.now(timezone.utc).astimezone(ist_tz)
    today_boot_str = now_ist_boot.strftime("%Y-%m-%d")

    daily_file = "/data/daily_msgs.json" if os.path.isdir("/data") else "daily_msgs.json"
    _night_notified_date = None
    _morning_notified_date = None
    try:
        if os.path.exists(daily_file):
            with open(daily_file, 'r') as f:
                d = json.load(f)
                _night_notified_date = d.get('night')
                _morning_notified_date = d.get('morning')
    except: pass

    is_boot_night = (now_ist_boot.hour == 0 and now_ist_boot.minute >= 30) or (1 <= now_ist_boot.hour < 5) or (now_ist_boot.hour == 5 and now_ist_boot.minute < 30)
    # Do not suppress night notification on restart if it hasn't been sent to channels yet today

    
    logger.info("News Monitor Service PAUSED. Bot 100% focused on EMA Signals & Delta Exchange Algo.")
    try:
        import urllib.request
        server_ip = urllib.request.urlopen("https://api.ipify.org", timeout=5).read().decode("utf-8")
        logger.info(f"SERVER OUTBOUND PUBLIC IP: {server_ip}")
    except Exception as e_ip:
        logger.warning(f"Could not resolve server IP: {e_ip}")
    
    try:
        try:
            import certifi, ssl
            ssl_ctx = ssl.create_default_context(cafile=certifi.where())
            connector = aiohttp.TCPConnector(limit=100, limit_per_host=30, ttl_dns_cache=300, ssl=ssl_ctx)
        except Exception:
            connector = aiohttp.TCPConnector(limit=100, limit_per_host=30, ttl_dns_cache=300, ssl=False)
        async with aiohttp.ClientSession(connector=connector) as session:
            _algo_wd = {"last_scan_ok_ts": time.time(), "consec_scan_errors": 0, "last_stall_alert_ts": 0.0}

            async def _tp_monitor_step():
                logger.info("⚡ Fast TP/SL Monitor Worker STARTED (Polling every 5s for real-time exchange TP/SL hit alerts & order sweeps)")
                from executor import executor
                from paper_trader import evaluate_paper_trades_async, load_wallet, generate_strategy_lookout_card, notify_telegram
                from state import get_last_lookout_ts, set_last_lookout_ts
                last_lookout_time = get_last_lookout_ts()
                while True:
                    try:
                        await executor.sync_and_manage_live_orders(session)
                    except Exception as tp_err:
                        logger.error(f"TP Monitor Worker error: {tp_err}")

                    try:
                        now_wd = time.time()
                        from config import is_night_maintenance_window as _wd_night, is_weekend_trading_blocked as _wd_wknd
                        _in_pause = _wd_night() or _wd_wknd()
                        _scan_stale_sec = now_wd - _algo_wd["last_scan_ok_ts"]
                        if (not _in_pause) and (now_wd - BOT_START_TIME >= 600) and (
                            (_scan_stale_sec >= 600) or (_algo_wd["consec_scan_errors"] >= 3)
                        ):
                            if (now_wd - _algo_wd["last_stall_alert_ts"]) >= 900:
                                _algo_wd["last_stall_alert_ts"] = now_wd
                                from telegram_bot import send_text_to_chat
                                from config import TELEGRAM_CHAT_ID
                                _adm_wd = str(TELEGRAM_CHAT_ID or "771305593").strip()
                                await send_text_to_chat(
                                    _adm_wd,
                                    f"🚨 <b>ALGO SCANNER HEALTH ALERT</b>\n"
                                    f"<b>Last Completed Scan:</b> {int(_scan_stale_sec)}s ago\n"
                                    f"<b>Consecutive Scan Errors:</b> {_algo_wd['consec_scan_errors']}\n"
                                    f"<i>24/7 Watchdog detected stalled/failing market scan loop.</i>"
                                )
                    except Exception:
                        pass

                    from config import PAPER_TRADING_ENABLED
                    if PAPER_TRADING_ENABLED:
                        try:
                            await evaluate_paper_trades_async(session, semaphore)
                        except Exception as paper_err:
                            logger.error(f"Paper Trade Monitor error: {paper_err}")

                        # Regular Automated Strategy Lookout Update (Every 1 hour when trades are active)
                        now_t = time.time()
                        if now_t - last_lookout_time >= 3600 and (now_t - BOT_START_TIME >= 65):
                            try:
                                wallet = load_wallet()
                                if wallet.get("active_positions") or wallet.get("resting_orders"):
                                    card = await generate_strategy_lookout_card(session)
                                    await notify_telegram(card)
                                    logger.info("Dispatched regular hourly paper trading strategy lookout update.")
                                last_lookout_time = now_t
                                set_last_lookout_ts(now_t)
                            except Exception as e_look:
                                logger.error(f"Error sending regular paper lookout update: {e_look}")
                    else:
                        # REAL LIVE TRADING: Multi-Account Hourly Position Tracking Lookout Update
                        now_t = time.time()
                        if now_t - last_lookout_time >= 3600 and (now_t - BOT_START_TIME >= 65):
                            try:
                                if executor.is_configured():
                                    import zoneinfo
                                    from telegram_bot import build_hourly_live_lookout_cards, send_text_to_chat
                                    from config import TELEGRAM_CHAT_ID
                                    ist_h = zoneinfo.ZoneInfo("Asia/Kolkata")
                                    time_str_h = datetime.now(ist_h).strftime("%d %b %Y, %I:%M %p IST")

                                    admin_card, client_dispatches = await build_hourly_live_lookout_cards(session, time_str_h)
                                    admin_chat = str(TELEGRAM_CHAT_ID or "771305593").strip()
                                    await send_text_to_chat(admin_chat, admin_card)
                                    logger.info("Dispatched multi-account hourly real live trading lookout update to Admin Telegram.")

                                    for client_chat, client_card in client_dispatches:
                                        try:
                                            await send_text_to_chat(client_chat, client_card)
                                            logger.info(f"Dispatched personal hourly lookout update to client chat {client_chat}.")
                                        except Exception as e_cli:
                                            logger.error(f"Error sending personal hourly lookout to {client_chat}: {e_cli}")
                                last_lookout_time = now_t
                                set_last_lookout_ts(now_t)
                            except Exception as e_live_look:
                                logger.error(f"Error sending regular live lookout update: {e_live_look}", exc_info=True)

                    await asyncio.sleep(5)

            async def tp_monitor_worker():
                while True:
                    try:
                        await _tp_monitor_step()
                    except asyncio.CancelledError:
                        raise
                    except BaseException as wd_fatal:
                        logger.critical(f"TP Monitor Supervisor caught fatal crash — restarting in 5s: {wd_fatal}", exc_info=True)
                        await asyncio.sleep(5)

            asyncio.create_task(tp_monitor_worker())
            from config import PAPER_TRADING_ENABLED as _ledger_paper_flag
            if not _ledger_paper_flag:
                from web_dashboard import ledger_sync_worker_loop
                asyncio.create_task(ledger_sync_worker_loop(session))
            from message_sync import start_deletion_sync_watcher
            asyncio.create_task(start_deletion_sync_watcher())

            last_dashboard_update_time = 0
            # MINOR #4 FIX: Load daily_digest_sent_today from daily_file to survive restarts
            daily_digest_sent_today = False
            try:
                if os.path.exists(daily_file):
                    with open(daily_file, 'r') as _f:
                        _d = json.load(_f)
                        _digest_date = _d.get('digest')
                        if _digest_date == now_ist_boot.strftime("%Y-%m-%d") and now_ist_boot.hour == 22:
                            daily_digest_sent_today = True
            except Exception:
                pass

            # 1-Minute Startup Reconciliation & Offline Audit on Resume
            await run_startup_reconciliation(session, semaphore)
            last_resolve_pending_t = 0.0

            while True:
                if os.path.exists("STOP_BOT.flag"):
                    logger.warning("STOP_BOT.flag detected! Emergency Stop Switch triggered. Exiting main scanner loop.")
                    break
                try:
                    now_ist = datetime.now(timezone.utc).astimezone(ist_tz)
                    today_str = now_ist.strftime("%Y-%m-%d")
                    # USER DIRECTIVE: Night Maintenance Pause (12:30 AM to 05:30 AM IST) strictly enforced
                    from config import is_night_maintenance_window
                    is_night_pause = is_night_maintenance_window(datetime.now(timezone.utc))
                    
                    # Resolve pending trades at most once per 60s (1H evaluation; live TPs monitored every 5s in tp_monitor_worker)
                    now_resolve_t = time.time()
                    if now_resolve_t - last_resolve_pending_t >= 60.0:
                        await resolve_pending_trades_async(session, semaphore)
                        last_resolve_pending_t = now_resolve_t
                    
                    if is_night_pause:
                        if _night_notified_date != today_str:
                            from telegram_bot import send_text_to_chat
                            from config import TELEGRAM_CHAT_ID, TELEGRAM_SIGNAL_CHANNEL_ID, TELEGRAM_SCANNER_CHANNEL_ID
                            night_msg = (
                                "🌙 <b>NIGHT MAINTENANCE PAUSE</b>\n\n"
                                "Scanner is currently taking a break for the night. New signals will resume automatically at 5:30 AM IST.\n\n"
                                "Rest well, snipers! ☀️"
                            )
                            # Broadcast to both channels and Personal DM
                            broadcast_targets = list(dict.fromkeys([
                                TELEGRAM_SIGNAL_CHANNEL_ID or "-1004463573705",
                                TELEGRAM_SCANNER_CHANNEL_ID or "-1004332146822",
                                TELEGRAM_CHAT_ID or "771305593"
                            ]))
                            for ch_id in broadcast_targets:
                                if ch_id:
                                    try:
                                        await send_text_to_chat(str(ch_id), night_msg)
                                    except Exception as e_ch:
                                        logger.error(f"Failed to send night pause to {ch_id}: {e_ch}")
                            _night_notified_date = today_str
                            try:
                                with open(daily_file, 'w') as f:
                                    json.dump({'morning': _morning_notified_date, 'night': _night_notified_date}, f)
                            except: pass
                        logger.info(f"Night Maintenance Pause Window ({now_ist.strftime('%H:%M IST')} - 12:30 AM to 05:30 AM IST). Resolving active trades only; new signal scanning paused.")
                    else:
                        if _morning_notified_date != today_str and ((now_ist.hour == 5 and now_ist.minute >= 30) or now_ist.hour == 6):
                            from telegram_bot import send_text_to_chat
                            from config import TELEGRAM_CHAT_ID, TELEGRAM_SIGNAL_CHANNEL_ID, TELEGRAM_SCANNER_CHANNEL_ID
                            morning_msg = "☀️ <b>GOOD MORNING! SCANNER ACTIVE</b>\n\nNight maintenance complete. The 1-minute sniper is now hunting for fresh Crossovers & Retests."
                            broadcast_targets = list(dict.fromkeys([
                                TELEGRAM_SIGNAL_CHANNEL_ID or "-1004463573705",
                                TELEGRAM_SCANNER_CHANNEL_ID or "-1004332146822",
                                TELEGRAM_CHAT_ID or "771305593"
                            ]))
                            for ch_id in broadcast_targets:
                                if ch_id:
                                    try:
                                        await send_text_to_chat(str(ch_id), morning_msg)
                                    except Exception as e_ch:
                                        logger.error(f"Failed to send morning active to {ch_id}: {e_ch}")
                            _morning_notified_date = today_str
                            try:
                                with open(daily_file, 'w') as f:
                                    json.dump({'morning': _morning_notified_date, 'night': _night_notified_date}, f)
                            except: pass
                            
                        # BTC Volatility Shock Shield Check (Protects crypto from whipsaws; allows clean-cascade 15M Chaser)
                        is_shock_active, shock_rem = await check_btc_volatility_shock(session, semaphore)
                        from indicators import get_btc_shock_context
                        shock_ctx = get_btc_shock_context()
                        if is_shock_active:
                            if shock_ctx.get("is_clean_cascade"):
                                logger.warning(f"⚡ BTC CLEAN CASCADE SHOCK ({shock_ctx.get('direction')}, {shock_rem:.1f}m rem). Regular alts paused; cascade-aligned 15M Runaway Chaser enabled (capped).")
                            else:
                                logger.warning(f"🛑 BTC WHIPSAW SHOCK ({shock_rem:.1f}m rem). Altcoins paused; commodities/stocks scanning normally...")

                        # RISK CIRCUIT BREAKER: 5 consecutive SLs/BEs -> Pause for 2 hours (120m)
                        from state import is_trading_paused
                        is_cb_paused, cb_rem_secs, cb_reason = is_trading_paused()
                        if is_cb_paused:
                            logger.warning(f"⏸️ CIRCUIT BREAKER ACTIVE: {cb_reason} ({cb_rem_secs/60:.1f}m remaining). Skipping scan cycle...")
                            record_quiet_scan_event("Circuit Breaker Pause")
                            await maybe_dispatch_inactivity_notice(session)
                            await asyncio.sleep(20)
                            continue
                        
                        logger.info("Starting Multi-Crossover scan...")
                        start_t = datetime.now()
                        
                        from pullback_tracker import WATCHLIST, SPECIAL_LIST, COMMODITIES, US_EQUITIES
                        from fetcher import get_top_pairs_by_volume
                        
                        # WEEKEND TRADING RULE:
                        # Commodities (Gold, Silver, Oil, Natgas) & US Equities are CLOSED on Sat & Sun.
                        # Strictly zero commodity or stock scanning/signals on weekends!
                        from config import _is_sat_or_sun_utc_or_ist
                        is_weekend = _is_sat_or_sun_utc_or_ist()

                        from config import US_STOCK_TOKENS
                        stock_symbols_set = {f"{tok}/USDT" for tok in US_STOCK_TOKENS}
                        # Include bare stock tickers on Binance Futures
                        stock_symbols_set.update({"INTC/USDT", "AMD/USDT", "BABA/USDT", "DIS/USDT", "PYPL/USDT", "BA/USDT", "XOM/USDT", "SOXL/USDT", "SNDK/USDT"})

                        if is_weekend:
                            COMMODITIES_LIST = []
                            US_STOCKS_LIST = []
                            # Exclude all commodities and US stocks from active scan on weekends (BTC and ETH are active 24/7)
                            weekend_blocked_assets = set(COMMODITIES + US_EQUITIES + list(stock_symbols_set) + ["XAUT/USDT", "XAG/USDT", "NATGAS/USDT", "CL/USDT"])
                        else:
                            # USER DIRECTIVE: Commodities Active — Gold strictly XAU/USDT (Binance Futures XAUUSDT; OANDA XAU/USD disabled)
                            COMMODITIES_LIST = [
                                "XAU/USDT", "NATGAS/USDT", "CL/USDT", "XAG/USDT"
                            ]
                            # US Equity Tokens (Binance Spot 24/7 feeds + yfinance fallback): Active all weekdays
                            US_STOCKS_LIST = [
                                "NVDAB/USDT", "TSLAB/USDT", "MSTRB/USDT", "AAPLB/USDT",
                                "AMZNB/USDT", "METAB/USDT", "MSFTB/USDT", "GOOGLB/USDT",
                                "SPYB/USDT", "QQQB/USDT", "COIN/USDT", "AMD/USDT"
                            ]
                            weekend_blocked_assets = set()
                        
                        # ── USER-DEFINED WEEKDAY vs WEEKEND SCANNING RULES ──
                        # 1. Mon - Fri: ONLY Top 25 Crypto coins + Commodities (Active) + US Equity Tokens (15).
                        # 2. Sat - Sun (Weekend): ALL Binance Futures coins EXCEPT BTC, ETH, Commodities, and US Equity Tokens.
                        all_futures_pairs = get_top_pairs_by_volume(top_n=None)
                        if not all_futures_pairs: all_futures_pairs = []

                        commodities_set = {"XAU/USDT", "XAUT/USDT", "XAG/USDT", "NATGAS/USDT", "CL/USDT", "BZ/USDT", "OIL/USDT"}

                        from fetcher import is_non_crypto_futures_symbol
                        if not is_weekend:
                            # Mon - Fri: ONLY Top 25 Crypto + Commodities + US Equities
                            # User Directive: PAXG is strictly stopped / blocked. Gold trading is strictly XAUUSDT.
                            top_25_crypto = [
                                sym for sym in all_futures_pairs
                                if sym not in stock_symbols_set
                                and sym not in commodities_set
                                and not is_non_crypto_futures_symbol(sym)
                            ][:25]
                            active_pairs = list(dict.fromkeys(top_25_crypto + COMMODITIES_LIST + US_STOCKS_LIST))
                        else:
                            # Sat - Sun: ALL Binance Futures + BTC & ETH (Commodities & US Equities remain CLOSED)
                            weekend_blocked = commodities_set.union(stock_symbols_set)
                            active_pairs = [
                                sym for sym in all_futures_pairs
                                if sym not in weekend_blocked
                                and not is_non_crypto_futures_symbol(sym)
                            ]
                            # Explicitly ensure BTC and ETH are scanned on weekends
                            for major in ["BTC/USDT", "ETH/USDT"]:
                                if major not in active_pairs:
                                    active_pairs.insert(0, major)
                        
                        if is_shock_active and not shock_ctx.get("is_clean_cascade"):
                            # Engine-level in_crypto_shock pauses regular crossovers, 1H squeezes, pullbacks,
                            # and non-cascade runaway chases while keeping T5 Daily-Bottom Reclaim live for crypto.
                            logger.debug("BTC whipsaw shock active — crypto restricted to T5 Daily-Bottom Reclaim only.")

                        from market_cache import refresh_btc_pulse_async
                        await refresh_btc_pulse_async(session, semaphore)

                        tasks = [scan_single_symbol_async(session, sym, semaphore, shock_ctx=shock_ctx) for sym in active_pairs]
                        results = await asyncio.gather(*tasks)

                        # ═════════════════════════════════════════════════════════════════════════════
                        # 1. IMMEDIATE LIVE TRADE EXECUTION (ZERO DELAY PRIORITY)
                        # User Directive: First order execution on exchange, then Telegram sharing!
                        # ═════════════════════════════════════════════════════════════════════════════
                        raw_candidates = []
                        for r in results:
                            if isinstance(r, dict):
                                for cand in r.get("trades", []):
                                    if isinstance(cand, dict):
                                        raw_candidates.append(cand)
                                # Backward compat: handle old "trade" key if any
                                if isinstance(r.get("trade"), dict):
                                    raw_candidates.append(r["trade"])
                        if raw_candidates:
                            from executor import executor
                            async def _check_auto_trade_eligibility(c):
                                from scanner_engines import evaluate_auto_trade_eligibility
                                return await evaluate_auto_trade_eligibility(session, c)

                            async def _eval_elig_safe(cand_item):
                                try:
                                    return await _check_auto_trade_eligibility(cand_item)
                                except Exception as e_elig:
                                    logger.error(f"Error checking auto-trade eligibility for {cand_item.get('symbol')}: {e_elig}", exc_info=True)
                                    return False, f"Eligibility check error: {e_elig}"

                            elig_results = await asyncio.gather(*[_eval_elig_safe(c) for c in raw_candidates])
                            eligible_candidates = []
                            rejected_candidates = []
                            for c, (is_ok, reason) in zip(raw_candidates, elig_results):
                                if is_ok:
                                    eligible_candidates.append(c)
                                else:
                                    rejected_candidates.append((c, reason))

                            from market_cache import _canon_conflict_symbol
                            eligible_sym_dirs = {
                                (_canon_conflict_symbol(c.get("symbol", "")), str(c.get("signal", "")).upper())
                                for c in eligible_candidates
                                if isinstance(c, dict)
                            }
                            for c, reason in rejected_candidates:
                                _log_auto_filter_once(c, reason)
                                from executor import is_us_stock_token, is_unsupported_shark_contract, to_shark_symbol
                                from config import is_weekend_trading_blocked
                                from state import update_trade_outcome, _make_key
                                rej_sym = c.get("symbol", "")
                                if (_canon_conflict_symbol(rej_sym), str(c.get("signal", "")).upper()) in eligible_sym_dirs:
                                    continue
                                if is_us_stock_token(rej_sym):
                                    st_k = _make_key(rej_sym, c.get("unique_key"), c.get("signal"), c.get("candle_ts"))
                                    update_trade_outcome(st_k, "SIGNAL_ONLY_US_STOCK")
                                elif is_weekend_trading_blocked(rej_sym) or "weekend" in str(reason).lower():
                                    st_k = _make_key(rej_sym, c.get("unique_key"), c.get("signal"), c.get("candle_ts"))
                                    update_trade_outcome(st_k, "SIGNAL_ONLY_WEEKEND")
                                elif is_unsupported_shark_contract(to_shark_symbol(rej_sym)):
                                    st_k = _make_key(rej_sym, c.get("unique_key"), c.get("signal"), c.get("candle_ts"))
                                    update_trade_outcome(st_k, "SIGNAL_ONLY_UNSUPPORTED")
                                else:
                                    await notify_signal_rejection(rej_sym, c.get("signal"), reason, cand=c)

                            if eligible_candidates:
                                from market_cache import resolve_symbol_direction_conflicts
                                eligible_candidates = resolve_symbol_direction_conflicts(eligible_candidates, log_conflicts=True)

                            if eligible_candidates and not executor.is_configured():
                                from config import PAPER_TRADING_ENABLED
                                if not PAPER_TRADING_ENABLED:
                                    for c_unconf in eligible_candidates:
                                        await notify_signal_rejection(
                                            c_unconf.get("symbol"),
                                            c_unconf.get("signal"),
                                            "Auto-Trading Disabled or Shark Exchange API keys not configured.",
                                            cand=c_unconf,
                                        )

                            if eligible_candidates and executor.is_configured():
                                from executor import clean_contract_symbol
                                TIER_1_SUPER_MAJORS = {"BTC", "ETH", "SOL", "BNB", "XAUT", "XAU", "XAG", "CL", "OIL", "COPPER", "BRONZE", "HG"}
                                TIER_2_MAJOR_ALTS   = {"AVAX", "LINK", "SUI", "NEAR", "ADA", "DOT", "LTC", "BCH", "ARB", "AAVE", "XRP", "DOGE", "SHIB", "TRX"}

                                # Ranking Formula (3-Tier Coin Classification First):
                                # Tier 3: Super Majors (BTC, ETH, SOL, BNB, XAUT)
                                # Tier 2: High Volume Major Alts (AVAX, LINK, SUI, NEAR, ARB, AAVE, etc.)
                                # Tier 1: Standard Altcoins (UNI, POL, RENDER, JUP, etc.)
                                def _coin_tier_rank(c):
                                    sym_clean = clean_contract_symbol(c.get("symbol", ""))
                                    if sym_clean in TIER_1_SUPER_MAJORS or c.get("is_special"):
                                        tier = 3
                                    elif sym_clean in TIER_2_MAJOR_ALTS:
                                        tier = 2
                                    else:
                                        tier = 1

                                    from market_cache import candidate_priority_score as _cand_prio
                                    return (tier, *_cand_prio(c))

                                eligible_candidates.sort(key=_coin_tier_rank, reverse=True)
                                
                                # USER DIRECTIVE: Portfolio cap removed completely — execute ALL eligible setups without limit
                                top_candidates = eligible_candidates
                                from indicators import is_choppy_adx_regime
                                from market_cache import get_symbol_1h_adx_snapshot
                                for _c in top_candidates:
                                    _a1, _ap = get_symbol_1h_adx_snapshot(_c.get("symbol", ""))
                                    _e_adx = _a1 if _a1 is not None else _c.get("adx")
                                    _c["entry_adx_1h"] = _e_adx
                                    _c["is_choppy_entry"] = is_choppy_adx_regime(adx1=_a1, adx1_prev=_ap, entry_adx=_e_adx)
                                schedule_saas_fanout_bridge(session, top_candidates, shock_ctx=shock_ctx)
                                logger.info(f"🏆 ALL {len(top_candidates)} ELIGIBLE SETUP(S) SELECTED FOR SHARK EXECUTION (No portfolio cap).")
                                batch_submitted_by_dir = {"BUY": [], "SELL": []}
                                batch_touched_shark_syms = set()
                                shock_crypto_executed = 0
                                for cand in top_candidates:
                                    sym = cand["symbol"]
                                    sig = cand["signal"]
                                    stars = cand.get("aligned_count", 0)
                                    from executor import to_shark_symbol
                                    cand_shark_sym = to_shark_symbol(sym)
                                    if cand_shark_sym in batch_touched_shark_syms:
                                        logger.debug(f"Skipping same-batch alias/duplicate for {sym} ({cand_shark_sym})")
                                        continue
                                    from market_cache import is_commodity_symbol, is_stock_symbol
                                    is_cand_exempt_shock = is_commodity_symbol(sym) or is_stock_symbol(sym)

                                    # USER DIRECTIVE: Same coin continuation trailing guard
                                    # If an active open position already exists in the SAME direction, pass to executor to trail SL & TP forward!
                                    # If opposite direction or duplicate resting entry order exists, shield to avoid duplicate exposure.
                                    active_pos = await executor.get_open_position(session, sym)
                                    is_same_dir_continuation = False
                                    if active_pos:
                                        pos_qty = abs(float(active_pos.get("quantity") or active_pos.get("positionAmount") or 0))
                                        if pos_qty > 0:
                                            pos_dir_raw = str(active_pos.get("positionType") or active_pos.get("positionSide") or active_pos.get("side") or "").upper()
                                            pos_dir = "BUY" if pos_dir_raw in ("LONG", "BUY") else "SELL"
                                            sig_dir = "BUY" if str(sig).upper() in ("BUY", "LONG") else "SELL"
                                            if pos_dir == sig_dir:
                                                is_same_dir_continuation = True

                                    # BTC Shock Basket Cap: max 2 crypto chases per cycle during clean cascade (matching 2-slot cap), 1 otherwise
                                    if is_shock_active and not is_cand_exempt_shock and not is_same_dir_continuation:
                                        is_clean_cascade_cycle = bool(shock_ctx and shock_ctx.get("is_clean_cascade"))
                                        shock_cycle_cap = 2 if is_clean_cascade_cycle else 1
                                        if shock_crypto_executed >= shock_cycle_cap:
                                            cap_reason = f"BTC Volatility Shock Cap: max {shock_cycle_cap} crypto chase(s) per cycle to prevent simultaneous SLs."
                                            logger.info(f"Skipping {sym} — {cap_reason}")
                                            await notify_signal_rejection(sym, sig, cap_reason, cand=cand)
                                            continue

                                    # USER DIRECTIVE: Separate Asset-Class Directional Risk Slots:
                                    # - BTC: No direction cap (exempt from same-direction slot limit per directive)
                                    # - Crypto: max 5 same-direction at-risk trades (tightened to 2 during BTC Shock or 15M Runaway)
                                    # - Commodities (XAU/XAG/CL/NATGAS/BZ): max 2 same-direction at-risk trades, tracked independently
                                    # Breakeven / Profit-Lock positions remain Zero-Risk & exempt.
                                    from config import is_btc_symbol
                                    if cand.get("is_btc_continuation_trail") and not is_same_dir_continuation:
                                        logger.info(f"Skipping {sym} — BTC continuation trail signal skipped because open position closed.")
                                        continue
                                    cand_dir = "BUY" if str(sig).upper() in ("BUY", "LONG") else "SELL"
                                    is_comm_slot = is_commodity_symbol(sym)
                                    if is_btc_symbol(sym):
                                        slot_cap = 999
                                        slot_info = {"allowed": True, "at_risk_count": 0, "at_risk_syms": [], "breakeven_syms": [], "reason": "OK (BTC Exempt)"}
                                        blocked_acc_names = []
                                    else:
                                        slot_cap = 2 if (is_comm_slot or (is_shock_active and not is_cand_exempt_shock) or cand.get("is_runaway_chase")) else 5
                                        slot_info = await executor.get_directional_risk_slots(
                                            session,
                                            signal=sig,
                                            max_at_risk=slot_cap,
                                            batch_submitted_syms=batch_submitted_by_dir[cand_dir],
                                            symbol=sym,
                                        )
                                        blocked_acc_names = list(slot_info.get("blocked_accounts") or [])
                                    if is_same_dir_continuation and blocked_acc_names:
                                        filtered_blocked = []
                                        for b_name in blocked_acc_names:
                                            b_acc = next((a for a in executor.get_all_configured_accounts() if a.name == b_name), None)
                                            b_pos = await b_acc.get_open_position(session, sym) if b_acc else None
                                            b_qty = abs(float((b_pos or {}).get("quantity") or (b_pos or {}).get("positionAmount") or 0))
                                            if b_qty <= 0:
                                                filtered_blocked.append(b_name)
                                        blocked_acc_names = filtered_blocked
                                    if slot_info["breakeven_syms"]:
                                        logger.info(
                                            f"🛡️ Directional Risk Slots [{cand_dir}]: {slot_info['at_risk_count']}/{slot_cap} at-risk "
                                            f"({', '.join(slot_info['at_risk_syms']) or 'None'}) | Breakeven-exempt: "
                                            f"{', '.join(slot_info['breakeven_syms'])}"
                                        )
                                    all_acc_names = {a.name for a in executor.get_all_configured_accounts()}
                                    if (not is_btc_symbol(sym)) and ((not is_same_dir_continuation and not slot_info["allowed"]) or (all_acc_names and all_acc_names.issubset(set(blocked_acc_names)))):
                                        basket_reason = slot_info["reason"]
                                        logger.info(f"Skipping {sym} — {basket_reason}")
                                        await notify_signal_rejection(sym, sig, basket_reason, cand=cand)
                                        continue

                                    # Verify duplicate check before submitting order (bypassed if same-direction continuation trailing)
                                    if not is_same_dir_continuation and await executor.has_active_trade_on_exchange(session, sym, signal=sig):
                                        if any((not a._last_positions_fetch_ok or not a._last_orders_fetch_ok) for a in executor.get_all_configured_accounts()):
                                            dup_reason = f"Shark Exchange API verification failed for {sym} (fail-closed shield) — check API connectivity / IP whitelist."
                                        else:
                                            dup_reason = f"Active trade or resting order already exists on Shark Exchange for {sym}. Single Order Margin Shield prevents duplicate overlapping positions."
                                        logger.info(f"Skipping {sym} — {dup_reason}")
                                        await notify_signal_rejection(sym, sig, dup_reason, cand=cand)
                                        continue

                                    action_desc = "CONTINUATION TRAIL SL/TP" if is_same_dir_continuation else "BULK TRADE EXECUTE"
                                    logger.info(f"⚡ {action_desc}: {sym} [{sig}] ({stars}/4 Stars Priority | AI Score: {cand.get('quality_score', 'N/A')}/100)")
                                    try:
                                        shark_res = await executor.execute_signal_trade(
                                            session, sym, sig, cand["entry"], cand["sl"], 
                                            cand["tp1"], cand["tp2"],
                                            aligned_count=stars,
                                            adx=cand.get("entry_adx_1h") or cand.get("adx"),
                                            force_market=bool(cand.get("force_market", False)),
                                            preserve_tp=bool(cand.get("is_btc_3m_scalp")),
                                            skip_accounts=blocked_acc_names,
                                            is_choppy=cand.get("is_choppy_entry"),
                                            target_r=cand.get("target_r"),
                                            full_trail_mode=cand.get("full_trail_mode"),
                                            trail_trigger_r=cand.get("trail_trigger_r"),
                                            trail_lock_r=cand.get("trail_lock_r"),
                                            trail_gap_r=cand.get("trail_gap_r"),
                                            auto_be_r=cand.get("auto_be_r"),
                                            tf_label=str(cand.get("tf_label") or ""),
                                            unique_key=str(cand.get("unique_key") or ""),
                                            is_runaway_chase=bool(cand.get("is_runaway_chase", False)),
                                        )
                                    except Exception as e_exec:
                                        logger.error(f"Unhandled exception executing {sym} [{sig}]: {e_exec}", exc_info=True)
                                        await notify_signal_rejection(sym, sig, f"Shark Broker Exception: {e_exec}", cand=cand)
                                        continue

                                    if shark_res and shark_res.get("status") in ("success", "partial_success", "trailed"):
                                        batch_touched_shark_syms.add(cand_shark_sym)
                                    if shark_res and shark_res.get("status") in ("success", "partial_success"):
                                        if is_shock_active and not is_cand_exempt_shock:
                                            shock_crypto_executed += 1
                                        from executor import to_shark_symbol
                                        sh_sym = to_shark_symbol(sym)
                                        if sh_sym not in batch_submitted_by_dir[cand_dir]:
                                            batch_submitted_by_dir[cand_dir].append(sh_sym)
                                        from state import record_shark_order_state
                                        t_qty = shark_res.get("total_qty", 0)
                                        state_key = record_shark_order_state(
                                            sym,
                                            sig,
                                            cand,
                                            t_qty,
                                            filled_immediately=bool(shark_res.get("filled_immediately")),
                                            executed_res=shark_res,
                                        )
                                        record_trade_activity_ts()
                                        reset_quiet_scan_stats()
                                        logger.info(f"Marked shark_order_placed=True for {state_key}")
                                        failed_accs = shark_res.get("failed_accounts") or []
                                        real_failures = [
                                            f for f in failed_accs
                                            if "already exists" not in str(f.get("reason", "")).lower()
                                        ]
                                        if real_failures:
                                            part_reason = " | ".join([f"{f['account']}: {f['reason']}" for f in real_failures])
                                            await notify_signal_rejection(sym, sig, f"Partial Account Rejection: {part_reason}", cand=cand)
                                    elif shark_res and shark_res.get("status") == "trailed":
                                        record_trade_activity_ts()
                                        reset_quiet_scan_stats()
                                        logger.info(f"✅ Position for {sym} successfully trailed SL/TP on continuation signal.")
                                    elif shark_res and shark_res.get("status") in ("skipped", "error"):
                                        fail_reason = shark_res.get("reason", "Broker execution rejected")
                                        from state import update_trade_outcome, release_unfilled_cooldowns, _make_key
                                        st_k = _make_key(sym, cand.get("unique_key"), sig, cand.get("candle_ts"))
                                        if shark_res.get("unsupported_contract"):
                                            update_trade_outcome(st_k, "SIGNAL_ONLY_UNSUPPORTED")
                                            logger.info(f"ℹ️ SIGNAL-ONLY (NOT LISTED ON SHARK): {sym} [{sig}] — {fail_reason}")
                                        else:
                                            if shark_res.get("status") == "error":
                                                update_trade_outcome(st_k, "REJECTED_EXCHANGE")
                                                release_unfilled_cooldowns(sym)
                                            await notify_signal_rejection(sym, sig, f"Shark Broker: {fail_reason}", cand=cand)
                                    
                                    # Minimal yield between batch executions without adding multi-second latency
                                    await asyncio.sleep(0.15)

                        # ═════════════════════════════════════════════════════════════════════════════
                        # 2. TELEGRAM CHANNEL BROADCASTS & BACKGROUND DISPATCHERS (RUN AFTER TRADES)
                        # ═════════════════════════════════════════════════════════════════════════════
                        from telegram_bot import flush_alerts
                        await flush_alerts()

                        # ── STAGE 1: WATCHLIST COILING DISPATCHER (All Ticks Verified + Anti-Spam Single-Best) ──
                        radar_candidates = [r["radar"] for r in results if isinstance(r, dict) and isinstance(r.get("radar"), dict)]
                        if radar_candidates:
                            from state import is_global_radar_on_cooldown, record_global_radar_sent, record_pre_squeeze_radar, is_radar_on_cooldown
                            # Filter candidates eligible for Telegram broadcast (not on 4-hour alert cooldown)
                            broadcast_eligible = [c for c in radar_candidates if not is_radar_on_cooldown(c["symbol"], cooldown_hours=4.0)]
                            if broadcast_eligible and not is_global_radar_on_cooldown(cooldown_minutes=10.0):
                                # Rank by Coiling Quality Score and select ONLY the #1 single best coiled setup across the market
                                broadcast_eligible.sort(key=lambda x: x.get("coiling_score", 0.0), reverse=True)
                                top_radar = broadcast_eligible[0]

                                from telegram_bot import send_pre_squeeze_radar_alert
                                await send_pre_squeeze_radar_alert(top_radar)
                                record_global_radar_sent()
                                record_pre_squeeze_radar(top_radar["symbol"], top_radar, is_broadcast=True)
                                logger.info(f"📡 DISPATCHED TOP #1 WATCHLIST COILING ALERT: {top_radar['symbol']} ({top_radar['direction']}) | Score: {top_radar.get('coiling_score')}")

                                # Silently track all other coiling candidates in state for Stage 2 breakout execution
                                for cand in radar_candidates:
                                    if cand["symbol"] != top_radar["symbol"]:
                                        record_pre_squeeze_radar(cand["symbol"], cand, is_broadcast=False)
                            else:
                                # All coiling candidates tracked silently in state for Stage 2 breakout execution
                                for cand in radar_candidates:
                                    record_pre_squeeze_radar(cand["symbol"], cand, is_broadcast=False)
                        
                        # SILENTLY EDIT PINNED 4H VOLATILITY DASHBOARD (Every 5 minutes)
                        if time.time() - last_dashboard_update_time >= 300:
                            try:
                                from volatility_dashboard import update_pinned_volatility_dashboard
                                await update_pinned_volatility_dashboard(session, semaphore)
                                last_dashboard_update_time = time.time()
                            except Exception as e_dash:
                                logger.error(f"Error updating pinned volatility dashboard: {e_dash}")
                        
                        # DAILY PNL & PERFORMANCE DIGEST CARD (10:00 PM IST)
                        if now_ist.hour == 22 and now_ist.minute <= 2 and not daily_digest_sent_today:
                            try:
                                from config import PAPER_TRADING_ENABLED
                                if PAPER_TRADING_ENABLED:
                                    from paper_trader import send_daily_paper_trading_digest
                                    await send_daily_paper_trading_digest()
                                daily_digest_sent_today = True
                                # MINOR #4 FIX: Persist digest sent date so restart doesn't re-send
                                try:
                                    with open(daily_file, 'r') as _f:
                                        _d = json.load(_f)
                                except Exception:
                                    _d = {}
                                _d['digest'] = today_str
                                with open(daily_file, 'w') as _f:
                                    json.dump(_d, _f)
                            except Exception as e_dig:
                                logger.error(f"Error dispatching daily digest: {e_dig}")
                        if now_ist.hour != 22:
                            daily_digest_sent_today = False

                        _QUIET_SCAN_STATS["scans_completed"] = int(_QUIET_SCAN_STATS.get("scans_completed", 0)) + 1
                        _QUIET_SCAN_STATS["pairs_scanned"] = len(active_pairs)
                        await maybe_dispatch_inactivity_notice(session)

                        _algo_wd["last_scan_ok_ts"] = time.time()
                        _algo_wd["consec_scan_errors"] = 0
                        total_sent = len(raw_candidates)
                        elapsed = (datetime.now() - start_t).total_seconds()
                        logger.info(f"Scan complete in {elapsed:.1f}s. {total_sent} signals sent.")
                
                    await asyncio.sleep(10)
                except Exception as e:
                    _algo_wd["consec_scan_errors"] = int(_algo_wd.get("consec_scan_errors", 0)) + 1
                    logger.error(f"Loop error (streak={_algo_wd['consec_scan_errors']}): {e}")
                    await asyncio.sleep(60)
    finally:
        await stop_telegram_bot_service()

if __name__ == "__main__":
    from crash_reporter import init_crash_analytics, install_global_crash_hooks, record_crash
    from dynamic_config import set_dyn_config

    init_crash_analytics("worker")
    install_global_crash_hooks("worker")

    new_cfg = {
        "ADX_THRESHOLD": 20.0, 
        "VOLUME_MULTIPLIER": 1.2,
        "BODY_RATIO": 0.25,
        "RSI_MIN": 45.0,
        "RSI_MAX": 75.0
    }
    set_dyn_config(new_cfg)
    
    while True:
        try:
            asyncio.run(main_loop())
        except Exception as e:
            record_crash("worker.main_loop", e, context="FATAL main_loop restart")
            logger.critical(f"FATAL ERROR in main_loop: {e}. Restarting in 10s...")
            time.sleep(10)
