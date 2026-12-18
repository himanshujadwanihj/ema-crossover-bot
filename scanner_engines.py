"""
Scanner Strategy Engines & Auto-Trade Eligibility Module.
Extracted from main.py to isolate each pattern detector (1H Squeeze / T5 Bottom Reclaim,
15M Runaway Chase, ETH 15M Tight Squeeze, Multi-TF EMA Crossovers, BTC 3M Scalp dispatch,
and Auto-Trade Eligibility Gates) cleanly without altering trading rules.
"""

import logging
from datetime import datetime, timezone, timedelta
import pandas as pd

logger = logging.getLogger("scanner_engines")


def to_utc_dt(ts):
    dt = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
    if hasattr(dt, "tzinfo"):
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    return pd.to_datetime(dt, utc=True)


def is_closed_candle_fresh(
    candle_open_ts,
    tf_seconds: int,
    max_after_close_seconds: int,
    now_utc: datetime | None = None,
) -> tuple[bool, float]:
    """
    Validates that a closed bar (`df.index[-2]`, timestamped at candle OPEN on OHLCV feeds)
    completed its `tf_seconds` duration and closed within `max_after_close_seconds` of `now_utc`.
    """
    if candle_open_ts is None:
        return False, -1.0
    candle_open_utc = to_utc_dt(candle_open_ts)
    ref_now = now_utc or datetime.now(timezone.utc)
    candle_close_utc = candle_open_utc + timedelta(seconds=int(tf_seconds))
    seconds_since_close = (ref_now - candle_close_utc).total_seconds()
    return (0.0 <= seconds_since_close <= float(max_after_close_seconds)), seconds_since_close


def ensure_indicators(df: pd.DataFrame) -> pd.DataFrame:
    if df is not None and "adx" in df.columns and "ema_26" in df.columns:
        return df
    from indicators import _compute_indicators
    return _compute_indicators(df)


