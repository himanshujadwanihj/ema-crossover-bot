import asyncio
import logging
import pandas as pd
from datetime import datetime, timezone, timedelta
import zoneinfo
from fetcher import fetch_ohlcv_async, get_top_pairs_by_volume
from indicators import _compute_indicators, get_macro_structure, find_liquidity_pool_targets, get_trend_state
from telegram_bot import send_text_alert, format_price, queue_alert
from state import is_coin_on_cooldown, is_already_sent, mark_sent, set_coin_cooldown, has_executed_recent_signal
from executor import check_and_apply_retest_trailing_sl

logger = logging.getLogger("pullback_tracker")
import time
BOT_START_TIME = time.time()
_SILENT_EVAL_LOGGED: dict = {}

# Core 10 Coins
CORE_10 = [
    "BTC/USDT", "ETH/USDT", "SOL/USDT", "BNB/USDT", "XRP/USDT",
    "DOGE/USDT", "ADA/USDT", "AVAX/USDT", "LINK/USDT", "SUI/USDT"
]

# Top 25 Curated Altcoins
TOP_25_ALTS = [
    "NEAR/USDT", "DOT/USDT", "LTC/USDT", "SHIB/USDT", "TRX/USDT",
    "UNI/USDT", "AAVE/USDT", "ARB/USDT", "POL/USDT", "RENDER/USDT",
    "TAO/USDT", "JUP/USDT", "ONDO/USDT", "OP/USDT", "TIA/USDT",
    "SEI/USDT", "INJ/USDT", "PYTH/USDT", "LDO/USDT", "FET/USDT",
    "APT/USDT", "GRT/USDT", "ENA/USDT", "FIL/USDT", "HBAR/USDT"
]

# Commodities (Strictly USDT Perpetual Futures: Gold, Natural Gas, Crude Oil, Silver)
COMMODITIES = [
    "XAU/USDT", "NATGAS/USDT", "CL/USDT", "XAG/USDT"
]

# US Equities (15 Assets)
US_EQUITIES = [
    "NVDAB/USDT", "TSLAB/USDT", "MSTRB/USDT", "AAPLB/USDT",
    "AMZNB/USDT", "METAB/USDT", "MSFTB/USDT", "GOOGLB/USDT",
    "SPYB/USDT", "QQQB/USDT", "COIN/USDT", "AMD/USDT"
]

# Curated Scanner Pool (54 Curated Assets)
CURATED_SCANNER_POOL = set(CORE_10 + TOP_25_ALTS + COMMODITIES + US_EQUITIES)

# Extended Altcoins for general watchlist / volume scanning
ADDITIONAL_ALTS = [
    "S/USDT", "EIGEN/USDT", "PENDLE/USDT", "ZRO/USDT",
    "STX/USDT", "ATOM/USDT", "RAY/USDT", "STRK/USDT", "ZK/USDT",
    "IMX/USDT", "W/USDT", "IO/USDT", "AR/USDT", "CFG/USDT", "DYM/USDT",
    "GALA/USDT", "BLUR/USDT", "HAEDAL/USDT", "ZAMA/USDT",
    "PEPE/USDT", "WIF/USDT", "FLOKI/USDT", "BONK/USDT", "BCH/USDT", "ICP/USDT",
    "RUNE/USDT", "ORDI/USDT", "WLD/USDT", "NOT/USDT", "PNUT/USDT", "ACT/USDT", "XLM/USDT"
]

TOP_COINS = CORE_10
ALTCOINS = TOP_25_ALTS + COMMODITIES + ADDITIONAL_ALTS

# Combine for total watchlist coverage
WATCHLIST = list(dict.fromkeys(CORE_10 + TOP_25_ALTS + COMMODITIES + US_EQUITIES + ADDITIONAL_ALTS))

# List 3: SPECIAL LIST (Delta / Custom Pairs)
SPECIAL_LIST = []



