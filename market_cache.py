"""
market_cache.py — In-memory market analysis cache for instant Telegram filtering.
Maintains latest EMA status across 1H, 4H, 8H, 1D, 1W for all scanned coins.
Supports ANY single timeframe, any combination, and full confluence queries.
"""

import logging
import zoneinfo
from datetime import datetime, timezone
from indicators import _compute_indicators

logger = logging.getLogger("market_cache")

ist_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
TF_HOURS = {"15m": 0.25, "1H": 1, "4H": 4, "1D": 24, "1W": 168}
VALID_TFS = ["15m", "1H", "4H", "1D", "1W"]

# In-memory dictionary: symbol -> market status
MARKET_CACHE = {}

def update_symbol_cache(symbol: str, tf_data: dict) -> None:
    """Updates in-memory market cache for a single symbol using its fetched timeframes."""
    if not tf_data:
        return
        
    tf_summary = {}
    latest_price = 0.0
    
    for tf in VALID_TFS:
        from config import get_tf_df
        df = get_tf_df(tf_data, tf)
        if df is None or len(df) < 15:
            tf_summary[tf] = {
                "trend": "Neutral",
                "detail": "Neutral",
                "bars_ago": -1,
                "pct_move": 0.0
            }
            continue
            
        try:
            df = _compute_indicators(df)
            row = df.iloc[-2] if len(df) >= 2 else df.iloc[-1]
            current_close = row['close']
            if latest_price == 0.0:
                latest_price = current_close
                
            ema9 = float(row.get('ema_9', 0.0) or 0.0)
            ema26 = float(row.get('ema_26', 0.0) or 0.0)
            if ema9 != ema9 or ema26 != ema26 or (ema9 == 0.0 and ema26 == 0.0):
                trend = "Neutral"
            else:
                trend = "Bullish" if ema9 > ema26 else "Bearish"
            
            bars_ago = -1
            cross_price = None
            cross_dt = None
            
            # Find most recent crossover
            for i in range(len(df)-2, 1, -1):
                cur = df.iloc[i]
                prev = df.iloc[i-1]
                if trend == "Bullish" and prev['ema_9'] <= prev['ema_26'] and cur['ema_9'] > cur['ema_26']:
                    bars_ago = (len(df) - 2) - i
                    cross_price = cur['close']
                    cross_dt = df.index[i]
                    break
                elif trend == "Bearish" and prev['ema_9'] >= prev['ema_26'] and cur['ema_9'] < cur['ema_26']:
                    bars_ago = (len(df) - 2) - i
                    cross_price = cur['close']
                    cross_dt = df.index[i]
                    break
                    
            pct_move = 0.0
            detail_str = ""
            if cross_dt is not None and cross_price is not None and bars_ago >= 0:
                if isinstance(cross_dt, str):
                    dt = datetime.fromisoformat(cross_dt.replace("Z", "+00:00"))
                else:
                    dt = cross_dt
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ist_dt = dt.astimezone(ist_tz)
                elapsed_hrs = bars_ago * TF_HOURS.get(tf, 1)
                
                now_ist = datetime.now(timezone.utc).astimezone(ist_tz)
                time_fmt = ist_dt.strftime("%d-%b %H:%M IST")
                pct_move = ((current_close - cross_price) / cross_price) * 100
                detail_str = f"{pct_move:+.2f}% | {time_fmt}"
            else:
                detail_str = f"{trend} Structure"
                
            prev_row = df.iloc[-3] if len(df) >= 3 else row
            raw_rsi = float(row.get('rsi', 0.0) or 0.0)
            raw_adx = float(row.get('adx', 0.0) or 0.0)
            prev_adx = float(prev_row.get('adx', 0.0) or 0.0)
            c_cur = float(row.get('close', 0.0) or 0.0)
            e26_cur = float(row.get('ema_26', 0.0) or 0.0)
            c_prv = float(prev_row.get('close', 0.0) or 0.0)
            e26_prv = float(prev_row.get('ema_26', 0.0) or 0.0)
            two_below_26 = bool(c_cur > 0 and e26_cur > 0 and c_prv > 0 and e26_prv > 0 and c_cur < e26_cur and c_prv < e26_prv)
            two_above_26 = bool(c_cur > 0 and e26_cur > 0 and c_prv > 0 and e26_prv > 0 and c_cur > e26_cur and c_prv > e26_prv)
            tf_summary[tf] = {
                "trend": trend,
                "ema9": ema9,
                "ema26": ema26,
                "rsi": raw_rsi if raw_rsi == raw_rsi else 0.0,
                "adx": raw_adx if raw_adx == raw_adx else 0.0,
                "adx_prev": prev_adx if prev_adx == prev_adx else 0.0,
                "two_bar_below_ema26": two_below_26,
                "two_bar_above_ema26": two_above_26,
                "bars_ago": bars_ago,
                "cross_price": cross_price,
                "detail": detail_str,
                "pct_move": pct_move
            }
        except Exception:
            tf_summary[tf] = {
                "trend": "Neutral",
                "detail": "Data Error",
                "bars_ago": -1,
                "pct_move": 0.0
            }
            
    daily_ctx = extract_daily_bottom_context(get_tf_df(tf_data, "1D"), latest_price)
    d_live = daily_ctx.get("daily_live_rsi")

    extra_reclaim_tfs = {}
    for ex_tf in ("3M", "5M", "30M"):
        ex_df = get_tf_df(tf_data, ex_tf)
        if ex_df is not None and len(ex_df) >= 28:
            try:
                ex_ind = _compute_indicators(ex_df)
                r_c = ex_ind.iloc[-2]
                r_p = ex_ind.iloc[-3]
                cc, ee = float(r_c.get("close", 0.0) or 0.0), float(r_c.get("ema_26", 0.0) or 0.0)
                pc, pe = float(r_p.get("close", 0.0) or 0.0), float(r_p.get("ema_26", 0.0) or 0.0)
                if cc > 0 and ee > 0 and pc > 0 and pe > 0:
                    extra_reclaim_tfs[ex_tf] = {
                        "two_bar_below_ema26": bool(cc < ee and pc < pe),
                        "two_bar_above_ema26": bool(cc > ee and pc > pe),
                    }
            except Exception:
                pass

    MARKET_CACHE[symbol] = {
        "price": latest_price,
        "updated_at": datetime.now(timezone.utc),
        "timeframes": tf_summary,
        "reclaim_tfs": extra_reclaim_tfs,
        "daily_live_rsi": d_live,
        "daily_closed_rsi": daily_ctx.get("daily_closed_rsi"),
        "pdl": daily_ctx.get("pdl"),
        "low_7d": daily_ctx.get("low_7d"),
        "in_daily_bottom_zone": bool(d_live is not None and d_live < 30.0),
    }

    from config import is_btc_symbol
    if is_btc_symbol(symbol):
        update_btc_pulse(tf_data)

_BTC_PULSE = {}

def _max_recent_candle_range_pct(df) -> float:
    """Returns max (high - low) / open * 100 across latest closed and forming bars."""
    if df is None or len(df) < 1:
        return 0.0
    max_rng = 0.0
    for idx in (-2, -1):
        if abs(idx) <= len(df):
            bar = df.iloc[idx]
            o = float(bar.get("open", 0.0) or 0.0)
            h = float(bar.get("high", 0.0) or 0.0)
            l = float(bar.get("low", 0.0) or 0.0)
            if o > 0 and h >= l:
                max_rng = max(max_rng, ((h - l) / o) * 100.0)
    return max_rng