async def evaluate_1h_squeeze_and_t5_engine(
    session,
    symbol: str,
    df_1h,
    tf_data: dict,
    tf_states: dict,
    macro_struct: str,
    in_crypto_shock: bool,
):
    """
    Section 0: Dedicated 1H Squeeze Breakout, Commodity Bear/Bull Trap Reversal,
    and T5 Crypto Daily-Bottom Reclaim Engine.
    """
    if df_1h is None or len(df_1h) < 25:
        return None

    try:
        from state import (
            is_already_sent,
            mark_sent,
            _parse_iso_dt,
            get_active_radar,
            mark_radar_triggered,
            mark_radar_invalidated,
            mark_radar_expired,
        )
        from fetcher import fetch_futures_microstructure_async
        from market_cache import (
            is_commodity_symbol,
            detect_t5_daily_bottom_long,
            get_healthy_rsi_bounds,
            is_btc_safe_for_altcoins,
        )
        from config import is_btc_or_eth_symbol, is_allowed_trading_asset
        from indicators import (
            build_full_trail_runner_fields,
            clamp_sl_to_asset_bounds,
            compute_atr_liquidity_sl,
        )
        from telegram_bot import queue_alert, send_radar_status_update, format_price
        from pullback_tracker import SPECIAL_LIST
        from executor import round_price

        sq_candidate = None
        fresh_1h, _ = is_closed_candle_fresh(df_1h.index[-2], tf_seconds=3600, max_after_close_seconds=3660)
        if not fresh_1h:
            return None

        recent_12 = df_1h.iloc[-14:-2] if len(df_1h) >= 14 else df_1h.iloc[:-2]
        range_high = float(recent_12["high"].max())
        range_low = float(recent_12["low"].min())
        candle_close = float(df_1h["close"].iloc[-2])
        candle_ts = str(df_1h.index[-2])

        range_width_pct = (range_high - range_low) / max(range_low, 1e-8)
        is_btc_eth_1h = is_btc_or_eth_symbol(symbol)
        is_valid_consolidation = (
            (0.006 <= range_width_pct <= 0.045)
            if is_btc_eth_1h
            else (0.008 <= range_width_pct <= 0.085)
        )

        radar_entry = get_active_radar(symbol)
        has_radar = radar_entry and radar_entry.get("status") == "WATCHING"

        c_open = float(df_1h["open"].iloc[-2])
        c_high = float(df_1h["high"].iloc[-2])
        c_low = float(df_1h["low"].iloc[-2])
        c_close = float(df_1h["close"].iloc[-2])
        c_body = abs(c_close - c_open)
        c_range = max(c_high - c_low, 1e-8)
        body_ratio = c_body / c_range
        lower_wick_ratio = (min(c_open, c_close) - c_low) / c_range
        upper_wick_ratio = (c_high - max(c_open, c_close)) / c_range

        vol_20_sma = df_1h["volume"].iloc[-22:-2].mean() if len(df_1h) >= 22 else df_1h["volume"].mean()
        breakout_vol = float(df_1h["volume"].iloc[-2])

        df_1h_ind = ensure_indicators(df_1h)
        sq_rsi = float(df_1h_ind["rsi"].iloc[-2]) if "rsi" in df_1h_ind and not pd.isna(df_1h_ind["rsi"].iloc[-2]) else 50.0
        atr_1h = float(df_1h_ind["atr"].iloc[-1]) if "atr" in df_1h_ind and not pd.isna(df_1h_ind["atr"].iloc[-1]) else (candle_close * 0.005)
        adx_1h_sq = float(df_1h_ind["adx"].iloc[-2]) if "adx" in df_1h_ind and not pd.isna(df_1h_ind["adx"].iloc[-2]) else None
        ema_26_1h = float(df_1h_ind["ema_26"].iloc[-1]) if "ema_26" in df_1h_ind and not pd.isna(df_1h_ind["ema_26"].iloc[-1]) else None

        sq_signal = None
        is_trap_reversal = False
        trap_direction = None

        df_15m = tf_data.get("15M") if tf_data.get("15M") is not None else tf_data.get("15m")
        choch_bullish = True
        choch_bearish = True
        if df_15m is not None and len(df_15m) >= 3:
            choch_bullish = bool(df_15m["high"].iloc[-1] >= df_15m["high"].iloc[-2])
            choch_bearish = bool(df_15m["low"].iloc[-1] <= df_15m["low"].iloc[-2])

        # Branch A: Liquidity Sweep Reversal / T5 Daily-Bottom Reclaim
        is_comm_trap = is_commodity_symbol(symbol)
        if is_comm_trap and (not in_crypto_shock) and is_valid_consolidation:
            if c_low < range_low:
                sweep_depth_pct = ((range_low - c_low) / range_low) * 100.0
                is_reclaimed = c_close >= (range_low * 0.999)
                trap_buy_ok = (
                    sweep_depth_pct <= 2.0 and c_range <= (2.5 * atr_1h)
                    and is_reclaimed and lower_wick_ratio >= 0.35 and sq_rsi < 42.0 and choch_bullish
                )
                if trap_buy_ok:
                    sq_signal = "BUY"
                    is_trap_reversal = True
                    trap_direction = "BEAR_TRAP"
                    logger.info(
                        f"🎯 DETECTED 1H BEAR TRAP: {symbol} swept {sweep_depth_pct:.2f}% below support, "
                        f"reclaimed with {lower_wick_ratio:.1%} lower wick (RSI {sq_rsi:.1f}). BUY Reversal Activated!"
                    )
            elif c_high > range_high and not sq_signal:
                sweep_depth_pct = ((c_high - range_high) / range_high) * 100.0
                is_rejected = c_close <= (range_high * 1.001)
                if (
                    sweep_depth_pct <= 2.0 and c_range <= (2.5 * atr_1h)
                    and is_rejected and upper_wick_ratio >= 0.35 and sq_rsi > 58.0 and choch_bearish
                ):
                    sq_signal = "SELL"
                    is_trap_reversal = True
                    trap_direction = "BULL_TRAP"
                    logger.info(
                        f"🎯 DETECTED 1H BULL TRAP: {symbol} swept {sweep_depth_pct:.2f}% above resistance, "
                        f"rejected with {upper_wick_ratio:.1%} upper wick (RSI {sq_rsi:.1f}). SELL Reversal Activated!"
                    )
        elif (not is_comm_trap) and is_allowed_trading_asset(symbol):
            t5_res = detect_t5_daily_bottom_long(symbol, tf_data, tf_states=tf_states)
            if t5_res:
                t5_ts = t5_res["candle_ts"]
                unique_t5_key = f"1H_T5DailyBottom_BUY_{t5_ts}"
                if not is_already_sent(symbol, unique_t5_key, "BUY", t5_ts):
                    micro_t5 = await fetch_futures_microstructure_async(session, symbol, "BUY", df=df_1h, closed_only=True)
                    cvd_m_t5 = micro_t5.get("cvd_metrics") or {}
                    t5_has_taker = bool(cvd_m_t5.get("has_taker_data", False)) or bool(t5_res.get("has_taker_data", False))
                    t5_delta = float(cvd_m_t5.get("delta_pct")) if cvd_m_t5.get("has_taker_data") else float(t5_res.get("delta_pct", 0.0))
                    if t5_has_taker and t5_delta < -5.0:
                        logger.info(f"FILTERED T5 BOTTOM LONG: {symbol} — closed 1H taker delta {t5_delta:+.1f}% < -5.0%.")
                    else:
                        entry_t5 = round_price(symbol, t5_res["entry"])
                        sl_t5 = round_price(symbol, clamp_sl_to_asset_bounds(symbol, entry_t5, t5_res["raw_sl"], "BUY", tf_label="1H"))
                        _ft_t5 = build_full_trail_runner_fields(entry_t5, sl_t5, "BUY", symbol, setup_kind="breakout", tf_data=tf_data, df=df_1h)
                        target_r_t5 = _ft_t5["target_r"]
                        tp1_t5 = _ft_t5["tp1"]
                        tp2_t5 = _ft_t5["tp2"]
                        cross_type_t5 = f"🎯 1D<30 Bottom Reclaim LONG (T5 {t5_res['sweep_tag']} + BullDiv + EMA9 ✅)"

                        t5_queued = await queue_alert(
                            symbol=symbol,
                            tf_label="1H",
                            signal="BUY",
                            entry=entry_t5,
                            sl=sl_t5,
                            tp=tp1_t5,
                            tf_states=tf_states,
                            cross_type=cross_type_t5,
                            candle_time=t5_ts,
                            macro_struct=macro_struct,
                            tp1=tp1_t5, tp2=tp2_t5,
                            rr=target_r_t5,
                            rr1=_ft_t5["rr1"], rr2=_ft_t5["rr2"],
                            lbl1=_ft_t5["lbl1"], lbl2=_ft_t5["lbl2"],
                            tf_data=tf_data,
                            is_special_list=(symbol in SPECIAL_LIST),
                            rsi=t5_res["rsi_1h"],
                            adx=t5_res["adx_1h"],
                            volume=t5_res["vol_1h"],
                            volume_sma=t5_res["vol_sma_1h"],
                            macd_line=t5_res["macd_line"],
                            macd_signal_val=t5_res["macd_signal"],
                            body_ratio=t5_res["body_ratio"],
                            daily_rsi=t5_res["daily_rsi"],
                            min_1d_rsi_48h=t5_res["min_1d_rsi_48h"],
                            delta_pct=t5_delta,
                            has_taker_data=t5_has_taker,
                            sweep_tag=t5_res["sweep_tag"],
                            is_dedicated_squeeze=True,
                            is_trap_reversal=True,
                            is_t5_bottom_long=True,
                            full_trail_mode=True,
                            trail_trigger_r=_ft_t5["trail_trigger_r"],
                            trail_lock_r=_ft_t5["trail_lock_r"],
                            trail_gap_r=_ft_t5["trail_gap_r"],
                        )
                        if t5_queued:
                            mark_sent(
                                symbol, unique_t5_key, "BUY", t5_ts,
                                entry=entry_t5, sl=sl_t5, tp=tp1_t5, tp1=tp1_t5, tp2=tp2_t5,
                                target_r=target_r_t5, full_trail_mode=True,
                                trail_trigger_r=_ft_t5["trail_trigger_r"],
                                trail_lock_r=_ft_t5["trail_lock_r"],
                                trail_gap_r=_ft_t5["trail_gap_r"],
                            )
                            logger.info(
                                f"🎯 T5 DAILY-BOTTOM RECLAIM LONG TRIGGERED for {symbol} @ {entry_t5} "
                                f"SL={sl_t5} TP={tp1_t5} (1D_RSI={t5_res['daily_rsi']:.1f}, 48hMin={t5_res['min_1d_rsi_48h']:.1f}, "
                                f"Sweep={t5_res['sweep_tag']}, Div={t5_res['div_rsi_prev']:.1f}->{t5_res['div_rsi_curr']:.1f}, Vol={t5_res['vol_ratio']:.1f}x, Delta={t5_delta:+.1f}%)"
                            )
                            sq_candidate = {
                                "symbol": symbol,
                                "signal": "BUY",
                                "entry": entry_t5,
                                "sl": sl_t5,
                                **_ft_t5,
                                "auto_be_r": 0.0,
                                "aligned_count": 4,
                                "is_3_htf_aligned": True,
                                "is_30m_early": False,
                                "is_special": (symbol in SPECIAL_LIST),
                                "is_dedicated_squeeze": True,
                                "is_trap_reversal": True,
                                "is_t5_bottom_long": True,
                                "unique_key": unique_t5_key,
                                "candle_ts": t5_ts,
                                "rr2": target_r_t5,
                                "rsi": t5_res["rsi_1h"],
                                "daily_rsi": t5_res["daily_rsi"],
                                "min_1d_rsi_48h": t5_res["min_1d_rsi_48h"],
                                "delta_pct": t5_delta,
                                "has_taker_data": t5_has_taker,
                                "sweep_tag": t5_res["sweep_tag"],
                                "tf_states": tf_states,
                                "tf_label": "1H",
                                "cross_type": cross_type_t5,
                            }

        # Branch B: Pre-Squeeze Radar & Direct 1H Consolidation Breakout
        if (not in_crypto_shock) and (not sq_signal) and (not sq_candidate):
            if has_radar:
                radar_trigger = float(radar_entry.get("trigger_entry", 0.0))
                radar_invalidation = float(radar_entry.get("invalidation_sl", 0.0))
                radar_dir = str(radar_entry.get("direction", "")).upper()

                is_invalidated = False
                invalidation_reason = ""
                if radar_dir == "BUY" and radar_invalidation > 0 and candle_close <= radar_invalidation:
                    is_invalidated = True
                    invalidation_reason = f"1H candle closed below support invalidation SL ({format_price(radar_invalidation, symbol)})."
                elif radar_dir == "SELL" and radar_invalidation > 0 and candle_close >= radar_invalidation:
                    is_invalidated = True
                    invalidation_reason = f"1H candle closed above resistance invalidation SL ({format_price(radar_invalidation, symbol)})."

                if is_invalidated:
                    mark_radar_invalidated(symbol, invalidation_reason)
                    await send_radar_status_update(radar_entry, status="INVALIDATED", reason=invalidation_reason, candle_close=candle_close)
                    logger.info(f"🛑 RADAR INVALIDATED for {symbol}: {invalidation_reason}")
                    has_radar = False

                if has_radar:
                    created_str = radar_entry.get("first_detected_at") or radar_entry.get("created_at")
                    if created_str:
                        try:
                            created_dt = datetime.fromisoformat(created_str)
                            if created_dt.tzinfo is None:
                                created_dt = created_dt.replace(tzinfo=timezone.utc)
                            if (datetime.now(timezone.utc) - created_dt).total_seconds() > 21600:
                                exp_reason = "6 hours elapsed without breakout close. Consolidation lost momentum."
                                mark_radar_expired(symbol)
                                await send_radar_status_update(radar_entry, status="EXPIRED", reason=exp_reason, candle_close=candle_close)
                                logger.info(f"⏱️ RADAR EXPIRED for {symbol} after 6h coiling window.")
                                has_radar = False
                        except Exception:
                            pass

                if has_radar:
                    if radar_dir == "BUY":
                        if candle_close >= (radar_trigger or (range_high * 1.001)):
                            sq_signal = "BUY"
                        elif c_high >= radar_trigger:
                            logger.info(f"🕯️ PRE-CLOSE WICK PROBE for {symbol} BUY ({format_price(c_high, symbol)} -> close {format_price(candle_close, symbol)}) — keeping radar WATCHING.")
                    elif radar_dir == "SELL":
                        if candle_close <= (radar_trigger or (range_low * 0.999)):
                            sq_signal = "SELL"
                        elif c_low <= radar_trigger:
                            logger.info(f"🕯️ PRE-CLOSE WICK PROBE for {symbol} SELL ({format_price(c_low, symbol)} -> close {format_price(candle_close, symbol)}) — keeping radar WATCHING.")

            elif is_valid_consolidation:
                bb_mid_1h = float(df_1h["close"].iloc[-21:-1].mean()) if len(df_1h) >= 21 else 0.0
                bb_std_1h = float(df_1h["close"].iloc[-21:-1].std()) if len(df_1h) >= 21 else 0.0
                bb_w_1h = ((4.0 * bb_std_1h) / bb_mid_1h * 100.0) if bb_mid_1h > 0 else 99.0
                h1_tr_b = str(tf_states.get("1H", "")).lower()
                h4_tr_b = str(tf_states.get("4H", "")).lower()
                d1_tr_b = str(tf_states.get("1D", "")).lower()
                if bb_w_1h <= 4.5:
                    d1_ok_sell = (not is_btc_eth_1h) or (d1_tr_b == "bearish")
                    d1_ok_buy = (not is_btc_eth_1h) or (d1_tr_b == "bullish")
                    if candle_close <= (range_low * 0.998) and h1_tr_b == "bearish" and h4_tr_b == "bearish" and d1_ok_sell:
                        sq_signal = "SELL"
                    elif candle_close >= (range_high * 1.002) and h1_tr_b == "bullish" and h4_tr_b == "bullish" and d1_ok_buy:
                        sq_signal = "BUY"

            if sq_signal and is_btc_eth_1h:
                from config import safe_float
                target_tr_1h = "bullish" if sq_signal == "BUY" else "bearish"
                h4_cur = str(tf_states.get("4H", "")).lower()
                d1_cur = str(tf_states.get("1D", "")).lower()
                bb_mid_chk = safe_float(df_1h["close"].iloc[-21:-1].mean(), 0.0) if len(df_1h) >= 21 else 0.0
                bb_std_chk = safe_float(df_1h["close"].iloc[-21:-1].std(), 0.0) if len(df_1h) >= 21 else 0.0
                bb_w_chk = safe_float((4.0 * bb_std_chk) / bb_mid_chk * 100.0, 99.0) if bb_mid_chk > 0 else 99.0
                if not is_valid_consolidation:
                    logger.info(f"FILTERED BTC/ETH 1H SQUEEZE: {symbol} box {range_width_pct:.2%} outside [0.6%-4.5%].")
                    sq_signal = None
                elif bb_w_chk > 4.5:
                    logger.info(f"FILTERED BTC/ETH 1H SQUEEZE: {symbol} BB width {bb_w_chk:.2f}% > 4.50%.")
                    sq_signal = None
                elif h4_cur != target_tr_1h or d1_cur != target_tr_1h:
                    logger.info(f"FILTERED BTC/ETH 1H SQUEEZE: {symbol} {sq_signal} misaligned with 4H={h4_cur} / 1D={d1_cur}.")
                    sq_signal = None

            if sq_signal:
                sq_r_min, sq_r_max = get_healthy_rsi_bounds(sq_signal, "1H", setup_kind="squeeze")
                req_body = 0.35 if has_radar else 0.45
                fail_reason = None
                if body_ratio < req_body:
                    fail_reason = f"Candle body ratio {body_ratio:.1%} < {req_body:.0%} (Weak expansion / long wick trap)."
                elif not (sq_r_min <= sq_rsi <= sq_r_max):
                    fail_reason = f"RSI {sq_rsi:.1f} outside unified squeeze bounds [{sq_r_min:g}, {sq_r_max:g}]."
                elif sq_signal == "BUY" and upper_wick_ratio > (0.45 if has_radar else 0.38):
                    fail_reason = f"Upper rejection wick {upper_wick_ratio:.1%} > {'45%' if has_radar else '38%'} (Shooting star / whale trap)."
                elif sq_signal == "SELL" and lower_wick_ratio > (0.45 if has_radar else 0.38):
                    fail_reason = f"Lower rejection wick {lower_wick_ratio:.1%} > {'45%' if has_radar else '38%'} (Hammer / bear trap)."
                elif vol_20_sma > 0 and breakout_vol < ((1.05 if has_radar else 1.25) * vol_20_sma):
                    fail_reason = f"Volume {breakout_vol:.0f} < {'1.05x' if has_radar else '1.25x'} 20-SMA {vol_20_sma:.0f} (Volume surge missing)."

                if fail_reason:
                    logger.info(f"FILTERED 1H CHASER: {symbol} rejected — {fail_reason}")
                    sq_signal = None

        if sq_signal:
            is_safe, btc_reason = is_btc_safe_for_altcoins(
                sq_signal,
                symbol,
                tf_data,
                is_bottom_reversal=bool(is_trap_reversal and sq_signal == "BUY"),
            )
            if not is_safe:
                logger.info(f"FILTERED 1H SIGNAL: {symbol} {sq_signal} rejected by BTC Micro-Gate ({btc_reason}).")
                sq_signal = None

            if sq_signal and candle_ts:
                c_dt = _parse_iso_dt(candle_ts)
                if c_dt:
                    sq_fresh, sq_age = is_closed_candle_fresh(c_dt, tf_seconds=3600, max_after_close_seconds=3900)
                    if not sq_fresh:
                        logger.info(f"FILTERED STALE 1H SIGNAL: {symbol} 1H candle closed {sq_age/60:.1f}m ago while bot was offline.")
                        sq_signal = None

            unique_sq_key = (
                f"1H_TrapReversal_{trap_direction}_{candle_ts}"
                if is_trap_reversal
                else (f"1H_RangeBreak_{sq_signal}_{candle_ts}" if not has_radar else f"1H_SqueezeBreakout_{sq_signal}_{candle_ts}")
            )
            if sq_signal and not is_already_sent(symbol, unique_sq_key, sq_signal, candle_ts):
                micro_1h = await fetch_futures_microstructure_async(session, symbol, sq_signal, df=df_1h, closed_only=True)
                cvd_metrics = micro_1h.get("cvd_metrics", {})
                cvd_aligned = cvd_metrics.get("is_aligned", True)

                if cvd_aligned:
                    entry = sl = 0.0
                    cross_type = ""
                    if is_trap_reversal:
                        if trap_direction == "BEAR_TRAP":
                            entry = round_price(symbol, candle_close)
                            raw_sl = float(c_low) * 0.998
                            raw_risk = abs(entry - raw_sl)
                            if raw_risk > (candle_close * 0.025):
                                logger.info(f"FILTERED REVERSAL: {symbol} Bear trap risk {raw_risk/candle_close:.1%} > 2.5% (Wick too long).")
                                sq_signal = None
                            sl = round_price(symbol, clamp_sl_to_asset_bounds(symbol, entry, raw_sl, "BUY", tf_label="1H"))
                            cross_type = "🚀 1H Bear Trap Reversal (Short Squeeze Bounce + SFP ✅)"
                        else:
                            entry = round_price(symbol, candle_close)
                            raw_sl = float(c_high) * 1.002
                            raw_risk = abs(raw_sl - entry)
                            if raw_risk > (candle_close * 0.025):
                                logger.info(f"FILTERED REVERSAL: {symbol} Bull trap risk {raw_risk/candle_close:.1%} > 2.5% (Wick too long).")
                                sq_signal = None
                            sl = round_price(symbol, clamp_sl_to_asset_bounds(symbol, entry, raw_sl, "SELL", tf_label="1H"))
                            cross_type = "🩸 1H Bull Trap Reversal (Long Squeeze Flush + SFP ✅)"
                    else:
                        box_hi_ref = float(radar_entry.get("range_high") or range_high) if has_radar else range_high
                        box_lo_ref = float(radar_entry.get("range_low") or range_low) if has_radar else range_low

                        if sq_signal == "BUY":
                            retest_target = box_hi_ref * 1.0015
                            entry = round_price(symbol, retest_target if candle_close > retest_target * 1.002 else min(candle_close, retest_target))
                            logger.info(f"🎯 1H SQUEEZE RETEST LIMIT (V2): {symbol} BUY limit @ {entry} (box high {box_hi_ref})")

                            def_sq_sl = float(df_1h["low"].iloc[-5:-1].min()) * 0.998
                            sl = round_price(
                                symbol,
                                compute_atr_liquidity_sl(
                                    df_1h, "BUY", entry, def_sq_sl,
                                    symbol=symbol, tf_data=tf_data,
                                    atr_override=atr_1h, ema26_override=ema_26_1h,
                                    extra_levels=[box_lo_ref],
                                ),
                            )
                            cross_type = "🚀 1H Range Breakout (Volume Expansion + CVD ✅)" if not has_radar else "🚀 1H Short-Squeeze Breakout (Retest Limit + CVD ✅)"
                        else:
                            retest_target = box_lo_ref * 0.9985
                            entry = round_price(symbol, retest_target if candle_close < retest_target * 0.998 else max(candle_close, retest_target))
                            logger.info(f"🎯 1H SQUEEZE RETEST LIMIT (V2): {symbol} SELL limit @ {entry} (box low {box_lo_ref})")

                            def_sq_sl = float(df_1h["high"].iloc[-5:-1].max()) * 1.002
                            sl = round_price(
                                symbol,
                                compute_atr_liquidity_sl(
                                    df_1h, "SELL", entry, def_sq_sl,
                                    symbol=symbol, tf_data=tf_data,
                                    atr_override=atr_1h, ema26_override=ema_26_1h,
                                    extra_levels=[box_hi_ref],
                                ),
                            )
                            cross_type = "🩸 1H Range Breakdown (Volume Expansion + CVD ✅)" if not has_radar else "🩸 1H Long-Squeeze Breakdown (Retest Limit + CVD ✅)"

                    if sq_signal:
                        dyn_sl = sl
                        _ft_sq = build_full_trail_runner_fields(
                            entry, dyn_sl, sq_signal, symbol,
                            setup_kind="standard" if is_trap_reversal else "breakout",
                            tf_data=tf_data, df=df_1h,
                        )
                        tp1, tp2 = _ft_sq["tp1"], _ft_sq["tp2"]
                        target_r = _ft_sq["target_r"]
                        rr1, rr2 = _ft_sq["rr1"], _ft_sq["rr2"]
                        lbl1, lbl2 = _ft_sq["lbl1"], _ft_sq["lbl2"]

                        sq_queued = await queue_alert(
                            symbol=symbol,
                            tf_label="1H",
                            signal=sq_signal,
                            entry=entry,
                            sl=dyn_sl,
                            tp=tp1,
                            tf_states=tf_states,
                            cross_type=cross_type,
                            candle_time=candle_ts,
                            macro_struct=macro_struct,
                            tp1=tp1, tp2=tp2,
                            rr=target_r,
                            rr1=rr1, rr2=rr2,
                            lbl1=lbl1, lbl2=lbl2,
                            tf_data=tf_data,
                            is_special_list=(symbol in SPECIAL_LIST),
                            rsi=sq_rsi,
                            is_dedicated_squeeze=True,
                            is_trap_reversal=is_trap_reversal,
                            full_trail_mode=True,
                            trail_trigger_r=_ft_sq["trail_trigger_r"],
                            trail_lock_r=_ft_sq["trail_lock_r"],
                            trail_gap_r=_ft_sq["trail_gap_r"],
                        )
                        auto_be_1h = 1.2 if (is_btc_eth_1h and not is_trap_reversal) else 0.0
                        if sq_queued:
                            mark_sent(
                                symbol, unique_sq_key, sq_signal, candle_ts,
                                entry=entry, sl=dyn_sl, tp=tp1, tp1=tp1, tp2=tp2,
                                target_r=target_r, auto_be_r=auto_be_1h,
                                full_trail_mode=True,
                                trail_trigger_r=_ft_sq["trail_trigger_r"],
                                trail_lock_r=_ft_sq["trail_lock_r"],
                                trail_gap_r=_ft_sq["trail_gap_r"],
                            )
                            if has_radar:
                                mark_radar_triggered(symbol)
                            logger.info(f"💥 DEDICATED 1H BREAKOUT/BREAKDOWN/REVERSAL TRIGGERED for {symbol} ({sq_signal}) @ {entry} (Target: {target_r}R = {tp1}, AutoBE={auto_be_1h}R)")

                            sq_candidate = {
                                "symbol": symbol,
                                "signal": sq_signal,
                                "entry": entry,
                                "sl": dyn_sl,
                                **_ft_sq,
                                "auto_be_r": auto_be_1h,
                                "aligned_count": 4,
                                "is_3_htf_aligned": True,
                                "is_30m_early": False,
                                "is_special": (symbol in SPECIAL_LIST),
                                "is_dedicated_squeeze": True,
                                "is_trap_reversal": is_trap_reversal,
                                "unique_key": unique_sq_key,
                                "candle_ts": candle_ts,
                                "rr2": target_r,
                                "rsi": sq_rsi,
                                "adx": adx_1h_sq,
                                "tf_states": tf_states,
                                "tf_label": "1H",
                                "cross_type": cross_type,
                            }
                elif has_radar:
                    logger.info(f"FILTERED 1H SQUEEZE CVD: {symbol} — waiting on closed candle CVD alignment (radar stays WATCHING).")
        return sq_candidate
    except Exception as e_sq_eng:
        logger.warning(f"Squeeze engine error for {symbol}: {e_sq_eng}", exc_info=True)
        return None