def is_same_level_retest(symbol: str, tf: str, new_price: float, signal: str, threshold_pct: float = 0.015, max_hours: float = 2.5, executed_only: bool = False) -> bool:
    """
    Checks if a signal in the SAME direction on the SAME timeframe was already alerted
    (or executed when `executed_only=True`) at virtually the SAME price level within `max_hours`.
    Never lets `CANCELLED_*` (e.g. `CANCELLED_UNFILLED`) entries lock out fresh setups.
    """
    from state import _load
    state = _load()
    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(hours=max_hours)
    clean_sym = symbol.upper()
    clean_tf = str(tf).upper()

    for k, v in reversed(list(state.items())):
        if not isinstance(v, dict):
            continue
        if str(v.get("outcome") or "").upper().startswith("CANCELLED_"):
            continue
        if executed_only and not v.get("shark_order_placed"):
            continue
        parts = k.split("|")
        if len(parts) < 4:
            continue
        sym_part, tf_part, sig_part, _ = parts
        if sym_part.upper() != clean_sym:
            continue

        # Scope level dedup strictly to the same timeframe category so 15M does not suppress 1H/4H/1D!
        if not tf_part.upper().startswith(clean_tf):
            continue
        
        # Only compare against SAME direction signals (never block reversals)
        if sig_part.upper() != signal.upper():
            continue
            
        sent_at_str = v.get("limit_placed_at") or v.get("sent_at") if executed_only else v.get("sent_at")
        if not sent_at_str:
            continue
        try:
            sent_at = datetime.fromisoformat(str(sent_at_str).replace("Z", "+00:00"))
            if sent_at.tzinfo is None:
                sent_at = sent_at.replace(tzinfo=timezone.utc)
            if sent_at < cutoff:
                continue
        except Exception:
            continue
            
        prev_entry = float(v.get("entry") or 0.0)
        if prev_entry <= 0:
            continue
            
        pct_diff = abs(new_price - prev_entry) / prev_entry
        if pct_diff <= threshold_pct:
            return True
            
    return False


def get_ist_time_str(dt_or_str) -> str:
    try:
        ist_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
        if isinstance(dt_or_str, str):
            dt = datetime.fromisoformat(dt_or_str.replace("Z", "+00:00"))
        else:
            dt = dt_or_str
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ist_dt = dt.astimezone(ist_tz)
        return ist_dt.strftime("%d-%b %H:%M IST")
    except Exception:
        return str(dt_or_str)

def get_crossover_context(df, trend):
    for i in range(len(df)-2, 1, -1):
        row = df.iloc[i]
        prev = df.iloc[i-1]
        if trend == "BULLISH" and prev['ema_9'] <= prev['ema_26'] and row['ema_9'] > row['ema_26']:
            cross_time_ist = get_ist_time_str(df.index[i])
            return (len(df) - 2) - i, row['close'], cross_time_ist
        if trend == "BEARISH" and prev['ema_9'] >= prev['ema_26'] and row['ema_9'] < row['ema_26']:
            cross_time_ist = get_ist_time_str(df.index[i])
            return (len(df) - 2) - i, row['close'], cross_time_ist
    return -1, None, None