def update_btc_pulse(tf_data: dict) -> None:
    global _BTC_PULSE
    try:
        from config import get_tf_df
        df_15m = get_tf_df(tf_data, "15M")
        df_1h = get_tf_df(tf_data, "1H")
        df_4h = get_tf_df(tf_data, "4H")
        
        dumping_15m = False
        pumping_15m = False
        if df_15m is not None and len(df_15m) >= 5:
            df_15m_ind = _compute_indicators(df_15m)
            c = df_15m_ind.iloc[-1]
            c_open = float(c['open'])
            c_close = float(c['close'])
            c_ema9 = float(c.get('ema_9', c_close))
            # Dumping if red candle closing below 9 EMA
            if c_close < c_open and c_close < c_ema9:
                dumping_15m = True
            # Pumping if green candle closing above 9 EMA
            elif c_close > c_open and c_close > c_ema9:
                pumping_15m = True

        btc_1h_bullish = False
        btc_1h_bearish = False
        btc_1h_reclaimed_bull = False
        btc_1h_reclaimed_bear = False
        btc_1h_rsi = None
        btc_1h_live_rsi = None
        if df_1h is not None and len(df_1h) >= 26:
            df_1h_ind = _compute_indicators(df_1h)
            c1 = df_1h_ind.iloc[-1]
            c1_close = float(c1['close'])
            c1_ema9 = float(c1.get('ema_9', c1_close))
            c1_ema26 = float(c1.get('ema_26', c1_close))
            if c1_close > c1_ema26 and c1_ema9 >= c1_ema26:
                btc_1h_bullish = True
            elif c1_close < c1_ema26 and c1_ema9 <= c1_ema26:
                btc_1h_bearish = True

            raw_live_rsi = c1.get('rsi')
            if raw_live_rsi is not None and raw_live_rsi == raw_live_rsi:
                btc_1h_live_rsi = float(raw_live_rsi)

            c1_closed = df_1h_ind.iloc[-2] if len(df_1h_ind) >= 2 else c1
            raw_closed_rsi = c1_closed.get('rsi')
            if raw_closed_rsi is not None and raw_closed_rsi == raw_closed_rsi:
                btc_1h_rsi = float(raw_closed_rsi)
            elif btc_1h_live_rsi is not None:
                btc_1h_rsi = btc_1h_live_rsi

            # 2-bar confirmed 1H EMA26 reclaim detects V-reversals / top breakdowns before lagging EMA9/26 cross
            if len(df_1h_ind) >= 3:
                c1_prev = df_1h_ind.iloc[-3]
                cc_cl = float(c1_closed['close'])
                cc_e26 = float(c1_closed.get('ema_26', cc_cl))
                pc_cl = float(c1_prev['close'])
                pc_e26 = float(c1_prev.get('ema_26', pc_cl))
                if cc_cl > cc_e26 and pc_cl > pc_e26:
                    btc_1h_reclaimed_bull = True
                elif cc_cl < cc_e26 and pc_cl < pc_e26:
                    btc_1h_reclaimed_bear = True

        btc_2h_ret = 0.0
        if df_1h is not None and len(df_1h) >= 3:
            c1_prev2 = float(df_1h['close'].iloc[-3])
            c1_now = float(df_1h['close'].iloc[-1])
            if c1_prev2 > 0:
                btc_2h_ret = ((c1_now - c1_prev2) / c1_prev2) * 100.0

        btc_4h_ret = 0.0
        if df_4h is not None and len(df_4h) >= 2:
            prev_4h_c = float(df_4h['close'].iloc[-2] or 0.0)
            if prev_4h_c > 0:
                btc_4h_ret = float(((df_4h['close'].iloc[-1] - prev_4h_c) / prev_4h_c) * 100.0)

        btc_1h_range_pct = _max_recent_candle_range_pct(df_1h)
        btc_4h_range_pct = _max_recent_candle_range_pct(df_4h)

        # BTC 15M Liquidity-Sweep & Counter-Breakout Reversal Detector:
        # Flags sharp V-reversal liquidity sweeps (12-bar & 6-bar) AND strong 15M breakout/breakdown
        # reversals breaking 6-bar structure so open profitable crypto trades lock gains tightly.
        sweep_rev_up = False
        sweep_rev_down = False
        if df_15m is not None and len(df_15m) >= 14:
            sw_hist = df_15m.iloc[-14:-2]
            sw_low_12 = float(sw_hist["low"].astype(float).min())
            sw_high_12 = float(sw_hist["high"].astype(float).max())
            sw_hist_6 = df_15m.iloc[-8:-2]
            sw_low_6 = float(sw_hist_6["low"].astype(float).min())
            sw_high_6 = float(sw_hist_6["high"].astype(float).max())
            for bar_idx in (-2, -1):
                b = df_15m.iloc[bar_idx]
                b_o = float(b["open"])
                b_h = float(b["high"])
                b_l = float(b["low"])
                b_c = float(b["close"])
                b_rng = max(b_h - b_l, 1e-9)
                low_wick_r = (b_c - b_l) / b_rng
                high_wick_r = (b_h - b_c) / b_rng
                wick_sw_up = (
                    (b_l < sw_low_12 and b_c >= sw_low_12 * 0.9995 and low_wick_r >= 0.40 and (b_c >= b_o or low_wick_r >= 0.55))
                    or (b_l < sw_low_6 and b_c >= sw_low_6 * 0.9995 and low_wick_r >= 0.45 and b_c > b_o)
                )
                imp_brk_up = bool(b_o > 0 and ((b_c - b_o) / b_o) >= 0.0055 and b_h > sw_high_6 and low_wick_r >= 0.65)
                if wick_sw_up or imp_brk_up:
                    sweep_rev_up = True

                wick_sw_dn = (
                    (b_h > sw_high_12 and b_c <= sw_high_12 * 1.0005 and high_wick_r >= 0.40 and (b_c <= b_o or high_wick_r >= 0.55))
                    or (b_h > sw_high_6 and b_c <= sw_high_6 * 1.0005 and high_wick_r >= 0.45 and b_c < b_o)
                )
                imp_brk_dn = bool(b_o > 0 and ((b_o - b_c) / b_o) >= 0.0055 and b_l < sw_low_6 and high_wick_r >= 0.65)
                if wick_sw_dn or imp_brk_dn:
                    sweep_rev_down = True

        _BTC_PULSE.update({
            "btc_15m_dumping": dumping_15m,
            "btc_15m_pumping": pumping_15m,
            "btc_15m_sweep_reversal_up": sweep_rev_up,
            "btc_15m_sweep_reversal_down": sweep_rev_down,
            "btc_1h_bullish": btc_1h_bullish,
            "btc_1h_bearish": btc_1h_bearish,
            "btc_1h_reclaimed_bull": btc_1h_reclaimed_bull,
            "btc_1h_reclaimed_bear": btc_1h_reclaimed_bear,
            "btc_1h_rsi": btc_1h_rsi,
            "btc_1h_live_rsi": btc_1h_live_rsi,
            "btc_2h_ret": btc_2h_ret,
            "btc_4h_ret": btc_4h_ret,
            "btc_1h_range_pct": btc_1h_range_pct,
            "btc_4h_range_pct": btc_4h_range_pct,
            "updated_at": datetime.now(timezone.utc)
        })
    except Exception:
        pass


def get_btc_sweep_reversal_context() -> dict:
    """Returns latest BTC 15M liquidity-sweep V-reversal flags to shield open crypto profits."""
    return {
        "sweep_up": bool(_BTC_PULSE.get("btc_15m_sweep_reversal_up", False)),
        "sweep_down": bool(_BTC_PULSE.get("btc_15m_sweep_reversal_down", False)),
    }