async def evaluate_15m_runaway_chase_setup(
    session,
    symbol: str,
    df_1h,
    df_15m_rc,
    tf_data: dict,
    tf_states: dict,
    macro_struct: str,
    in_crypto_shock: bool,
    shock_ctx: dict | None,
):
    """
    Section 0B: 15M 8H/4H-Breakout Runaway Chase Engine (Wide 1H ATR SL).
    Returns normalized field dictionary for candidate assembly, or None.
    """
    from config import is_btc_symbol

    if is_btc_symbol(symbol) or df_15m_rc is None or len(df_15m_rc) < 36 or df_1h is None or len(df_1h) < 26:
        return None

    try:
        from state import is_coin_on_cooldown, set_coin_cooldown, is_already_sent, mark_sent
        from market_cache import (
            _BTC_PULSE,
            is_commodity_symbol as _is_comm_rc,
            validate_runaway_chase,
            is_btc_safe_for_altcoins,
        )
        from signal_analyser import analyse_signal
        from fetcher import fetch_futures_microstructure_async, fetch_orderbook_depth_async
        from indicators import build_full_trail_runner_fields, compute_atr_liquidity_sl
        from telegram_bot import queue_alert
        from pullback_tracker import SPECIAL_LIST
        from executor import round_price

        fresh_15_rc, _ = is_closed_candle_fresh(df_15m_rc.index[-2], tf_seconds=900, max_after_close_seconds=960)
        if not fresh_15_rc or is_coin_on_cooldown(symbol, "15M_RUNAWAY", max_hours=2.0):
            return None

        df_15m_ind = ensure_indicators(df_15m_rc)
        df_1h_ind_rc = ensure_indicators(df_1h)

        d15_hi = float(df_15m_rc["high"].iloc[-34:-2].max())
        d15_lo = float(df_15m_rc["low"].iloc[-34:-2].min())
        d4h_hi = float(df_15m_rc["high"].iloc[-18:-2].max())
        d4h_lo = float(df_15m_rc["low"].iloc[-18:-2].min())
        c15_open = float(df_15m_rc["open"].iloc[-2])
        c15_high = float(df_15m_rc["high"].iloc[-2])
        c15_low = float(df_15m_rc["low"].iloc[-2])
        c15_close = float(df_15m_rc["close"].iloc[-2])
        c15_vol = float(df_15m_rc["volume"].iloc[-2])
        vol_sma_15 = float(df_15m_rc["volume"].iloc[-22:-2].mean()) if len(df_15m_rc) >= 22 else c15_vol
        body_15 = abs(c15_close - c15_open) / max(c15_high - c15_low, 1e-8)
        rsi_15_rc = float(df_15m_ind["rsi"].iloc[-2]) if "rsi" in df_15m_ind and not pd.isna(df_15m_ind["rsi"].iloc[-2]) else 50.0
        adx_15m_rc = float(df_15m_ind["adx"].iloc[-2]) if "adx" in df_15m_ind and not pd.isna(df_15m_ind["adx"].iloc[-2]) else 0.0
        adx_1h_rc = float(df_1h_ind_rc["adx"].iloc[-2]) if "adx" in df_1h_ind_rc and not pd.isna(df_1h_ind_rc["adx"].iloc[-2]) else 0.0
        atr_1h_rc = float(df_1h_ind_rc["atr"].iloc[-2]) if "atr" in df_1h_ind_rc and not pd.isna(df_1h_ind_rc["atr"].iloc[-2]) else (c15_close * 0.01)

        h1_tr_rc = str(tf_states.get("1H", "")).lower()
        h4_tr_rc = str(tf_states.get("4H", "")).lower()
        d1_tr_rc = str(tf_states.get("1D", "")).lower()
        c15_range_rc = max(c15_high - c15_low, 1e-8)
        lower_wick_15 = (min(c15_open, c15_close) - c15_low) / c15_range_rc
        upper_wick_15 = (c15_high - max(c15_open, c15_close)) / c15_range_rc
        vol_ratio_15 = (c15_vol / vol_sma_15) if vol_sma_15 > 0 else 0.0
        is_clean_cascade_shock = bool(in_crypto_shock and shock_ctx and shock_ctx.get("is_clean_cascade"))
        shock_dir_rc = str(shock_ctx.get("direction") or "").upper() if shock_ctx else ""

        btc_pulse_has_1h = bool(_BTC_PULSE.get("btc_1h_bullish") or _BTC_PULSE.get("btc_1h_bearish"))
        btc_1h_ok_buy = True if (_is_comm_rc(symbol) or not btc_pulse_has_1h) else bool(_BTC_PULSE.get("btc_1h_bullish"))
        btc_1h_ok_sell = True if (_is_comm_rc(symbol) or not btc_pulse_has_1h) else bool(_BTC_PULSE.get("btc_1h_bearish"))

        cascade_buy_ok = bool(is_clean_cascade_shock and (not shock_dir_rc or shock_dir_rc == "BUY"))
        cascade_sell_ok = bool(is_clean_cascade_shock and (not shock_dir_rc or shock_dir_rc == "SELL"))
        is_strong_coin_runaway = bool(adx_1h_rc >= 28.0 and vol_ratio_15 >= 2.0 and body_15 >= 0.55)
        est_risk_rc = max(1.2 * atr_1h_rc, c15_close * 0.012)

        buy_8h_brk = (c15_close > (d15_hi * 1.001))
        buy_4h_brk = (
            (not buy_8h_brk)
            and (c15_close > (d4h_hi * 1.001))
            and (d15_hi > d4h_hi * 1.005)
            and ((d15_hi - c15_close) >= est_risk_rc)
            and (body_15 >= 0.55)
        )
        sell_8h_brk = (c15_close < (d15_lo * 0.999))
        sell_4h_brk = (
            (not sell_8h_brk)
            and (c15_close < (d4h_lo * 0.999))
            and (d4h_lo > d15_lo * 1.005)
            and ((c15_close - d15_lo) >= est_risk_rc)
            and (body_15 >= 0.55)
        )

        rc_signal = None
        rc_brk_mode = "8H"
        if body_15 >= 0.50:
            if buy_8h_brk or buy_4h_brk:
                trend_vol_buy = ((adx_1h_rc >= 15.0 or adx_15m_rc >= 22.0) and vol_ratio_15 >= 1.5) if cascade_buy_ok else (adx_1h_rc >= 22.0 and vol_ratio_15 >= 1.8)
                buy_htf_ok = (h1_tr_rc == "bullish" and h4_tr_rc == "bullish" and btc_1h_ok_buy and (True if (cascade_buy_ok or is_strong_coin_runaway) else (d1_tr_rc == "bullish")))
                if trend_vol_buy and buy_htf_ok:
                    rc_signal = "BUY"
                    rc_brk_mode = "8H" if buy_8h_brk else "4H"
            elif sell_8h_brk or sell_4h_brk:
                trend_vol_sell = ((adx_1h_rc >= 15.0 or adx_15m_rc >= 22.0) and vol_ratio_15 >= 1.5) if cascade_sell_ok else (adx_1h_rc >= 22.0 and vol_ratio_15 >= 1.8)
                sell_htf_ok = (h1_tr_rc == "bearish" and h4_tr_rc == "bearish" and btc_1h_ok_sell and (True if (cascade_sell_ok or is_strong_coin_runaway) else (d1_tr_rc == "bearish")))
                if trend_vol_sell and sell_htf_ok:
                    rc_signal = "SELL"
                    rc_brk_mode = "8H" if sell_8h_brk else "4H"

        if rc_signal and in_crypto_shock:
            if not is_clean_cascade_shock:
                logger.debug(f"FILTERED 15M RUNAWAY {symbol} {rc_signal} — BTC shock is two-sided whipsaw.")
                rc_signal = None
            elif shock_dir_rc and rc_signal != shock_dir_rc:
                logger.debug(f"FILTERED 15M RUNAWAY {symbol} {rc_signal} — opposes BTC shock cascade ({shock_dir_rc}).")
                rc_signal = None

        if not rc_signal:
            return None

        is_rc_cascade_aligned = bool(is_clean_cascade_shock and (not shock_dir_rc or rc_signal == shock_dir_rc))
        adx_rc_eval = max(adx_1h_rc, adx_15m_rc) if (is_rc_cascade_aligned and adx_15m_rc >= 22.0) else adx_1h_rc
        aligned_rc = sum(
            1 for t in ["1H", "4H", "1D", "1W"]
            if tf_states.get(t, "neutral").lower() == ("bullish" if rc_signal == "BUY" else "bearish")
        )
        macd_line_rc = float(df_15m_ind["macd_line"].iloc[-2]) if "macd_line" in df_15m_ind and not pd.isna(df_15m_ind["macd_line"].iloc[-2]) else None
        macd_sig_rc = float(df_15m_ind["macd_signal"].iloc[-2]) if "macd_signal" in df_15m_ind and not pd.isna(df_15m_ind["macd_signal"].iloc[-2]) else None
        rc_analysis = analyse_signal(
            symbol=symbol,
            signal=rc_signal,
            rsi=rsi_15_rc,
            adx=adx_rc_eval,
            volume=c15_vol,
            volume_sma=vol_sma_15,
            macd_line=macd_line_rc,
            macd_signal_val=macd_sig_rc,
            body_ratio=body_15,
            aligned_count=aligned_rc,
            tf_label="15M",
            cross_type="⚡ 15M Runaway Chase",
        )
        rc_score = int(rc_analysis.get("score", 0))
        rc_non_rsi = rc_score - int((rc_analysis.get("components") or {}).get("rsi", 0))
        rc_ok, rc_reason = validate_runaway_chase(
            rc_signal,
            rsi_15_rc,
            body_ratio=body_15,
            upper_wick=upper_wick_15,
            lower_wick=lower_wick_15,
            vol_ratio=vol_ratio_15,
            adx_1h=adx_1h_rc,
            analysis_score=rc_score,
            non_rsi_score=rc_non_rsi,
            adx_15m=adx_15m_rc,
            is_clean_cascade=is_rc_cascade_aligned,
        )
        if not rc_ok:
            logger.info(f"FILTERED 15M RUNAWAY {symbol} {rc_signal} — {rc_reason}")
            return None

        is_cascade_chaser = bool((is_clean_cascade_shock and rc_signal == shock_dir_rc) or rc_non_rsi >= 52)
        is_btc_ok, btc_rc_reason = is_btc_safe_for_altcoins(
            rc_signal,
            symbol,
            tf_data,
            is_cascade_chaser=is_cascade_chaser,
        )
        candle_15_ts = str(df_15m_rc.index[-2])
        unique_rc_key = f"15M_RunawayChase_{rc_signal}_{candle_15_ts}"
        if not is_btc_ok:
            logger.info(f"FILTERED 15M RUNAWAY {symbol} {rc_signal} — {btc_rc_reason}")
            return None
        if is_already_sent(symbol, unique_rc_key, rc_signal, candle_15_ts):
            return None

        live_15m_close = float(df_15m_rc["close"].iloc[-1])
        if rc_signal == "BUY":
            raw_entry = min(max(c15_close, live_15m_close), c15_close * 1.0015) if live_15m_close > c15_close else c15_close
        else:
            raw_entry = max(min(c15_close, live_15m_close), c15_close * 0.9985) if live_15m_close < c15_close else c15_close
        entry = round_price(symbol, raw_entry)
        raw_sl_rc = (entry - max(1.25 * atr_1h_rc, entry * 0.012)) if rc_signal == "BUY" else (entry + max(1.25 * atr_1h_rc, entry * 0.012))
        sl = round_price(
            symbol,
            compute_atr_liquidity_sl(
                df_15m_rc, rc_signal, entry, raw_sl_rc,
                symbol=symbol, tf_data=tf_data, atr_override=atr_1h_rc,
            ),
        )
        _ft_rc = build_full_trail_runner_fields(entry, sl, rc_signal, symbol, setup_kind="breakout", tf_data=tf_data, df=df_15m_rc)
        tp1, tp2 = _ft_rc["tp1"], _ft_rc["tp2"]
        target_r = _ft_rc["target_r"]

        micro_rc = await fetch_futures_microstructure_async(session, symbol, rc_signal, df=df_15m_rc, closed_only=True)
        cvd_m_rc = micro_rc.get("cvd_metrics") or {}
        cvd_rc_aligned = bool(cvd_m_rc.get("is_aligned", True))
        rc_has_taker = bool(cvd_m_rc.get("has_taker_data", False))
        rc_delta_pct = cvd_m_rc.get("delta_pct")
        rc_abs_flag = bool(cvd_m_rc.get("absorption_flag", False))

        rc_flow_ok, rc_flow_reason = validate_runaway_chase(
            rc_signal,
            rsi_15_rc,
            body_ratio=body_15,
            upper_wick=upper_wick_15,
            lower_wick=lower_wick_15,
            vol_ratio=vol_ratio_15,
            adx_1h=adx_1h_rc,
            analysis_score=rc_score,
            non_rsi_score=rc_non_rsi,
            delta_pct=rc_delta_pct,
            has_taker_data=rc_has_taker,
            cvd_aligned=cvd_rc_aligned,
            absorption_flag=rc_abs_flag,
            adx_15m=adx_15m_rc,
            is_clean_cascade=is_rc_cascade_aligned,
        )
        if not rc_flow_ok:
            logger.info(f"FILTERED 15M RUNAWAY {symbol} {rc_signal} — {rc_flow_reason}")
            return None

        funding_rc = float(micro_rc.get("funding_pct", 0.0))
        if not _is_comm_rc(symbol):
            if rc_signal == "SELL" and funding_rc <= -0.040:
                logger.info(f"FILTERED 15M RUNAWAY {symbol} SELL — overcrowded short funding ({funding_rc:+.4f}%).")
                return None
            if rc_signal == "BUY" and funding_rc >= 0.050:
                logger.info(f"FILTERED 15M RUNAWAY {symbol} BUY — overcrowded long funding ({funding_rc:+.4f}%).")
                return None

        room_ok, room_reason = True, ""
        ob_res = await fetch_orderbook_depth_async(session, symbol, entry, sl, rc_signal)
        if ob_res.get("wall_blocking"):
            logger.info(f"FILTERED 15M RUNAWAY {symbol} {rc_signal} — {ob_res.get('reason')}")
            return None

        cross_type_rc = f"⚡ 15M Runaway Chase ({rc_brk_mode} Breakout + Wide 1H ATR SL ✅)"
        rc_queued = await queue_alert(
            symbol=symbol,
            tf_label="15M",
            signal=rc_signal,
            entry=entry,
            sl=sl,
            tp=tp1,
            tf_states=tf_states,
            cross_type=cross_type_rc,
            candle_time=candle_15_ts,
            macro_struct=macro_struct,
            tp1=tp1, tp2=tp2,
            rr1=_ft_rc["rr1"], rr2=_ft_rc["rr2"],
            lbl1=_ft_rc["lbl1"], lbl2=_ft_rc["lbl2"],
            tf_data=tf_data,
            is_special_list=(symbol in SPECIAL_LIST),
            rsi=rsi_15_rc,
            adx=adx_rc_eval,
            adx_1h=adx_1h_rc,
            adx_15m=adx_15m_rc,
            is_clean_cascade=is_rc_cascade_aligned,
            volume=c15_vol,
            volume_sma=vol_sma_15,
            macd_line=macd_line_rc,
            macd_signal_val=macd_sig_rc,
            body_ratio=body_15,
            upper_wick_ratio=upper_wick_15,
            lower_wick_ratio=lower_wick_15,
            vol_ratio=vol_ratio_15,
            non_rsi_score=rc_non_rsi,
            analysis=rc_analysis,
            delta_pct=rc_delta_pct,
            has_taker_data=rc_has_taker,
            cvd_aligned=cvd_rc_aligned,
            absorption_flag=rc_abs_flag,
            htf_room_ok=room_ok,
            ob_wall_blocking=bool(ob_res.get("wall_blocking", False)),
            is_runaway_chase=True,
            full_trail_mode=True,
            trail_trigger_r=_ft_rc["trail_trigger_r"],
            trail_lock_r=_ft_rc["trail_lock_r"],
            trail_gap_r=_ft_rc["trail_gap_r"],
        )
        if not rc_queued:
            return None

        mark_sent(
            symbol, unique_rc_key, rc_signal, candle_15_ts,
            entry=entry, sl=sl, tp=tp1, tp1=tp1, tp2=tp2,
            target_r=target_r, full_trail_mode=True,
            trail_trigger_r=_ft_rc["trail_trigger_r"],
            trail_lock_r=_ft_rc["trail_lock_r"],
            trail_gap_r=_ft_rc["trail_gap_r"],
        )
        set_coin_cooldown(symbol, "15M_RUNAWAY")
        logger.info(f"⚡ 15M {rc_brk_mode}-BREAKOUT RUNAWAY CHASE TRIGGERED: {symbol} [{rc_signal}] @ {entry} SL={sl} TP={tp1} (ADX={adx_1h_rc:.1f}, Vol={vol_ratio_15:.1f}x, AI={rc_score})")
        return {
            "signal": rc_signal,
            "entry": entry,
            "sl": sl,
            **_ft_rc,
            "aligned_count": max(aligned_rc, 2),
            "is_3_htf_aligned": aligned_rc >= 3,
            "is_special": (symbol in SPECIAL_LIST),
            "unique_key": unique_rc_key,
            "candle_ts": candle_15_ts,
            "rsi": rsi_15_rc,
            "adx": adx_rc_eval,
            "adx_1h": adx_1h_rc,
            "adx_15m": adx_15m_rc,
            "is_clean_cascade": is_rc_cascade_aligned,
            "volume": c15_vol,
            "volume_sma": vol_sma_15,
            "macd_line": macd_line_rc,
            "macd_signal_val": macd_sig_rc,
            "body_ratio": body_15,
            "upper_wick_ratio": upper_wick_15,
            "lower_wick_ratio": lower_wick_15,
            "vol_ratio": vol_ratio_15,
            "non_rsi_score": rc_non_rsi,
            "quality_score": rc_score,
            "analysis": rc_analysis,
            "funding_pct": funding_rc,
            "delta_pct": rc_delta_pct,
            "has_taker_data": rc_has_taker,
            "cvd_aligned": cvd_rc_aligned,
            "absorption_flag": rc_abs_flag,
            "htf_room_ok": room_ok,
            "htf_room_reason": room_reason,
            "ob_wall_blocking": bool(ob_res.get("wall_blocking", False)),
            "ob_wall_reason": ob_res.get("reason", ""),
            "breakout_window": rc_brk_mode,
            "cross_type": cross_type_rc,
        }
    except Exception as e_rc:
        logger.warning(f"15M runaway chase engine error for {symbol}: {e_rc}", exc_info=True)
        return None