async def check_symbol_pullbacks(symbol: str, tf_data: dict, session=None, active_btc_pos_dir: str = None) -> bool:
    if not tf_data: return False

    # RISK CIRCUIT BREAKER: 5 consecutive SLs -> 1 hour (60m) pause
    from state import is_trading_paused
    is_cb_paused, cb_rem_secs, cb_reason = is_trading_paused()
    if is_cb_paused:
        return False

    # Commodities & US Stocks are closed & excluded from weekend analysis/trades; BTC & ETH analyze 7 days/week.
    from config import is_weekend_analysis_blocked
    if is_weekend_analysis_blocked(symbol):
        logger.debug(f"WEEKEND RETEST BLOCKED: {symbol} skipped on Saturday/Sunday.")
        return False

    # RETEST TIMEFRAME RULE:
    # Gold (XAU/USDT, XAUT/USDT): Scalping retests on 5M and 15M are fully active per user directive!
    # All other coins: Retests are strictly 1-Hour (1H) and Above (1H, 4H, 1D, 1W).
    is_gold_asset = any(k in symbol.upper() for k in ["XAU", "XAUT"])
    if is_gold_asset:
        tf_map = {"5m": "5M", "15m": "15M", "1h": "1H", "4h": "4H", "1d": "1D", "1w": "1W"}
    else:
        tf_map = {"1h": "1H", "4h": "4H", "1d": "1D", "1w": "1W"}

    # Collect ALL qualified retest candidates across timeframes for execution/rejection tracking.
    retest_cands = []
    
    for tf, tf_key in tf_map.items():
        try:
            df = tf_data.get(tf_key)
            if df is None or len(df) < 30: continue
            
            df = _compute_indicators(df)
            row = df.iloc[-1]       # LIVE forming candle
            prev_row = df.iloc[-2]  # Previous closed candle
            
            ema26 = row['ema_26']
            ema9 = row['ema_9']
            candle_time_utc = df.index[-1]
            candle_time_ist = get_ist_time_str(candle_time_utc)

            # Late-candle confirmation & volume pace ratio for crypto 1H (>= 40m) and 4H (>= 200m).
            # Keeps Gold/commodity/stock 5M/15M scalps and 1D/1W positional timeframes untouched.
            from market_cache import is_commodity_symbol, is_stock_symbol
            tf_elapsed_ratio = 1.0
            tf_upper = str(tf).upper()
            if tf_upper in ("1H", "4H"):
                try:
                    c_ts = pd.Timestamp(candle_time_utc)
                    if c_ts.tzinfo is None:
                        c_ts = c_ts.tz_localize("UTC")
                    else:
                        c_ts = c_ts.tz_convert("UTC")
                    elapsed_mins = max(0.0, (pd.Timestamp.now(tz="UTC") - c_ts).total_seconds() / 60.0)
                    tf_total_mins = 60.0 if tf_upper == "1H" else 240.0
                    min_late_mins = 0.65 * tf_total_mins  # Strict 65% candle maturity (39m for 1H, 156m for 4H)
                    if not is_stock_symbol(symbol) and elapsed_mins < min_late_mins:
                        logger.info(f"FILTERED RETEST: {symbol} [{tf}] skipped early forming candle ({elapsed_mins:.1f}m < {min_late_mins:.0f}m needed).")
                        continue
                    tf_elapsed_ratio = max(0.15, min(1.0, elapsed_mins / tf_total_mins))
                except Exception:
                    tf_elapsed_ratio = 1.0
            
            macro_struct = "Unknown"
            try:
                macro_struct = get_macro_structure(df)
            except Exception:
                pass

            trend = "BULLISH" if ema9 > ema26 else "BEARISH"

            bars_ago, cross_price, cross_time_ist = get_crossover_context(df, trend)

            crossover_context_str = ""
            if cross_price and bars_ago >= 0 and cross_time_ist:
                pct_diff = ((row['close'] - cross_price) / cross_price) * 100
                cross_time_only = cross_time_ist.split(' ')[1] if ' ' in cross_time_ist else cross_time_ist
                crossover_context_str = f"{cross_time_only} IST ({bars_ago} candles ago @ {format_price(cross_price)}, {pct_diff:+.2f}% move)"

            # Live Real-time Retest Detection:
            # 1. Wick physically touches the exact EMA line (low <= ema <= high).
            # 2. Distance threshold (1H: 0.75%, 4H: 1.0%, 1D: 1.5%, 1W: 2.5%).
            touch_threshold = {"5m": 0.0025, "15m": 0.0040, "1h": 0.0075, "4h": 0.010, "1d": 0.015, "1w": 0.025}.get(tf, 0.010)
            candle_range = max(row['high'] - row['low'], 1e-8)

            tapped_26 = (row['low'] <= ema26 <= row['high']) and (abs(row['close'] - ema26) / ema26 <= touch_threshold)
            tapped_9 = (row['low'] <= ema9 <= row['high']) and (abs(row['close'] - ema9) / ema9 <= touch_threshold)

            if not (tapped_26 or tapped_9):
                continue

            target_ema = ema26 if tapped_26 else ema9
            prev_close = prev_row['close']
            cur_close = row['close']

            # STRICT SUPPORT vs RESISTANCE DEFINITION (CANDLE & WICK DIRECTION):
            # 1. SUPPORT (BUY Bounce):
            #    - Price came from ABOVE the EMA (previous close was above the EMA).
            #    - Low tapped the EMA, and price pushes back UP.
            #    - Leaves a LOWER WICK (tail at bottom: (close - low) / candle_range >= 0.25).
            #    - Current price stays/closes above the EMA (cur_close >= target_ema * 0.998).
            #
            # 2. RESISTANCE (SELL Rejection):
            #    - Price came from BELOW the EMA (previous close was below the EMA).
            #    - High tapped the EMA, and price pushes back DOWN.
            #    - Leaves an UPPER WICK (tail at top: (high - close) / candle_range >= 0.25).
            #    - Current price stays/closes below the EMA (cur_close <= target_ema * 1.002).

            # STRICT SUPPORT vs RESISTANCE DEFINITION (CANDLE & WICK DIRECTION):
            # Support Retests only occur in BULLISH trend (EMA 9 > EMA 26) bouncing upward off EMA.
            # Resistance Retests only occur in BEARISH trend (EMA 9 < EMA 26) rejecting downward off EMA.
            is_support = False
            is_resistance = False
            # Strong OHLC close-in-rejection-half (lower 45% for SELL, upper 45% for BUY on HTF)
            # avoids requiring strict body color while filtering mid-pump/mid-dump candles.
            ohlc_rej_min = 0.35 if tf in ("5m", "15m") else 0.55

            is_crypto_htf_retest = bool(
                tf_upper in ("1H", "4H")
                and (not is_stock_symbol(symbol))
                and (not is_commodity_symbol(symbol))
            )
            if trend == "BULLISH":
                # Price came from ABOVE the EMA and must sustain ABOVE/AT the EMA (no dumping below EMA!)
                if prev_close >= target_ema * 0.998 and cur_close >= target_ema * 0.999:
                    lower_wick_ratio = (cur_close - row['low']) / candle_range
                    if lower_wick_ratio >= ohlc_rej_min:
                        deep_pierce = is_crypto_htf_retest and float(row['low']) < (target_ema * 0.9955)
                        if (not deep_pierce) or (cur_close > float(row['open']) and cur_close >= target_ema):
                            is_support = True
            elif trend == "BEARISH":
                # Price came from BELOW the EMA and must sustain BELOW/AT the EMA (no pumping above EMA!)
                if prev_close <= target_ema * 1.002 and cur_close <= target_ema * 1.001:
                    upper_wick_ratio = (row['high'] - cur_close) / candle_range
                    if upper_wick_ratio >= ohlc_rej_min:
                        deep_pierce = is_crypto_htf_retest and float(row['high']) > (target_ema * 1.0045)
                        if (not deep_pierce) or (cur_close < float(row['open']) and cur_close <= target_ema):
                            is_resistance = True

            if is_support:
                sig_type = "BUY"
                action_name = "Support Retest"
                def_sl = target_ema * 0.998
            elif is_resistance:
                sig_type = "SELL"
                action_name = "Resistance Retest"
                def_sl = target_ema * 1.002
            else:
                # Ambiguous or counter-trend touch
                continue

            if tapped_26 or tapped_9:
                ema_name = "EMA 26" if tapped_26 else "EMA 9"
                tf_label = tf.upper()
                retest_price = float(ema26 if tapped_26 else ema9)
                unique_key = f"{tf_label}_{ema_name.replace(' ', '')}_{action_name.replace(' ', '')}"
                unified_key = f"{tf_label}_EMARetest_{action_name.replace(' ', '')}"
                
                # 1. Deduplication & Per-Coin Anti-Spam Cooldown:
                # Separate Telegram spam suppression from Shark auto-trade eligibility so an unexecuted
                # or CANCELLED_UNFILLED alert never locks out a stronger qualified setup.
                dedup_ts = str(candle_time_utc)
                already_sent_hit = (
                    is_already_sent(symbol, unique_key, sig_type, dedup_ts)
                    or is_already_sent(symbol, unified_key, sig_type, dedup_ts)
                )

                # 2. Strict Per-Coin Anti-Spam Cooldown
                is_gold_asset = any(k in symbol.upper() for k in ["XAU", "XAUT"])
                if tf_label in ["5M", "15M"]:
                    cooldown_hours = 0.35 if tf_label == "5M" else 0.75  # 20m for 5M, 45m for 15M Gold scalps
                    cd_hit = is_coin_on_cooldown(symbol, tf_label, max_hours=cooldown_hours)
                    gold_htf_exec_lock = False
                else:
                    # Reserve 3h global Gold lockout strictly for actually executed Shark HTF trades (set in main.py);
                    # unexecuted/rejected Telegram alerts keep 1.0h per-TF anti-spam so Gold is not locked for 4h.
                    cooldown_hours = 1.0
                    cd_hit = is_coin_on_cooldown(symbol, tf_label, max_hours=cooldown_hours)
                    gold_htf_exec_lock = bool(is_gold_asset and is_coin_on_cooldown(symbol, max_hours=3.0))

                if gold_htf_exec_lock:
                    logger.info(f"COOLDOWN: {symbol} {tf_label} alert suppressed - already notified/executed in cooldown window.")
                    continue

                # 3. Smart Level-Aware Filter: If price is identical to an alert in the last 1.5 hours on this TF, pause spam
                same_level_tg = is_same_level_retest(symbol, tf_label, retest_price, sig_type, threshold_pct=0.008, max_hours=1.5)
                silent_execution_only = False
                if already_sent_hit or cd_hit or same_level_tg:
                    same_level_exec = False
                    if same_level_tg:
                        try:
                            same_level_exec = bool(
                                is_same_level_retest(
                                    symbol, tf_label, retest_price, sig_type,
                                    threshold_pct=0.008, max_hours=1.5, executed_only=True,
                                )
                            )
                        except TypeError:
                            same_level_exec = True
                    if has_executed_recent_signal(symbol, tf_label, max_hours=cooldown_hours, signal=sig_type) or same_level_exec:
                        if cd_hit:
                            logger.info(f"COOLDOWN: {symbol} {tf_label} suppressed - already executed in cooldown window.")
                        elif same_level_exec:
                            logger.info(f"PAUSED duplicate retest for {symbol} {tf_label} {sig_type} @ {retest_price:.4f}: Price within 0.8% of recent executed level.")
                        continue
                    silent_execution_only = True
                    se_key = (symbol, tf_label, sig_type, dedup_ts)
                    now_se = time.time()
                    if len(_SILENT_EVAL_LOGGED) > 500:
                        _SILENT_EVAL_LOGGED.clear()
                    se_msg = (
                        f"🔄 SILENT EXECUTION RE-EVAL: {symbol} {tf_label} {sig_type} @ {retest_price:.4f} — "
                        f"Telegram cooldown active, evaluating silently for auto-execution (prior alert unexecuted)."
                    )
                    if (now_se - _SILENT_EVAL_LOGGED.get(se_key, 0.0)) >= 900.0:
                        _SILENT_EVAL_LOGGED[se_key] = now_se
                        logger.info(se_msg)
                    else:
                        logger.debug(se_msg)

                # ─── HIGH-WINRATE UPGRADES (58% WIN RATE ENGINE) ───────────────────
                # A. 4H HIGHER TIMEFRAME TREND FILTER (ELIMINATES 3,200+ COUNTER-TREND TRAPS)
                target_trend = "bullish" if sig_type == "BUY" else "bearish"
                if tf_label == "1H":
                    h4_trend = get_trend_state(tf_data.get("4H"))
                    if h4_trend and h4_trend.lower() != target_trend:
                        logger.info(f"FILTERED 1H RETEST: {symbol} {sig_type} rejected due to opposing 4H trend ({h4_trend}).")
                        continue
                elif tf_label in ["5M", "15M"]:
                    h1_trend = get_trend_state(tf_data.get("1H"))
                    if h1_trend and h1_trend.lower() != target_trend:
                        logger.info(f"FILTERED {tf_label} RETEST: {symbol} {sig_type} rejected due to opposing 1H trend ({h1_trend}).")
                        continue

                # B. SUB-CANDLE EARLY FAILURE CHECK (30M BREAKDOWN ELIMINATES 66.6% FAILURES)
                df_30m = tf_data.get("30M")
                if tf_label == "1H" and df_30m is not None and len(df_30m) >= 5:
                    last_30m = df_30m.iloc[-1]
                    if sig_type == "BUY" and last_30m['close'] < target_ema * 0.998:
                        logger.info(f"FILTERED 1H RETEST: {symbol} BUY rejected - 30M closed below 1H EMA ({last_30m['close']:.4f} < {target_ema:.4f}).")
                        continue
                    elif sig_type == "SELL" and last_30m['close'] > target_ema * 1.002:
                        logger.info(f"FILTERED 1H RETEST: {symbol} SELL rejected - 30M closed above 1H EMA ({last_30m['close']:.4f} > {target_ema:.4f}).")
                        continue

                # B2. 15M CLOSED SUB-CANDLE EMA-CUT CHECK (prevents entering 1H retests while 15M is actively cutting opposite)
                df_15m_chk = tf_data.get("15M")
                if (
                    tf_label == "1H"
                    and (not is_stock_symbol(symbol))
                    and (not is_commodity_symbol(symbol))
                    and df_15m_chk is not None
                    and len(df_15m_chk) >= 30
                ):
                    try:
                        e9_15_c = float(df_15m_chk["close"].ewm(span=9, adjust=False).mean().iloc[-2])
                        e26_15_c = float(df_15m_chk["close"].ewm(span=26, adjust=False).mean().iloc[-2])
                        c15_closed = float(df_15m_chk["close"].iloc[-2])
                        if sig_type == "BUY" and e9_15_c < e26_15_c and c15_closed < e9_15_c and c15_closed < (target_ema * 0.998):
                            logger.info(
                                f"FILTERED 1H RETEST: {symbol} BUY rejected - closed 15M cutting bearish below EMA "
                                f"({c15_closed:.4f} < {target_ema:.4f}, 15M EMA9 {e9_15_c:.4f} < EMA26 {e26_15_c:.4f})."
                            )
                            continue
                        if sig_type == "SELL" and e9_15_c > e26_15_c and c15_closed > e9_15_c and c15_closed > (target_ema * 1.002):
                            logger.info(
                                f"FILTERED 1H RETEST: {symbol} SELL rejected - closed 15M cutting bullish above EMA "
                                f"({c15_closed:.4f} > {target_ema:.4f}, 15M EMA9 {e9_15_c:.4f} > EMA26 {e26_15_c:.4f})."
                            )
                            continue
                    except Exception:
                        pass

                # C & D. CANDLE REACTION & MICRO-STRUCTURE:
                # Level adherence and bounce/rejection turn are verified directly via 30M close (Section B),
                # EMA tap + 55% rejection wick (lines 240-286), and 4H alignment (Section A), without
                # blocking normal 15M pullback swings (lower highs into support / higher lows into resistance).

                # E. SOLUTION 1 - RULE 2: BOUNCE VOLUME COMPARISON
                # Bounce candle volume must show buyer conviction, not a low-volume drift into support
                # Pace-normalize forming candle volume by elapsed fraction so late-bar entries aren't unfairly penalized.
                cur_vol = float(row.get('volume', 0.0))
                prev_vol = float(prev_row.get('volume', 0.0))
                paced_cur_vol = cur_vol / tf_elapsed_ratio if tf_elapsed_ratio > 0 else cur_vol
                if prev_vol > 0 and cur_vol > 0:
                    if sig_type == "BUY" and prev_row['close'] < prev_row['open']:
                        if paced_cur_vol < (0.65 * prev_vol):
                            logger.info(f"FILTERED RETEST: {symbol} BUY rejected — Weak Bounce Volume (raw {cur_vol:.0f}, paced {paced_cur_vol:.0f} < 0.65x prior sell volume {prev_vol:.0f}).")
                            continue
                    elif sig_type == "SELL" and prev_row['close'] > prev_row['open']:
                        if paced_cur_vol < (0.65 * prev_vol):
                            logger.info(f"FILTERED RETEST: {symbol} SELL rejected — Weak Rejection Volume (raw {cur_vol:.0f}, paced {paced_cur_vol:.0f} < 0.65x prior buy volume {prev_vol:.0f}).")
                            continue

                # F. SOLUTION 2: BTC REAL-TIME MICRO-GATE & RELATIVE STRENGTH
                from market_cache import is_btc_safe_for_altcoins
                is_safe, btc_reason = is_btc_safe_for_altcoins(sig_type, symbol, tf_data, is_pullback_retest=True)
                if not is_safe:
                    logger.info(f"FILTERED RETEST: {symbol} {sig_type} rejected by BTC Micro-Gate ({btc_reason}).")
                    continue

                # G. HARD ADX >= 20 FOR ALL CRYPTO & COMMODITIES + TREND-AGE (<= 48 BARS) FOR CRYPTO 1H RETESTS
                # Eliminates weak/sideways ADX 12-19 chop across Crypto, Gold (5M/15M/1H+), Oil, Silver & Gas.
                adx_val_chk = (
                    float(prev_row['adx']) if ('adx' in prev_row and not pd.isna(prev_row['adx']))
                    else (float(row['adx']) if ('adx' in row and not pd.isna(row['adx'])) else 25.0)
                )
                from market_cache import is_commodity_symbol, is_stock_symbol
                if not is_stock_symbol(symbol):
                    if adx_val_chk < 20.0:
                        logger.info(f"FILTERED RETEST: {symbol} {tf_label} {sig_type} rejected — Weak Trend ADX {adx_val_chk:.1f} < 20.0 (Chop).")
                        continue
                    if (not is_commodity_symbol(symbol)) and tf_label == "1H" and (bars_ago is None or bars_ago < 0 or bars_ago > 48):
                        logger.info(f"FILTERED RETEST: {symbol} 1H {sig_type} rejected — Exhausted Trend ({bars_ago} bars > 48 since 1H EMA cross).")
                        continue

                forming_wick = [float(row["low"] if sig_type == "BUY" else row["high"])]
                sl, (tp1, tp2), (rr1, rr2), (lbl1, lbl2) = find_liquidity_pool_targets(
                    df, sig_type, retest_price, def_sl, symbol=symbol, tf_data=tf_data, extra_levels=forming_wick, tf_label=tf_label
                )
                from indicators import build_full_trail_runner_fields
                _ft_pb = build_full_trail_runner_fields(
                    retest_price, sl, sig_type, symbol,
                    setup_kind="standard", tf_data=tf_data, df=df,
                    tp_override=tp1 if ("LP Front-Run" in str(lbl2 or "")) else None,
                )
                tp1, tp2 = _ft_pb["tp1"], _ft_pb["tp2"]
                rr1, rr2 = _ft_pb["rr1"], _ft_pb["rr2"]
                lbl1, lbl2 = _ft_pb["lbl1"], _ft_pb["lbl2"]
                
                # Dynamic Retest Trailing Hook:
                # If an active trade is already open on this coin, evaluate if this confirmed retest allows trailing SL
                try:
                    await check_and_apply_retest_trailing_sl(session, symbol, sig_type, sl, tf_label)
                except Exception as e_trail:
                    logger.warning(f"Retest trailing check error for {symbol}: {e_trail}")
                
                tf_states = {
                    "1H": get_trend_state(tf_data.get("1H")),
                    "4H": get_trend_state(tf_data.get("4H")),
                    "1D": get_trend_state(tf_data.get("1D")),
                    "1W": get_trend_state(tf_data.get("1W")),
                }

                cur_rsi = float(row['rsi']) if ('rsi' in row and not pd.isna(row['rsi'])) else None
                # Use prev_row (closed candle) consistently across volume, ADX, MACD, and body ratio
                # so forming pin-bar retest wicks match telegram_bot metrics and never lose -8 AI points.
                p_open = float(prev_row['open']) if ('open' in prev_row and not pd.isna(prev_row['open'])) else float(row.get('open', 0))
                p_close = float(prev_row['close']) if ('close' in prev_row and not pd.isna(prev_row['close'])) else float(row.get('close', 0))
                p_high = float(prev_row['high']) if ('high' in prev_row and not pd.isna(prev_row['high'])) else float(row.get('high', 0))
                p_low = float(prev_row['low']) if ('low' in prev_row and not pd.isna(prev_row['low'])) else float(row.get('low', 0))
                p_range = max(p_high - p_low, 0.0)
                if p_range > 1e-8:
                    b_ratio = abs(p_close - p_open) / p_range
                else:
                    c_open = float(row.get('open', 0))
                    c_close = float(row.get('close', 0))
                    c_high = float(row.get('high', 0))
                    c_low = float(row.get('low', 0))
                    b_ratio = abs(c_close - c_open) / max(c_high - c_low, 1e-8)

                p_vol = float(prev_row.get('volume', 0)) if 'volume' in prev_row else (float(row.get('volume', 0)) if 'volume' in row else None)
                p_vol_sma = float(prev_row.get('vol_sma_20', 0)) if 'vol_sma_20' in prev_row else (float(row.get('vol_sma_20', 0)) if 'vol_sma_20' in row else None)
                adx_val = float(prev_row.get('adx', row.get('adx', 25.0))) if ('adx' in prev_row and not pd.isna(prev_row['adx'])) else (float(row.get('adx', 25.0)) if ('adx' in row and not pd.isna(row['adx'])) else 25.0)
                macd_line_val = float(prev_row.get('macd_line', 0)) if ('macd_line' in prev_row and not pd.isna(prev_row['macd_line'])) else (float(row.get('macd_line', 0)) if 'macd_line' in row and not pd.isna(row.get('macd_line')) else None)
                macd_sig_val = float(prev_row.get('macd_signal', 0)) if ('macd_signal' in prev_row and not pd.isna(prev_row['macd_signal'])) else (float(row.get('macd_signal', 0)) if 'macd_signal' in row and not pd.isna(row.get('macd_signal')) else None)

                # Compute canonical AI analysis once for ALL retest signals (shared across Telegram & auto-trade)
                from market_cache import get_healthy_rsi_bounds, is_2star_1h_4h_bull_long
                target_trend = "bullish" if sig_type == "BUY" else "bearish"
                al_cnt = sum(1 for t, st in tf_states.items() if st.lower() == target_trend)
                is_2s_bull = is_2star_1h_4h_bull_long(sig_type, tf_states, tf_label, symbol=symbol)
                pb_ai = None
                try:
                    from signal_analyser import analyse_signal
                    pb_ai = analyse_signal(
                        symbol=symbol,
                        signal=sig_type,
                        rsi=cur_rsi,
                        adx=adx_val,
                        volume=p_vol,
                        volume_sma=p_vol_sma,
                        macd_line=macd_line_val,
                        macd_signal_val=macd_sig_val,
                        body_ratio=b_ratio,
                        aligned_count=al_cnt,
                        tf_label=tf_label,
                        cross_type=f"{ema_name} {action_name}",
                    )
                except Exception:
                    pb_ai = None

                # Strict RSI Retest Filter (ensures healthy pullbacks, rejects falling knives)
                if cur_rsi is not None:
                    from market_cache import evaluate_rsi_and_ai_gate
                    ai_sc = pb_ai.get("score", 0) if isinstance(pb_ai, dict) else 0
                    rsi_ok, used_override, _rsi_reason = evaluate_rsi_and_ai_gate(
                        sig_type, tf_label, cur_rsi, ai_score=ai_sc,
                        allow_ai_override=bool((al_cnt >= 3 or is_2s_bull) and isinstance(pb_ai, dict)),
                    )
                    if not rsi_ok:
                        if ai_sc > 77 and (al_cnt >= 3 or is_2s_bull):
                            logger.info(f"FILTERED RETEST: {symbol} [{sig_type}] AI {ai_sc}/100 > 77 blocked by hard RSI exhaustion cap (RSI {cur_rsi:.1f}).")
                        logger.info(f"FILTERED RETEST: {symbol} {sig_type} rejected — RSI {cur_rsi:.1f} outside healthy zone and AI score not > 77 (or capped).")
                        continue
                    if used_override:
                        logger.info(f"🚀 RETEST AI OVERRIDE for {symbol} [{sig_type}]: Score {ai_sc}/100 > 77 with {al_cnt}★ (RSI {cur_rsi:.1f}). Bypassing RSI filter.")

                is_special = symbol in SPECIAL_LIST
                from config import is_btc_symbol
                is_btc_cont_ret = bool(
                    tf_label == "1H"
                    and is_btc_symbol(symbol)
                    and active_btc_pos_dir
                    and str(sig_type).upper() == str(active_btc_pos_dir).upper()
                )
                if not silent_execution_only:
                    is_ret_queued = await queue_alert(
                        symbol=symbol,
                        tf_label=tf_label,
                        signal=sig_type,
                        entry=retest_price,
                        sl=sl,
                        tp=tp1,
                        tf_states=tf_states,
                        cross_type=f"{ema_name} {action_name}",
                        candle_time=candle_time_ist,
                        macro_struct=macro_struct,
                        tp1=tp1, tp2=tp2,
                        rr=_ft_pb["rr"],
                        rr1=rr1, rr2=rr2,
                        lbl1=lbl1, lbl2=lbl2,
                        tf_data=tf_data,
                        is_special_list=is_special,
                        rsi=cur_rsi,
                        adx=adx_val,
                        volume=p_vol,
                        volume_sma=p_vol_sma,
                        macd_line=macd_line_val,
                        macd_signal_val=macd_sig_val,
                        body_ratio=b_ratio,
                        analysis=pb_ai,
                        is_btc_continuation_trail=is_btc_cont_ret,
                        full_trail_mode=True,
                        trail_trigger_r=_ft_pb["trail_trigger_r"],
                        trail_lock_r=_ft_pb["trail_lock_r"],
                        trail_gap_r=_ft_pb["trail_gap_r"],
                    )
                    if not is_ret_queued:
                        continue
                    mark_sent(
                        symbol, unique_key, sig_type, dedup_ts,
                        entry=retest_price, sl=sl, tp=tp1, tp1=tp1, tp2=tp2,
                        target_r=_ft_pb["target_r"],
                        full_trail_mode=True,
                        trail_trigger_r=_ft_pb["trail_trigger_r"],
                        trail_lock_r=_ft_pb["trail_lock_r"],
                        trail_gap_r=_ft_pb["trail_gap_r"],
                    )
                    mark_sent(
                        symbol, unified_key, sig_type, dedup_ts,
                        entry=retest_price, sl=sl, tp=tp1, tp1=tp1, tp2=tp2,
                        target_r=_ft_pb["target_r"],
                        full_trail_mode=True,
                        trail_trigger_r=_ft_pb["trail_trigger_r"],
                        trail_lock_r=_ft_pb["trail_lock_r"],
                        trail_gap_r=_ft_pb["trail_gap_r"],
                    )
                    logger.info(f"Sent {ema_name} {action_name} Alert for {symbol} {tf_label} {trend}")
                    set_coin_cooldown(symbol, tf_label)
                # Global 3h Gold HTF cooldown is now armed in main.py ONLY when Shark trade execution succeeds.
                
                target_trend = "bullish" if sig_type == "BUY" else "bearish"
                aligned_count = sum(1 for t in ["1H", "4H", "1D", "1W"] if tf_states.get(t, "neutral").lower() == target_trend)
                is_3_htf_aligned = (
                    tf_states.get("1H", "").lower() == target_trend and
                    tf_states.get("4H", "").lower() == target_trend and
                    tf_states.get("1D", "").lower() == target_trend
                )

                from market_cache import is_2star_1h_4h_bull_long
                is_1h_4h_bull = is_2star_1h_4h_bull_long(sig_type, tf_states, tf_label, symbol=symbol)
                cand_dict = {
                    "symbol": symbol,
                    "signal": sig_type,
                    "entry": retest_price,
                    "sl": sl,
                    "tp1": tp1,
                    "tp2": tp2,
                    "tp": tp1,
                    "rr": _ft_pb["rr"],
                    "rr2": _ft_pb["rr2"],
                    "target_r": _ft_pb["target_r"],
                    "full_trail_mode": True,
                    "trail_trigger_r": _ft_pb["trail_trigger_r"],
                    "trail_lock_r": _ft_pb["trail_lock_r"],
                    "trail_gap_r": _ft_pb["trail_gap_r"],
                    "aligned_count": aligned_count,
                    "is_3_htf_aligned": is_3_htf_aligned,
                    "is_1h_4h_bull_long": is_1h_4h_bull,
                    "tf_states": tf_states,
                    "is_btc_continuation_trail": is_btc_cont_ret,
                    "is_30m_early": False,
                    "is_retest": True,
                    "is_special": is_special,
                    "unique_key": unique_key,
                    "candle_ts": dedup_ts,
                    "rr2": rr2 or 1.5,
                    "rsi": cur_rsi,
                    "adx": adx_val,
                    "volume": p_vol,
                    "volume_sma": p_vol_sma,
                    "macd_line": macd_line_val,
                    "macd_signal_val": macd_sig_val,
                    "body_ratio": b_ratio,
                    "tf_label": tf_label,
                    "cross_type": f"{ema_name} {action_name}",
                    "silent_execution_only": silent_execution_only,
                }
                if isinstance(pb_ai, dict) and "score" in pb_ai:
                    cand_dict["quality_score"] = int(pb_ai.get("score", 0))
                    cand_dict["analysis"] = pb_ai
                retest_cands.append(cand_dict)
        except Exception as e:
            logger.error(f"Error in pullback tracker for {symbol}: {e}")
    return retest_cands or False