def is_btc_weekend_wild_move() -> bool:
    """
    Returns True when BTC shows active wild volatility/momentum (15M shock/cascade
    or sharp multi-hour move/range expansion), unlocking BTC/ETH weekend trading
    while keeping quiet/choppy weekends skipped.
    """
    try:
        from indicators import get_btc_shock_context
        if get_btc_shock_context().get("active"):
            return True
    except Exception:
        pass

    pulse = _BTC_PULSE
    if not pulse:
        return False
    return bool(
        abs(float(pulse.get("btc_2h_ret") or 0.0)) >= 1.8
        or abs(float(pulse.get("btc_4h_ret") or 0.0)) >= 2.5
        or float(pulse.get("btc_1h_range_pct") or 0.0) >= 2.0
        or float(pulse.get("btc_4h_range_pct") or 0.0) >= 2.8
    )


async def refresh_btc_pulse_async(session, semaphore) -> None:
    """Refreshes _BTC_PULSE sequentially before parallel altcoin scans so no symbol reads stale BTC state."""
    try:
        import asyncio
        from config import OHLCV_LIMIT
        from fetcher import fetch_ohlcv_async

        df_15m, df_1h, df_4h = await asyncio.gather(
            fetch_ohlcv_async(session, "BTC/USDT", "15m", OHLCV_LIMIT, semaphore),
            fetch_ohlcv_async(session, "BTC/USDT", "1h", OHLCV_LIMIT, semaphore),
            fetch_ohlcv_async(session, "BTC/USDT", "4h", OHLCV_LIMIT, semaphore),
        )
        update_btc_pulse({"15M": df_15m, "1H": df_1h, "4H": df_4h})
    except Exception:
        pass

def is_commodity_symbol(symbol: str) -> bool:
    """Identifies Commodities (Gold, Silver, Crude Oil, Natgas, Brent, etc.). Single source in config.py."""
    from config import is_commodity_symbol as _cfg_is_comm
    return _cfg_is_comm(symbol)


def is_stock_symbol(symbol: str) -> bool:
    """Identifies US Equity synthetics/tokens decoupled from BTC. Single source in config.py."""
    from config import is_us_stock_token
    return is_us_stock_token(symbol)


def is_btc_safe_for_altcoins(
    signal: str,
    symbol: str,
    alt_tf_data: dict = None,
    is_cascade_chaser: bool = False,
    is_bottom_reversal: bool = False,
    is_pullback_retest: bool = False,
) -> tuple:
    from config import clean_contract_symbol, is_btc_symbol
    clean_sym = clean_contract_symbol(symbol)

    # 1. BTC itself is exempt
    if is_btc_symbol(clean_sym) or clean_sym.startswith("WBTC"):
        return True, "Exempt (BTC)"

    # 2. USER DIRECTIVE: Commodities are 100% exempt from BTC Micro-Gate & correlation
    if is_commodity_symbol(symbol):
        return True, f"Exempt (Commodity {symbol} decoupled from BTC)"

    # 3. US Equities are exempt
    if is_stock_symbol(symbol):
        return True, f"Exempt (Stock {symbol} decoupled from BTC)"

    pulse = _BTC_PULSE
    if not pulse:
        return True, "No BTC pulse yet"

    sig_clean = str(signal).upper()

    # Rule 1: BTC Micro-Gate (15M Correlation), 2H Velocity, 2-Bar Reclaim & 1H RSI Exhaustion Shield
    btc_2h_ret = float(pulse.get("btc_2h_ret", 0.0))
    btc_1h_rsi = pulse.get("btc_1h_rsi")
    btc_live_rsi = pulse.get("btc_1h_live_rsi")
    if sig_clean in ["BUY", "LONG"]:
        if not is_pullback_retest and pulse.get("btc_15m_dumping", False):
            return False, "BTC currently dumping below 15M 9 EMA"
        if not is_bottom_reversal and not is_cascade_chaser:
            if pulse.get("btc_1h_bearish", False):
                return False, "BTC 1H Macro is Bearish (Below 26 EMA) — Altcoin Longs prohibited"
            if pulse.get("btc_1h_reclaimed_bear", False):
                return False, "BTC closed 2 consecutive 1H bars below 26 EMA — Altcoin Longs blocked"
        if btc_2h_ret <= (-8.0 if is_bottom_reversal else -1.8):
            return False, f"BTC 2H drop {btc_2h_ret:+.2f}% — Altcoin Longs blocked"
        if not is_cascade_chaser and (
            (btc_1h_rsi is not None and btc_1h_rsi >= 72.0) or (btc_live_rsi is not None and btc_live_rsi >= 75.0)
        ):
            disp_rsi = btc_1h_rsi if btc_1h_rsi is not None else btc_live_rsi
            return False, f"BTC 1H RSI exhausted overbought ({disp_rsi:.1f}) — Altcoin Longs blocked"
    elif sig_clean in ["SELL", "SHORT"]:
        if not is_pullback_retest and pulse.get("btc_15m_pumping", False):
            return False, "BTC currently pumping above 15M 9 EMA"
        if not is_cascade_chaser:
            if pulse.get("btc_1h_bullish", False):
                return False, "BTC 1H Macro is Bullish (Above 26 EMA) — Altcoin Shorts prohibited"
            if pulse.get("btc_1h_reclaimed_bull", False):
                return False, "BTC closed 2 consecutive 1H bars above 26 EMA — Altcoin Shorts blocked"
        if btc_2h_ret >= 1.8:
            return False, f"BTC 2H bounce {btc_2h_ret:+.2f}% >= +1.8% — Altcoin Shorts blocked"
        if not is_cascade_chaser and (
            (btc_1h_rsi is not None and btc_1h_rsi <= 22.0) or (btc_live_rsi is not None and btc_live_rsi <= 20.0)
        ):
            disp_rsi = btc_1h_rsi if btc_1h_rsi is not None else btc_live_rsi
            return False, f"BTC 1H RSI extreme oversold ({disp_rsi:.1f}) — Altcoin Shorts blocked (Short Squeeze risk)"

    # Rule 2: Altcoin Relative Strength (vs BTC 4H) — bottom sweeps already reclaim above swept support
    if sig_clean in ["BUY", "LONG"] and alt_tf_data and not is_bottom_reversal:
        df_4h = alt_tf_data.get("4H") if alt_tf_data.get("4H") is not None else alt_tf_data.get("4h")
        if df_4h is not None and len(df_4h) >= 2:
            alt_4h_ret = float(((df_4h['close'].iloc[-1] - df_4h['close'].iloc[-2]) / df_4h['close'].iloc[-2]) * 100.0)
            btc_4h_ret = pulse.get("btc_4h_ret", 0.0)
            if alt_4h_ret < (btc_4h_ret - 2.5):
                return False, f"Altcoin severely underperforming BTC ({alt_4h_ret:+.1f}% vs BTC {btc_4h_ret:+.1f}%)"

    return True, "Safe"


def is_2star_1h_4h_bull_long(signal: str, tf_states: dict = None, tf_label: str = "1H", cand: dict = None, symbol: str = "") -> bool:
    """Option B: Allow 2-Star BUY setups on 1H (and Gold 5M/15M scalps) strictly when BOTH 1H and 4H are Bullish."""
    if str(signal or "").upper() not in ("BUY", "LONG"):
        return False
    tf_u = str(tf_label or (cand or {}).get("tf_label", "")).upper().replace("MIN", "M")
    sym_eff = str(symbol or (cand or {}).get("symbol", "")).upper()
    is_gold_scalp = bool(sym_eff and ("XAU" in sym_eff) and tf_u in ("5M", "15M"))
    if tf_u != "1H" and not is_gold_scalp:
        return False
    states = tf_states or ((cand or {}).get("tf_states") if cand else None) or {}
    if states:
        return (
            str(states.get("1H", "")).lower() == "bullish"
            and str(states.get("4H", "")).lower() == "bullish"
        )
    return bool(cand and cand.get("is_1h_4h_bull_long"))