async def evaluate_eth_15m_tight_squeeze_engine(
    session,
    symbol: str,
    df_15m_rc,
    tf_data: dict,
    tf_states: dict,
    macro_struct: str,
    in_crypto_shock: bool,
    has_sq_candidate: bool,
):
    """Section 0C: ETH-only 15M Tight 12H Squeeze Pullback Limit Engine."""
    from config import is_eth_symbol

    if not is_eth_symbol(symbol) or in_crypto_shock or has_sq_candidate or df_15m_rc is None or len(df_15m_rc) < 54:
        return None

    try:
        from state import is_coin_on_cooldown, set_coin_cooldown, is_already_sent, mark_sent
        from fetcher import fetch_futures_microstructure_async
        from market_cache import is_btc_safe_for_altcoins
        from indicators import build_full_trail_runner_fields, clamp_sl_to_asset_bounds
        from telegram_bot import queue_alert
        from pullback_tracker import SPECIAL_LIST
        from executor import round_price

        fresh_15_sq, _ = is_closed_candle_fresh(df_15m_rc.index[-2], tf_seconds=900, max_after_close_seconds=960)
        if not fresh_15_sq or is_coin_on_cooldown(symbol, "15M_TIGHT_SQUEEZE", max_hours=1.5):
            return None

        df_15m_sq_ind = ensure_indicators(df_15m_rc)
        box_48 = df_15m_rc.iloc[-50:-2]
        box_hi = float(box_48["high"].max())
        box_lo = float(box_48["low"].min())
        box_width = (box_hi - box_lo) / max(box_lo, 1e-9)
        if not (0.005 <= box_width <= 0.025):
            return None

        c15_open = float(df_15m_rc["open"].iloc[-2])
        c15_high = float(df_15m_rc["high"].iloc[-2])
        c15_low = float(df_15m_rc["low"].iloc[-2])
        c15_close = float(df_15m_rc["close"].iloc[-2])
        c15_vol = float(df_15m_rc["volume"].iloc[-2])
        vol_sma_15 = float(df_15m_rc["volume"].iloc[-22:-2].mean()) if len(df_15m_rc) >= 22 else c15_vol
        body_15 = abs(c15_close - c15_open) / max(c15_high - c15_low, 1e-8)
        rsi_15_sq = float(df_15m_sq_ind["rsi"].iloc[-2]) if "rsi" in df_15m_sq_ind and not pd.isna(df_15m_sq_ind["rsi"].iloc[-2]) else 50.0
        atr_15_sq = float(df_15m_sq_ind["atr"].iloc[-2]) if "atr" in df_15m_sq_ind and not pd.isna(df_15m_sq_ind["atr"].iloc[-2]) else (c15_close * 0.004)
        adx_15_sq = float(df_15m_sq_ind["adx"].iloc[-2]) if "adx" in df_15m_sq_ind and not pd.isna(df_15m_sq_ind["adx"].iloc[-2]) else 25.0

        h4_tr_sq = str(tf_states.get("4H", "")).lower()
        eth_sq_sig = None
        if vol_sma_15 > 0 and c15_vol >= (1.8 * vol_sma_15) and body_15 >= 0.45:
            if c15_close > box_hi and h4_tr_sq == "bullish" and 48.0 <= rsi_15_sq <= 74.0:
                eth_sq_sig = "BUY"
            elif c15_close < box_lo and h4_tr_sq == "bearish" and 26.0 <= rsi_15_sq <= 52.0:
                eth_sq_sig = "SELL"

        if eth_sq_sig:
            is_btc_eth_ok, btc_eth_reason = is_btc_safe_for_altcoins(eth_sq_sig, symbol, tf_data)
            if not is_btc_eth_ok:
                logger.info(f"FILTERED ETH 15M SQUEEZE: {symbol} {eth_sq_sig} rejected by BTC Shield ({btc_eth_reason}).")
                eth_sq_sig = None

        if not eth_sq_sig:
            return None

        candle_15_ts_sq = str(df_15m_rc.index[-2])
        unique_eth_sq_key = f"15M_TightSqueeze_{eth_sq_sig}_{candle_15_ts_sq}"
        if is_already_sent(symbol, unique_eth_sq_key, eth_sq_sig, candle_15_ts_sq):
            return None

        micro_15_sq = await fetch_futures_microstructure_async(session, symbol, eth_sq_sig, df=df_15m_rc, closed_only=True)
        cvd_sq_ok = (micro_15_sq.get("cvd_metrics") or {}).get("is_aligned", True)
        if not cvd_sq_ok:
            return None

        box_mid = 0.5 * (box_hi + box_lo)
        retest_lim = (box_hi * 1.001) if eth_sq_sig == "BUY" else (box_lo * 0.999)
        raw_entry = min(c15_close, retest_lim) if eth_sq_sig == "BUY" else max(c15_close, retest_lim)
        entry = round_price(symbol, raw_entry)

        if eth_sq_sig == "BUY":
            raw_sl = min(float(df_15m_rc["low"].iloc[-6:-1].min()) - 0.3 * atr_15_sq, box_mid)
            sl = round_price(symbol, clamp_sl_to_asset_bounds(symbol, entry, raw_sl, "BUY", tf_label="1H"))
            cross_type_eth_sq = "🚀 ETH 15M Tight 12H Squeeze Breakout (Pullback Limit + CVD ✅)"
        else:
            raw_sl = max(float(df_15m_rc["high"].iloc[-6:-1].max()) + 0.3 * atr_15_sq, box_mid)
            sl = round_price(symbol, clamp_sl_to_asset_bounds(symbol, entry, raw_sl, "SELL", tf_label="1H"))
            cross_type_eth_sq = "🩸 ETH 15M Tight 12H Squeeze Breakdown (Pullback Limit + CVD ✅)"

        _ft_eth = build_full_trail_runner_fields(entry, sl, eth_sq_sig, symbol, setup_kind="breakout", tf_data=tf_data, df=df_15m_rc)
        tp1, tp2 = _ft_eth["tp1"], _ft_eth["tp2"]
        target_r = _ft_eth["target_r"]
        eth_sq_queued = await queue_alert(
            symbol=symbol,
            tf_label="15M",
            signal=eth_sq_sig,
            entry=entry,
            sl=sl,
            tp=tp1,
            tf_states=tf_states,
            cross_type=cross_type_eth_sq,
            candle_time=candle_15_ts_sq,
            macro_struct=macro_struct,
            tp1=tp1, tp2=tp2,
            rr1=_ft_eth["rr1"], rr2=_ft_eth["rr2"],
            lbl1=_ft_eth["lbl1"], lbl2=_ft_eth["lbl2"],
            tf_data=tf_data,
            is_special_list=(symbol in SPECIAL_LIST),
            rsi=rsi_15_sq,
            adx=adx_15_sq,
            is_dedicated_squeeze=True,
            is_eth_tight_squeeze=True,
            full_trail_mode=True,
            trail_trigger_r=_ft_eth["trail_trigger_r"],
            trail_lock_r=_ft_eth["trail_lock_r"],
            trail_gap_r=_ft_eth["trail_gap_r"],
        )
        if not eth_sq_queued:
            return None

        mark_sent(
            symbol, unique_eth_sq_key, eth_sq_sig, candle_15_ts_sq,
            entry=entry, sl=sl, tp=tp1, tp1=tp1, tp2=tp2,
            target_r=target_r, auto_be_r=0.0, limit_expire_mins=45.0,
            full_trail_mode=True,
            trail_trigger_r=_ft_eth["trail_trigger_r"],
            trail_lock_r=_ft_eth["trail_lock_r"],
            trail_gap_r=_ft_eth["trail_gap_r"],
        )
        set_coin_cooldown(symbol, "15M_TIGHT_SQUEEZE")
        aligned_eth_sq = sum(1 for t in ["1H", "4H", "1D", "1W"] if tf_states.get(t, "neutral").lower() == ("bullish" if eth_sq_sig == "BUY" else "bearish"))
        logger.info(f"⚡ ETH 15M TIGHT 12H SQUEEZE TRIGGERED: {symbol} [{eth_sq_sig}] @ {entry} SL={sl} TP={tp1} (Box={box_width:.2%}, Vol={c15_vol/vol_sma_15:.1f}x)")
        return {
            "symbol": symbol,
            "signal": eth_sq_sig,
            "entry": entry,
            "sl": sl,
            **_ft_eth,
            "auto_be_r": 0.0,
            "limit_expire_mins": 45.0,
            "aligned_count": max(aligned_eth_sq, 2),
            "is_3_htf_aligned": aligned_eth_sq >= 3,
            "is_30m_early": False,
            "is_special": (symbol in SPECIAL_LIST),
            "is_dedicated_squeeze": True,
            "is_eth_tight_squeeze": True,
            "unique_key": unique_eth_sq_key,
            "candle_ts": candle_15_ts_sq,
            "rsi": rsi_15_sq,
            "adx": adx_15_sq,
            "tf_label": "15M",
            "cross_type": cross_type_eth_sq,
        }
    except Exception as e_eth_sq:
        logger.warning(f"ETH 15M tight squeeze engine error for {symbol}: {e_eth_sq}", exc_info=True)
        return None