def validate_2star_quality(cand: dict, quality_score: int, is_commodity: bool = False) -> tuple[bool, str]:
    """Strict confirmation gate for Option B 2-Star (1H+4H Bull Long) auto-trades."""
    min_ai = 72
    if int(quality_score or 0) < min_ai:
        return False, f"2-Star AI Quality Score {quality_score}/100 < {min_ai} required (strict 2-Star gate)."

    adx_raw = (cand or {}).get("adx")
    if adx_raw is not None:
        try:
            adx_val = float(adx_raw)
            if adx_val == adx_val and adx_val < 24.0:
                return False, f"2-Star ADX {adx_val:.1f} < 24.0 required (weak trend strength)."
        except (TypeError, ValueError):
            pass

    if not is_commodity:
        vol_raw = (cand or {}).get("volume")
        vsma_raw = (cand or {}).get("volume_sma")
        if vol_raw is not None and vsma_raw is not None:
            try:
                vol_val = float(vol_raw)
                vsma_val = float(vsma_raw)
                if vol_val == vol_val and vsma_val == vsma_val and vsma_val > 0 and vol_val < vsma_val:
                    return False, f"2-Star Volume {vol_val:.0f} < 1.0x SMA {vsma_val:.0f} (weak bounce conviction)."
            except (TypeError, ValueError):
                pass

    macd_l = (cand or {}).get("macd_line")
    macd_s = (cand or {}).get("macd_signal_val")
    if macd_l is not None and macd_s is not None:
        try:
            ml = float(macd_l)
            ms = float(macd_s)
            if ml == ml and ms == ms and ml <= ms:
                return False, f"2-Star MACD bearish/unaligned ({ml:.4f} <= {ms:.4f})."
        except (TypeError, ValueError):
            pass

    return True, "2-Star Strict Quality Confirmed"


def validate_standard_conviction(
    cand: dict,
    quality_score: int = 0,
    is_commodity: bool = False,
    is_retest: bool = False,
) -> tuple[bool, str]:
    """
    Blocks low-conviction standard trades (Crossovers & Retests) on non-commodity pairs
    where BOTH volume is below average (< 0.90x SMA20) AND MACD is opposing direction.
    Prevents weak high-RSI/HTF setups from auto-executing into SLs without orderflow support.
    """
    if is_commodity:
        return True, "Exempt (Commodity)"
    if not isinstance(cand, dict):
        return True, "No candidate metrics"
    sig_u = "BUY" if str(cand.get("signal") or "").upper() in ("BUY", "LONG") else "SELL"
    vol_raw = cand.get("volume")
    vsma_raw = cand.get("volume_sma")
    macd_l = cand.get("macd_line")
    macd_s = cand.get("macd_signal_val")
    if vol_raw is not None and vsma_raw is not None and macd_l is not None and macd_s is not None:
        try:
            v = float(vol_raw)
            vs = float(vsma_raw)
            ml = float(macd_l)
            ms = float(macd_s)
            if v == v and vs == vs and ml == ml and ms == ms and vs > 0:
                vol_ratio = v / vs
                macd_aligned = (ml > ms) if sig_u == "BUY" else (ml < ms)
                if vol_ratio < 0.90 and (not macd_aligned):
                    return False, (
                        f"Weak conviction: Volume {vol_ratio:.2f}x < 0.90x avg AND MACD opposing {sig_u}"
                    )
        except (TypeError, ValueError):
            pass
    return True, "Standard conviction confirmed"


def validate_runaway_chase(
    signal: str,
    rsi: float | None,
    body_ratio: float | None = None,
    upper_wick: float | None = None,
    lower_wick: float | None = None,
    vol_ratio: float | None = None,
    adx_1h: float | None = None,
    analysis_score: int = 0,
    non_rsi_score: int = 0,
    max_wick_ratio: float = 0.35,
    delta_pct: float | None = None,
    has_taker_data: bool = False,
    cvd_aligned: bool | None = None,
    absorption_flag: bool = False,
    adx_15m: float | None = None,
    is_clean_cascade: bool = False,
) -> tuple[bool, str]:
    """
    Symmetrical validator for 15M 8H-Breakout Runaway Chase signals (BUY pumps & SELL dumps).
    Extended cascade momentum (SELL RSI < 28 or BUY RSI > 72) is permitted strictly when
    multi-factor strength passes without opposing exhaustion wicks, climax absorption, or
    unaligned trigger-candle taker delta. During a confirmed clean cascade, uses responsive
    15M trend/volume/delta thresholds so early cascades are not blocked by lagging 1H ADX(14).
    """
    from config import safe_float, normalize_trade_side
    sig_u = normalize_trade_side(signal)
    adx_1h = safe_float(adx_1h)
    adx_15m = safe_float(adx_15m)
    vol_ratio = safe_float(vol_ratio)
    body_ratio = safe_float(body_ratio)
    upper_wick = safe_float(upper_wick)
    lower_wick = safe_float(lower_wick)
    delta_pct = safe_float(delta_pct)
    rsi = safe_float(rsi)

    if is_clean_cascade:
        adx_1h_ok = (adx_1h is None or float(adx_1h) >= 15.0)
        adx_15m_ok = (adx_15m is not None and float(adx_15m) >= 22.0)
        if not (adx_1h_ok or adx_15m_ok):
            return False, (
                f"Runaway {sig_u} rejected — 1H ADX {float(adx_1h or 0.0):.1f} < 15.0 "
                f"& 15M ADX {float(adx_15m or 0.0):.1f} < 22.0."
            )
    elif adx_1h is not None and float(adx_1h) < 22.0:
        return False, f"Runaway {sig_u} rejected — 1H ADX {float(adx_1h):.1f} < 22.0."

    min_vol = 1.5 if is_clean_cascade else 1.8
    if vol_ratio is not None and float(vol_ratio) < min_vol:
        return False, f"Runaway {sig_u} rejected — 15M Volume {float(vol_ratio):.2f}x < {min_vol:.2f}x."
    if body_ratio is not None and float(body_ratio) < 0.50:
        return False, f"Runaway {sig_u} rejected — 15M Body {float(body_ratio):.0%} < 50%."
    if sig_u == "SELL" and lower_wick is not None and float(lower_wick) > max_wick_ratio:
        return False, f"Runaway SELL rejected — lower rejection wick {float(lower_wick):.0%} > {max_wick_ratio:.0%} (bottom hammer risk)."
    if sig_u == "BUY" and upper_wick is not None and float(upper_wick) > max_wick_ratio:
        return False, f"Runaway BUY rejected — upper rejection wick {float(upper_wick):.0%} > {max_wick_ratio:.0%} (top shooting-star risk)."

    # Upgrade 2A: Extreme climax volume failing strong body close -> absorption/exhaustion guard
    if vol_ratio is not None and float(vol_ratio) >= 4.5 and body_ratio is not None and float(body_ratio) < 0.62:
        return False, (
            f"Runaway {sig_u} rejected — climax volume {float(vol_ratio):.2f}x with weak body "
            f"{float(body_ratio):.0%} < 62% (exhaustion/absorption risk)."
        )

    # Upgrade 1 + Upgrade 2B: Trigger-candle taker delta dominance & climax delta check (when taker feed exists)
    min_delta = 5.0 if is_clean_cascade else 8.0
    if has_taker_data:
        if cvd_aligned is False:
            return False, f"Runaway {sig_u} rejected — 15M CVD divergence (orderflow unaligned)."
        if delta_pct is not None:
            d_pct = float(delta_pct)
            if sig_u == "SELL" and d_pct > -min_delta:
                return False, (
                    f"Runaway SELL rejected — trigger candle seller delta weak ({d_pct:+.1f}% > -{min_delta:.1f}%, "
                    f"Cautious/Buyer absorption risk)."
                )
            if sig_u == "BUY" and d_pct < min_delta:
                return False, (
                    f"Runaway BUY rejected — trigger candle buyer delta weak ({d_pct:+.1f}% < +{min_delta:.1f}%, "
                    f"Cautious/Seller absorption risk)."
                )
            if vol_ratio is not None and float(vol_ratio) >= 3.5 and abs(d_pct) < 15.0:
                return False, (
                    f"Runaway {sig_u} rejected — climax spike {float(vol_ratio):.2f}x absorbed "
                    f"(|delta| {abs(d_pct):.1f}% < 15%)."
                )

    if rsi is None:
        return True, "Runaway metrics clean"

    f_rsi = float(rsi)
    in_standard = (f_rsi <= 72.0) if sig_u == "BUY" else (f_rsi >= 28.0)
    if in_standard:
        if analysis_score and int(analysis_score) < 62:
            return False, f"Runaway {sig_u} AI Score {analysis_score}/100 < 62 required."
        return True, f"Runaway {sig_u} passed (RSI {f_rsi:.1f})"

    # Extended cascade momentum: verify multi-factor strength (trend/ADX/vol/MACD/body)
    if int(non_rsi_score or 0) < 48 and int(analysis_score or 0) < 64:
        return False, (
            f"Runaway {sig_u} RSI {f_rsi:.1f} extended & multi-factor AI quality weak "
            f"(non-RSI {non_rsi_score}/80, total {analysis_score}/100)."
        )
    return True, f"Runaway {sig_u} Cascade Verified (RSI {f_rsi:.1f}, non-RSI {non_rsi_score}/80, AI {analysis_score}/100)"


def check_htf_room_to_move(
    signal: str,
    entry_price: float,
    sl_price: float | None,
    tf_data: dict | None,
    min_clearance_r: float = 0.85,
) -> tuple[bool, str, dict]:
    """
    Upgrade 3A: Verifies sufficient structural room before the nearest un-broken 4H / 1D
    established pivot support (for SELL) or pivot resistance (for BUY).
    Allows clean breakouts once the level is already surpassed, while blocking entries
    firing straight into a nearby HTF wall (< min_clearance_r * SL risk).
    """
    if not isinstance(tf_data, dict) or not entry_price or float(entry_price) <= 0:
        return True, "HTF clearance N/A", {}
    ep = float(entry_price)
    sp = float(sl_price or 0.0)
    risk = abs(ep - sp) if (sp > 0 and abs(ep - sp) > 1e-12) else (ep * 0.012)
    sig_u = "BUY" if str(signal or "").upper() in ("BUY", "LONG") else "SELL"

    nearest_hit = None
    for tf_name, lookback in (("4H", 60), ("1D", 30)):
        df_htf = tf_data.get(tf_name) if tf_data.get(tf_name) is not None else tf_data.get(tf_name.lower())
        if df_htf is None or len(df_htf) < 10:
            continue
        df_c = df_htf.iloc[:-1]
        if len(df_c) < 7:
            continue
        start_i = max(2, len(df_c) - lookback)
        end_i = len(df_c) - 2
        if sig_u == "SELL":
            lows = df_c["low"].astype(float).tolist()
            pivots = [
                lows[i] for i in range(start_i, end_i)
                if lows[i] <= min(lows[i - 2:i + 3]) and lows[i] < (ep * 0.9985)
            ]
            if pivots:
                lvl = max(pivots)
                room_r = (ep - lvl) / risk
                if room_r < min_clearance_r:
                    if nearest_hit is None or room_r < nearest_hit["room_r"]:
                        nearest_hit = {"tf": tf_name, "level": lvl, "room_r": room_r}
        else:
            highs = df_c["high"].astype(float).tolist()
            pivots = [
                highs[i] for i in range(start_i, end_i)
                if highs[i] >= max(highs[i - 2:i + 3]) and highs[i] > (ep * 1.0015)
            ]
            if pivots:
                lvl = min(pivots)
                room_r = (lvl - ep) / risk
                if room_r < min_clearance_r:
                    if nearest_hit is None or room_r < nearest_hit["room_r"]:
                        nearest_hit = {"tf": tf_name, "level": lvl, "room_r": room_r}

    if nearest_hit is not None:
        wall_kind = "resistance" if sig_u == "BUY" else "support"
        reason = (
            f"Runaway {sig_u} blocked — {nearest_hit['tf']} swing {wall_kind} @ "
            f"{nearest_hit['level']:.4g} only {nearest_hit['room_r']:.2f}R ahead (< {min_clearance_r:.2f}R room)."
        )
        return False, reason, nearest_hit

    return True, "HTF room clear", {}


def get_healthy_rsi_bounds(signal: str, tf_label: str = "1H", setup_kind: str = "standard") -> tuple[float, float]:
    """Returns canonical (min_rsi, max_rsi) bounds shared across detector, queue, and auto-trade gates."""
    is_buy = str(signal or "").upper() in ("BUY", "LONG")
    if str(setup_kind or "standard").lower() == "squeeze":
        return (38.0, 80.0) if is_buy else (20.0, 62.0)
    tf_u = str(tf_label or "1H").upper().replace("MIN", "M")
    is_scalp_tf = tf_u in ("5M", "15M")
    if is_buy:
        return (40.0, 65.0) if is_scalp_tf else (42.0, 62.0)
    return (35.0, 60.0) if is_scalp_tf else (34.0, 58.0)


def evaluate_rsi_and_ai_gate(
    signal: str,
    tf_label: str,
    rsi_val: float | None,
    ai_score: int = 0,
    allow_ai_override: bool = True,
    setup_kind: str = "standard",
) -> tuple[bool, bool, str]:
    """
    Canonical RSI health + AI>77 override check shared by pullback_tracker & main eligibility.
    Returns (passed, used_ai_override, fail_reason).
    """
    if rsi_val is None:
        return False, False, "RSI indicator value not available"
    r_min, r_max = get_healthy_rsi_bounds(signal, tf_label, setup_kind=setup_kind)
    if r_min <= rsi_val <= r_max:
        return True, False, ""
    sig_u = str(signal or "").upper()
    rsi_fail_reason = f"RSI {rsi_val:.1f} is outside healthy {sig_u} zone [{r_min:.1f} - {r_max:.1f}]"
    rsi_within_extreme = (
        (sig_u in ("BUY", "LONG") and rsi_val <= 70.0)
        or (sig_u in ("SELL", "SHORT") and rsi_val >= 24.0)
    )
    if allow_ai_override and int(ai_score or 0) > 77 and rsi_within_extreme:
        return True, True, rsi_fail_reason
    return False, False, rsi_fail_reason


def normalize_timeframe_tokens(tokens: list) -> list:
    """Takes any user input list like ['1h', '1d', '4H'] and normalizes to unique valid TFs in order."""
    normalized = []
    lookup = {"15m": "15m", "15M": "15m", "1H": "1H", "4H": "4H", "8H": "8H", "1D": "1D", "1W": "1W",
              "15": "15m", "1": "1H", "4": "4H", "8": "8H", "D": "1D", "W": "1W"}
    for raw in tokens:
        clean = str(raw or "").upper().strip().replace("/", "").replace("+", "").replace("-", "")
        # handle glued combos like '1H1D' or '15M1H' without matching '4H' inside '24H'
        import re as _re
        for tf in VALID_TFS:
            tf_pat = rf"(?<![0-9]){_re.escape(tf.upper())}(?![A-Z])"
            if (_re.search(tf_pat, clean)) and tf not in normalized:
                normalized.append(tf)
        if clean in lookup and lookup[clean] not in normalized:
            normalized.append(lookup[clean])
            
    # Sort according to standard order
    return [tf for tf in VALID_TFS if tf in normalized]