async def evaluate_ema_crossover_engine(
    symbol: str,
    tf_data: dict,
    tf_states: dict,
    macro_struct: str,
    in_crypto_shock: bool,
    active_btc_pos_dir: str | None = None,
    sq_alert_dir: str | None = None,
    record_quiet_event=None,
) -> list[dict]:
    """
    Section 1: Multi-Timeframe EMA 9/26 Crossover Scanner (5M/15M Gold, 30M early cross, 1H/4H/1D/1W).
    """
    from config import is_btc_symbol
    from state import is_already_sent, mark_sent, set_coin_cooldown
    from indicators import analyze_crossovers, find_last_crossover_time, build_full_trail_runner_fields
    from market_cache import is_btc_safe_for_altcoins, is_2star_1h_4h_bull_long
    from pullback_tracker import SPECIAL_LIST
    from telegram_bot import queue_alert

    if in_crypto_shock:
        return []

    collected = []
    tf_seconds_map = {
        "5M": 300,
        "15m": 900, "15M": 900,
        "30m": 1800, "30M": 1800,
        "1h": 3600, "1H": 3600,
        "4h": 14400, "4H": 14400,
        "1d": 86400, "1D": 86400,
        "1w": 604800, "1W": 604800,
    }
    is_gold = symbol in ["XAU/USDT", "XAUT/USDT", "XAUTUSDT"] or "XAU" in symbol.upper()

    for label in ["5M", "15M", "30M", "1H", "4H", "1D", "1W"]:
        if label in ["5M", "5m", "15M", "15m"] and not is_gold:
            continue

        df = tf_data.get(label)
        if df is None:
            df = tf_data.get(label.lower())
        if df is None:
            df = tf_data.get(label.upper())
        if df is None:
            continue

        crossovers = analyze_crossovers(df, symbol=symbol, tf_data=tf_data)
        candle_ts = str(df.index[-2]) if len(df) >= 2 else "unknown"

        for cross in crossovers:
            signal = cross["signal"]
            entry = cross["price"]
            sl = cross["sl"]
            cross_type = cross["type"]

            if label in ["30M", "30m"]:
                target_trend = "bullish" if signal == "BUY" else "bearish"
                is_1h_aligned = tf_states.get("1H", "").lower() == target_trend
                aligned_count_check = sum(1 for t in ["1H", "4H", "1D", "1W"] if tf_states.get(t, "neutral").lower() == target_trend)
                if not (is_1h_aligned and aligned_count_check >= 2):
                    logger.debug(f"30M signal for {symbol} [{signal}] skipped — less than 2-star HTF alignment.")
                    continue

                cross_candle = df.iloc[-2]
                vol_20_sma = df["volume"].iloc[-22:-2].mean() if len(df) >= 22 else df["volume"].mean()
                is_vol_surge = cross_candle["volume"] > (1.20 * vol_20_sma) if vol_20_sma > 0 else True
                df_ind = ensure_indicators(df)
                adx_val = df_ind.iloc[-2].get("adx", 0.0)
                is_adx_valid = (not pd.isna(adx_val)) and (adx_val >= 20.0)
                candle_body = abs(cross_candle["close"] - cross_candle["open"])
                candle_range = abs(cross_candle["high"] - cross_candle["low"])
                body_ratio = (candle_body / candle_range) if candle_range > 0 else 0
                is_valid_body = body_ratio >= 0.25

                if not (is_vol_surge and is_adx_valid and is_valid_body):
                    logger.debug(
                        f"30M signal for {symbol} [{signal}] skipped — Tech Quality Failed: "
                        f"Vol Surge:{is_vol_surge}, ADX >= 20:{is_adx_valid}, Body >= 25%:{is_valid_body}"
                    )
                    continue
                cross_type = "⚡ 30M Early Cross (3 HTF + 3 Tech Quality Signs ✅)"

            unique_key = f"{label}_{cross_type}"
            candle_time_utc = to_utc_dt(df.index[-2])
            now_utc = datetime.now(timezone.utc)
            tf_duration_seconds = tf_seconds_map.get(label, 3600)
            is_fresh_cross, seconds_since_close = is_closed_candle_fresh(
                candle_time_utc, tf_seconds=tf_duration_seconds,
                max_after_close_seconds=tf_duration_seconds, now_utc=now_utc,
            )
            if not is_fresh_cross:
                continue

            target_trend = "bullish" if signal == "BUY" else "bearish"
            is_30m_early = "30M Early Cross" in cross_type

            if str(label).upper() == "1H" and sq_alert_dir and str(signal).upper() == sq_alert_dir:
                logger.info(f"DEDUP SAME-CYCLE: {symbol} 1H {signal} crossover skipped — 1H Squeeze/Trap already queued.")
                continue

            if is_already_sent(symbol, unique_key, signal, candle_ts):
                continue

            risk = abs(entry - sl)
            if risk == 0:
                continue

            tp_label = cross.get("tp_label", "Liquidity Pool Target")
            rsi = cross.get("rsi")
            last_1h_cross_time = None
            if label in ["4H", "1D"] and "1H" in tf_data:
                last_1h_cross_time = find_last_crossover_time(tf_data["1H"], signal, cross_type)

            is_safe, btc_reason = is_btc_safe_for_altcoins(signal, symbol, tf_data)
            if not is_safe:
                logger.info(f"FILTERED CROSSOVER: {symbol} {signal} rejected by BTC Micro-Gate ({btc_reason}).")
                if record_quiet_event:
                    record_quiet_event(f"BTC Micro-Gate: {btc_reason}", f"{symbol} {label} {signal}")
                continue

            logger.info(f"NEW SIGNAL: {signal} {symbol} {label} ({cross_type}) | entry={entry} sl={sl} tp1={cross.get('tp1')} tp2={cross.get('tp2')}")
            is_special = symbol in SPECIAL_LIST
            open_time_iso = candle_time_utc.isoformat()
            is_btc_cont_1h = bool(
                is_btc_symbol(symbol)
                and active_btc_pos_dir
                and str(signal).upper() == str(active_btc_pos_dir).upper()
                and str(label).upper() in ["1H", "1HR", "60M"]
                and not is_30m_early
            )

            _ft_x = build_full_trail_runner_fields(
                entry, sl, signal, symbol,
                tp_override=cross.get("tp1") if ("LP Front-Run" in str(cross.get("lbl2") or "")) else None,
                setup_kind="standard", tf_data=tf_data, df=df,
            )
            tp1, tp2, tp = _ft_x["tp1"], _ft_x["tp2"], _ft_x["tp"]
            rr1, rr2, rr = _ft_x["rr1"], _ft_x["rr2"], _ft_x["rr"]
            lbl1, lbl2 = _ft_x["lbl1"], _ft_x["lbl2"]

            is_queued = await queue_alert(
                symbol, label, signal, entry, sl, tp, tf_states, cross_type,
                last_1h_cross_time, candle_time=open_time_iso, macro_struct=macro_struct,
                rr=rr, tp_label=tp_label, tf_data=tf_data, tp1=tp1, tp2=tp2, rr1=rr1, rr2=rr2,
                lbl1=lbl1, lbl2=lbl2, is_special_list=is_special, rsi=rsi, adx=cross.get("adx"),
                volume=cross.get("volume"), volume_sma=cross.get("volume_sma"),
                macd_line=cross.get("macd_line"), macd_signal_val=cross.get("macd_signal"),
                body_ratio=cross.get("body_ratio"),
                is_btc_continuation_trail=is_btc_cont_1h,
                full_trail_mode=True,
                trail_trigger_r=_ft_x["trail_trigger_r"],
                trail_lock_r=_ft_x["trail_lock_r"],
                trail_gap_r=_ft_x["trail_gap_r"],
            )
            if not is_queued:
                if record_quiet_event:
                    record_quiet_event("RSI / Quality Filter (ADX / Body / RSI)", f"{symbol} {label} {signal}")
                mark_sent(
                    symbol, unique_key, signal, candle_ts,
                    entry=entry, sl=sl, tp=tp, tp1=tp1, tp2=tp2,
                    target_r=_ft_x["target_r"], full_trail_mode=True,
                    trail_trigger_r=_ft_x["trail_trigger_r"],
                    trail_lock_r=_ft_x["trail_lock_r"],
                    trail_gap_r=_ft_x["trail_gap_r"],
                )
                continue

            is_3_htf_aligned = (
                tf_states.get("1H", "").lower() == target_trend
                and tf_states.get("4H", "").lower() == target_trend
                and tf_states.get("1D", "").lower() == target_trend
            )
            aligned_count = sum(1 for t in ["1H", "4H", "1D", "1W"] if tf_states.get(t, "neutral").lower() == target_trend)
            mark_sent(
                symbol, unique_key, signal, candle_ts,
                entry=entry, sl=sl, tp=tp, tp1=tp1, tp2=tp2,
                target_r=_ft_x["target_r"], full_trail_mode=True,
                trail_trigger_r=_ft_x["trail_trigger_r"],
                trail_lock_r=_ft_x["trail_lock_r"],
                trail_gap_r=_ft_x["trail_gap_r"],
            )
            set_coin_cooldown(symbol, tf=label)
            is_1h_4h_bull = is_2star_1h_4h_bull_long(signal, tf_states, label, symbol=symbol)
            collected.append({
                "symbol": symbol,
                "signal": signal,
                "entry": entry,
                "sl": sl,
                **_ft_x,
                "aligned_count": aligned_count,
                "is_3_htf_aligned": is_3_htf_aligned,
                "is_1h_4h_bull_long": is_1h_4h_bull,
                "tf_states": tf_states,
                "is_30m_early": is_30m_early,
                "is_special": is_special,
                "unique_key": unique_key,
                "candle_ts": candle_ts,
                "adx": cross.get("adx"),
                "rsi": rsi,
                "volume": cross.get("volume"),
                "volume_sma": cross.get("volume_sma"),
                "macd_line": cross.get("macd_line"),
                "macd_signal_val": cross.get("macd_signal"),
                "body_ratio": cross.get("body_ratio"),
                "tf_label": label,
                "cross_type": cross_type,
                "is_btc_continuation_trail": is_btc_cont_1h,
            })
    return collected