def filter_market_cache(required_tfs: list, target_trend: str = "Bullish") -> tuple:
    """
    Filters MARKET_CACHE by matching ALL timeframes in required_tfs against target_trend.
    Returns (normalized_tfs, matched_coins_list).
    """
    norm_tfs = normalize_timeframe_tokens(required_tfs)
    if not norm_tfs:
        norm_tfs = ["1H"]
        
    target_trend_clean = target_trend.capitalize()
    matches = []
    
    for symbol, data in MARKET_CACHE.items():
        tfs = data.get("timeframes", {})
        matched = True
        for req in norm_tfs:
            if tfs.get(req, {}).get("trend") != target_trend_clean:
                matched = False
                break
        if matched:
            matches.append({
                "symbol": symbol,
                "price": data.get("price", 0.0),
                "details": {req: tfs.get(req, {}).get("detail", "") for req in norm_tfs}
            })
            
    # Sort matches alphabetically by symbol
    matches.sort(key=lambda x: x["symbol"])
    return norm_tfs, matches

def format_price(p: float) -> str:
    if p is None or p == 0.0: return "0.00"
    if p >= 1000: return f"{p:,.2f}"
    elif p >= 1: return f"{p:.4f}"
    elif p >= 0.0001: return f"{p:.6f}"
    else: return f"{p:.8f}"

def format_filter_result_card(norm_tfs: list, matches: list, target_trend: str = "Bullish") -> str:
    """Renders a sleek, institutional, non-warping Telegram result card."""
    tf_header = " + ".join(norm_tfs)
    trend_tag = "BULLISH (LONG)" if target_trend.lower() == "bullish" else "BEARISH (SHORT)"
    icon = "🟢" if target_trend.lower() == "bullish" else "🔴"
    
    total_scanned = len(MARKET_CACHE)
    total_matched = len(matches)
    
    if len(norm_tfs) == 5:
        header_icon = "🔥 "
    elif len(norm_tfs) == 4:
        header_icon = "⚡ "
    else:
        header_icon = ""

    msg_lines = [
        f"<b>{header_icon}TIMEFRAME FILTER | {tf_header}</b>",
        f"{trend_tag} • {total_matched}/{total_scanned} COINS MATCHED\n"
    ]
    
    if not matches:
        msg_lines.append(f"No coins currently meet all <b>{tf_header}</b> {target_trend.lower()} requirements.")
        msg_lines.append(f"<i>(Total tracked assets: {total_scanned})</i>")
        return "\n".join(msg_lines)
        
    # Cap displayed results to 20 to stay well within Telegram message limits
    display_limit = 20
    for coin in matches[:display_limit]:
        sym = coin["symbol"]
        pr = format_price(coin["price"])
        msg_lines.append(f"• <b>{sym}</b> ({pr})")
        
        detail_items = list(coin["details"].items())
        for idx, (tf, detail) in enumerate(detail_items):
            prefix = "└" if idx == len(detail_items) - 1 else "├"
            msg_lines.append(f"  {prefix} <b>{tf}:</b> {icon} {detail}")
            
    if total_matched > display_limit:
        msg_lines.append(f"\n<i>...and {total_matched - display_limit} more coins matched.</i>")
        
    return "\n".join(msg_lines)


def extract_daily_bottom_context(df_1d, ref_close: float, ref_ts=None) -> dict:
    """
    Computes zero-lookahead Daily RSI (live intraday + prior closed), Previous Day Low (PDL),
    and 7-Day Swing Low for Bottom Zone tracking and T5 Liquidity-Sweep reversals.
    """
    out = {"daily_live_rsi": None, "daily_closed_rsi": None, "pdl": 0.0, "low_7d": 0.0}
    if df_1d is None or len(df_1d) < 16 or not ref_close or float(ref_close) <= 0:
        return out
    try:
        df_d = _compute_indicators(df_1d)
        if ref_ts is not None and hasattr(df_d.index, "normalize"):
            ref_day = ref_ts.normalize()
            closed_d = df_d[df_d.index.normalize() < ref_day]
        else:
            closed_d = df_d.iloc[:-1]
        if len(closed_d) < 14:
            closed_d = df_d.iloc[:-1]
        if len(closed_d) < 14:
            return out

        closes = closed_d["close"].astype(float).tolist()
        closes.append(float(ref_close))
        diffs = [closes[k] - closes[k - 1] for k in range(max(1, len(closes) - 14), len(closes))]
        if len(diffs) >= 14:
            gains = sum(d for d in diffs[-14:] if d > 0) / 14.0
            losses = sum(-d for d in diffs[-14:] if d < 0) / 14.0
            if gains == 0.0 and losses == 0.0:
                out["daily_live_rsi"] = 50.0
            else:
                rs = gains / max(losses, 1e-9)
                out["daily_live_rsi"] = 100.0 - (100.0 / (1.0 + rs))

        raw_closed_rsi = closed_d["rsi"].iloc[-1]
        if raw_closed_rsi is not None and raw_closed_rsi == raw_closed_rsi:
            out["daily_closed_rsi"] = float(raw_closed_rsi)
        out["pdl"] = float(closed_d["low"].iloc[-1])
        out["low_7d"] = float(closed_d["low"].iloc[-7:].min())
    except Exception:
        pass
    return out


def detect_t5_daily_bottom_long(
    symbol: str,
    tf_data: dict,
    tf_states: dict = None,
    delta_pct: float | None = None,
    has_taker_data: bool = False,
) -> dict | None:
    """
    Backtest-verified T5 Crypto Daily-Oversold Bottom Reversal Engine (120d: 60.0% WR, PF 2.57, MaxDD 5.2R):
      1. Crypto asset (not commodity/equity) in approved execution universe
      2. Closed 1H bar reclaims ABOVE EMA 9 (close[-2] > ema9[-2] & close[-3] <= ema9[-3])
      3. 48-hour minimum intraday/closed 1D RSI < 30.0
      4. PDL / 7D Low / 12H Low liquidity sweep (0.05% - 4.0%) within last 6 closed 1H bars
      5. 1H Bullish RSI Divergence (recent 4-bar low <= prior 5..28-bar low * 1.002 & RSI > +2.5 pts)
      6. Buying Volume confirmation (vol >= 1.0x SMA20 & closed 1H taker delta >= -5.0% when available)
      7. BTC 15M not actively dumping & 2H return > -8.0%
    """
    if not symbol or not isinstance(tf_data, dict):
        return None
    if is_commodity_symbol(symbol) or is_stock_symbol(symbol):
        return None
    try:
        from config import is_allowed_trading_asset
        if not is_allowed_trading_asset(symbol):
            return None
    except Exception:
        pass

    df_1h_raw = tf_data.get("1H") if tf_data.get("1H") is not None else tf_data.get("1h")
    df_1d_raw = tf_data.get("1D") if tf_data.get("1D") is not None else tf_data.get("1d")
    if df_1h_raw is None or len(df_1h_raw) < 50 or df_1d_raw is None or len(df_1d_raw) < 18:
        return None

    df_1h = _compute_indicators(df_1h_raw)
    df_1d = _compute_indicators(df_1d_raw)
    i = len(df_1h) - 2
    if i < 30:
        return None

    cl = df_1h["close"].astype(float).tolist()
    lo = df_1h["low"].astype(float).tolist()
    op = df_1h["open"].astype(float).tolist()
    hi = df_1h["high"].astype(float).tolist()
    vol = df_1h["volume"].astype(float).tolist()
    ema9 = df_1h["ema_9"].astype(float).tolist()
    rsi_1h = df_1h["rsi"].astype(float).tolist()
    atr_1h_ser = df_1h["atr"].astype(float).tolist()
    vol_sma_ser = df_1h["vol_sma_20"].astype(float).tolist() if "vol_sma_20" in df_1h.columns else [0.0] * len(df_1h)

    cur_cl = cl[i]
    cur_ema9 = ema9[i]
    prev_cl = cl[i - 1]
    prev_ema9 = ema9[i - 1]
    if any(x != x for x in (cur_cl, cur_ema9, prev_cl, prev_ema9)):
        return None

    # 1. 1H Close reclaims ABOVE EMA 9
    if not (cur_cl > cur_ema9 and prev_cl <= prev_ema9):
        return None

    # 2. BTC safety (do not catch knives while BTC 15M actively dumps)
    is_btc_ok, _ = is_btc_safe_for_altcoins("BUY", symbol, tf_data, is_bottom_reversal=True)
    if not is_btc_ok:
        return None

    # 3. 1H Bullish RSI Divergence at swept/equal low
    rec_slice = lo[i - 3:i + 1]
    pri_slice = lo[i - 28:i - 4]
    if not rec_slice or not pri_slice:
        return None
    ri = (i - 3) + min(range(len(rec_slice)), key=lambda k: rec_slice[k])
    pi = (i - 28) + min(range(len(pri_slice)), key=lambda k: pri_slice[k])
    rec_lo = lo[ri]
    pri_lo = lo[pi]
    rec_rsi = rsi_1h[ri] if rsi_1h[ri] == rsi_1h[ri] else 50.0
    pri_rsi = rsi_1h[pi] if rsi_1h[pi] == rsi_1h[pi] else 50.0
    if not (rec_lo <= pri_lo * 1.002 and rec_rsi > pri_rsi + 2.5 and cur_cl > rec_lo):
        return None

    # 4. Buying Volume + Taker Delta proof on closed 1H trigger bar
    vsma = vol_sma_ser[i] if (vol_sma_ser[i] == vol_sma_ser[i] and vol_sma_ser[i] > 0) else (
        sum(vol[max(0, i - 20):i]) / max(1, min(20, i))
    )
    if vsma <= 0 or vol[i] < vsma:
        return None

    calc_dp = delta_pct
    taker_present = has_taker_data
    if calc_dp is None and "taker_buy_vol" in df_1h.columns and vol[i] > 0:
        tb_val = float(df_1h["taker_buy_vol"].iloc[i])
        if tb_val == tb_val:
            taker_present = True
            calc_dp = ((2.0 * tb_val - vol[i]) / vol[i]) * 100.0
    if taker_present and calc_dp is not None and float(calc_dp) < -5.0:
        return None

    # 5. Daily RSI < 30.0 in last 48h & Liquidity Sweep (PDL / 7D Low / 12H Low) in last 6h
    min_1d_48h = 999.0
    cur_d1_rsi = None
    has_sweep_6h = False
    sweep_tags = []
    start_48 = max(15, i - 47)
    for k in range(start_48, i + 1):
        ts_k = df_1h.index[k]
        d_ctx = extract_daily_bottom_context(df_1d, cl[k], ref_ts=ts_k)
        dl = d_ctx.get("daily_live_rsi")
        if dl is not None and dl < min_1d_48h:
            min_1d_48h = dl
        if k == i:
            cur_d1_rsi = dl
        if k >= max(15, i - 5):
            lo_k = lo[k]
            box12_lo = min(lo[k - 12:k])
            if box12_lo > 0 and 0.0005 <= (box12_lo - lo_k) / box12_lo <= 0.04:
                has_sweep_6h = True
                if "12H_Low" not in sweep_tags:
                    sweep_tags.append("12H_Low")
            for lbl_lvl, lvl in (("PDL", d_ctx.get("pdl", 0.0)), ("7D_Low", d_ctx.get("low_7d", 0.0))):
                if lvl and lvl > 0 and 0.0005 <= (lvl - lo_k) / lvl <= 0.04:
                    has_sweep_6h = True
                    if lbl_lvl not in sweep_tags:
                        sweep_tags.append(lbl_lvl)

    if min_1d_48h >= 30.0 or not has_sweep_6h:
        return None

    atr_val = atr_1h_ser[i] if (atr_1h_ser[i] == atr_1h_ser[i] and atr_1h_ser[i] > 0) else (cur_cl * 0.01)
    raw_sl = min(rec_lo * 0.998, cur_cl - max(1.2 * atr_val, cur_cl * 0.012))
    if (cur_cl - raw_sl) / cur_cl > 0.045:
        raw_sl = cur_cl - max(1.5 * atr_val, cur_cl * 0.015)

    c_rng = max(hi[i] - lo[i], 1e-8)
    body_r = abs(cur_cl - op[i]) / c_rng
    adx_val = float(df_1h["adx"].iloc[i]) if ("adx" in df_1h.columns and df_1h["adx"].iloc[i] == df_1h["adx"].iloc[i]) else 22.0
    ml = float(df_1h["macd_line"].iloc[i]) if ("macd_line" in df_1h.columns and df_1h["macd_line"].iloc[i] == df_1h["macd_line"].iloc[i]) else None
    ms = float(df_1h["macd_signal"].iloc[i]) if ("macd_signal" in df_1h.columns and df_1h["macd_signal"].iloc[i] == df_1h["macd_signal"].iloc[i]) else None

    return {
        "signal": "BUY",
        "entry": cur_cl,
        "raw_sl": raw_sl,
        "target_r": 5.0,
        "rsi_1h": float(rsi_1h[i]) if rsi_1h[i] == rsi_1h[i] else 40.0,
        "daily_rsi": float(cur_d1_rsi) if cur_d1_rsi is not None else float(min_1d_48h),
        "min_1d_rsi_48h": float(min_1d_48h),
        "vol_1h": float(vol[i]),
        "vol_sma_1h": float(vsma),
        "vol_ratio": float(vol[i] / vsma),
        "delta_pct": float(calc_dp) if calc_dp is not None else 0.0,
        "has_taker_data": bool(taker_present),
        "sweep_tag": "/".join(sweep_tags) if sweep_tags else "SwingLow",
        "div_rsi_prev": float(pri_rsi),
        "div_rsi_curr": float(rec_rsi),
        "adx_1h": adx_val,
        "macd_line": ml,
        "macd_signal": ms,
        "body_ratio": body_r,
        "candle_ts": str(df_1h.index[i]),
    }


def summarize_market_regime_snapshot() -> dict:
    """
    Aggregates the current in-memory MARKET_CACHE across all scanned pairs to explain
    market-wide conditions (HTF conflicts, extended RSI extremes, choppy ADX, BTC structure, Daily Bottom Zone).
    """
    btc_trends = {"1H": "?", "4H": "?", "1D": "?"}
    total_coins = 0
    htf_split_count = 0
    aligned_3star_count = 0
    overbought_count = 0
    oversold_count = 0
    daily_oversold_count = 0
    daily_bottom_coins = []
    choppy_adx_count = 0

    for sym, data in list(MARKET_CACHE.items()):
        tfs = data.get("timeframes") or {}
        if not tfs:
            continue
        total_coins += 1
        t1h = str((tfs.get("1H") or {}).get("trend") or "Neutral")
        t4h = str((tfs.get("4H") or {}).get("trend") or "Neutral")
        t1d = str((tfs.get("1D") or {}).get("trend") or "Neutral")

        from config import is_btc_symbol
        if is_btc_symbol(sym):
            btc_trends = {"1H": t1h, "4H": t4h, "1D": t1d}

        htf_vals = [t for t in (t1h, t4h, t1d) if t in ("Bullish", "Bearish")]
        if t1h in ("Bullish", "Bearish") and t1h == t4h == t1d:
            aligned_3star_count += 1
        elif len(set(htf_vals)) > 1:
            htf_split_count += 1

        rsi_1h = float((tfs.get("1H") or {}).get("rsi") or 0.0)
        adx_1h = float((tfs.get("1H") or {}).get("adx") or 0.0)
        if rsi_1h > 62.0:
            overbought_count += 1
        elif 0.0 < rsi_1h < 38.0:
            oversold_count += 1
        if 0.0 < adx_1h < 20.0:
            choppy_adx_count += 1
        if data.get("in_daily_bottom_zone"):
            daily_oversold_count += 1
            d_r = data.get("daily_live_rsi")
            daily_bottom_coins.append(f"{sym} ({d_r:.1f})" if d_r is not None else sym)

    return {
        "btc_trends": btc_trends,
        "total_coins": total_coins,
        "htf_split_count": htf_split_count,
        "aligned_3star_count": aligned_3star_count,
        "overbought_count": overbought_count,
        "oversold_count": oversold_count,
        "daily_oversold_count": daily_oversold_count,
        "daily_bottom_coins": daily_bottom_coins,
        "choppy_adx_count": choppy_adx_count,
    }