async def dispatch_btc_3m_scalp_alert(
    symbol: str,
    res_3m: dict,
    df_3m_btc,
    tf_data: dict,
    tf_states: dict,
    macro_struct: str,
    existing_candidates: list,
):
    """Alert & deduplication dispatch for BTC 15M+3M scalp result."""
    from state import is_already_sent, mark_sent
    from pullback_tracker import SPECIAL_LIST
    from telegram_bot import queue_alert

    sig_3m = res_3m["signal"]
    c3_ts = res_3m["candle_ts"]
    u_3m_key = f"3M_BTC_SCALP_{sig_3m}_{c3_ts}"
    has_higher_same_dir = any(
        str(c.get("tf_label") or "").upper() in ("1H", "1HR", "60M")
        and (not c.get("is_t5_bottom_long"))
        and str(c.get("signal") or "").upper() == str(sig_3m).upper()
        for c in existing_candidates
        if isinstance(c, dict)
    )
    if has_higher_same_dir or is_already_sent(symbol, u_3m_key, sig_3m, c3_ts):
        return None

    open_3m_iso = to_utc_dt(df_3m_btc.index[-2]).isoformat()
    target_3m_tr = "bullish" if sig_3m == "BUY" else "bearish"
    aligned_3m = sum(1 for t in ["1H", "4H", "1D", "1W"] if tf_states.get(t, "neutral").lower() == target_3m_tr)
    cross_type_3m = "⚡ BTC 15M Trend + 3M EMA Cross (Full Trail @ 1.25R -> Min 1:1)"
    q_3m_ok = await queue_alert(
        symbol=symbol,
        tf_label="3M",
        signal=sig_3m,
        entry=res_3m["entry"],
        sl=res_3m["sl"],
        tp=res_3m["tp1"],
        tf_states=tf_states,
        cross_type=cross_type_3m,
        candle_time=open_3m_iso,
        macro_struct=macro_struct,
        tp1=res_3m["tp1"],
        tp2=res_3m["tp2"],
        rr=res_3m["target_r"],
        rr1=res_3m["trail_trigger_r"],
        rr2=res_3m["target_r"],
        lbl1=f"{res_3m['trail_trigger_r']:g}R Lock +{res_3m['trail_lock_r']:g}R (Min 1:1)",
        lbl2=f"{res_3m['target_r']:g}R Runner Cap",
        tf_data=tf_data,
        is_special_list=(symbol in SPECIAL_LIST),
        rsi=res_3m["rsi"],
        adx=res_3m["adx"],
        volume=res_3m["volume"],
        volume_sma=res_3m["volume_sma"],
        macd_line=res_3m["macd_line"],
        macd_signal_val=res_3m["macd_signal_val"],
        body_ratio=res_3m["body_ratio"],
        is_btc_3m_scalp=True,
        full_trail_mode=True,
        trail_trigger_r=res_3m["trail_trigger_r"],
        trail_lock_r=res_3m["trail_lock_r"],
        trail_gap_r=res_3m["trail_gap_r"],
    )
    if not q_3m_ok:
        return None

    mark_sent(
        symbol, u_3m_key, sig_3m, c3_ts,
        entry=res_3m["entry"], sl=res_3m["sl"], tp=res_3m["tp1"],
        tp1=res_3m["tp1"], tp2=res_3m["tp2"],
        target_r=res_3m["target_r"], auto_be_r=res_3m["auto_be_r"],
        entry_adx=res_3m["entry_adx_1h"], is_choppy_entry=res_3m["is_choppy_entry"],
        full_trail_mode=True,
        trail_trigger_r=res_3m["trail_trigger_r"],
        trail_lock_r=res_3m["trail_lock_r"],
        trail_gap_r=res_3m["trail_gap_r"],
    )
    logger.info(
        f"⚡ BTC 15M+3M TRIGGERED: {symbol} [{sig_3m}] @ {res_3m['entry']} "
        f"SL={res_3m['sl']} CapTP={res_3m['tp1']} (RSI={res_3m['rsi']:.1f}, ADX={res_3m['adx']:.1f})"
    )
    return {
        "aligned_count": aligned_3m,
        "is_3_htf_aligned": aligned_3m >= 3,
        "is_special": (symbol in SPECIAL_LIST),
        "unique_key": u_3m_key,
        "cross_type": cross_type_3m,
    }