def _canon_conflict_symbol(symbol: str) -> str:
    """Normalizes symbol aliases (e.g. XAU/USD, XAU/USDT, XAUUSDT -> XAUUSDT) for conflict checks."""
    try:
        from config import to_shark_symbol
        return to_shark_symbol(symbol or "")
    except Exception:
        return str(symbol or "").upper().replace("/", "").replace("_", "").replace("-", "").split(":")[0]


def _get_market_cache_entry(symbol: str, max_age_sec: float = 7200.0) -> dict | None:
    """Finds fresh MARKET_CACHE entry by exact or canonical Shark symbol."""
    if not symbol or not MARKET_CACHE:
        return None
    entry = MARKET_CACHE.get(symbol)
    if entry is None:
        target_canon = _canon_conflict_symbol(symbol)
        for k, v in MARKET_CACHE.items():
            if _canon_conflict_symbol(k) == target_canon:
                entry = v
                break
    if not isinstance(entry, dict):
        return None
    upd = entry.get("updated_at")
    if isinstance(upd, datetime):
        try:
            u_dt = upd.replace(tzinfo=timezone.utc) if upd.tzinfo is None else upd.astimezone(timezone.utc)
            if (datetime.now(timezone.utc) - u_dt).total_seconds() > max_age_sec:
                return None
        except Exception:
            pass
    return entry


def get_symbol_1h_adx_snapshot(symbol: str) -> tuple[float | None, float | None]:
    """Returns cached latest closed (1H ADX, previous 1H ADX) for `symbol` if available."""
    entry = _get_market_cache_entry(symbol)
    if entry is None:
        return None, None
    tf_1h = (entry.get("timeframes") or {}).get("1H") or {}
    from config import safe_float
    adx_cur = safe_float(tf_1h.get("adx"), 0.0) or 0.0
    adx_prev = safe_float(tf_1h.get("adx_prev"), 0.0) or 0.0
    return (adx_cur if adx_cur > 0 else None), (adx_prev if adx_prev > 0 else None)


def get_symbol_tf_ema26_reclaim_snapshot(symbol: str, tf_label: str = "1H") -> dict:
    """Returns cached 2-bar closed EMA26 reclaim flags for `symbol` on `tf_label` (default 1H)."""
    entry = _get_market_cache_entry(symbol)
    if entry is None:
        return {}
    from config import canon_tf_label
    tf_u = canon_tf_label(tf_label, default="1H")
    extra_tfs = entry.get("reclaim_tfs") or {}
    tf_obj = extra_tfs.get(tf_u)
    if not isinstance(tf_obj, dict):
        tfs = entry.get("timeframes") or {}
        tf_obj = tfs.get(tf_u)
        if not isinstance(tf_obj, dict):
            tf_obj = next(
                (v for k, v in tfs.items() if canon_tf_label(k) == tf_u),
                None,
            )
        if not isinstance(tf_obj, dict):
            tf_obj = tfs.get("1H") or {}
    if not isinstance(tf_obj, dict):
        return {}
    return {
        "two_bar_below_ema26": bool(tf_obj.get("two_bar_below_ema26")),
        "two_bar_above_ema26": bool(tf_obj.get("two_bar_above_ema26")),
    }


def candidate_priority_score(cand: dict) -> tuple:
    """
    Ranks trade candidates across conflicting engines/directions by:
      1) Engine Priority Tier (50: Runaway Chase / ETH-Tight -> 40: Trap / 1H Squeeze -> 30: HTF Cross -> 25: T5 Bottom -> 20: Retest -> 10: 30M/Scalp)
      2) AI Quality Score (0-100)
      3) HTF Aligned Star Count (0-4)
      4) Risk-Reward Target
      5) Volume Surge Ratio
      6) Non-30M Early flag
    """
    if not isinstance(cand, dict):
        return (0, 0, 0, 0.0, 0.0, 0)
    tf_u = str(cand.get("tf_label", "")).upper().replace("MIN", "M")
    if cand.get("is_runaway_chase") or cand.get("is_eth_tight_squeeze"):
        setup_tier = 50
    elif (cand.get("is_trap_reversal") or cand.get("is_dedicated_squeeze")) and not cand.get("is_t5_bottom_long"):
        setup_tier = 40
    elif tf_u in ("1H", "4H", "1D", "1W") and not cand.get("is_retest") and not cand.get("is_30m_early") and not cand.get("is_t5_bottom_long"):
        setup_tier = 30
    elif cand.get("is_t5_bottom_long"):
        setup_tier = 25
    elif cand.get("is_retest"):
        setup_tier = 20
    else:
        setup_tier = 10

    ai_raw = cand.get("quality_score")
    if ai_raw is None and isinstance(cand.get("analysis"), dict):
        ai_raw = cand["analysis"].get("score")
    ai_score = int(ai_raw or 0)
    stars = int(cand.get("aligned_count") or 0)
    rr = float(cand.get("target_r") or cand.get("rr2") or cand.get("rr") or 1.5)
    vol_r = cand.get("vol_ratio")
    if vol_r is None and cand.get("volume") and cand.get("volume_sma"):
        try:
            vs = float(cand["volume_sma"])
            vol_r = float(cand["volume"]) / vs if vs > 0 else 1.0
        except (TypeError, ValueError):
            vol_r = 1.0
    vol_val = float(vol_r or 1.0)
    non_early = 0 if cand.get("is_30m_early") else 1
    return (setup_tier, ai_score, stars, round(rr, 2), round(vol_val, 3), non_early)


def resolve_symbol_direction_conflicts(candidates: list, log_conflicts: bool = False) -> list:
    """
    Resolves same-symbol multi-engine / opposing-direction (LONG vs SHORT) conflicts by selecting
    the single highest-priority & highest-AI-score candidate per canonical contract symbol.
    """
    if not candidates:
        return []
    best_by_sym = {}
    ordered_keys = []
    for idx, cand in enumerate(candidates):
        if not isinstance(cand, dict):
            continue
        k = _canon_conflict_symbol(cand.get("symbol", ""))
        rank = candidate_priority_score(cand)
        prev = best_by_sym.get(k)
        if prev is None:
            best_by_sym[k] = (rank, idx, cand)
            ordered_keys.append(k)
            continue
        prev_rank, _, prev_cand = prev
        if rank > prev_rank:
            loser, winner = prev_cand, cand
            loser_rank, winner_rank = prev_rank, rank
            best_by_sym[k] = (rank, idx, cand)
        else:
            winner, loser = prev_cand, cand
            winner_rank, loser_rank = prev_rank, rank
        if log_conflicts:
            w_dir = str(winner.get("signal", "")).upper()
            l_dir = str(loser.get("signal", "")).upper()
            if w_dir and l_dir and w_dir != l_dir:
                logger.info(
                    f"⚔️ CONFLICT RESOLVED [{winner.get('symbol')}]: Selected {w_dir} "
                    f"(Tier={winner_rank[0]}, AI={winner_rank[1]}, {winner.get('tf_label')}) "
                    f"over {l_dir} (Tier={loser_rank[0]}, AI={loser_rank[1]}, {loser.get('tf_label')})."
                )
    return [best_by_sym[k][2] for k in ordered_keys]