async def evaluate_auto_trade_eligibility(session, c: dict) -> tuple[bool, str]:
    """
    Unified institutional auto-trade eligibility gate covering Maintenance/Weekend windows,
    asset allowlist, post-SL cooldown, setup-specific validators, AI score, RSI gate,
    and Funding Rate Squeeze Shield.
    """
    from config import (
        is_night_maintenance_window,
        AUTO_TRADE_EXCLUDED_SYMBOLS,
        is_weekend_trading_blocked,
        is_btc_symbol,
        _is_sat_or_sun_utc_or_ist,
        is_allowed_trading_asset,
    )
    from executor import is_us_stock_token, is_unsupported_shark_contract, to_shark_symbol
    from state import is_post_sl_cooldown
    from market_cache import (
        get_healthy_rsi_bounds,
        validate_runaway_chase,
        is_commodity_symbol as _is_comm_el,
        is_2star_1h_4h_bull_long,
        evaluate_rsi_and_ai_gate,
        validate_2star_quality,
        validate_standard_conviction,
    )
    from signal_analyser import analyse_signal
    from fetcher import fetch_futures_microstructure_async

    if is_night_maintenance_window():
        return False, "Night Maintenance Mode active (12:30 AM - 05:30 AM IST) — Auto-execution paused to protect capital."

    sym = c.get("symbol", "")
    sym_upper = sym.upper()
    sig = c.get("signal", "BUY").upper()
    stars = c.get("aligned_count", 0)
    rsi = c.get("rsi")

    sym_clean = sym_upper.replace("/", "").replace("_", "").replace("-", "").split(":")[0]
    if sym_clean == "XAUUSD":
        return False, "OANDA XAU/USD disabled — Gold trading strictly uses Binance Futures XAU/USDT."
    if sym_clean in ("XAGUSD", "CLUSD", "NATGASUSD", "BZUSD"):
        return False, f"Legacy /USD CFD ({sym}) disabled — Commodity trading strictly uses /USDT Perpetuals."
    sym_base = sym_clean.replace("USDT", "").replace("USD", "").replace("FDUSD", "")
    for excl in AUTO_TRADE_EXCLUDED_SYMBOLS:
        excl_clean = excl.upper().replace("/", "").replace("_", "")
        excl_base = excl_clean.replace("USDT", "").replace("USD", "").replace("FDUSD", "")
        if sym_clean == excl_clean or sym_base == excl_base:
            return False, f"Symbol {sym} is in AUTO_TRADE_EXCLUDED_SYMBOLS config."

    if is_weekend_trading_blocked(sym):
        return False, f"Weekend trading paused for {sym} (Sat/Sun per directive). Weekdays only."
    if c.get("is_btc_3m_scalp") and _is_sat_or_sun_utc_or_ist():
        return False, "Weekend trading strictly paused for BTC 3M setup (Mon-Fri only)."

    if is_us_stock_token(sym):
        return False, f"{sym} is a US Stock Token (Automated execution disabled per user directive; Telegram signal only)."
    if is_unsupported_shark_contract(to_shark_symbol(sym)):
        return False, f"{sym} is not listed on Shark Exchange (Error 2303 — signal only)."

    if not is_allowed_trading_asset(sym):
        return False, f"{sym} is outside Approved Top 25 volume crypto & commodities list."

    is_t5_setup = bool(c.get("is_t5_bottom_long") or "1H_T5_" in str(c.get("unique_key") or "").upper())
    if not is_t5_setup:
        on_sl_cd, rem_sl_mins = is_post_sl_cooldown(sym, sig, max_hours=3.0)
        if on_sl_cd:
            return False, f"Post-SL 3h Cooldown: {sym} [{sig}] stopped out recently ({rem_sl_mins:.0f}m remaining). Opposite trend-change or T5 setup allowed."

    if c.get("is_trap_reversal") or c.get("is_t5_bottom_long"):
        if c.get("is_t5_bottom_long"):
            if rsi is not None:
                try:
                    f_rsi = float(rsi)
                    if f_rsi > 62.0:
                        return False, f"T5 Bottom Long rejected — 1H RSI {f_rsi:.1f} overbought (> 62.0)."
                except (ValueError, TypeError):
                    pass
            d_min48 = c.get("min_1d_rsi_48h")
            d_cur = c.get("daily_rsi")
            if d_min48 is not None and float(d_min48) >= 30.0:
                return False, f"T5 Bottom Long rejected — 48h Min 1D RSI {float(d_min48):.1f} >= 30.0."
            if d_cur is not None and float(d_cur) > 35.0:
                return False, f"T5 Bottom Long rejected — live 1D RSI {float(d_cur):.1f} > 35.0."
            if c.get("has_taker_data") and c.get("delta_pct") is not None and float(c.get("delta_pct")) < -5.0:
                return False, f"T5 Bottom Long rejected — 1H taker delta {float(c.get('delta_pct')):+.1f}% < -5.0%."
            return True, "Eligible (T5 1D<30 Liquidity Sweep + BullDiv + EMA9 Reclaim + BuyVol)"
        if rsi is not None:
            try:
                f_rsi = float(rsi)
                if sig == "BUY" and f_rsi > 45.0:
                    return False, f"Bear Trap BUY rejected — RSI {f_rsi:.1f} not oversold enough (> 45.0)."
                elif sig == "SELL" and f_rsi < 55.0:
                    return False, f"Bull Trap SELL rejected — RSI {f_rsi:.1f} not overbought enough (< 55.0)."
            except (ValueError, TypeError):
                pass
        return True, "Eligible (1H SFP / Trap Reversal with Reclaim + Sweep Guard)"

    if c.get("is_dedicated_squeeze"):
        if rsi is not None:
            try:
                f_rsi = float(rsi)
                sq_min, sq_max = get_healthy_rsi_bounds(sig, c.get("tf_label", "1H"), setup_kind="squeeze")
                if not (sq_min <= f_rsi <= sq_max):
                    return False, f"Squeeze {sig} RSI {f_rsi:.1f} is outside unified zone [{sq_min:g} - {sq_max:g}]."
            except (ValueError, TypeError):
                pass
        return True, "Eligible (1H Squeeze Breakout with Verified Coiling + CVD)"

    if c.get("is_runaway_chase"):
        f_rsi_rc = None
        if rsi is not None:
            try:
                f_rsi_rc = float(rsi)
            except (ValueError, TypeError):
                pass
        rc_pre = c.get("analysis")
        if not (isinstance(rc_pre, dict) and "score" in rc_pre):
            rc_pre = analyse_signal(
                symbol=sym,
                signal=sig,
                rsi=f_rsi_rc,
                adx=c.get("adx"),
                volume=c.get("volume"),
                volume_sma=c.get("volume_sma"),
                macd_line=c.get("macd_line"),
                macd_signal_val=c.get("macd_signal_val"),
                body_ratio=c.get("body_ratio"),
                aligned_count=stars,
                tf_label=c.get("tf_label", "15M"),
                cross_type=c.get("cross_type", ""),
            )
            c["analysis"] = rc_pre
        rc_tot = int(rc_pre.get("score", 0))
        rc_non_rsi = int(c.get("non_rsi_score") if c.get("non_rsi_score") is not None else (rc_tot - int((rc_pre.get("components") or {}).get("rsi", 0))))
        rc_ok, rc_reason = validate_runaway_chase(
            sig,
            f_rsi_rc,
            body_ratio=c.get("body_ratio"),
            upper_wick=c.get("upper_wick_ratio"),
            lower_wick=c.get("lower_wick_ratio"),
            vol_ratio=c.get("vol_ratio"),
            adx_1h=float(c.get("adx_1h")) if c.get("adx_1h") is not None else (float(c.get("adx")) if c.get("adx") is not None else None),
            analysis_score=rc_tot,
            non_rsi_score=rc_non_rsi,
            delta_pct=c.get("delta_pct"),
            has_taker_data=bool(c.get("has_taker_data", False)),
            cvd_aligned=c.get("cvd_aligned"),
            absorption_flag=bool(c.get("absorption_flag", False)),
            adx_15m=float(c.get("adx_15m")) if c.get("adx_15m") is not None else None,
            is_clean_cascade=bool(c.get("is_clean_cascade", False)),
        )
        if not rc_ok:
            return False, rc_reason
        if c.get("ob_wall_blocking"):
            return False, (c.get("ob_wall_reason") or "Blocked by opposing Futures orderbook wall.")
        if not _is_comm_el(sym) and c.get("funding_pct") is not None:
            f_pct = float(c.get("funding_pct"))
            if sig == "SELL" and f_pct <= -0.040:
                return False, f"Runaway SELL funding negative ({f_pct:+.4f}%) — Short Squeeze risk."
            if sig == "BUY" and f_pct >= 0.050:
                return False, f"Runaway BUY funding positive ({f_pct:+.4f}%) — Long Liquidation risk."
        return True, f"Eligible ({rc_reason} + 1H/HTF/CVD/Funding + Wide ATR SL)"

    if str(c.get("tf_label", "")).upper() == "30M" or c.get("is_30m_early"):
        return False, "30M Crossovers restricted to Telegram signal-only (auto-execution uses 1H+ setups)."

    if c.get("is_btc_3m_scalp"):
        try:
            micro_3m = await fetch_futures_microstructure_async(session, sym, signal=sig)
            f_3m = float(micro_3m.get("funding_pct", 0.01))
            c["funding_pct"] = f_3m
            if sig == "SELL" and f_3m <= -0.040:
                return False, f"BTC 3M SELL funding negative ({f_3m:+.4f}%) — Short Squeeze shield."
            if sig == "BUY" and f_3m >= 0.050:
                return False, f"BTC 3M BUY funding positive ({f_3m:+.4f}%) — Long Liquidation shield."
        except Exception:
            pass
        return True, "Eligible (BTC 15m Trend + 3m EMA Cross + Full Trail @ 1.5R)"

    if c.get("is_btc_continuation_trail") and is_btc_symbol(sym):
        return True, "Eligible (BTC Same-Dir 1H Continuation Profit Trail)"

    is_2star_bull_long = is_2star_1h_4h_bull_long(sig, c.get("tf_states"), c.get("tf_label", "1H"), cand=c, symbol=sym)
    if stars < 3 and not is_2star_bull_long:
        return False, f"Confluence is only {stars}/4 stars (Minimum 3-Star HTF alignment required for execution)."

    f_rsi_val = None
    if rsi is not None:
        try:
            f_rsi_val = float(rsi)
        except (ValueError, TypeError):
            pass

    pre_analysis = c.get("analysis")
    if isinstance(pre_analysis, dict) and "score" in pre_analysis:
        analysis = pre_analysis
    else:
        analysis = analyse_signal(
            symbol=sym,
            signal=sig,
            rsi=f_rsi_val,
            adx=c.get("adx"),
            volume=c.get("volume"),
            volume_sma=c.get("volume_sma"),
            macd_line=c.get("macd_line"),
            macd_signal_val=c.get("macd_signal_val"),
            body_ratio=c.get("body_ratio"),
            aligned_count=stars,
            tf_label=c.get("tf_label", "1H"),
            cross_type=c.get("cross_type", ""),
        )
    quality_score = int(analysis.get("score", 0))
    verdict = analysis.get("verdict", "N/A")
    c["quality_score"] = quality_score
    c["analysis"] = analysis

    rsi_ok, used_ai_override, rsi_fail_reason = evaluate_rsi_and_ai_gate(
        sig, c.get("tf_label", "1H"), f_rsi_val,
        ai_score=quality_score, allow_ai_override=True,
    )
    is_retest = c.get("is_retest", False) or "retest" in str(c.get("cross_type", "")).lower()
    from market_cache import is_commodity_symbol
    is_commodity_sym = is_commodity_symbol(sym)
    is_strict_2star = (stars < 3 and is_2star_bull_long)

    if not rsi_ok:
        return False, f"{rsi_fail_reason} (AI Quality Score {quality_score}/100 or extreme RSI exhaustion)."
    if used_ai_override:
        logger.info(
            f"🚀 AI QUALITY OVERRIDE for {sym} [{sig}]: Score {quality_score}/100 > 77 with {stars}★ Confluence! "
            f"Executing trade despite RSI ({rsi_fail_reason}) per user directive."
        )
    else:
        min_score_required = 72 if is_strict_2star else (68 if is_retest else (65 if stars >= 4 else 70))
        if quality_score < min_score_required:
            comps = analysis.get("components", {})
            comp_summary = (
                f"HTF:{comps.get('htf',0)}/20, RSI:{comps.get('rsi',0)}/20, "
                f"Vol:{comps.get('volume',0)}/15, ADX:{comps.get('adx',0)}/15, "
                f"MACD:{comps.get('macd',0)}/10, Body:{comps.get('body',0)}/10, Session:{comps.get('session',0)}/10"
            )
            return False, f"Multi-Factor Score is {quality_score}/100 (< {min_score_required} required | {verdict} | Breakdown: {comp_summary})"

    if is_strict_2star:
        ok_2s, reason_2s = validate_2star_quality(c, quality_score, is_commodity=is_commodity_sym)
        if not ok_2s:
            return False, reason_2s
    elif not c.get("is_dedicated_squeeze") and not c.get("is_runaway_chase") and not c.get("is_trap_reversal") and not c.get("is_t5_bottom_long") and not c.get("is_btc_3m_scalp") and not c.get("is_btc_continuation_trail"):
        ok_conv, reason_conv = validate_standard_conviction(
            c, quality_score, is_commodity=is_commodity_sym, is_retest=is_retest,
        )
        if not ok_conv:
            return False, reason_conv

    if not is_commodity_sym and not c.get("is_trap_reversal") and not c.get("is_t5_bottom_long"):
        try:
            micro_data = await fetch_futures_microstructure_async(session, sym, signal=sig)
            funding_pct = float(micro_data.get("funding_pct", 0.01))
            c["funding_pct"] = funding_pct
            if sig == "SELL" and funding_pct <= -0.040:
                return False, f"Funding Rate is heavily negative ({funding_pct:+.4f}%). Retail overcrowded SHORT — high risk of Short Squeeze trap."
            if sig == "BUY" and funding_pct >= 0.050:
                return False, f"Funding Rate is heavily positive ({funding_pct:+.4f}%). Retail overcrowded LONG — high risk of Long Liquidation cascade."
        except Exception as e_fr:
            logger.debug(f"Funding rate check bypassed for {sym}: {e_fr}")

    rsi_status_lbl = "AI Score > 77 Override" if used_ai_override else "RSI Healthy"
    return True, f"Eligible ({stars}★ Confluence, {rsi_status_lbl}, Score: {quality_score}/100, Funding Clean)"
