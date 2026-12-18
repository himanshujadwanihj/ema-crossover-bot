import channel_manager
import time
import asyncio
import logging
from telegram import (
    Bot,
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardRemove,
    BotCommand,
    MenuButtonCommands
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes
)
import zoneinfo
from datetime import datetime, timezone, timedelta
from config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TIMEZONE, ALLOWED_15M_COINS
from market_cache import (
    filter_market_cache,
    format_filter_result_card,
    normalize_timeframe_tokens,
    VALID_TFS,
    MARKET_CACHE
)

from signal_analyser import analyse_signal

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
logger = logging.getLogger(__name__)

_app_instance = None
_bot_instance = None
BATCH_CROSSOVERS = []
BATCH_RETESTS = []
BATCH_BREAKOUTS = []

def _get_bot():
    global _bot_instance
    if _bot_instance is None:
        _bot_instance = Bot(token=TELEGRAM_BOT_TOKEN)
    return _bot_instance

_send_lock = asyncio.Lock()

async def send_text_to_chat(chat_id: str, message: str, disable_notification: bool = False):
    if not message:
        return None
    import re
    import html as _html
    from telegram.error import RetryAfter, BadRequest
    bot = _get_bot()

    def _split_chunks(text: str, max_len: int = 3900) -> list[str]:
        if len(text) <= max_len:
            return [text]
        chunks = []
        current = []
        cur_len = 0
        for line in text.split("\n"):
            add_len = len(line) + (1 if current else 0)
            if cur_len + add_len > max_len and current:
                chunks.append("\n".join(current))
                current = [line]
                cur_len = len(line)
            else:
                current.append(line)
                cur_len += add_len
        if current:
            chunks.append("\n".join(current))
        return chunks

    def _strip_html(text: str) -> str:
        plain = re.sub(r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|a\b[^>]*)>", "", text)
        return _html.unescape(plain)

    last_sent = None
    async with _send_lock:
        for chunk in _split_chunks(str(message)):
            for attempt in range(5):
                try:
                    last_sent = await bot.send_message(
                        chat_id=chat_id,
                        text=chunk,
                        parse_mode="HTML",
                        disable_web_page_preview=False,
                        disable_notification=disable_notification,
                    )
                    await asyncio.sleep(1.5)
                    break
                except RetryAfter as e:
                    wait_s = getattr(e, "retry_after", 20)
                    logger.warning(f"Telegram Flood Control hit for {chat_id}. Waiting {wait_s}s...")
                    await asyncio.sleep(wait_s + 1)
                except BadRequest as br:
                    logger.error(f"Telegram BadRequest for chat {chat_id}: {br}")
                    err_l = str(br).lower()
                    if "parse entities" in err_l or "tag" in err_l or "entity" in err_l:
                        try:
                            last_sent = await bot.send_message(
                                chat_id=chat_id,
                                text=_strip_html(chunk),
                                parse_mode=None,
                                disable_web_page_preview=False,
                                disable_notification=disable_notification,
                            )
                            await asyncio.sleep(1.5)
                        except Exception as e_plain:
                            logger.error(f"Plain-text fallback also failed for {chat_id}: {e_plain}")
                    break
                except Exception as e:
                    logger.error(f"Failed to send to chat {chat_id} (attempt {attempt + 1}): {e}")
                    await asyncio.sleep(2)
    return last_sent

import os

async def send_text_alert(message: str):
    """Broadcasts a text alert strictly to Personal DM (771305593)."""
    target = TELEGRAM_CHAT_ID or "771305593"
    await send_text_to_chat(target, message)

TF_ORDER = ["1H", "4H", "1D", "1W"]

SYMBOL_NAME_MAP = {
    "龙虾": "LOBSTER (LONGXIA)",
    "牛来": "BULL ARRIVES (NIULAI)",
    "币安人生": "BINANCE LIFE (BIANRENSHENG)",
    "我踏马来了": "WTML (I AM COMING)",
    "哈基米": "HAJIMI",
}

def format_display_symbol(symbol: str) -> str:
    """
    Translates foreign/non-ASCII coin names to clean English names.
    Also enhances commodity tickers to clear CFD labels.
    """
    if not symbol:
        return ""
    cfd_labels = {
        "XAU/USDT": "XAU/USDT",
        "XAU/USD": "XAU/USD",
        "XAUT/USDT": "XAUT/USDT",
        "XAG/USDT": "XAG/USDT",
        "CL/USDT": "CL/USDT",
        "NATGAS/USDT": "NATGAS/USDT",
    }
    if symbol in cfd_labels:
        return cfd_labels[symbol]
    stock_display_map = {
        "NVDAB/USDT": "NVIDIA (NVDA)",
        "TSLAB/USDT": "TESLA (TSLA)",
        "AAPLB/USDT": "APPLE (AAPL)",
        "MSTRB/USDT": "MICROSTRATEGY (MSTR)",
        "AMZNB/USDT": "AMAZON (AMZN)",
        "METAB/USDT": "META (META)",
        "MSFTB/USDT": "MICROSOFT (MSFT)",
        "GOOGLB/USDT": "ALPHABET (GOOGL)",
        "SPYB/USDT": "S&P 500 ETF (SPY)",
        "QQQB/USDT": "NASDAQ 100 ETF (QQQ)",
        "NVDA/USDT": "NVIDIA (NVDA)",
        "TSLA/USDT": "TESLA (TSLA)",
        "AAPL/USDT": "APPLE (AAPL)",
        "MSTR/USDT": "MICROSTRATEGY (MSTR)",
        "AMZN/USDT": "AMAZON (AMZN)",
        "META/USDT": "META (META)",
        "MSFT/USDT": "MICROSOFT (MSFT)",
        "GOOGL/USDT": "ALPHABET (GOOGL)",
        "SPY/USDT": "S&P 500 ETF (SPY)",
        "QQQ/USDT": "NASDAQ 100 ETF (QQQ)",
    }
    if symbol in stock_display_map:
        return stock_display_map[symbol]

    if not symbol:
        return ""
    import re
    res = str(symbol)
    for foreign_key, english_name in SYMBOL_NAME_MAP.items():
        if foreign_key in res:
            res = res.replace(foreign_key, english_name)

    # Filter out any leftover CJK characters
    res = re.sub(r'[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]', '', res)
    return res.strip()

def format_price(p: float, symbol: str = None) -> str:
    if p is None or p == 0.0: return "0.00"
    if symbol:
        from executor import round_price
        rounded = round_price(symbol, p)
        if rounded >= 1000:
            return f"{rounded:,.2f}"
        elif rounded >= 10:
            s = f"{rounded:.4f}".rstrip('0').rstrip('.')
            return f"{rounded:.2f}" if len(s.split('.')[-1]) < 2 else s
        elif rounded >= 1:
            s = f"{rounded:.4f}".rstrip('0').rstrip('.')
            return f"{rounded:.2f}" if len(s.split('.')[-1]) < 2 else s
        else:
            return f"{rounded:.8f}".rstrip('0').rstrip('.')
    if p >= 1000: return f"{p:,.2f}"
    elif p >= 10: return f"{p:.4f}"
    elif p >= 0.001: return f"{p:.6f}"
    else: return f"{p:.8f}"

_RECENT_ALERT_TIMESTAMPS = {}

def _telegram_alert_cooldown_key(symbol: str, tf_label: str, signal: str, cross_type: str) -> str:
    from config import clean_contract_symbol, to_shark_symbol, canon_tf_label, normalize_trade_side
    clean_sym = to_shark_symbol(symbol) or clean_contract_symbol(symbol) or str(symbol or "").upper()
    clean_tf = canon_tf_label(tf_label)
    norm_sig = normalize_trade_side(signal, default=str(signal or "").upper())
    kind = "retest" if "retest" in str(cross_type).lower() else ("squeeze" if "squeeze" in str(cross_type).lower() else "cross")
    return f"{clean_sym}_{clean_tf}_{norm_sig}_{kind}"


def _is_telegram_alert_in_cooldown(symbol: str, tf_label: str, signal: str, cross_type: str, record: bool = False) -> bool:
    """Anti-spam deduplication gate: Prevents repeated notifications for the same symbol & TF."""
    global _RECENT_ALERT_TIMESTAMPS
    clean_tf = str(tf_label).upper()

    cooldown_seconds = 3600  # 60 minutes for 1H
    if "3M" in clean_tf:
        cooldown_seconds = 180  # 3 minutes for 3M BTC setups
    elif "15M" in clean_tf:
        cooldown_seconds = 1200  # 20 minutes
    elif "30M" in clean_tf:
        cooldown_seconds = 1800  # 30 minutes
    elif "5M" in clean_tf:
        cooldown_seconds = 600   # 10 minutes
    elif any(k in clean_tf for k in ["4H", "1D", "1W"]):
        cooldown_seconds = 10800  # 3 hours

    key = _telegram_alert_cooldown_key(symbol, tf_label, signal, cross_type)
    now = time.time()
    last_time = _RECENT_ALERT_TIMESTAMPS.get(key, 0.0)
    if not last_time:
        kind = "retest" if "retest" in str(cross_type).lower() else ("squeeze" if "squeeze" in str(cross_type).lower() else "cross")
        last_time = _RECENT_ALERT_TIMESTAMPS.get(f"{symbol}_{clean_tf}_{signal}_{kind}", 0.0)
    if now - last_time < cooldown_seconds:
        return True

    if record:
        _RECENT_ALERT_TIMESTAMPS[key] = now
    return False


def _record_telegram_alert_sent(symbol: str, tf_label: str, signal: str, cross_type: str) -> None:
    """Records Telegram alert dispatch timestamp ONLY after validation & queuing succeed."""
    key = _telegram_alert_cooldown_key(symbol, tf_label, signal, cross_type)
    _RECENT_ALERT_TIMESTAMPS[key] = time.time()


def clear_telegram_alert_cooldown(symbol: str) -> int:
    """Clears in-memory Telegram cooldown entries for `symbol` (e.g. after CANCELLED_UNFILLED)."""
    from config import clean_contract_symbol, to_shark_symbol
    target_raw = str(symbol or "").upper()
    target_clean = clean_contract_symbol(symbol)
    target_shark = to_shark_symbol(symbol)
    removed = 0
    for k in list(_RECENT_ALERT_TIMESTAMPS.keys()):
        k_sym = k.split("_", 1)[0]
        if (
            k_sym == target_raw
            or clean_contract_symbol(k_sym) == target_clean
            or to_shark_symbol(k_sym) == target_shark
        ):
            _RECENT_ALERT_TIMESTAMPS.pop(k, None)
            removed += 1
    return removed


def _extract_signal_candle_metrics(tf_data, tf_label: str) -> dict:
    """Extracts last completed candle volume, volume SMA, body ratio, and MACD from tf_data."""
    from config import get_tf_df
    df_tf = get_tf_df(tf_data, tf_label, fallback_tfs=("1H",))

    out = {"volume": None, "volume_sma": None, "body_ratio": None, "macd_line": None, "macd_signal_val": None}
    if df_tf is not None and len(df_tf) >= 22:
        try:
            out["volume"] = float(df_tf["volume"].iloc[-2])
            out["volume_sma"] = float(df_tf["volume"].iloc[-22:-2].mean())
            c_open = float(df_tf["open"].iloc[-2])
            c_high = float(df_tf["high"].iloc[-2])
            c_low = float(df_tf["low"].iloc[-2])
            c_close = float(df_tf["close"].iloc[-2])
            c_range = max(c_high - c_low, 1e-8)
            out["body_ratio"] = abs(c_close - c_open) / c_range
            macd_line_ser = df_tf["close"].ewm(span=12, adjust=False).mean() - df_tf["close"].ewm(span=26, adjust=False).mean()
            macd_sig_ser = macd_line_ser.ewm(span=9, adjust=False).mean()
            out["macd_line"] = float(macd_line_ser.iloc[-2])
            out["macd_signal_val"] = float(macd_sig_ser.iloc[-2])
        except Exception:
            pass
    return out


def _compute_signal_ai_analysis(
    symbol: str,
    signal: str,
    rsi,
    adx,
    tf_data,
    tf_label: str,
    aligned_count: int,
    cross_type: str = "9/26 EMA Cross",
    volume=None,
    volume_sma=None,
    macd_line=None,
    macd_signal_val=None,
    body_ratio=None,
) -> dict:
    """Computes AI Signal Analyser score & components from OHLCV dataframe + explicit metrics."""
    from signal_analyser import analyse_signal

    extracted = _extract_signal_candle_metrics(tf_data, tf_label)
    return analyse_signal(
        symbol=symbol,
        signal=signal,
        rsi=rsi,
        adx=adx,
        volume=volume if volume is not None else extracted["volume"],
        volume_sma=volume_sma if volume_sma is not None else extracted["volume_sma"],
        macd_line=macd_line if macd_line is not None else extracted["macd_line"],
        macd_signal_val=macd_signal_val if macd_signal_val is not None else extracted["macd_signal_val"],
        body_ratio=body_ratio if body_ratio is not None else extracted["body_ratio"],
        aligned_count=aligned_count,
        tf_label=tf_label,
        cross_type=cross_type,
    )


async def queue_alert(symbol, tf_label, signal, entry, sl, tp, tf_states, cross_type="9/26 EMA Cross", last_1h_cross_time=None, candle_time=None, macro_struct="Unknown", rr=1.5, tp_label="BSL Pool", tf_data=None, tp1=None, tp2=None, tp3=None, rr1=None, rr2=None, rr3=None, lbl1=None, lbl2=None, lbl3=None, is_special_list=False, rsi=None, adx=None, **kwargs):
    """Queues an alert in memory instead of sending instantly. Flushed at the end of the scan loop."""
    # AIRTIGHT ANTI-DUPLICATE SHIELD: Prevent repeated notifications
    if _is_telegram_alert_in_cooldown(symbol, tf_label, signal, cross_type):
        logger.info(f"🚫 BLOCKED duplicate notification for {symbol} ({tf_label} {signal}) — already alerted recently.")
        return False

    # Commodities & US Stocks blocked on Sat & Sun; BTC & ETH analysis/alerts remain active full week.
    from config import is_btc_symbol, is_weekend_analysis_blocked, is_weekend_trading_blocked, is_eth_symbol
    if is_weekend_analysis_blocked(symbol):
        logger.info(f"🚫 BLOCKED alert for {symbol} ({tf_label} {signal}) — Commodities and US stocks closed on Saturday/Sunday.")
        return False

    # STRICT SQUEEZE TIMEFRAME RULE:
    # Generic 15M Squeezes remain blocked; 15M 8H-Breakout Runaway Chase & ETH-only 15M Tight 12H Squeeze are allowed cleanly.
    is_btc_3m_scalp = bool(kwargs.get("is_btc_3m_scalp")) or (is_btc_symbol(symbol) and str(tf_label).upper() in ["3M", "3MIN"])
    is_btc_cont_trail = bool(kwargs.get("is_btc_continuation_trail"))
    is_runaway_chase = kwargs.get("is_runaway_chase", False) or ("Runaway" in cross_type)
    is_eth_tight_sq = is_eth_symbol(symbol) and (str(tf_label).upper() in ["15M", "15MIN"]) and (
        kwargs.get("is_eth_tight_squeeze", False) or ("Tight 12H Squeeze" in cross_type)
    )
    is_sq_check = (not is_runaway_chase) and (
        ("Squeeze" in cross_type)
        or kwargs.get("is_dedicated_squeeze", False)
        or ("Breakout" in cross_type and "Retest" not in cross_type)
    )
    if is_sq_check and str(tf_label).upper() not in ["1H", "1HR", "60M"] and not is_eth_tight_sq:
        logger.info(f"🚫 BLOCKED Squeeze alert for {symbol} ({tf_label}) — Squeeze breakouts strictly restricted to 1H timeframe (except ETH 15M Tight Squeeze).")
        return False

    is_retest = "Retest" in cross_type
    if is_retest:
        candle_time = datetime.now(timezone.utc).isoformat()

    target_trend = "bullish" if signal == "BUY" else "bearish"
    aligned_count = sum(1 for t in ["1H", "4H", "1D", "1W"] if tf_states and tf_states.get(t, "neutral").lower() == target_trend)
    is_3m = str(tf_label).upper() in ["3M", "3MIN"]
    is_15m = str(tf_label).upper() in ["15M", "15MIN"]
    is_5m = str(tf_label).upper() in ["5M", "5MIN"]
    is_t5_bottom = bool(kwargs.get("is_t5_bottom_long", False) or ("Bottom Reclaim" in cross_type) or ("T5 " in cross_type))
    is_trap_type = ("Trap" in cross_type) or ("SFP" in cross_type) or kwargs.get("is_trap_reversal", False) or is_t5_bottom
    is_squeeze_type = ("Squeeze" in cross_type) or ("Breakout" in cross_type) or ("Breakdown" in cross_type) or is_trap_type
    from market_cache import is_commodity_symbol
    is_gold_scalp = (symbol in ALLOWED_15M_COINS or is_commodity_symbol(symbol)) and is_15m

    if is_3m and not is_btc_3m_scalp:
        logger.info(f"BLOCKED 3M signal for {symbol} — 3M strictly BTC only.")
        return False

    if is_5m:
        logger.info(f"BLOCKED 5M signal for {symbol} — 5M scalps disabled across all assets.")
        return False

    if is_15m and (symbol not in ALLOWED_15M_COINS and not is_commodity_symbol(symbol)) and (not is_squeeze_type) and (not is_runaway_chase):
        logger.info(f"BLOCKED 15M signal for {symbol} — not in ALLOWED_15M_COINS.")
        return False

    # USER DIRECTIVE & DUAL CHANNEL DISTRIBUTION:
    # 1. Retest alerts: Strictly minimum 3-Star (3/4 ⭐⭐⭐) and 4-Star (4/4 ⭐⭐⭐⭐) for HTF,
    #    plus Option B: 2-Star 1H BUY when BOTH 1H + 4H are Bullish.
    #    For Gold Scalps (5M & 15M): Allowed directly without requiring 3/4 stars!
    # 2. Fresh crossovers:
    #    - If timeframe is 5M/15M Gold Scalp or BTC 3M+15M setup: Allowed directly.
    #    - If BTC 1H Continuation Profit Trail (active open same-dir trade): Allowed directly.
    #    - For all other timeframes (30M, 1H, 4H, 1D, 1W): Strictly minimum 3-Star (or Option B 2★ 1H+4H Bull Long).
    from market_cache import is_2star_1h_4h_bull_long
    is_valid_2star_long = is_2star_1h_4h_bull_long(signal, tf_states, tf_label, symbol=symbol)

    if is_retest:
        if not is_gold_scalp and not is_btc_cont_trail and aligned_count < 3 and not is_valid_2star_long:
            logger.info(f"BLOCKED {signal} retest for {symbol} ({tf_label}) — only {aligned_count}/4 stars (minimum 3 required, ignoring 2 stars).")
            return False
    else:
        if is_btc_3m_scalp or is_btc_cont_trail:
            pass
        elif is_15m or is_5m:
            if (symbol not in ALLOWED_15M_COINS and not is_commodity_symbol(symbol)) and (not is_squeeze_type) and (not is_runaway_chase):
                logger.info(f"BLOCKED {tf_label} crossover for {symbol} — not in ALLOWED_15M_COINS.")
                return False
        else:
            if not is_trap_type and not is_squeeze_type and aligned_count < 3 and not is_valid_2star_long:
                logger.info(f"BLOCKED {signal} crossover for {symbol} ({tf_label}) — {aligned_count}/4 stars (minimum 3 required for HTF).")
                return False

    # STRICT RSI MOMENTUM GATE (Bypassed for 3★/4★ or Option B 2★ Bull Long setups with AI Score > 77):
    pre_ai = kwargs.get("analysis")
    ai_check = pre_ai if (isinstance(pre_ai, dict) and "score" in pre_ai) else None
    extracted_metrics = _extract_signal_candle_metrics(tf_data, tf_label)
    m_vol = kwargs.get("volume") if kwargs.get("volume") is not None else extracted_metrics["volume"]
    m_vsma = kwargs.get("volume_sma") if kwargs.get("volume_sma") is not None else extracted_metrics["volume_sma"]
    m_ml = kwargs.get("macd_line") if kwargs.get("macd_line") is not None else extracted_metrics["macd_line"]
    m_ms = kwargs.get("macd_signal_val") if kwargs.get("macd_signal_val") is not None else extracted_metrics["macd_signal_val"]
    m_body = kwargs.get("body_ratio") if kwargs.get("body_ratio") is not None else extracted_metrics["body_ratio"]

    if rsi is not None:
        try:
            f_rsi = float(rsi)
            rsi_blocked_reason = None
            if is_trap_type:
                if is_t5_bottom:
                    d_rsi_q = kwargs.get("daily_rsi")
                    if f_rsi > 62.0:
                        rsi_blocked_reason = f"T5 Bottom Long rejected — 1H RSI {f_rsi:.1f} overbought (> 62.0)."
                    elif d_rsi_q is not None and float(d_rsi_q) > 35.0:
                        rsi_blocked_reason = f"T5 Bottom Long rejected — Daily RSI {float(d_rsi_q):.1f} > 35.0."
                elif signal == "BUY" and f_rsi > 45.0:
                    rsi_blocked_reason = f"RSI {f_rsi:.1f} not oversold enough (> 45.0)."
                elif signal == "SELL" and f_rsi < 55.0:
                    rsi_blocked_reason = f"RSI {f_rsi:.1f} not overbought enough (< 55.0)."
            elif is_runaway_chase:
                from market_cache import validate_runaway_chase
                if ai_check is None:
                    try:
                        ai_check = _compute_signal_ai_analysis(
                            symbol=symbol,
                            signal=signal,
                            rsi=f_rsi,
                            adx=adx,
                            tf_data=tf_data,
                            tf_label=tf_label,
                            aligned_count=aligned_count,
                            cross_type=cross_type,
                            volume=m_vol,
                            volume_sma=m_vsma,
                            macd_line=m_ml,
                            macd_signal_val=m_ms,
                            body_ratio=m_body,
                        )
                    except Exception:
                        ai_check = None
                ai_tot = int(ai_check.get("score", 0)) if isinstance(ai_check, dict) else 0
                ai_non_rsi = int(
                    kwargs.get("non_rsi_score")
                    if kwargs.get("non_rsi_score") is not None
                    else (ai_tot - int((ai_check.get("components") or {}).get("rsi", 0)) if isinstance(ai_check, dict) else 0)
                )
                rc_vol_ratio = (m_vol / m_vsma) if (m_vol is not None and m_vsma and m_vsma > 0) else kwargs.get("vol_ratio")
                rc_has_taker = kwargs.get("has_taker_data")
                rc_delta_pct = kwargs.get("delta_pct")
                rc_cvd_aligned = kwargs.get("cvd_aligned")
                rc_abs_flag = bool(kwargs.get("absorption_flag", False))
                if rc_has_taker is None and isinstance(tf_data, dict):
                    df_15_q = tf_data.get("15M") if tf_data.get("15M") is not None else tf_data.get("15m")
                    if df_15_q is not None and len(df_15_q) >= 6:
                        try:
                            from fetcher import calculate_cvd_metrics
                            cvd_q = calculate_cvd_metrics(df_15_q, signal=signal, closed_only=True)
                            rc_has_taker = bool(cvd_q.get("has_taker_data", False))
                            rc_delta_pct = cvd_q.get("delta_pct")
                            rc_cvd_aligned = bool(cvd_q.get("is_aligned", True))
                            rc_abs_flag = bool(cvd_q.get("absorption_flag", False))
                        except Exception:
                            rc_has_taker = False
                rc_ok, rc_reason = validate_runaway_chase(
                    signal,
                    f_rsi,
                    body_ratio=m_body,
                    upper_wick=kwargs.get("upper_wick_ratio"),
                    lower_wick=kwargs.get("lower_wick_ratio"),
                    vol_ratio=rc_vol_ratio,
                    adx_1h=float(kwargs["adx_1h"]) if kwargs.get("adx_1h") is not None else (float(adx) if adx is not None else None),
                    analysis_score=ai_tot,
                    non_rsi_score=ai_non_rsi,
                    delta_pct=rc_delta_pct,
                    has_taker_data=bool(rc_has_taker),
                    cvd_aligned=rc_cvd_aligned,
                    absorption_flag=rc_abs_flag,
                    adx_15m=float(kwargs["adx_15m"]) if kwargs.get("adx_15m") is not None else None,
                    is_clean_cascade=bool(kwargs.get("is_clean_cascade", False)),
                )
                if not rc_ok:
                    logger.info(f"🚫 BLOCKED {symbol} {signal} ({tf_label}) — {rc_reason}")
                    return False
                if kwargs.get("ob_wall_blocking"):
                    logger.info(f"🚫 BLOCKED {symbol} {signal} ({tf_label}) — Opposing orderbook wall.")
                    return False
            elif is_btc_3m_scalp or is_btc_cont_trail:
                pass  # BTC 3m+15m uses its dedicated [42-62 / 38-58] RSI gate; 1H continuation trails existing profit
            elif is_squeeze_type or kwargs.get("is_dedicated_squeeze", False):
                from market_cache import get_healthy_rsi_bounds
                sq_min, sq_max = get_healthy_rsi_bounds(signal, tf_label, setup_kind="squeeze")
                if not (sq_min <= f_rsi <= sq_max):
                    rsi_blocked_reason = f"RSI {f_rsi:.1f} outside unified squeeze bounds [{sq_min:g}, {sq_max:g}]."
            else:
                from market_cache import get_healthy_rsi_bounds
                r_min, r_max = get_healthy_rsi_bounds(signal, tf_label)
                if not (r_min <= f_rsi <= r_max):
                    rsi_blocked_reason = f"RSI {f_rsi:.1f} outside healthy momentum bounds [{r_min:g}, {r_max:g}]."

            if rsi_blocked_reason:
                bypass_rsi_ai = False
                if aligned_count >= 3 or is_valid_2star_long:
                    try:
                        if ai_check is None:
                            ai_check = _compute_signal_ai_analysis(
                                symbol=symbol,
                                signal=signal,
                                rsi=f_rsi,
                                adx=adx,
                                tf_data=tf_data,
                                tf_label=tf_label,
                                aligned_count=aligned_count,
                                cross_type=cross_type,
                                volume=m_vol,
                                volume_sma=m_vsma,
                                macd_line=m_ml,
                                macd_signal_val=m_ms,
                                body_ratio=m_body,
                            )
                        if ai_check.get("score", 0) > 77:
                            bypass_rsi_ai = True
                            logger.info(
                                f"🚀 QUEUE AI OVERRIDE for {symbol} [{signal} {tf_label}]: "
                                f"Score {ai_check.get('score')}/100 > 77 with {aligned_count}★. "
                                f"Bypassing RSI gate ({rsi_blocked_reason})."
                            )
                    except Exception:
                        pass
                if not bypass_rsi_ai:
                    logger.info(f"🚫 BLOCKED {symbol} {signal} ({tf_label}) — {rsi_blocked_reason}")
                    return False
        except (ValueError, TypeError):
            pass

    # STRICT 2-STAR SIGNAL PARITY GATE (prevents weak 2-star Telegram alerts that execution rejects)
    is_strict_2star_alert = is_valid_2star_long and aligned_count < 3 and (not is_trap_type) and (not is_squeeze_type) and (not is_runaway_chase) and (not is_gold_scalp)
    if is_strict_2star_alert:
        if adx is not None:
            try:
                f_adx_2s = float(adx)
                if f_adx_2s == f_adx_2s and f_adx_2s < 24.0:
                    logger.info(f"🚫 BLOCKED 2-Star {symbol} {signal} ({tf_label}) — ADX {f_adx_2s:.1f} < 24.0 required.")
                    return False
            except (TypeError, ValueError):
                pass
        has_rich_2s_data = (tf_data is not None) or (m_vol is not None and m_vsma is not None) or (m_ml is not None and m_ms is not None) or (ai_check is not None)
        if has_rich_2s_data:
            from market_cache import validate_2star_quality, is_commodity_symbol
            if ai_check is None:
                try:
                    ai_check = _compute_signal_ai_analysis(
                        symbol=symbol,
                        signal=signal,
                        rsi=rsi,
                        adx=adx,
                        tf_data=tf_data,
                        tf_label=tf_label,
                        aligned_count=aligned_count,
                        cross_type=cross_type,
                        volume=m_vol,
                        volume_sma=m_vsma,
                        macd_line=m_ml,
                        macd_signal_val=m_ms,
                        body_ratio=m_body,
                    )
                except Exception:
                    ai_check = None
            if isinstance(ai_check, dict):
                cand_2s_q = {
                    "adx": adx,
                    "volume": m_vol,
                    "volume_sma": m_vsma,
                    "macd_line": m_ml,
                    "macd_signal_val": m_ms,
                }
                ok_2s_q, reason_2s_q = validate_2star_quality(
                    cand_2s_q, int(ai_check.get("score", 0)), is_commodity=is_commodity_symbol(symbol)
                )
                if not ok_2s_q:
                    logger.info(f"🚫 BLOCKED 2-Star {symbol} {signal} ({tf_label}) — {reason_2s_q}")
                    return False

    if (not is_trap_type) and (not is_squeeze_type) and (not is_runaway_chase) and (not is_btc_3m_scalp) and (not is_btc_cont_trail):
        from market_cache import validate_standard_conviction, is_commodity_symbol, is_stock_symbol
        if not is_commodity_symbol(symbol) and not is_stock_symbol(symbol):
            ok_conv, reason_conv = validate_standard_conviction(
                {
                    "signal": signal,
                    "volume": m_vol,
                    "volume_sma": m_vsma,
                    "macd_line": m_ml,
                    "macd_signal_val": m_ms,
                },
                quality_score=int(ai_check.get("score", 0)) if isinstance(ai_check, dict) else 0,
                is_retest=("Retest" in cross_type),
            )
            if not ok_conv:
                logger.info(f"🚫 BLOCKED {symbol} {signal} ({tf_label}) — {reason_conv}")
                return False
    
 
            
    # Fetch live Futures Microstructure (Funding Rate, OI trend, CVD Delta & Session timing)
    from config import get_tf_df
    from fetcher import fetch_futures_microstructure_async, get_market_session_info
    micro = None
    try:
        df_signal = get_tf_df(tf_data, tf_label, fallback_tfs=("1H",))
        micro = await fetch_futures_microstructure_async(None, symbol, signal, df=df_signal, closed_only=True)
    except Exception as e_micro:
        logger.warning(f"Error fetching microstructure for {symbol}: {e_micro}")
        micro = {"session_info": get_market_session_info()}

    session_info = micro.get("session_info") if micro else get_market_session_info()
    
    # Strictly decouple Squeeze & Runaway Chase from Retest & Crossovers!
    is_retest_sig = "Retest" in cross_type
    is_cross_sig = ("Cross" in cross_type or "Crossover" in cross_type) and not is_retest_sig
    is_dedicated_sq = (
        (not is_runaway_chase)
        and ("Squeeze" in cross_type or "Breakout" in cross_type or "Breakdown" in cross_type or kwargs.get("is_dedicated_squeeze", False))
        and not is_retest_sig
        and not is_cross_sig
    )

    alert_data = {
        "symbol": symbol, "tf_label": tf_label, "signal": signal, "entry": entry,
        "sl": sl, "tp": tp, "tf_states": tf_states, "cross_type": cross_type,
        "candle_time": candle_time, "macro_struct": macro_struct, "rr": rr,
        "tp1": tp1, "tp2": tp2 if tp2 is not None else (tp1 if tp1 is not None else tp), "tp3": tp3 if tp3 is not None else (tp2 if tp2 is not None else (tp1 if tp1 is not None else tp)),
        "rr1": rr1, "rr2": rr2 if rr2 is not None else (rr if rr is not None else rr1), "rr3": rr3 if rr3 is not None else (rr2 if rr2 is not None else (rr if rr is not None else rr1)),
        "full_trail_mode": bool(kwargs.get("full_trail_mode", False)),
        "trail_trigger_r": kwargs.get("trail_trigger_r"),
        "trail_lock_r": kwargs.get("trail_lock_r"),
        "trail_gap_r": kwargs.get("trail_gap_r"),
        "is_special_list": is_special_list, "tf_data": tf_data, "aligned_count": aligned_count,
        "rsi": rsi, "adx": adx,
        "volume": m_vol, "volume_sma": m_vsma,
        "macd_line": m_ml, "macd_signal_val": m_ms, "body_ratio": m_body,
        "microstructure": micro, "session_info": session_info, 
        "is_squeeze": is_dedicated_sq,
        "is_dedicated_squeeze": is_dedicated_sq,
        "is_runaway_chase": is_runaway_chase,
        "is_eth_tight_squeeze": is_eth_tight_sq,
        "is_btc_3m_scalp": is_btc_3m_scalp,
        "is_btc_continuation_trail": is_btc_cont_trail,
        "is_t5_bottom_long": is_t5_bottom,
        "daily_rsi": kwargs.get("daily_rsi"),
        "sweep_tag": kwargs.get("sweep_tag"),
        "is_1h_4h_bull_long": is_valid_2star_long,
        "analysis": ai_check if isinstance(ai_check, dict) else None,
    }
    
    if is_retest_sig:
        BATCH_RETESTS.append(alert_data)
        # ARCHITECTURE ROUTING: Retest signals go STRICTLY to EMA Scanner Channel (-1004332146822)!
        # EMA Signal Bot (Personal DM / 771305593) is strictly reserved for TRADING EXECUTION ONLY!
        try:
            header = "🔄 <b>LIVE EMA RETEST</b>\n"
            retest_msg = header + _build_single_coin_block(alert_data)
            EMA_SCANNER_CHANNEL = "-1004332146822"
            asyncio.create_task(send_text_to_chat(EMA_SCANNER_CHANNEL, retest_msg))
            alert_data["instant_sent"] = True
            logger.info(f"⚡ INSTANT RETEST ALERT DISPATCHED: {symbol} {tf_label} {signal} -> {EMA_SCANNER_CHANNEL}")
        except Exception as e_ret:
            logger.error(f"Error dispatching instant retest alert: {e_ret}")
    elif is_dedicated_sq or is_runaway_chase:
        BATCH_BREAKOUTS.append(alert_data)
    else:
        BATCH_CROSSOVERS.append(alert_data)
    _record_telegram_alert_sent(symbol, tf_label, signal, cross_type)
    return True

def _parse_ist_candle_dt(candle_time_str: str, tz) -> datetime | None:
    if not candle_time_str:
        return None
    c_str = str(candle_time_str).strip()
    if "IST" in c_str and len(c_str.split(" ")) == 3 and "-" in c_str:
        for fmt in ("%Y-%m-%d %H:%M IST", "%d-%b %H:%M IST"):
            try:
                dt = datetime.strptime(c_str, fmt)
                if fmt.startswith("%d-%b"):
                    dt = dt.replace(year=datetime.now(timezone.utc).astimezone(tz).year)
                return dt.replace(tzinfo=tz)
            except Exception:
                continue
        return None
    try:
        clean = c_str.replace("Z", "+00:00").replace(" IST", "").strip()
        if "-" not in clean and len(clean.split(":")) >= 2:
            today = datetime.now(timezone.utc).date()
            clean = f"{today}T{clean}" if "+" in clean else f"{today}T{clean}+00:00"
        elif " " in clean:
            clean = clean.replace(" ", "T")
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(tz)
    except Exception:
        return None


def calculate_candle_close_time(candle_time_str: str, tf_label: str) -> str:
    """Calculates the exact close time of the candle in IST."""
    tz = zoneinfo.ZoneInfo(TIMEZONE)
    base_dt = _parse_ist_candle_dt(candle_time_str, tz)
    if not base_dt:
        base_dt = datetime.now(timezone.utc).astimezone(tz)

    tf_clean = str(tf_label).upper()
    delta = timedelta(minutes=15)
    if "3M" in tf_clean:
        delta = timedelta(minutes=3)
    elif "5M" in tf_clean:
        delta = timedelta(minutes=5)
    elif "15M" in tf_clean:
        delta = timedelta(minutes=15)
    elif "30M" in tf_clean:
        delta = timedelta(minutes=30)
    elif "1H" in tf_clean:
        delta = timedelta(hours=1)
    elif "4H" in tf_clean:
        delta = timedelta(hours=4)
    elif "1D" in tf_clean:
        delta = timedelta(days=1)
    elif "1W" in tf_clean:
        delta = timedelta(weeks=1)

    close_dt = base_dt + delta

    # SANITY GUARDRAIL: A completed candle CANNOT close in the future!
    # If close_dt is ahead of current time, base_dt was already the close time or miscalculated.
    now_ist = datetime.now(timezone.utc).astimezone(tz)
    if close_dt > (now_ist + timedelta(minutes=2)):
        # Auto-heal: If close_dt is in the future, fallback to base_dt or current candle close boundary
        if base_dt <= now_ist:
            close_dt = base_dt
        else:
            close_dt = now_ist

    return close_dt.strftime("%d-%b %H:%M IST")

def _build_single_coin_block(data, index=None):
    symbol = data["symbol"]
    display_symbol = format_display_symbol(symbol)
    signal = data["signal"]
    tf_label = data["tf_label"]
    cross_type = data["cross_type"]
    entry = data["entry"]
    sl = data["sl"]
    tp1 = data.get("tp1")
    tp2 = data.get("tp2") or data.get("tp3")
    rr1 = data.get("rr1")
    rr2 = data.get("rr2") or data.get("rr3")
    tf_states = data["tf_states"]
    
    target_trend = "bullish" if signal == "BUY" else "bearish"
    aligned_count = sum(1 for t in ["1H", "4H", "1D", "1W"] if tf_states.get(t, "neutral").lower() == target_trend)
    
    rsi = data.get("rsi")
    has_rsi_boost = False
    if rsi is not None:
        try:
            f_rsi = float(rsi)
            if signal == "BUY" and 45.0 <= f_rsi <= 72.0:
                has_rsi_boost = True
            elif signal == "SELL" and 28.0 <= f_rsi <= 55.0:
                has_rsi_boost = True
        except (ValueError, TypeError):
            pass

    rsi_star = " ✨" if has_rsi_boost else ""
    star_rating = f"{'⭐' * aligned_count}{rsi_star}"
    
    c_1h = tf_states.get("1H", "neutral").capitalize()
    c_4h = tf_states.get("4H", "neutral").capitalize()
    c_1d = tf_states.get("1D", "neutral").capitalize()
    c_1w = tf_states.get("1W", "neutral").capitalize()
    i_1h = "🟢" if c_1h == "Bullish" else ("🔴" if c_1h == "Bearish" else "⚪")
    i_4h = "🟢" if c_4h == "Bullish" else ("🔴" if c_4h == "Bearish" else "⚪")
    i_1d = "🟢" if c_1d == "Bullish" else ("🔴" if c_1d == "Bearish" else "⚪")
    i_1w = "🟢" if c_1w == "Bullish" else ("🔴" if c_1w == "Bearish" else "⚪")
    
    direction_icon = "🟢" if signal == "BUY" else "🔴"
    direction_tag = "BUY (LONG)" if signal == "BUY" else "SELL (SHORT)"
    special_tag = "💎 " if data.get("is_special_list") else ""
    
    num_prefix = f"{index}. " if index else ""

    # Strict SL Direction Guarantee in Telegram Message Display
    if signal == "BUY" and sl >= entry:
        sl = entry * 0.995
    elif signal == "SELL" and sl <= entry:
        sl = entry * 1.005
    
    is_retest = "Retest" in cross_type
    is_3m = str(tf_label).upper() in ["3M", "3MIN"]
    is_15m = str(tf_label).upper() in ["15M", "15MIN"]
    close_time_str = calculate_candle_close_time(data.get("candle_time"), tf_label)
    retest_time_str = _format_time(data.get("candle_time"))

    # Squeeze Badge header & Market Dynamic explanation (Strict separation: Dedicated Squeeze / Runaway takes priority)
    is_dedicated_sq = bool(data.get("is_dedicated_squeeze", False))
    is_runaway_sq = bool(data.get("is_runaway_chase", False) or ("Runaway" in cross_type))
    is_eth_tight_sq = bool(data.get("is_eth_tight_squeeze", False) or ("Tight 12H Squeeze" in cross_type))
    is_btc_3m_sq = bool(data.get("is_btc_3m_scalp", False))
    is_t5_bottom_sq = bool(data.get("is_t5_bottom_long", False) or ("Bottom Reclaim" in cross_type) or ("T5 " in cross_type))
    if is_dedicated_sq or is_runaway_sq or is_eth_tight_sq or is_t5_bottom_sq:
        is_squeeze = True
        is_retest = False
        is_cross = False
    else:
        is_retest = "Retest" in cross_type
        is_cross = ("Cross" in cross_type or "Crossover" in cross_type) and not is_retest
        is_squeeze = ("Squeeze" in cross_type or "Breakout" in cross_type or "Breakdown" in cross_type) and not is_retest and not is_cross
    if is_btc_3m_sq:
        from indicators import (
            FULL_TRAIL_BREAKOUT_TARGET_R,
            FULL_TRAIL_CHOP_GAP_R,
            FULL_TRAIL_DEFAULT_LOCK_R,
            FULL_TRAIL_DEFAULT_TRIGGER_R,
            FULL_TRAIL_BTC3M_TREND_GAP_R,
        )
        _b3_cap = float(rr2 or data.get("rr") or FULL_TRAIL_BREAKOUT_TARGET_R)
        _b3_trig = float(data.get("trail_trigger_r") or FULL_TRAIL_DEFAULT_TRIGGER_R)
        _b3_lock = float(data.get("trail_lock_r") or FULL_TRAIL_DEFAULT_LOCK_R)
        sq_icon = "⚡"
        if signal == "BUY":
            squeeze_title = "BTC 15M TREND + 3M BULL CROSS"
            action_desc = "🟢 BUY (LONG) — 15m Bullish + 3m EMA9/26 + Vol/MACD/RSI"
            market_dynamic = (
                f"⚡ <b>BTC 3M Runner:</b> 15m Bullish aligned with 3m EMA Cross (>1.2x Vol). "
                f"SL @ 15m 26 EMA - 0.35×ATR; locks +{_b3_lock:g}R (Min 1:1) @ +{_b3_trig:g}R & "
                f"trails w/ {FULL_TRAIL_CHOP_GAP_R:g}R-{FULL_TRAIL_BTC3M_TREND_GAP_R:g}R breathing space up to {_b3_cap:g}R."
            )
        else:
            squeeze_title = "BTC 15M TREND + 3M BEAR CROSS"
            action_desc = "🔴 SELL (SHORT) — 15m Bearish + 3m EMA9/26 + Vol/MACD/RSI"
            market_dynamic = (
                f"🩸 <b>BTC 3M Runner:</b> 15m Bearish aligned with 3m EMA Cross (>1.2x Vol). "
                f"SL @ 15m 26 EMA + 0.35×ATR; locks +{_b3_lock:g}R (Min 1:1) @ +{_b3_trig:g}R & "
                f"trails w/ {FULL_TRAIL_CHOP_GAP_R:g}R-{FULL_TRAIL_BTC3M_TREND_GAP_R:g}R breathing space up to {_b3_cap:g}R."
            )
        block = f"{sq_icon} <b>{num_prefix}{special_tag}{display_symbol} | {squeeze_title}</b>\n"
        block += f"🎯 <b>Action:</b> <b>{action_desc}</b>\n"
    elif is_squeeze:
        if is_eth_tight_sq:
            sq_icon = "⚡"
            if signal == "BUY":
                squeeze_title = "🚀 ETH 15M TIGHT SQUEEZE BREAKOUT"
                action_desc = "🟢 BUY (LONG) — ETH 12H Tight Coil + 4H Trend"
                market_dynamic = "⚡ <b>12H Tight Box Expansion:</b> ETH 15M broke 0.5%–2.5% coil on >=1.8x Vol + CVD aligned with 4H trend (Pullback Limit @ 2.2R)."
            else:
                squeeze_title = "🩸 ETH 15M TIGHT SQUEEZE BREAKDOWN"
                action_desc = "🔴 SELL (SHORT) — ETH 12H Tight Coil + 4H Trend"
                market_dynamic = "⚡ <b>12H Tight Box Breakdown:</b> ETH 15M broke below 0.5%–2.5% coil on >=1.8x Vol + CVD aligned with 4H trend (Pullback Limit @ 2.2R)."
        elif is_runaway_sq:
            sq_icon = "⚡"
            if signal == "BUY":
                squeeze_title = "🚀 15M RUNAWAY BULLISH BREAKOUT"
                action_desc = "🟢 BUY (LONG) — 8H Box Trend Expansion"
                market_dynamic = "⚡ <b>Runaway Surge:</b> 15M broke 8H High on >=1.8x Vol aligned with 1H+4H+BTC (ADX>=22 & Wide 1H ATR SL)."
            else:
                squeeze_title = "🩸 15M RUNAWAY BEARISH BREAKDOWN"
                action_desc = "🔴 SELL (SHORT) — 8H Box Trend Cascade"
                market_dynamic = "⚡ <b>Runaway Dump:</b> 15M broke 8H Low on >=1.8x Vol aligned with 1H+4H+BTC (ADX>=22 & Wide 1H ATR SL)."
        elif is_t5_bottom_sq or "Bottom Reclaim" in cross_type or "T5 " in cross_type:
            sq_icon = "🎯"
            squeeze_title = "1D<30 BOTTOM RECLAIM LONG (T5)"
            action_desc = "🟢 BUY (LONG) — Macro Liquidity Sweep + EMA9 Reclaim"
            d_rsi_tag = f"1D RSI: {data.get('daily_rsi'):.1f}" if data.get("daily_rsi") is not None else "1D RSI < 30"
            sw_tag = data.get("sweep_tag") or "PDL/7D"
            market_dynamic = f"🎯 <b>T5 Verified Bottom:</b> {d_rsi_tag} | Swept {sw_tag} + Bullish RSI Div + 1H Close > EMA9 with real Buying Volume & Delta ✅"
        elif "Bear Trap" in cross_type:
            sq_icon = "🚀"
            squeeze_title = "🚀 1H BEAR TRAP REVERSAL"
            action_desc = "🟢 BUY (LONG) — Support Reclaim SFP"
            market_dynamic = "🪤 <b>Bear Trap Reclaim:</b> Price swept liquidity below range support, trapped breakout shorters, and reclaimed support with strong buying absorption!"
        elif "Bull Trap" in cross_type:
            sq_icon = "🩸"
            squeeze_title = "🩸 1H BULL TRAP REVERSAL"
            action_desc = "🔴 SELL (SHORT) — Resistance Flush SFP"
            market_dynamic = "🪤 <b>Bull Trap Rejection:</b> Price swept liquidity above range resistance, trapped breakout longs, and rejected back inside range with strong selling absorption!"
        elif signal == "BUY":
            sq_icon = "🟢"
            squeeze_title = "🚀 SHORT-SQUEEZE BREAKOUT"
            action_desc = "🟢 BUY (LONG)"
            market_dynamic = "💥 <b>Short Squeeze:</b> Trapped shorts covering/liquidating — CVD aggressive buying driving price upward"
        else:
            sq_icon = "🔴"
            squeeze_title = "🩸 LONG-SQUEEZE BREAKDOWN"
            action_desc = "🔴 SELL (SHORT)"
            market_dynamic = "💥 <b>Long Squeeze:</b> Trapped longs liquidating — CVD aggressive selling cascading price downward"

        block = f"{sq_icon} <b>{num_prefix}{special_tag}{display_symbol} | {squeeze_title}</b>\n"
        block += f"🎯 <b>Action:</b> <b>{action_desc}</b>\n"
    else:
        block = f"{direction_icon} <b>{num_prefix}{special_tag}{display_symbol} | {direction_tag}</b>\n"
        if is_retest:
            if signal == "BUY":
                market_dynamic = "🟢 <b>EMA Support Bounce:</b> Price tested EMA dynamic support & bounced with buyer defense"
            else:
                market_dynamic = "🔴 <b>EMA Resistance Rejection:</b> Price tested EMA dynamic resistance & rejected with seller defense"
        else:
            if signal == "BUY":
                market_dynamic = "🟢 <b>Bullish EMA Cross:</b> Fast EMA crossed above Slow EMA — Trend expansion starting"
            else:
                market_dynamic = "🔴 <b>Bearish EMA Cross:</b> Fast EMA crossed below Slow EMA — Trend breakdown starting"

    block += f"<b>Setup:</b> {cross_type} ({tf_label} Chart)\n"
    block += f"🧲 <b>Market Dynamic:</b> {market_dynamic}\n"

    if is_retest:
        block += f"⏱ <b>Retest Touch Time:</b> {retest_time_str}\n"
    else:
        block += f"⏱ <b>Candle Closed:</b> {close_time_str}\n"
    if not ((is_15m or is_3m) and aligned_count < 3):
        block += f"<b>Confluence:</b> {aligned_count}/4 {star_rating} ({i_1h} 1H | {i_4h} 4H | {i_1d} 1D | {i_1w} 1W)\n"

    # Explicit RSI Momentum Display on all Fresh Crossovers & Live Retests
    if rsi is not None:
        try:
            f_rsi = float(rsi)
            if signal == "BUY":
                rsi_status = "Bullish Momentum 🟢" if f_rsi >= 50.0 else "Healthy Dip 🟢"
            else:
                rsi_status = "Bearish Momentum 🔴" if f_rsi <= 50.0 else "Healthy Pullback 🔴"
            block += f"📊 <b>RSI:</b> <code>{f_rsi:.1f}</code> ({rsi_status})\n"
        except (ValueError, TypeError):
            pass

    micro = data.get("microstructure") or {}
    cvd_metrics = micro.get("cvd_metrics") or {}
    cvd_disp = cvd_metrics.get("cvd_display", "")
    funding_pct = micro.get("funding_pct")
    if is_squeeze and (cvd_disp or funding_pct is not None):
        block += f"⚡ <b>Taker Flow:</b> {cvd_disp}"
        if funding_pct is not None:
            block += f" | <b>Funding:</b> <code>{funding_pct:+.4f}%</code>"
        block += "\n"

    block += f"🎯 <b>ENTRY:</b> {format_price(entry, symbol)}\n"
    block += f"🔴 <b>STOP-LOSS:</b> {format_price(sl, symbol)}\n"
    
    from indicators import (
        FULL_TRAIL_CHOP_GAP_R,
        FULL_TRAIL_DEFAULT_LOCK_R,
        FULL_TRAIL_DEFAULT_TARGET_R,
        FULL_TRAIL_DEFAULT_TRIGGER_R,
        FULL_TRAIL_TREND_GAP_R,
    )
    target_tp = tp1 or data.get("tp")
    f_trig = float(data.get("trail_trigger_r") or (rr1 if rr1 is not None else FULL_TRAIL_DEFAULT_TRIGGER_R))
    f_lock = float(data.get("trail_lock_r") or FULL_TRAIL_DEFAULT_LOCK_R)
    f_rr2 = float(rr2) if rr2 is not None else (float(data.get("rr")) if data.get("rr") is not None else (float(rr1) if rr1 is not None else FULL_TRAIL_DEFAULT_TARGET_R))
    calc_tp_rr = None
    try:
        if target_tp is not None and entry is not None and sl is not None and abs(float(entry) - float(sl)) > 1e-12:
            calc_tp_rr = round(abs(float(target_tp) - float(entry)) / abs(float(entry) - float(sl)), 2)
    except (TypeError, ValueError):
        calc_tp_rr = None
    tp_rr_disp = calc_tp_rr if (calc_tp_rr is not None and calc_tp_rr > 0 and abs(calc_tp_rr - f_rr2) >= 0.15) else (f_rr2 if f_rr2 > 0 else (calc_tp_rr or FULL_TRAIL_DEFAULT_TARGET_R))
    is_trail_alert = bool(is_btc_3m_sq or data.get("full_trail_mode") or tp_rr_disp >= 1.35)
    block += f"🎯 <b>TARGET ({tp_rr_disp:.1f}R — 100% Full Exit):</b> {format_price(target_tp, symbol)} (1:{tp_rr_disp:.1f} R:R)\n"
    if is_trail_alert:
        block += (
            f"🛡️ <b>1:1+ TRAIL:</b> Locks +{f_lock:g}R (Min 1:1) @ +{f_trig:g}R | "
            f"-{FULL_TRAIL_CHOP_GAP_R:g}R/{FULL_TRAIL_TREND_GAP_R:g}R Breathing Space\n"
        )
    try:
        from config import is_btc_or_eth_symbol, is_weekend_trading_blocked
        if is_btc_or_eth_symbol(symbol) and is_weekend_trading_blocked(symbol):
            block += "📊 <b>Mode:</b> <i>Weekend Quiet Mode (BTC/ETH live Mon–Fri or Wild Moves)</i>\n"
    except Exception:
        pass
        
    # -- AI SIGNAL ANALYSIS BLOCK --
    try:
        analysis = data.get("analysis")
        if not (isinstance(analysis, dict) and "score" in analysis):
            analysis = _compute_signal_ai_analysis(
                symbol=symbol,
                signal=signal,
                rsi=data.get("rsi"),
                adx=data.get("adx"),
                tf_data=data.get("tf_data"),
                tf_label=tf_label,
                aligned_count=aligned_count,
                cross_type=cross_type,
                volume=data.get("volume"),
                volume_sma=data.get("volume_sma"),
                macd_line=data.get("macd_line"),
                macd_signal_val=data.get("macd_signal_val"),
                body_ratio=data.get("body_ratio"),
            )
        # Background only -- do NOT append to Telegram message
        logger.info(
            "[AI-ANALYSER] %s %s %s | Score=%s/100 | %s | "
            "RSI=%s ADX=%s Vol=%s HTF=%s MACD=%s Body=%s Session=%s",
            symbol, tf_label, signal,
            analysis["score"], analysis["verdict"],
            analysis["components"].get("rsi", 0),
            analysis["components"].get("adx", 0),
            analysis["components"].get("volume", 0),
            analysis["components"].get("htf", 0),
            analysis["components"].get("macd", 0),
            analysis["components"].get("body", 0),
            analysis["components"].get("session", 0),
        )
    except Exception as _ae:
        pass
    # -- END AI SIGNAL ANALYSIS BLOCK (background logging only) --
    return block

def _format_time(candle_time):
    tz = zoneinfo.ZoneInfo(TIMEZONE)
    dt = _parse_ist_candle_dt(candle_time, tz)
    if dt is not None:
        return dt.strftime("%d-%b %H:%M IST")
    if candle_time:
        c_str = str(candle_time).strip()
        return c_str if c_str.endswith("IST") else f"{c_str[:16]} IST"
    return datetime.now(timezone.utc).astimezone(tz).strftime("%d-%b %H:%M IST")

def _get_sort_key(data):
    # USER PRIORITY RANKING:
    # 1. Highest Stars FIRST (4★ before 3★, etc.)
    # 2. Highest Timeframe FIRST (1W > 1D > 4H > 1H > 30M > 15M > 5M > 3M)
    # 3. Direction (BUY then SELL)
    from config import canon_tf_label, is_buy_dir
    is_buy = is_buy_dir(data.get("signal", ""))
    target_trend = "bullish" if is_buy else "bearish"
    tf_states_map = data.get("tf_states") or {}
    aligned_count = sum(1 for t in ["1H", "4H", "1D", "1W"] if str(tf_states_map.get(t, "neutral")).lower() == target_trend)
    stars_rank = -aligned_count  # -4 comes before -3

    tf_weight = {
        "1W": 0, "1D": 1, "4H": 2, "1H": 3, "30M": 4, "15M": 5, "5M": 6, "3M": 7,
    }
    tf_rank = tf_weight.get(canon_tf_label(data.get("tf_label")), 99)
    direction_val = 0 if is_buy else 1

    return (stars_rank, tf_rank, direction_val)

async def _send_chunked_digest(items: list, header_title: str, emoji: str, chats: list):
    """Splits queued items into chunked messages (max 5 items each) to keep under Telegram's 4096 char limit."""
    if not items:
        return
    time_str = _format_time(items[0]["candle_time"])
    chunk_size = 5
    chunks = [items[i:i + chunk_size] for i in range(0, len(items), chunk_size)]
    total_chunks = len(chunks)

    # Deduplicate chat IDs
    unique_chats = list(dict.fromkeys([c for c in chats if c]))

    for idx, chunk in enumerate(chunks, 1):
        if len(items) == 1:
            msg = f"{emoji} <b>{header_title}</b>\n⏱ <b>Time:</b> {time_str}\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        elif total_chunks == 1:
            msg = f"{emoji} <b>{len(items)} {header_title}S</b>\n⏱ <b>Time:</b> {time_str}\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        else:
            msg = f"{emoji} <b>{len(items)} {header_title}S (Part {idx}/{total_chunks})</b>\n⏱ <b>Time:</b> {time_str}\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"

        start_i = (idx - 1) * chunk_size + 1
        for i, data in enumerate(chunk, start_i):
            try:
                msg += _build_single_coin_block(data, index=i if len(items) > 1 else None)
                msg += "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            except Exception as e_block:
                logger.error(f"Error building block for {data.get('symbol')}: {e_block}", exc_info=True)

        for chat_id in unique_chats:
            try:
                await send_text_to_chat(chat_id, msg)
            except Exception as e:
                logger.error(f"Failed to send digest chunk to {chat_id}: {e}")

async def flush_alerts():
    """
    Flushes queued alerts as stated in strategy:
    - EMA Cross Channel (-1004463573705): All coins, fresh crossovers only (strictly 3★ and 4★, 15M allowed coins only).
    - EMA Scanner Channel (-1004332146822): Curated Pool ONLY (54 assets) for both fresh crossovers and live retests.
    """
    global BATCH_CROSSOVERS, BATCH_RETESTS, BATCH_BREAKOUTS
    from pullback_tracker import CURATED_SCANNER_POOL

    EMA_CROSS_CHANNEL = "-1004463573705"
    EMA_SCANNER_CHANNEL = "-1004332146822"

    # Resolve conflicting opposing directions (LONG vs SHORT) across engines before dispatching batch alerts
    all_pending = list(BATCH_BREAKOUTS) + list(BATCH_CROSSOVERS) + list(BATCH_RETESTS)
    if len(all_pending) > 1:
        from market_cache import resolve_symbol_direction_conflicts, _canon_conflict_symbol
        winners = resolve_symbol_direction_conflicts(all_pending, log_conflicts=True)
        win_dir_by_sym = {
            _canon_conflict_symbol(w.get("symbol", "")): str(w.get("signal", "")).upper()
            for w in winners
        }
        def _matches_win_dir(it):
            wd = win_dir_by_sym.get(_canon_conflict_symbol(it.get("symbol", "")))
            return (not wd) or str(it.get("signal", "")).upper() == wd
        BATCH_CROSSOVERS[:] = [x for x in BATCH_CROSSOVERS if _matches_win_dir(x)]
        BATCH_RETESTS[:] = [x for x in BATCH_RETESTS if _matches_win_dir(x)]
        BATCH_BREAKOUTS[:] = [x for x in BATCH_BREAKOUTS if _matches_win_dir(x)]

    # 1. EMA Cross Channel (-1004463573705):
    # Sends fresh crossovers across ALL scanned coins:
    # - 15M: Allowed ONLY for coins in ALLOWED_15M_COINS (sent regardless of star count).
    # - HTF (30M, 1H, 4H, 1D, 1W): Strictly 3★ and 4★ only.
    from config import canon_tf_label, clean_contract_symbol, to_shark_symbol
    allowed_15m_canon = {to_shark_symbol(x) or clean_contract_symbol(x) for x in ALLOWED_15M_COINS}
    curated_pool_canon = {to_shark_symbol(x) or clean_contract_symbol(x) for x in CURATED_SCANNER_POOL}

    def _in_canon_pool(sym_val: str, raw_pool: set, canon_pool: set) -> bool:
        return (sym_val in raw_pool) or ((to_shark_symbol(sym_val) or clean_contract_symbol(sym_val)) in canon_pool)

    cross_channel_items = [
        item for item in BATCH_CROSSOVERS
        if (
            (canon_tf_label(item.get("tf_label", "")) == "15M" and (_in_canon_pool(item["symbol"], ALLOWED_15M_COINS, allowed_15m_canon) or item.get("is_squeeze", False) or "Squeeze" in item.get("cross_type", "")))
            or item.get("is_btc_3m_scalp", False)
            or item.get("is_btc_continuation_trail", False)
            or (canon_tf_label(item.get("tf_label", "")) not in ("5M", "15M") and (item.get("aligned_count", 0) >= 3 or item.get("is_1h_4h_bull_long", False)))
        )
    ]

    if cross_channel_items:
        cross_channel_items.sort(key=_get_sort_key)
        if len(cross_channel_items) == 1:
            try:
                header = "⚡ <b>FRESH EMA CROSSOVER</b>\n"
                msg = header + _build_single_coin_block(cross_channel_items[0])
                await send_text_to_chat(EMA_CROSS_CHANNEL, msg)
            except Exception as e:
                logger.error(f"Failed to send crossover alert to {EMA_CROSS_CHANNEL}: {e}")
        else:
            await _send_chunked_digest(cross_channel_items, "FRESH EMA CROSSOVER", "⚡", [EMA_CROSS_CHANNEL])

    # 2. EMA Scanner Channel (-1004332146822):
    # Curated pool ONLY (Core 10 + 25 Alts + Commodities + US Equities)
    # - 5M & 15M: Strictly Gold Scalps and Squeeze Breakouts only (no generic 15M alts/majors)
    # - 30M, 1H, 4H, 1D, 1W: All standard crossovers and retests
    scanner_crossovers = [
        item for item in BATCH_CROSSOVERS
        if _in_canon_pool(item["symbol"], CURATED_SCANNER_POOL, curated_pool_canon) and (
            canon_tf_label(item.get("tf_label", "")) not in ("5M", "15M")
            or item["symbol"] in ALLOWED_15M_COINS
            or item.get("is_squeeze", False)
            or "Squeeze" in item.get("cross_type", "")
        )
    ]
    scanner_retests = [item for item in BATCH_RETESTS if _in_canon_pool(item["symbol"], CURATED_SCANNER_POOL, curated_pool_canon)]

    if scanner_crossovers:
        scanner_crossovers.sort(key=_get_sort_key)
        if len(scanner_crossovers) == 1:
            try:
                header = "⚡ <b>FRESH EMA CROSSOVER</b>\n"
                msg = header + _build_single_coin_block(scanner_crossovers[0])
                await send_text_to_chat(EMA_SCANNER_CHANNEL, msg)
            except Exception as e:
                logger.error(f"Failed to send curated crossover alert to {EMA_SCANNER_CHANNEL}: {e}")
        else:
            await _send_chunked_digest(scanner_crossovers, "FRESH EMA CROSSOVER", "⚡", [EMA_SCANNER_CHANNEL])

    if scanner_retests:
        scanner_retests.sort(key=_get_sort_key)
        unsent_retests = [item for item in scanner_retests if not item.get("instant_sent")]
        if len(unsent_retests) == 1:
            try:
                header = "🔄 <b>LIVE EMA RETEST</b>\n"
                msg = header + _build_single_coin_block(unsent_retests[0])
                await send_text_to_chat(EMA_SCANNER_CHANNEL, msg)
            except Exception as e:
                logger.error(f"Failed to send curated retest alert to {EMA_SCANNER_CHANNEL}: {e}")
        elif len(unsent_retests) > 1:
            await _send_chunked_digest(unsent_retests, "LIVE EMA RETEST", "🔄", [EMA_SCANNER_CHANNEL])

    # 3. AlphaCryptoSignals Filter Bot Subscribers Dispatch:
    try:
        from filter_bot import dispatch_filtered_alert
        for item in BATCH_CROSSOVERS:
            try:
                header = "⚡ <b>FRESH EMA CROSSOVER</b>\n"
                msg = header + _build_single_coin_block(item)
                await dispatch_filtered_alert(item, msg)
            except Exception as e_ind:
                logger.error(f"Error dispatching crossover to filter subscriber: {e_ind}")
        for item in BATCH_RETESTS:
            try:
                header = "🔄 <b>LIVE EMA RETEST</b>\n"
                msg = header + _build_single_coin_block(item)
                await dispatch_filtered_alert(item, msg)
            except Exception as e_ind:
                logger.error(f"Error dispatching retest to filter subscriber: {e_ind}")
    except Exception as e_filter:
        logger.error(f"Error dispatching to filter bot subscribers: {e_filter}")

    # 4. Squeeze Breakouts & 15M Runaway Chasers (Dedicated Independent Alert Flow — Never mixed with Crossovers):
    if BATCH_BREAKOUTS:
        BATCH_BREAKOUTS.sort(key=_get_sort_key)
        for item in BATCH_BREAKOUTS:
            try:
                sig = item.get("signal", "BUY")
                ctype_b = str(item.get("cross_type", ""))
                is_rc_b = bool(item.get("is_runaway_chase") or ("Runaway" in ctype_b))
                is_eth_sq_b = bool(item.get("is_eth_tight_squeeze") or ("Tight 12H Squeeze" in ctype_b))
                if is_eth_sq_b:
                    header = "⚡ <b>ETH 15M TIGHT SQUEEZE BREAKOUT TRIGGERED</b>\n" if sig == "BUY" else "⚡ <b>ETH 15M TIGHT SQUEEZE BREAKDOWN TRIGGERED</b>\n"
                elif is_rc_b:
                    header = "⚡ <b>15M RUNAWAY CHASER TRIGGERED (BULLISH SURGE)</b>\n" if sig == "BUY" else "⚡ <b>15M RUNAWAY CHASER TRIGGERED (BEARISH DUMP)</b>\n"
                elif "Bottom Reclaim" in ctype_b or "T5 " in ctype_b:
                    header = "🎯 <b>1D&lt;30 BOTTOM RECLAIM LONG TRIGGERED (T5)</b>\n"
                elif "Bear Trap" in ctype_b:
                    header = "🪤 <b>1H BEAR TRAP REVERSAL TRIGGERED</b>\n"
                elif "Bull Trap" in ctype_b:
                    header = "🪤 <b>1H BULL TRAP REVERSAL TRIGGERED</b>\n"
                elif sig == "BUY":
                    header = "🚀 <b>SHORT-SQUEEZE BREAKOUT TRIGGERED (BULLISH PUMP)</b>\n"
                else:
                    header = "🩸 <b>LONG-SQUEEZE BREAKDOWN TRIGGERED (BEARISH DUMP)</b>\n"
                msg = header + _build_single_coin_block(item)
                for ch in [EMA_SCANNER_CHANNEL, EMA_CROSS_CHANNEL]:
                    try:
                        await send_text_to_chat(ch, msg)
                    except Exception as e:
                        logger.error(f"Failed to send squeeze breakout alert to {ch}: {e}")
                try:
                    from filter_bot import dispatch_filtered_alert
                    await dispatch_filtered_alert(item, msg)
                except Exception as e_f:
                    logger.error(f"Error dispatching squeeze to filter bot: {e_f}")
            except Exception as e_item:
                logger.error(f"Error processing squeeze breakout item for {item.get('symbol')}: {e_item}")

    # 5. Register signals into Virtual Paper Trading Engine (Crossovers, Retests, and Squeeze Breakouts with 4-Star confluence)
    from config import PAPER_TRADING_ENABLED
    if PAPER_TRADING_ENABLED:
        from paper_trader import register_paper_trade
        for item in (BATCH_CROSSOVERS + BATCH_RETESTS + BATCH_BREAKOUTS):
            try:
                await register_paper_trade(item)
            except Exception as e:
                logger.error(f"Error registering paper trade: {e}")

    # Clear all queues
    BATCH_CROSSOVERS.clear()
    BATCH_RETESTS.clear()
    BATCH_BREAKOUTS.clear()

async def send_startup_message():
    await send_text_alert("🚀 <b>BOT STARTED</b>\nRunning Dynamic Liquidity Pool Strategy (Batch Digest Active).")

# ── Bot Management & Channel Helpers ──────────────────────────────────────────

async def on_channel_activity(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    fwd_chat = getattr(msg, 'forward_from_chat', None) if msg else None
    if fwd_chat:
        try:
            await context.bot.send_message(
                chat_id=msg.chat_id,
                text=(
                    f"📋 <b>Channel ID Found!</b>\n\n"
                    f"<b>Channel:</b> {fwd_chat.title or 'Unknown'}\n"
                    f"<b>ID:</b> <code>{fwd_chat.id}</code>\n\n"
                    f"Send this ID to the agent!"
                ),
                parse_mode="HTML"
            )
        except Exception as e:
            logger.error(f"Error replying with channel ID: {e}")
        return

    chat = update.effective_chat
    if chat and chat.type in ["channel", "supergroup", "group"]:
        logger.info(f"CHANNEL DETECTED: {chat.id} ({chat.title})")
        with open("channel_id.txt", "w") as f:
            f.write(str(chat.id))

async def cmd_setchannel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if context.args:
        cid = context.args[0].strip()
        with open("channel_id.txt", "w") as f:
            f.write(cid)
        await update.message.reply_text(f"Target channel linked to: <code>{cid}</code>", parse_mode="HTML")
        return
    if chat:
        with open("channel_id.txt", "w") as f:
            f.write(str(chat.id))
        await update.message.reply_text(f"Target channel linked to: <code>{chat.id}</code> ({chat.title})", parse_mode="HTML")

async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id) if update.effective_chat else ""
    _, is_admin = resolve_user_account_context(chat_id)
    if not is_admin:
        await cmd_start(update, context)
        return

    from state import get_all_signals
    from config import ist_date_str
    today_str = ist_date_str()
    
    # ── Signals sent today (from state, IST normalized) ──
    signals = get_all_signals()
    today_signals = [s for s in signals if ist_date_str(s.get("sent_at")) == today_str]
    total_signals = len(today_signals)

    from config import PAPER_TRADING_ENABLED
    from executor import executor

    if not PAPER_TRADING_ENABLED and executor.is_configured():
        # REAL LIVE TRADING REPORT: Direct from Shark Exchange
        try:
            import aiohttp
            async with aiohttp.ClientSession() as sess:
                shark_pos = await executor.get_open_positions(sess)
                open_orders = await executor.get_open_orders(sess)
                shark_bal = await executor.get_wallet_balance_summary(sess)
                st_cl, closed_raw = await executor.shark_get(sess, "/v1/positions/CLOSED")
                if st_cl == 200 and isinstance(closed_raw, list):
                    today_closed = [p for p in closed_raw if ist_date_str(p.get("updatedAt") or p.get("closedAt")) == today_str]
                else:
                    today_closed = []
        except Exception:
            shark_pos = []
            open_orders = []
            shark_bal = ""
            today_closed = []

        resting_entries = [o for o in open_orders if not o.get("reduceOnly") and o.get("placeType") != "POSITION"]

        from executor import classify_realized_pnl_outcome
        wins = 0
        losses = 0
        breakevens = 0
        realized_pnl = sum(float(p.get("realizedProfitInMarginAsset") or 0) for p in today_closed)
        pnl_sign = "+" if realized_pnl >= 0 else ""

        closed_lines = []
        for cp in today_closed:
            sym_c = executor.clean_sym(cp)
            pos_t = str(cp.get("positionType") or "SHORT").upper()
            sig_c = "SHORT" if pos_t in ("SHORT", "SELL") else "LONG"
            pnl_inr = float(cp.get("realizedProfitInMarginAsset") or 0.0)
            entry_c = float(cp.get("entryPrice") or 0.0)
            qty_c = abs(float(cp.get("quantity") or cp.get("positionAmount") or 0.0))
            sign = "+" if pnl_inr >= 0 else ""
            cls_r = classify_realized_pnl_outcome(pnl_inr, entry_c, qty_c, executor.usd_inr_rate)
            if cls_r == "BE":
                breakevens += 1
                status_txt = "BREAKEVEN (CTC)"
            elif cls_r == "WIN":
                wins += 1
                status_txt = "TP WIN"
            else:
                losses += 1
                status_txt = "SL HIT"
            closed_lines.append(f"  • {sym_c} [{sig_c}] — <b>{status_txt}</b>: {sign}₹{pnl_inr:,.2f}")
        closed_str = "\n".join(closed_lines) if closed_lines else "  • <i>No closed trades today.</i>"

        msg = (
            f"🦈 <b>TODAY'S REAL LIVE TRADING REPORT</b>\n"
            f"<code>Date: {today_str}</code>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"💼 <b>Status:</b> 🟢 <b>Real Live Trading Active (Shark Exchange)</b>\n"
            f"{shark_bal}\n\n"
            f"📡 <b>Signals Sent Today:</b> {total_signals}\n"
            f"⚡ <b>Executed Trades Today:</b> {len(today_closed)} ({wins}W - {losses}L - {breakevens}BE)\n"
            f"💰 <b>Realized PnL Today:</b> <b>{pnl_sign}₹{realized_pnl:,.2f} INR</b>\n\n"
            f"📜 <b>Closed Trades Summary:</b>\n{closed_str}\n\n"
            f"🟢 <b>Active Broker Positions:</b> {len(shark_pos)}\n"
            f"⏳ <b>Resting Entry Orders:</b> {len(resting_entries)}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━"
        )
    else:
        # Paper trading fallback
        from paper_trader import load_wallet, INITIAL_CAPITAL
        wallet = load_wallet()
        closed = wallet.get("closed_trades", [])
        CANCELLED_STATUSES = {"CANCELLED_30MIN_EXPIRED", "CANCELLED_20MIN_EXPIRED", "CANCELLED_SIGNAL_REVERSAL", "CANCELLED_UNFILLED"}
        today_exec = [
            t for t in closed
            if str(t.get("closed_at", "")).startswith(today_str)
            and t.get("status", "") not in CANCELLED_STATUSES
            and "CANCEL" not in str(t.get("status", ""))
            and t.get("symbol") != "PROFIT_INJECTION"
            and float(t.get("cumulative_pnl", 0.0) or 0.0) != 0.0
        ]
        today_expired = [
            t for t in closed
            if str(t.get("closed_at", "")).startswith(today_str)
            and t.get("status", "") in CANCELLED_STATUSES
        ]
        exec_wins = sum(1 for t in today_exec if float(t.get("cumulative_pnl", 0.0) or 0.0) > 0)
        exec_losses = sum(1 for t in today_exec if float(t.get("cumulative_pnl", 0.0) or 0.0) < 0)
        today_pnl = sum(float(t.get("cumulative_pnl", 0.0) or 0.0) for t in today_exec)

        active_now = len(wallet.get("active_positions", []))
        resting_now = len(wallet.get("resting_orders", []))

        if total_signals == 0 and not today_exec:
            await update.message.reply_text(f"📊 <b>TODAY'S REPORT</b>\n\nNo signals or trades recorded yet for {today_str}.", parse_mode="HTML")
            return

        pnl_sign = "+" if today_pnl >= 0 else ""
        msg = (
            f"📊 <b>TODAY'S REPORT</b>\n"
            f"<code>Date: {today_str}</code>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"📡 <b>Signals Sent Today:</b> {total_signals}\n"
            f"⚡ <b>Executed Trades Today:</b> {len(today_exec)} ({exec_wins}W - {exec_losses}L)\n"
            f"⏰ <b>Unfilled (Expired):</b> {len(today_expired)} limit orders\n"
            f"🟢 <b>Still Active Right Now:</b> {active_now} positions + {resting_now} resting\n"
            f"💰 <b>Today's Realized PnL:</b> <code>{pnl_sign}₹{today_pnl:,.2f} INR</code>\n\n"
        )


    if today_signals:
        msg += f"<b>Recent Signals Log (last 15):</b>\n"
        wins = sum(1 for s in today_signals if str(s.get("outcome") or "").upper() in ("WIN", "TP1_EXIT", "TP2_EXIT", "TP3_EXIT", "TP1_HIT_100_PERCENT", "SHARK_WIN", "SHARK_TRAIL_LOCK"))
        losses = sum(1 for s in today_signals if str(s.get("outcome") or "").upper() in ("LOSS", "SL_HIT", "SHARK_SL", "SHARK_CHOP_LOCK"))
        pending = total_signals - (wins + losses)
        msg += f"🎯 Wins: {wins} | 🔴 Losses: {losses} | ⏳ Pending/Active: {pending}\n\n"
        for idx, s in enumerate(today_signals[:15], 1):
            sym = s.get("symbol", "")
            sig = s.get("signal", "")
            tf = s.get("tf", "")
            out = s.get("outcome", "PENDING")
            icon = "🎯" if "WIN" in out or "TP" in out else ("🔴" if "LOSS" in out or "SL" in out else "⏳")
            msg += f"{idx}. {icon} <b>{sym}</b> {tf} [{sig}] — <i>{out}</i>\n"
        if total_signals > 15:
            msg += f"\n<i>...and {total_signals - 15} more signals earlier today.</i>"
        
    await update.message.reply_text(msg, parse_mode="HTML")



async def on_forwarded_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Auto-detects channel ID from any forwarded message and replies instantly."""
    msg = update.message
    if not msg:
        return
    if getattr(msg, "forward_from_chat", None):
        chat = msg.forward_from_chat
        await msg.reply_text(
            f"📋 <b>Channel ID Found!</b>\n\n"
            f"<b>Channel:</b> {chat.title or 'Unknown'}\n"
            f"<b>ID:</b> <code>{chat.id}</code>\n\n"
            f"Send this ID to the agent!",
            parse_mode="HTML"
        )
    elif msg.forward_from:
        await msg.reply_text(f"That was forwarded from a user, not a channel. Please forward a message FROM the channel itself.", parse_mode="HTML")

ANUJ_CHAT_ID = "1010973596"
ADMIN_CHAT_ID = "771305593"

def resolve_user_account_context(chat_id: str | int) -> tuple[int, bool]:
    """
    Resolves the account index and admin status for a given Telegram chat ID.
    - Admin ('771305593' / primary chat): Account 1 default, is_admin=True.
    - Configured secondary account (Acc 2..10 matching telegram_chat_id): strictly that Account index, is_admin=False.
    - Anuj Sharma ('1010973596'): Strictly Account 2, is_admin=False.
    """
    cid = str(chat_id).strip()
    if cid == ADMIN_CHAT_ID:
        return 1, True
    try:
        from executor import executor
        for i, acc in enumerate(getattr(executor, "accounts", []) or []):
            acc_cid = str(getattr(acc, "telegram_chat_id", "") or "").strip()
            if i >= 1 and acc_cid and acc_cid == cid:
                return i + 1, False
    except Exception:
        pass
    if cid == ANUJ_CHAT_ID:
        return 2, False
    return 1, False


def _format_account_tag_and_footer(acc, acc_idx: int, is_admin: bool, footer_kind: str = "front") -> tuple[str, str]:
    """Formats dynamic Telegram account header and isolation footer for any configured account (1..10)."""
    acc_name = (getattr(acc, "name", None) or f"Account {acc_idx}").strip()
    if not is_admin:
        tag = f"👤 <b>{acc_name.upper()} (PERSONAL PORTFOLIO)</b>"
        if footer_kind == "trades":
            footer = f"<i>Strictly filtered to {acc_name} — No other account's trades mixed here.</i>"
        elif footer_kind == "pos":
            footer = "<i>Status: Strict Personal Isolation Active (Direct Broker Link)</i>"
        else:
            footer = "<i>Strict Personal Isolation • Direct Broker Link</i>"
        return tag, footer
    if acc_idx == 1:
        tag = "👑 <b>MINE (HIMANSHU - ADMIN MASTER)</b>" if footer_kind == "front" else "👑 <b>MINE (HIMANSHU - ADMIN)</b>"
        footer = "<i>Admin Master Controller Active</i>" if footer_kind == "front" else (
            "<i>Status: Multi-Account Management Active</i>" if footer_kind == "pos" else f"<i>Filtered to {acc_name} — Admin View</i>"
        )
        return tag, footer
    tag = f"👤 <b>{acc_name.upper()} (ACCOUNT {acc_idx})</b>"
    footer = (
        "<i>Viewing as Admin • Multi-Account Managed</i>"
        if footer_kind == "front"
        else ("<i>Status: Multi-Account Management Active</i>" if footer_kind == "pos" else f"<i>Filtered to {acc_name} — Admin View</i>")
    )
    return tag, footer


def get_account_keyboard(acc_idx: int = 1, view: str = "front", is_admin: bool = False) -> InlineKeyboardMarkup:
    """
    Builds interactive inline buttons.
    - If is_admin=False: Strictly personal buttons locked to that user's Account (Acc 2..10).
    - If is_admin=True: Dynamic switcher buttons for ALL configured accounts (1..N) + All Accounts Overview.
    """
    if not is_admin:
        btn_front = InlineKeyboardButton("🏠 Front Page ✅" if view == "front" else "🏠 Front Page", callback_data=f"acc_front_{acc_idx}")
        btn_pos = InlineKeyboardButton("🟢 Live Trades ✅" if view == "pos" else "🟢 Live Trades", callback_data=f"acc_pos_{acc_idx}")
        btn_trades = InlineKeyboardButton("📜 Trade History ✅" if view == "trades" else "📜 Trade History", callback_data=f"acc_trades_{acc_idx}")
        btn_refresh = InlineKeyboardButton("🔄 Refresh", callback_data=f"acc_refresh_{acc_idx}_{view}")
        web_url = (
            "https://worker-production-e82be7c6.up.railway.app/anuj"
            if acc_idx == 2
            else f"https://worker-production-e82be7c6.up.railway.app/client?account={acc_idx}&isolated=1"
        )
        btn_web = InlineKeyboardButton("🌐 Open Web Dashboard", url=web_url)
        keyboard = [
            [btn_front, btn_pos],
            [btn_trades, btn_refresh],
            [btn_web]
        ]
        return InlineKeyboardMarkup(keyboard)

    acc_btns = []
    try:
        from executor import executor
        configured = [a for a in executor.accounts if a.is_configured()]
    except Exception:
        configured = []
    if not configured:
        acc_btns = [
            InlineKeyboardButton("👑 Mine (Himanshu) ✅" if acc_idx == 1 else "👑 Mine (Himanshu)", callback_data=f"acc_{view}_1"),
            InlineKeyboardButton("👤 Account 2 ✅" if acc_idx == 2 else "👤 Account 2", callback_data=f"acc_{view}_2"),
        ]
    else:
        for i, a in enumerate(configured, 1):
            short_name = "Mine (Himanshu)" if i == 1 else a.name[:16]
            icon = "👑" if i == 1 else "👤"
            tick = " ✅" if acc_idx == i else ""
            acc_btns.append(InlineKeyboardButton(f"{icon} {i}. {short_name}{tick}", callback_data=f"acc_{view}_{i}"))

    keyboard = [acc_btns[i:i + 2] for i in range(0, len(acc_btns), 2)]

    btn_front = InlineKeyboardButton("🏠 Front Page ✅" if view == "front" else "🏠 Front Page", callback_data=f"acc_front_{acc_idx}")
    btn_pos = InlineKeyboardButton("🟢 Live Trades ✅" if view == "pos" else "🟢 Live Trades", callback_data=f"acc_pos_{acc_idx}")
    btn_trades = InlineKeyboardButton("📜 Trade History ✅" if view == "trades" else "📜 Trade History", callback_data=f"acc_trades_{acc_idx}")
    btn_refresh = InlineKeyboardButton("🔄 Refresh", callback_data=f"acc_refresh_{acc_idx}_{view}")
    btn_all = InlineKeyboardButton("🌐 All Accounts Overview", callback_data="acc_all_summary")
    web_url = (
        "https://worker-production-e82be7c6.up.railway.app/"
        if acc_idx == 1
        else ("https://worker-production-e82be7c6.up.railway.app/anuj" if acc_idx == 2 else f"https://worker-production-e82be7c6.up.railway.app/client?account={acc_idx}&isolated=1")
    )
    btn_web = InlineKeyboardButton("🌐 Open Web Dashboard", url=web_url)

    keyboard.extend([
        [btn_front, btn_pos],
        [btn_trades, btn_refresh],
        [btn_all, btn_web]
    ])
    return InlineKeyboardMarkup(keyboard)


async def _fetch_account_positions_snapshot(acc, session) -> dict:
    """
    Shared live snapshot builder for a SharkExchangeExecutor account:
    - Fetches open positions & open orders cleanly.
    - Extracts SL, TP, and live Mark Price directly from Shark orderbook + multi-exchange feeds.
    - Never drops positions due to truncation or missing fields, and never confuses notional positionAmount with coin quantity.
    """
    from web_dashboard import fetch_live_market_price
    from state import get_latest_symbol_state

    positions = await acc.get_open_positions(session)
    pos_ok = bool(getattr(acc, "_last_positions_fetch_ok", True))
    open_orders = await acc.get_open_orders(session)
    ord_ok = bool(getattr(acc, "_last_orders_fetch_ok", True))

    orders_by_sym = {}
    resting_orders = []
    cur_market_by_sym = {}

    for o in open_orders:
        sym = acc.clean_sym(o)
        if not sym:
            continue
        mp = float(o.get("curMarketPrice") or 0)
        if mp > 0:
            cur_market_by_sym[sym] = mp

        place_up = str(o.get("placeType") or "").upper()
        typ_up = str(o.get("type") or "").upper()
        sub_up = str(o.get("subType") or "").upper()
        link_up = str(o.get("linkType") or "").upper()
        is_red = bool(o.get("reduceOnly", False))

        is_bracket = (
            place_up == "POSITION"
            or is_red
            or link_up in ("ORDER_SL", "ORDER_TP")
            or sub_up in ("STOP_LOSS", "TAKE_PROFIT")
            or typ_up in ("STOP_MARKET", "STOP_LIMIT", "STOP")
        )
        if is_bracket:
            orders_by_sym.setdefault(sym, []).append(o)
        else:
            o_px = float(o.get("price") or 0)
            o_qty = float(o.get("orderAmount") or o.get("quantity") or o.get("origQty") or 0)
            resting_orders.append({
                "symbol": sym,
                "side": str(o.get("side") or "BUY").upper(),
                "price": o_px,
                "qty": o_qty,
            })

    parsed_positions = []
    tot_unrealized_inr = 0.0
    usd_rate = getattr(acc, "usd_inr_rate", 102.0)

    for p in positions:
        sym = acc.clean_sym(p)
        if not sym:
            continue
        # Prioritize true coin qty keys before notional positionAmount
        sz = 0.0
        for q_key in ("quantity", "holdQty", "openQty", "posQty", "size", "amount", "positionAmount"):
            val = p.get(q_key)
            if val is not None:
                try:
                    fv = abs(float(val))
                    if fv > 0:
                        sz = fv
                        break
                except Exception:
                    pass
        if sz <= 0:
            continue

        pos_dir = str(p.get("positionType") or p.get("positionSide") or p.get("side") or "LONG").upper()
        side = "SHORT" if pos_dir in ("SHORT", "SELL") else "LONG"

        entry_p = float(p.get("entryPrice") or p.get("avgPrice") or 0)
        pos_size = abs(float(p.get("positionSize") or 0))
        if entry_p <= 0 and pos_size > 0 and sz > 0:
            entry_p = round(pos_size / sz, 6)

        st_sym = (
            acc._load_direction_matched_state(sym, "SELL" if side == "SHORT" else "BUY")
            or {}
        )
        if not st_sym:
            raw_st = get_latest_symbol_state(sym) or {}
            st_sig = str(raw_st.get("direction") or raw_st.get("signal") or "").upper()
            if (
                str(raw_st.get("outcome") or "PENDING").upper() == "PENDING"
                and (not st_sig or (st_sig in ("BUY", "LONG")) == (side == "LONG"))
            ):
                st_sym = raw_st
        if entry_p <= 0:
            entry_p = float(st_sym.get("entry") or 0)

        mark_p = await fetch_live_market_price(session, sym)
        if mark_p <= 0:
            mark_p = float(cur_market_by_sym.get(sym) or p.get("markPrice") or p.get("lastPrice") or entry_p)

        sl_p = float(p.get("stopLossPrice") or p.get("stopLoss") or st_sym.get("cur_sl") or st_sym.get("initial_sl") or 0)
        tp_p = float(p.get("takeProfitPrice") or p.get("takeProfit") or st_sym.get("tp1") or 0)

        found_sls = []
        live_sl_qty = 0.0
        found_tps = []
        live_tp_qty = 0.0
        for o_ord in orders_by_sym.get(sym, []):
            typ_u = str(o_ord.get("type") or "").upper()
            sub_u = str(o_ord.get("subType") or "").upper()
            lnk_u = str(o_ord.get("linkType") or "").upper()
            oq = acc.extract_order_qty(o_ord) if hasattr(acc, "extract_order_qty") else float(o_ord.get("orderAmount") or o_ord.get("quantity") or o_ord.get("origQty") or 0)
            if typ_u in ("STOP_MARKET", "STOP_LIMIT", "STOP") or lnk_u == "ORDER_SL" or sub_u == "STOP_LOSS":
                sl_ord = float(o_ord.get("stopLossPrice") or o_ord.get("stopPrice") or o_ord.get("triggerPrice") or o_ord.get("price") or 0)
                if sl_ord > 0:
                    found_sls.append(sl_ord)
                    live_sl_qty += oq
            elif typ_u == "LIMIT" and (
                str(o_ord.get("placeType") or "").upper() == "POSITION"
                or lnk_u == "ORDER_TP"
                or sub_u == "TAKE_PROFIT"
                or o_ord.get("reduceOnly")
            ):
                tp_ord = float(o_ord.get("price") or 0)
                if tp_ord > 0:
                    found_tps.append(tp_ord)
                    live_tp_qty += oq

        if found_sls:
            sl_p = found_sls[0]
        if found_tps:
            found_tps.sort()
            tp_p = found_tps[-1] if side == "SHORT" else found_tps[0]
            if len(found_tps) == 1:
                tp_p = found_tps[0]

        health_flags = []
        if ord_ok:
            if len(found_sls) == 0:
                health_flags.append("SL_MISSING")
                sl_p = 0.0
            elif len(found_sls) > 1:
                health_flags.append(f"DUP_SL({len(found_sls)})")
            if len(found_sls) >= 1 and live_sl_qty > 0 and sz > 0 and abs(live_sl_qty - sz) > (sz * 0.08):
                health_flags.append(f"SL_QTY({live_sl_qty:g}v{sz:g})")

            if len(found_tps) == 0:
                health_flags.append("TP_MISSING")
                tp_p = 0.0
            elif len(found_tps) > 1:
                health_flags.append(f"DUP_TP({len(found_tps)})")
            if len(found_tps) >= 1 and live_tp_qty > 0 and sz > 0 and abs(live_tp_qty - sz) > (sz * 0.08):
                health_flags.append(f"TP_QTY({live_tp_qty:g}v{sz:g})")

        lev = float(p.get("leverage") or getattr(acc, "leverage", 10) or 10)
        if side == "SHORT":
            upnl_usd = (entry_p - mark_p) * sz if entry_p > 0 else 0.0
            pct = ((entry_p - mark_p) / entry_p * 100.0 * lev) if entry_p > 0 else 0.0
        else:
            upnl_usd = (mark_p - entry_p) * sz if entry_p > 0 else 0.0
            pct = ((mark_p - entry_p) / entry_p * 100.0 * lev) if entry_p > 0 else 0.0

        upnl_inr = upnl_usd * usd_rate
        tot_unrealized_inr += upnl_inr
        parsed_positions.append({
            "symbol": sym,
            "side": side,
            "qty": sz,
            "entry": entry_p,
            "mark": mark_p,
            "sl": sl_p,
            "tp": tp_p,
            "sl_count": len(found_sls),
            "tp_count": len(found_tps),
            "sl_qty": live_sl_qty,
            "tp_qty": live_tp_qty,
            "health_flags": health_flags,
            "ord_ok": ord_ok,
            "upnl_inr": upnl_inr,
            "pct": pct,
        })

    return {
        "pos_ok": pos_ok,
        "ord_ok": ord_ok,
        "consec_api_fails": int(getattr(acc, "_consec_api_fail_count", 0)),
        "positions": parsed_positions,
        "resting_orders": resting_orders,
        "total_upnl_inr": tot_unrealized_inr,
    }


def _format_position_lines(parsed_positions: list) -> list[str]:
    lines = []
    for p in parsed_positions:
        sym = p["symbol"]
        pnl_sign = "+" if p["upnl_inr"] >= 0 else ""
        pct_sign = "+" if p["pct"] >= 0 else ""
        icon = "🟢" if p["upnl_inr"] >= 0 else "🔴"
        entry_d = format_price(p["entry"], sym)
        mark_d = format_price(p["mark"], sym)
        flags = list(p.get("health_flags") or [])
        ord_ok = p.get("ord_ok", True)
        brackets = []
        if "SL_MISSING" in flags:
            brackets.append("🛑 SL: 🚨 <b>MISSING</b>")
        elif p["sl"] > 0:
            brackets.append(f"🛑 SL: <code>{format_price(p['sl'], sym)}</code>")
        if "TP_MISSING" in flags:
            brackets.append("🎯 TP: 🚨 <b>MISSING</b>")
        elif p["tp"] > 0:
            brackets.append(f"🎯 TP: <code>{format_price(p['tp'], sym)}</code>")
        bracket_line = f"\n     {' | '.join(brackets)}" if brackets else ""
        if flags:
            health_line = f"\n     🚨 <i>Order/SL/TP Issue: {', '.join(flags)}</i>"
        elif not ord_ok:
            health_line = "\n     ⚠️ <i>Order book unverified (API retry)</i>"
        else:
            health_line = "\n     🛡️ <i>Health: 1 SL + 1 TP Live (Qty Match)</i>"
        lines.append(
            f"  {icon} <b>{sym}</b> [{p['side']}] Qty: {p['qty']}\n"
            f"     Entry: <code>{entry_d}</code> | Mark: <code>{mark_d}</code>"
            f"{bracket_line}{health_line}\n"
            f"     Floating: <b>{pnl_sign}₹{p['upnl_inr']:,.2f}</b> ({pct_sign}{p['pct']:.2f}%)"
        )
    return lines


def _format_resting_order_lines(resting_orders: list) -> list[str]:
    return [
        f"  • <b>{o['symbol']}</b> [{o['side']}] Limit @ <code>{format_price(o['price'], o['symbol'])}</code> (Qty: {o['qty']})"
        for o in resting_orders
    ]


async def build_hourly_live_lookout_cards(session, time_str_h: str) -> tuple[str, list[tuple[str, str]]]:
    """
    Builds accurate Multi-Account Hourly Live Lookout cards:
    - admin_card: Complete overview covering EVERY configured account (Himanshu + Client accounts),
      never omitting secondary account trades, never truncating resting orders, always showing SL/TP.
    - client_cards: List of (chat_id, isolated_card) strictly scoped to each non-admin account.
    """
    from executor import executor
    from config import TELEGRAM_CHAT_ID, is_night_maintenance_window

    admin_chat = str(TELEGRAM_CHAT_ID or "771305593").strip()
    configured_accs = executor.get_all_configured_accounts()
    is_maint = is_night_maintenance_window()
    maint_banner = (
        "\n🌙 <b>Mode:</b> <i>Night Maintenance Window (12:30 AM–05:30 AM IST) — New entries paused; open SL/TP guarded 24/7</i>"
        if is_maint else
        "\n💼 <b>Status:</b> 🟢 <b>Real Live Trading Active</b> (Shark Exchange)"
    )

    admin_sections = []
    client_dispatches = []
    total_pos_all = 0
    total_ord_all = 0
    total_upnl_all = 0.0

    for idx, acc in enumerate(configured_accs, 1):
        bal_str = await acc.get_wallet_balance_summary(session)
        snap = await _fetch_account_positions_snapshot(acc, session)
        pos_list = snap["positions"]
        ord_list = snap["resting_orders"]
        acc_upnl = snap["total_upnl_inr"]
        total_pos_all += len(pos_list)
        total_ord_all += len(ord_list)
        total_upnl_all += acc_upnl

        pos_lines = _format_position_lines(pos_list)
        ord_lines = _format_resting_order_lines(ord_list)

        if not snap["pos_ok"]:
            pos_str = "  • ⚠️ <i>Shark API positions fetch temporarily failed — retrying next cycle.</i>"
        elif pos_lines:
            pos_str = "\n".join(pos_lines)
        else:
            pos_str = "  • <i>No open exchange positions currently.</i>"

        if not snap["ord_ok"]:
            ord_str = "  • ⚠️ <i>Shark API open-orders fetch temporarily failed.</i>"
        elif ord_lines:
            ord_str = "\n".join(ord_lines)
        else:
            ord_str = "  • <i>No pending entry orders resting on book.</i>"

        upnl_s = "+" if acc_upnl >= 0 else ""
        acc_tag = "👑" if idx == 1 else "👤"
        bal_block = bal_str if bal_str else "💼 <b>Shark Wallet:</b> <i>Temporarily unavailable</i>"
        all_flags = [fl for pos_i in pos_list for fl in (pos_i.get("health_flags") or [])]
        api_streak = int(snap.get("consec_api_fails") or 0)
        if not snap["pos_ok"] or not snap["ord_ok"] or api_streak > 0:
            acc_health_line = f"🔴 <b>System Health:</b> API Read Issue (fails={api_streak}, pos={snap['pos_ok']}, ord={snap['ord_ok']})"
        elif all_flags:
            acc_health_line = f"🚨 <b>System Health:</b> Bracket Issue Detected ({', '.join(all_flags[:4])})"
        else:
            acc_health_line = "🛡️ <b>System Health:</b> ✅ API, Orders, SL &amp; TP All Healthy"
        section = (
            f"{acc_tag} <b>[{idx}] {acc.name}</b>\n"
            f"{bal_block}\n"
            f"{acc_health_line}\n\n"
            f"🟢 <b>Active Positions ({len(pos_list)})</b> | Net Floating: <b>{upnl_s}₹{acc_upnl:,.2f}</b>\n"
            f"{pos_str}\n\n"
            f"⏳ <b>Resting Entry Orders ({len(ord_list)}):</b>\n"
            f"{ord_str}"
        )
        admin_sections.append(section)

        acc_chat = str(getattr(acc, "telegram_chat_id", "") or "").strip()
        if acc_chat and acc_chat != admin_chat:
            personal_card = (
                f"🦈 <b>REAL LIVE TRADING: HOURLY POSITION LOOKOUT</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 <b>Account:</b> {acc.name} (Personal Isolated)\n"
                f"⏰ <b>Time:</b> {time_str_h}"
                f"{maint_banner}\n\n"
                f"{bal_block}\n"
                f"{acc_health_line}\n\n"
                f"🟢 <b>Active Positions ({len(pos_list)})</b> | Floating: <b>{upnl_s}₹{acc_upnl:,.2f}</b>\n"
                f"{pos_str}\n\n"
                f"⏳ <b>Resting Entry Orders ({len(ord_list)}):</b>\n"
                f"{ord_str}\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"<i>Automated Hourly Position Tracker • Personal Portfolio Feed</i>"
            )
            client_dispatches.append((acc_chat, personal_card))

    tot_sign = "+" if total_upnl_all >= 0 else ""
    body_sections = "\n\n──────────────────────────\n\n".join(admin_sections) if admin_sections else "<i>No configured accounts active.</i>"
    admin_card = (
        f"🦈 <b>REAL LIVE TRADING: HOURLY POSITION LOOKOUT</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⏰ <b>Time:</b> {time_str_h}"
        f"{maint_banner}\n"
        f"📊 <b>All Accounts Totals:</b> <b>{total_pos_all}</b> Open Positions | <b>{total_ord_all}</b> Resting Orders | Floating: <b>{tot_sign}₹{total_upnl_all:,.2f}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{body_sections}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"<i>Automated Multi-Account Position Tracker • 100% Target Engine Active</i>"
    )
    return admin_card, client_dispatches


def _fmt_inr_tg(val: float, signed: bool = False) -> str:
    num = float(val or 0.0)
    if num < 0:
        return f"-₹{abs(num):,.2f}"
    return f"+₹{num:,.2f}" if signed else f"₹{num:,.2f}"


async def _get_reconciled_telegram_summary(acc, session, floating_pnl_inr: float = 0.0) -> tuple:
    """Reuses web_dashboard ledger reconciliation so Telegram & Web match 100%."""
    from executor import executor
    from web_dashboard import (
        _fetch_wallet_and_funding_async,
        _fetch_closed_positions_with_pagination_async,
        _format_closed_trades_from_raw,
        _resolve_ledger_account_id,
        _reconcile_shark_account_state,
        BOT_LIVE_START_UTC,
    )
    w_info = await _fetch_wallet_and_funding_async(acc, session)
    st_cl, closed_raw, is_complete_history = await _fetch_closed_positions_with_pagination_async(acc, session)
    formatted_closed, _, _ = _format_closed_trades_from_raw(acc, st_cl, closed_raw, executor.usd_inr_rate)
    ledger_acc_id = _resolve_ledger_account_id(acc, executor)
    summary = _reconcile_shark_account_state(
        ledger_acc_id=ledger_acc_id,
        live_closed_trades=formatted_closed,
        futures_balance_inr=w_info["raw_total"],
        funding_balance_inr=w_info["funding_balance"],
        unrealized_pnl_inr=floating_pnl_inr,
        usd_inr_rate=executor.usd_inr_rate,
        wallet_api_ok=w_info["wallet_api_ok"],
        funding_api_ok=w_info["funding_api_ok"],
        history_complete=is_complete_history,
        bot_start_utc=BOT_LIVE_START_UTC,
    )
    return st_cl, summary


async def build_front_page_card(acc, session, acc_idx: int = 1, is_admin: bool = False) -> str:
    """
    Builds the Front Page dashboard displaying:
    1. Account header & isolation badge
    2. Transparent capital & bank-withdrawal reconciliation + Futures margin
    3. Live active positions (entry, mark, floating PnL in INR & %, SL/TP)
    4. Resting entry limit orders
    5. All-Time performance scorecard & profit above ₹50k base capital
    """
    bal_str = await acc.get_wallet_balance_summary(session)
    if not bal_str:
        bal_str = "💼 <b>Futures Wallet:</b> <i>Balance loading or broker syncing...</i>"

    snap = await _fetch_account_positions_snapshot(acc, session)
    positions = snap["positions"]
    pos_lines = _format_position_lines(positions)
    pos_str = "\n".join(pos_lines) if pos_lines else "  • <i>No open active positions right now.</i>"

    ord_lines = _format_resting_order_lines(snap["resting_orders"])
    ord_str = "\n".join(ord_lines) if ord_lines else "  • <i>No resting entry limit orders.</i>"

    _, summary = await _get_reconciled_telegram_summary(acc, session, floating_pnl_inr=snap.get("total_upnl_inr", 0.0))
    c_wins = summary["wins"]
    c_losses = summary["losses"]
    c_be = summary["breakevens"]
    total_closed = summary["total_executed"]
    win_rate = summary["win_rate_pct"]
    all_trades = summary.get("all_trades", [])

    last_trade_str = "None yet"
    if all_trades:
        lt = all_trades[0]
        lt_pnl = float(lt.get("pnl_inr") or 0.0)
        lt_status = str(lt.get("status") or "")
        cstat = "WIN 🎯" if "WIN" in lt_status else ("BE ⚖️" if ("BE" in lt_status or "CTC" in lt_status) else "LOSS 🔴")
        last_trade_str = f"<b>{lt.get('symbol', '?')}</b> [{lt.get('signal', '?')}] <code>{_fmt_inr_tg(lt_pnl, True)}</code> ({cstat})"

    init_cap = summary["initial_capital_inr"]
    fut_bal = summary["futures_balance_inr"]
    cap_var = summary["capital_variance_inr"]
    fund_bal = summary["funding_balance_inr"]
    bank_wd = summary["bank_withdrawn_inr"]
    total_val = summary["total_account_value_inr"]
    net_above = summary["net_profit_above_capital_inr"]
    roi_pct = summary["roi_pct"]
    closed_pnl = summary["all_time_closed_pnl_inr"]
    var_txt = f"{_fmt_inr_tg(cap_var, True)} vs ₹{init_cap:,.0f}"

    # Header and tag
    tag, footer = _format_account_tag_and_footer(acc, acc_idx, is_admin, footer_kind="front")

    card = (
        f"🦈 <b>SHARK EXCHANGE — DASHBOARD FRONT PAGE</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Account: {tag}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{bal_str}\n"
        f"🏦 <b>Transparent Capital Breakdown:</b>\n"
        f"  • Initial Base: <b>₹{init_cap:,.0f}</b> | Futures: <b>{_fmt_inr_tg(fut_bal)}</b> ({var_txt})\n"
        f"  • Funding Wallet: <b>{_fmt_inr_tg(fund_bal)}</b> | Bank Withdrawn: <b>{_fmt_inr_tg(bank_wd)}</b>\n"
        f"  • Total Account Value: <b>{_fmt_inr_tg(total_val)}</b>\n\n"
        f"🟢 <b>Live Active Positions ({len(positions)}):</b>\n"
        f"{pos_str}\n\n"
        f"⏳ <b>Resting Entry Orders ({len(ord_lines)}):</b>\n"
        f"{ord_str}\n\n"
        f"💰 <b>Profits &amp; Performance Scorecard (All-Time):</b>\n"
        f"  • Net Profit Above Base: <b>{_fmt_inr_tg(net_above, True)} INR</b> ({'+' if roi_pct >= 0 else ''}{roi_pct:.2f}% ROI)\n"
        f"  • All-Time Scorecard: <b>{c_wins}W</b> - <b>{c_losses}L</b> - <b>{c_be}BE</b> ({total_closed} Closed | <b>{win_rate:.1f}%</b> WR)\n"
        f"  • All-Time Closed PnL: <b>{_fmt_inr_tg(closed_pnl, True)} INR</b>\n"
        f"  • Last Closed Trade: {last_trade_str}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{footer}"
    )
    return card


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Responds to /start by removing any sticky bottom keyboard and loading Front Page Dashboard."""
    msg = update.message
    if not msg:
        return
    chat_id = str(update.effective_chat.id)
    user = msg.from_user
    name = f"{user.first_name or ''} {user.last_name or ''}".strip() if user else "Trader"
    acc_idx, is_admin = resolve_user_account_context(chat_id)
    logger.info(f"📩 /start received from {name} (Chat ID: {chat_id}, acc_idx: {acc_idx}, is_admin: {is_admin})")

    # Actively remove any previously cached sticky ReplyKeyboard so it never blocks screen space;
    # users use the clean ≡ Menu button on the bottom-left and inline dashboard buttons below cards.
    welcome_text = (
        f"👋 <b>Welcome {name}!</b>\n"
        f"📋 <b>Your Chat ID:</b> <code>{chat_id}</code>\n"
        f"≡ <i>Use the <b>Menu</b> button (bottom-left) anytime for quick commands.</i>"
    )
    await msg.reply_text(welcome_text, reply_markup=ReplyKeyboardRemove(), parse_mode="HTML")

    if not _is_authorized_legacy_account(chat_id, is_admin):
        base_url = (os.getenv("PUBLIC_BASE_URL") or "https://alphasniper.up.railway.app").strip().rstrip("/")
        paid_sig = _has_paid_telegram_signal_access(chat_id)
        status_line = "✅ Active" if paid_sig else "🔒 <code>PAYMENT REQUIRED</code> (Signals locked until paid)"
        await msg.reply_text(
            f"📡 <b>Signals Status:</b> {status_line}\n"
            f"🌐 <b>Manage Plan &amp; Connect Shark API:</b> {base_url}/portal",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    from executor import executor
    import aiohttp
    acc = executor.get_account(str(acc_idx)) or executor.primary
    async with aiohttp.ClientSession() as s:
        card = await build_front_page_card(acc, s, acc_idx=acc_idx, is_admin=is_admin)
        kb = get_account_keyboard(acc_idx=acc_idx, view="front", is_admin=is_admin)
        await msg.reply_text(card, reply_markup=kb, parse_mode="HTML")


async def cmd_getid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reports the channel ID of any forwarded message or current chat."""
    msg = update.message
    if not msg:
        return
    
    logger.info(f"📩 /id received from {msg.chat_id}")
    if msg.forward_from_chat:
        chat = msg.forward_from_chat
        await msg.reply_text(
            f"📋 <b>Channel Detected!</b>\n\n"
            f"<b>Name:</b> {chat.title or 'Unknown'}\n"
            f"<b>ID:</b> <code>{chat.id}</code>\n\n"
            f"Copy this ID and send it to the agent!",
            parse_mode="HTML"
        )
    else:
        await msg.reply_text(
            f"📋 <b>Current Chat ID:</b> <code>{msg.chat_id}</code>\n\n"
            f"<i>To get a channel ID, forward any message FROM that channel TO this bot, then type /getid</i>",
            parse_mode="HTML"
        )


async def build_account_positions_card(acc, session, acc_idx: int = 1, is_admin: bool = False) -> str:
    bal_str = await acc.get_wallet_balance_summary(session)
    if not bal_str:
        bal_str = "💼 <b>Futures Wallet:</b> <i>Balance loading or broker syncing...</i>"
    snap = await _fetch_account_positions_snapshot(acc, session)
    positions = snap["positions"]
    pos_lines = _format_position_lines(positions)
    pos_str = "\n".join(pos_lines) if pos_lines else "  • <i>No open active positions right now.</i>"

    ord_lines = _format_resting_order_lines(snap["resting_orders"])
    ord_str = "\n".join(ord_lines) if ord_lines else "  • <i>No resting entry limit orders.</i>"
    
    tag, footer = _format_account_tag_and_footer(acc, acc_idx, is_admin, footer_kind="pos")
    
    card = (
        f"🦈 <b>SHARK EXCHANGE — ISOLATED POSITIONS VIEW</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Account: {tag}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{bal_str}\n\n"
        f"🟢 <b>Live Active Positions ({len(positions)}):</b>\n"
        f"{pos_str}\n\n"
        f"⏳ <b>Resting Entry Orders ({len(ord_lines)}):</b>\n"
        f"{ord_str}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{footer}"
    )
    return card


async def build_account_trades_card(acc, session, acc_idx: int = 1, is_admin: bool = False) -> str:
    st_cl, summary = await _get_reconciled_telegram_summary(acc, session, floating_pnl_inr=0.0)
    tag, footer = _format_account_tag_and_footer(acc, acc_idx, is_admin, footer_kind="trades")

    all_trades = summary.get("all_trades", [])
    if st_cl != 200 and not all_trades:
        return (
            f"📜 <b>TRADE HISTORY LEDGER</b>\n"
            f"Account: {tag}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"<i>Unable to query closed trades from Shark Exchange API (Status: {st_cl}).</i>"
        )

    if not all_trades:
        return (
            f"📜 <b>TRADE HISTORY LEDGER</b>\n"
            f"Account: {tag}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"<i>No closed trades recorded yet for this account. Active positions will appear here once closed.</i>"
        )

    trade_items = []
    for t in all_trades[:18]:
        sym = t.get("symbol", "?")
        sig = t.get("signal", "?")
        pnl_inr = float(t.get("pnl_inr") or 0.0)
        st_lbl = str(t.get("status") or "")
        if "BE" in st_lbl or "CTC" in st_lbl:
            status_txt, icon = "BE", "⚖️"
        elif "WIN" in st_lbl or pnl_inr > 0:
            status_txt, icon = "WIN", "🎯"
        else:
            status_txt, icon = "LOSS", "🔴"
        ts_clean = t.get("time_ist") or str(t.get("closed_at") or "")[:16].replace("T", " ") or "Recent"
        trade_items.append(f"{icon} <b>{sym}</b> [{sig}] <code>{_fmt_inr_tg(pnl_inr, True)}</code> ({status_txt}) — <i>{ts_clean}</i>")

    c_wins = summary["wins"]
    c_losses = summary["losses"]
    c_be = summary["breakevens"]
    total_exec = summary["total_executed"]
    win_rate = summary["win_rate_pct"]
    gross_wins = summary["gross_wins_inr"]
    gross_losses = summary["gross_losses_inr"]
    closed_pnl = summary["all_time_closed_pnl_inr"]
    init_cap = summary["initial_capital_inr"]
    fut_bal = summary["futures_balance_inr"]
    fund_bal = summary["funding_balance_inr"]
    bank_wd = summary["bank_withdrawn_inr"]
    net_above = summary["net_profit_above_capital_inr"]
    roi_pct = summary["roi_pct"]

    recent_display = "\n".join(trade_items)
    more_count = max(0, total_exec - 18)
    more_txt = f"\n<i>...plus {more_count} earlier closed trades persisted in ledger.</i>" if more_count > 0 else ""

    card = (
        f"📜 <b>ALL CLOSED TRADES (PURANE + NEW)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Account: {tag}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>Net Profit Above Base (₹{init_cap:,.0f}):</b> <b>{_fmt_inr_tg(net_above, True)} INR</b> ({'+' if roi_pct >= 0 else ''}{roi_pct:.2f}% ROI)\n"
        f"   └ Futures: <b>{_fmt_inr_tg(fut_bal)}</b> | Funding: <b>{_fmt_inr_tg(fund_bal)}</b> | Bank: <b>{_fmt_inr_tg(bank_wd)}</b>\n"
        f"🎯 <b>All-Time Scorecard:</b> <b>{c_wins}W</b> - <b>{c_losses}L</b> - <b>{c_be}BE</b>\n"
        f"📈 <b>Win Rate:</b> <b>{win_rate:.1f}%</b> ({total_exec} Total Closed Setups)\n"
        f"🧾 <b>All-Time Closed PnL:</b> <b>{_fmt_inr_tg(closed_pnl, True)} INR</b>\n"
        f"   └ Gross Wins: +₹{gross_wins:,.2f} | Losses: -₹{gross_losses:,.2f}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>Closed Trades Ledger (Most Recent):</b>\n"
        f"{recent_display}{more_txt}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{footer}"
    )
    return card


async def build_all_accounts_summary_card(session) -> str:
    from executor import executor
    accs = executor.get_all_configured_accounts()
    lines = []
    lines.append("🌐 <b>MULTI-ACCOUNT PORTFOLIO OVERVIEW</b>")
    lines.append("━━━━━━━━━━━━━━━━━━━━━━━━━━")

    for i, acc in enumerate(accs, 1):
        tag = "👑 Mine (Himanshu)" if i == 1 else f"👤 {acc.name}"
        bal_str = await acc.get_wallet_balance_summary(session)
        snap = await _fetch_account_positions_snapshot(acc, session)
        pos = snap["positions"]
        resting = snap["resting_orders"]
        _, summary = await _get_reconciled_telegram_summary(acc, session, floating_pnl_inr=snap.get("total_upnl_inr", 0.0))

        lines.append(f"<b>[{i}] {tag}</b>")
        lines.append(f"  • Active Positions: <b>{len(pos)}</b> | Resting Limits: <b>{len(resting)}</b>")
        lines.append(
            f"  • Profit Above ₹{summary['initial_capital_inr']:,.0f}: <b>{_fmt_inr_tg(summary['net_profit_above_capital_inr'], True)} INR</b> "
            f"(Bank: {_fmt_inr_tg(summary['bank_withdrawn_inr'])}, Fund: {_fmt_inr_tg(summary['funding_balance_inr'])})"
        )
        lines.append(f"  • All-Time Closed Trades: <b>{summary['total_executed']}</b> ({summary['wins']}W-{summary['losses']}L-{summary['breakevens']}BE)")
        if bal_str:
            lines.append(f"  {bal_str}")
        lines.append("──────────────────────────")

    lines.append("<i>Use buttons below to inspect individual account trades &amp; positions.</i>")
    return "\n".join(lines)


async def on_account_filter_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    data = query.data or ""
    
    chat_id = str(update.effective_chat.id)
    acc_idx, is_admin = resolve_user_account_context(chat_id)
    if not (is_admin or acc_idx >= 2 or chat_id == ANUJ_CHAT_ID):
        await query.answer("Access Denied.", show_alert=True)
        return
    await query.answer()
    
    from executor import executor
    import aiohttp
    
    async with aiohttp.ClientSession() as s:
        # Non-admin users: strictly locked to their matched secondary account (Acc 2..10)
        if not is_admin:
            locked_idx = acc_idx if acc_idx >= 2 else 2
            acc = executor.get_account(str(locked_idx)) or executor.primary
            if data.startswith("acc_pos_"):
                view = "pos"
                card = await build_account_positions_card(acc, s, acc_idx=locked_idx, is_admin=False)
            elif data.startswith("acc_trades_"):
                view = "trades"
                card = await build_account_trades_card(acc, s, acc_idx=locked_idx, is_admin=False)
            else:
                view = "front"
                card = await build_front_page_card(acc, s, acc_idx=locked_idx, is_admin=False)

            kb = get_account_keyboard(acc_idx=locked_idx, view=view, is_admin=False)
            try:
                await query.edit_message_text(card, reply_markup=kb, parse_mode="HTML")
            except Exception as e_edit:
                logger.debug(f"Edit message skipped: {e_edit}")
            return

        # Admin (Himanshu)
        if data == "acc_all_summary":
            card = await build_all_accounts_summary_card(s)
            kb = get_account_keyboard(acc_idx=1, view="pos", is_admin=True)
            try:
                await query.edit_message_text(card, reply_markup=kb, parse_mode="HTML")
            except Exception:
                pass
            return
            
        parts = data.split("_")
        # formats: acc_pos_1, acc_trades_2, acc_front_1, acc_refresh_1_front, acc_refresh_2_pos
        view = "front"
        acc_idx = 1
        if len(parts) >= 3:
            action = parts[1]
            if action == "refresh":
                acc_idx = int(parts[2])
                view = parts[3] if len(parts) > 3 else "front"
            elif action in ("pos", "trades", "front"):
                view = action
                acc_idx = int(parts[2])
                
        acc = executor.get_account(str(acc_idx)) or executor.primary
        if view == "trades":
            card = await build_account_trades_card(acc, s, acc_idx=acc_idx, is_admin=True)
        elif view == "pos":
            card = await build_account_positions_card(acc, s, acc_idx=acc_idx, is_admin=True)
        else:
            card = await build_front_page_card(acc, s, acc_idx=acc_idx, is_admin=True)
            
        kb = get_account_keyboard(acc_idx=acc_idx, view=view, is_admin=True)
        try:
            await query.edit_message_text(card, reply_markup=kb, parse_mode="HTML")
        except Exception as e_edit:
            logger.debug(f"Edit message skipped: {e_edit}")


async def cmd_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Sends interactive account switcher & filter menu."""
    msg = update.message
    if not msg:
        return
    chat_id = str(update.effective_chat.id)
    acc_idx, is_admin = resolve_user_account_context(chat_id)
    if not is_admin:
        await cmd_start(update, context)
        return

    import aiohttp
    from executor import executor
    async with aiohttp.ClientSession() as s:
        card = await build_all_accounts_summary_card(s)
        kb = get_account_keyboard(acc_idx=1, view="pos", is_admin=True)
        await msg.reply_text(card, reply_markup=kb, parse_mode="HTML")


async def cmd_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Syncs missing active trades from Admin to secondary accounts."""
    msg = update.message
    if not msg:
        return
    chat_id = str(update.effective_chat.id)
    acc_idx, is_admin = resolve_user_account_context(chat_id)
    if not is_admin:
        await msg.reply_text("⛔ Admin permission required.")
        return

    import aiohttp
    from executor import executor
    from web_dashboard import fetch_live_market_price
    
    target_idx = 2
    target_acc = executor.get_account(str(target_idx))
    if not target_acc or not target_acc.is_configured():
        await msg.reply_text("❌ Secondary account (Anuj Sharma) not configured or disabled.")
        return
        
    await msg.reply_text("🔄 <i>Checking open positions across accounts and synchronizing...</i>", parse_mode="HTML")
    async with aiohttp.ClientSession() as s:
        primary_pos = await executor.primary.get_open_positions(s)
        primary_orders = await executor.primary.get_open_orders(s)
        target_pos = await target_acc.get_open_positions(s)
        target_orders = await target_acc.get_open_orders(s)
        
        target_syms = set()
        for p in target_pos:
            target_syms.add(target_acc.clean_sym(p))
        for o in target_orders:
            target_syms.add(target_acc.clean_sym(o))
            
        synced = []
        for p in primary_pos:
            sym = executor.primary.clean_sym(p)
            if sym in target_syms:
                continue
            qty = abs(float(p.get("quantity") or p.get("holdQty") or p.get("positionAmount") or p.get("amount") or p.get("size") or 0))
            if qty <= 0:
                continue
            pos_dir_raw = str(p.get("positionType") or p.get("positionSide") or p.get("side") or "").upper()
            sig = "SELL" if pos_dir_raw in ("SHORT", "SELL") else "BUY"
            entry = float(p.get("entryPrice") or p.get("price") or 0)
            sl = float(p.get("stopLossPrice") or p.get("stopLoss") or 0)
            tp1 = float(p.get("takeProfitPrice") or p.get("takeProfit") or 0)
            tp2 = float(p.get("takeProfitPrice2") or 0)
            for ord_p in primary_orders:
                if executor.primary.clean_sym(ord_p) != sym:
                    continue
                st_up = str(ord_p.get("subType") or ord_p.get("linkType") or "").upper()
                typ_up = str(ord_p.get("type") or "").upper()
                px_o = float(ord_p.get("stopLossPrice") or ord_p.get("stopPrice") or ord_p.get("price") or 0)
                if px_o <= 0:
                    continue
                if sl <= 0 and ("STOP_LOSS" in st_up or "SL" in st_up or typ_up in ("STOP_MARKET", "STOP_LIMIT", "STOP")):
                    sl = px_o
                elif tp1 <= 0 and (ord_p.get("placeType") == "POSITION" or ord_p.get("reduceOnly")) and typ_up == "LIMIT":
                    tp1 = px_o
            curr_p = await fetch_live_market_price(s, sym)
            use_entry = curr_p if curr_p > 0 else entry
            if sl == 0 or (sig == "BUY" and sl >= use_entry) or (sig == "SELL" and sl <= use_entry):
                sl = use_entry * 1.015 if sig == "SELL" else use_entry * 0.985
            if tp1 == 0 or (sig == "BUY" and tp1 <= use_entry) or (sig == "SELL" and tp1 >= use_entry):
                risk_u = abs(use_entry - sl) or (use_entry * 0.015)
                tp1 = use_entry - 1.5 * risk_u if sig == "SELL" else use_entry + 1.5 * risk_u
            if tp2 == 0:
                tp2 = tp1
            res = await target_acc.execute_signal_trade(s, sym, sig, use_entry, sl, tp1, tp2, aligned_count=4, allow_during_maintenance=True)
            synced.append(f"• <b>{sym}</b> [{sig}]: {res.get('status')} ({res.get('reason', 'OK')})")
            
        if synced:
            await msg.reply_text(f"✅ <b>SYNC COMPLETED for {target_acc.name}!</b>\n\n" + "\n".join(synced), parse_mode="HTML")
        else:
            await msg.reply_text(f"ℹ️ All active positions are already in sync on {target_acc.name}!", parse_mode="HTML")


def _has_paid_telegram_signal_access(chat_id: str) -> bool:
    """Checks SaaS DB fail-closed for active paid signal entitlement (admin always exempt)."""
    cid = str(chat_id or "").strip()
    if cid == ADMIN_CHAT_ID or cid == str(os.getenv("TELEGRAM_CHAT_ID") or "").strip():
        return True
    if os.getenv("SAAS_ENFORCE_SIGNAL_SUBSCRIPTIONS", "true").lower() not in ("1", "true", "yes"):
        return True
    try:
        from saas_db import get_saas_db
        return bool(get_saas_db().has_signal_access_by_telegram(cid))
    except Exception:
        return False


def _is_authorized_legacy_account(chat_id: str, is_admin: bool) -> bool:
    return bool(is_admin or str(chat_id).strip() == ANUJ_CHAT_ID)


async def cmd_trades(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reports all closed trades (purane + naye sab) for specified or authorized account."""
    msg = update.message
    if not msg:
        return
    chat_id = str(update.effective_chat.id)
    acc_idx, is_admin = resolve_user_account_context(chat_id)

    if not _is_authorized_legacy_account(chat_id, is_admin):
        base_url = (os.getenv("PUBLIC_BASE_URL") or "https://alphasniper.up.railway.app").strip().rstrip("/")
        await msg.reply_text(
            f"🔒 <b>Personal Trade Ledger:</b> Open {base_url}/portal to view your own connected Shark Exchange trade ledger (active subscription required).",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    if is_admin and context.args:
        arg = context.args[0].lower()
        acc_idx = 2 if arg in ("2", "anuj", "sharma") else 1
    elif not is_admin:
        acc_idx = 2

    from executor import executor
    import aiohttp
    acc = executor.get_account(str(acc_idx)) or executor.primary
    async with aiohttp.ClientSession() as s:
        card = await build_account_trades_card(acc, s, acc_idx=acc_idx, is_admin=is_admin)
        kb = get_account_keyboard(acc_idx=acc_idx, view="trades", is_admin=is_admin)
        await msg.reply_text(card, reply_markup=kb, parse_mode="HTML")


async def cmd_positions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reports real-time Shark Live Positions & Margins."""
    msg = update.message
    if not msg:
        return
    chat_id = str(update.effective_chat.id)
    acc_idx, is_admin = resolve_user_account_context(chat_id)

    if not _is_authorized_legacy_account(chat_id, is_admin):
        base_url = (os.getenv("PUBLIC_BASE_URL") or "https://alphasniper.up.railway.app").strip().rstrip("/")
        await msg.reply_text(
            f"🔒 <b>Personal Live Trades:</b> Open {base_url}/portal to view your own connected Shark Exchange positions (active subscription required).",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    try:
        from executor import executor
        import aiohttp

        if is_admin and context.args:
            arg = context.args[0].lower()
            if arg in ("all", "overview", "summary"):
                async with aiohttp.ClientSession() as s:
                    card = await build_all_accounts_summary_card(s)
                    kb = get_account_keyboard(acc_idx=1, view="pos", is_admin=True)
                    await msg.reply_text(card, reply_markup=kb, parse_mode="HTML")
                    return
            acc_idx = 2 if arg in ("2", "anuj", "sharma") else 1
        elif not is_admin:
            acc_idx = 2

        acc = executor.get_account(str(acc_idx)) or executor.primary
        async with aiohttp.ClientSession() as s:
            card = await build_account_positions_card(acc, s, acc_idx=acc_idx, is_admin=is_admin)
            kb = get_account_keyboard(acc_idx=acc_idx, view="pos", is_admin=is_admin)
            await msg.reply_text(card, reply_markup=kb, parse_mode="HTML")
    except Exception as e:
        logger.error(f"cmd_positions error: {e}")
        await msg.reply_text(f"⚠️ Error querying positions: {e}")


async def on_user_quick_button_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles any leftover taps from old sticky keyboard buttons by removing it cleanly and routing."""
    msg = update.message
    if not msg or not msg.text:
        return
    text = msg.text.strip()
    if text.startswith("/"):
        return

    chat_id = str(update.effective_chat.id)
    acc_idx, is_admin = resolve_user_account_context(chat_id)
    t_lower = text.lower()
    known_keywords = ("front", "home", "dashboard", "refresh", "live", "position", "active", "profit", "scorecard", "stat", "radar", "coiling", "squeeze", "trade", "history", "ledger", "closed", "filter", "setting", "web", "site", "url", "portfolio", "all account", "overview")
    if any(k in t_lower for k in known_keywords):
        try:
            await msg.reply_text("🧹 <i>Sticky bar removed — use ≡ Menu or card buttons.</i>", reply_markup=ReplyKeyboardRemove(), parse_mode="HTML")
        except Exception:
            pass

    if "front" in t_lower or "home" in t_lower or "dashboard" in t_lower or (t_lower == "🔄 refresh"):
        if not _is_authorized_legacy_account(chat_id, is_admin):
            await cmd_start(update, context)
            return
        from executor import executor
        import aiohttp
        acc = executor.get_account(str(acc_idx)) or executor.primary
        async with aiohttp.ClientSession() as s:
            card = await build_front_page_card(acc, s, acc_idx=acc_idx, is_admin=is_admin)
            kb = get_account_keyboard(acc_idx=acc_idx, view="front", is_admin=is_admin)
            await msg.reply_text(card, reply_markup=kb, parse_mode="HTML")
    elif "live" in t_lower or "position" in t_lower or "active" in t_lower:
        await cmd_positions(update, context)
    elif "profit" in t_lower or "scorecard" in t_lower or "stat" in t_lower:
        await cmd_trades(update, context)
    elif "radar" in t_lower or "coiling" in t_lower or "squeeze" in t_lower:
        await cmd_radar(update, context)
    elif "trade" in t_lower or "history" in t_lower or "ledger" in t_lower or "closed" in t_lower:
        await cmd_trades(update, context)
    elif "filter" in t_lower or "setting" in t_lower:
        await msg.reply_text(
            "⚙️ <b>Signal Filter & Alert Settings:</b>\n\n"
            "Open @Alpha_Crypto_SignalBot to customize your coin watchlists, setups (Crossover/Retest), and star quality!",
            parse_mode="HTML"
        )
    elif "web" in t_lower or "site" in t_lower or "url" in t_lower or "portfolio" in t_lower:
        await cmd_web(update, context)
    elif "all account" in t_lower or "overview" in t_lower:
        if is_admin:
            await cmd_accounts(update, context)
        else:
            await cmd_start(update, context)


async def cmd_web(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Sends personal live web dashboard link."""
    msg = update.message
    if not msg:
        return
    chat_id = str(update.effective_chat.id)
    acc_idx, is_admin = resolve_user_account_context(chat_id)
    if is_admin:
        url = "https://worker-production-e82be7c6.up.railway.app/anuj" if acc_idx == 2 else "https://worker-production-e82be7c6.up.railway.app/"
        title = "ANUJ SHARMA — Personal Live Dashboard" if acc_idx == 2 else "HIMANSHU — AlphaSniper Master Dashboard"
    elif chat_id == ANUJ_CHAT_ID:
        url = "https://worker-production-e82be7c6.up.railway.app/anuj"
        title = "ANUJ SHARMA — Personal Live Dashboard"
    else:
        base_url = (os.getenv("PUBLIC_BASE_URL") or "https://alphasniper.up.railway.app").strip().rstrip("/")
        url = f"{base_url}/portal"
        title = "AlphaSniper SaaS Customer Portal"
    await msg.reply_text(
        f"🌐 <b>{title}</b>\n\n"
        f"🔗 <a href='{url}'>{url}</a>\n\n"
        f"⚡ <i>Direct browser link with real-time live positions, margin balance, resting limit orders, and realized trade ledger!</i>",
        parse_mode="HTML"
    )


async def cmd_radar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reports all active Pre-Squeeze Radars currently on Watchlist (paid signal access only)."""
    msg = update.message
    if not msg:
        return
    chat_id = str(update.effective_chat.id)
    if not _has_paid_telegram_signal_access(chat_id):
        base_url = (os.getenv("PUBLIC_BASE_URL") or "https://alphasniper.up.railway.app").strip().rstrip("/")
        await msg.reply_text(
            f"🔒 <b>Subscription Required:</b> Pre-Squeeze Radar signals stay locked until payment is completed.\n"
            f"📋 Your Chat ID: <code>{chat_id}</code>\n"
            f"👉 Subscribe at {base_url}/#public-pricing and link your Chat ID.",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return
    from state import get_all_active_radars
    radars = get_all_active_radars()
    if not radars:
        await msg.reply_text(
            "📡 <b>PRE-SQUEEZE RADAR (Coiling Watchlist)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "<i>No active coiling setups on the radar right now.</i>\n\n"
            "Scanner evaluates 1H Binance candles every scan loop.\n"
            "As soon as a tight squeeze coil is verified, it will alert here and track for breakout!",
            parse_mode="HTML"
        )
        return

    lines = [
        f"📡 <b>ACTIVE PRE-SQUEEZE RADARS ({len(radars)})</b>",
        "<i>Continuous Breakout & Invalidation Monitoring Active</i>",
        "━━━━━━━━━━━━━━━━━━━━━━"
    ]
    for sym, r in radars.items():
        dir_t = r.get("direction", "BUY")
        icon = "🟢 LONG" if dir_t == "BUY" else "🔴 SHORT"
        sq_type = r.get("squeeze_type", "SQUEEZE")
        trig = float(r.get("trigger_entry", 0.0))
        sl = float(r.get("invalidation_sl", 0.0))
        comp = float(r.get("compression_pct", 0.0))
        score = float(r.get("coiling_score", 0.0))
        tf_l = r.get("tf_label", "1H")
        lines.append(
            f"• <b>{sym}</b> ({tf_l}) [{icon}]\n"
            f"   Setup: {sq_type}\n"
            f"   🎯 Breakout Trigger: <code>{format_price(trig, sym)}</code>\n"
            f"   🛑 Invalidation SL: <code>{format_price(sl, sym)}</code>\n"
            f"   📊 Compression: <code>{comp:.2f}%</code> | Score: <b>{score:.1f}</b>"
        )
    lines.append("━━━━━━━━━━━━━━━━━━━━━━")
    lines.append("💡 <i>Breakout order executes automatically on 1H candle confirmation, OR failure alert is dispatched!</i>")
    await msg.reply_text("\n".join(lines), parse_mode="HTML")


async def on_any_channel_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Catches any message posted in any channel and prints it to the console loudly."""
    if update.channel_post:
        chat = update.channel_post.chat
        print(f"\n\n🔥🔥🔥 CHANNEL DETECTED 🔥🔥🔥")
        print(f"NAME: {chat.title}")
        print(f"ID: {chat.id}")
        print(f"🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥\n\n")
        logging.getLogger("telegram_bot").error(f"CHANNEL DETECTED: {chat.title} -> {chat.id}")

async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command in main bot: deletes message across all users and channels."""
    user_id = str(update.effective_user.id if update.effective_user else "")
    from config import TELEGRAM_CHAT_ID
    admin_id = str(TELEGRAM_CHAT_ID or "771305593")
    if user_id != admin_id:
        return

    import message_sync
    if update.message and update.message.reply_to_message:
        replied_mid = update.message.reply_to_message.message_id
        try:
            await update.message.reply_to_message.delete()
        except Exception:
            pass
        try:
            await update.message.delete()
        except Exception:
            pass
        found = await message_sync.delete_by_admin_message_id(replied_mid)
        if not found:
            await message_sync.delete_last_n_broadcasts(1)
        return

    count = 1
    if context.args and context.args[0].isdigit():
        count = int(context.args[0])
    try:
        await update.message.delete()
    except Exception:
        pass
    await message_sync.delete_last_n_broadcasts(count)


async def cmd_stop_bot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command: Immediately stops all bots, scanners, and channels."""
    user_id = str(update.effective_user.id if update.effective_user else "")
    from config import TELEGRAM_CHAT_ID
    admin_id = str(TELEGRAM_CHAT_ID or "771305593")
    if user_id != admin_id:
        return
    with open("STOP_BOT.flag", "w") as f:
        f.write("STOPPED via Telegram /stop at " + datetime.now(timezone.utc).isoformat())
    await update.message.reply_text("🛑 <b>EMERGENCY STOP TRIGGERED</b>\n\nAll scanners, trades, and channels have been immediately stopped and frozen!\n\nTo resume, send /startbot", parse_mode="HTML")


# ── CHANNEL MEMBERSHIP & KICK/BAN ADMIN MANAGEMENT ───────────────────

async def cmd_channels(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command to list and manage members across EMA Cross, EMA Signal Scanner, and Alpha."""
    user_id = str(update.effective_user.id if update.effective_user else "")
    from config import TELEGRAM_CHAT_ID
    admin_id = str(TELEGRAM_CHAT_ID or "771305593").strip()
    if user_id != admin_id:
        return

    try:
        await channel_manager.sync_channel_admins(context.bot)
    except Exception:
        pass

    import admin_panel
    text, kb = admin_panel.build_admin_overview()
    await update.message.reply_text(text, reply_markup=kb, parse_mode="HTML")


async def cmd_kick_or_ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command: /kick <scanner|cross> <user_id> or /banchannel <scanner|cross> <user_id>"""
    user_id = str(update.effective_user.id if update.effective_user else "")
    from config import TELEGRAM_CHAT_ID
    admin_id = str(TELEGRAM_CHAT_ID or "771305593").strip()
    if user_id != admin_id:
        return

    args = context.args
    if len(args) < 2:
        await update.message.reply_text(
            "ℹ️ <b>Channel Member Control Usage:</b>\n\n"
            "• <code>/kick &lt;scanner|cross&gt; &lt;user_id&gt;</code> &mdash; Kick user from channel\n"
            "• <code>/banchannel &lt;scanner|cross&gt; &lt;user_id&gt;</code> &mdash; Ban user from channel\n\n"
            "<i>💡 Type <code>/channels</code> to see all members with 1-click kick options next to their names.</i>",
            parse_mode="HTML"
        )
        return

    ch_target = args[0].lower().strip()
    target_uid = args[1].strip()
    cmd_name = (update.message.text or "").split()[0].lower()
    is_ban = "ban" in cmd_name

    ch_id = "-1004332146822" if "scan" in ch_target or "4332146822" in ch_target else "-1004463573705"
    ch_title = channel_manager.CHANNELS.get(ch_id, "Channel")

    if is_ban:
        ok, res = await channel_manager.ban_channel_member(context.bot, ch_id, target_uid)
        act_text = "PERMANENTLY BANNED"
    else:
        ok, res = await channel_manager.kick_channel_member(context.bot, ch_id, target_uid)
        act_text = "KICKED / REMOVED"

    if ok:
        await update.message.reply_text(
            f"✅ User <code>{target_uid}</code> has been <b>{act_text}</b> from <b>{ch_title}</b>.",
            parse_mode="HTML"
        )
    else:
        await update.message.reply_text(
            f"⚠️ Failed to remove user <code>{target_uid}</code> from <b>{ch_title}</b>:\n<code>{res}</code>",
            parse_mode="HTML"
        )


async def cmd_quick_channel_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles 1-tap commands like /rm_scan_12345, /ban_cross_12345, /unban_alpha_12345 directly."""
    user_id = str(update.effective_user.id if update.effective_user else "")
    from config import TELEGRAM_CHAT_ID
    admin_id = str(TELEGRAM_CHAT_ID or "771305593").strip()
    if user_id != admin_id:
        return

    text = (update.message.text or "").strip()
    if not text.startswith("/"):
        return

    import re
    import admin_panel

    match = re.match(r"^/(rm|ban|unban)_(scan|scanner|cross|alpha)_(\d+)", text)
    if match:
        act_verb, platform, target_uid = match.groups()
        plat = "scan" if "scan" in platform else platform
        act_key = f"{act_verb}_{plat}"
        ok, res_msg = await admin_panel.execute_action(context.bot, act_key, target_uid)
        status_emoji = "✅" if ok else "⚠️"
        await update.message.reply_text(f"{status_emoji} <b>{res_msg}</b>", parse_mode="HTML")
        return

    parts = text[1:].split("_")
    if len(parts) == 3:
        act, ch_alias, uid = parts[0].lower(), parts[1].lower(), parts[2].strip()
        ch_id = "-1004332146822" if "scan" in ch_alias else "-1004463573705"
        ch_title = channel_manager.CHANNELS.get(ch_id, "Channel")
        if act == "kick":
            ok, res = await channel_manager.kick_channel_member(context.bot, ch_id, uid)
            act_text = "KICKED"
        else:
            ok, res = await channel_manager.ban_channel_member(context.bot, ch_id, uid)
            act_text = "PERMANENTLY BANNED"
        status_emoji = "✅" if ok else "⚠️"
        await update.message.reply_text(f"{status_emoji} User <code>{uid}</code> <b>{act_text}</b> from <b>{ch_title}</b>.", parse_mode="HTML")


async def on_channel_member_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    from config import TELEGRAM_CHAT_ID
    admin_id = str(TELEGRAM_CHAT_ID or "771305593").strip()
    user_id = str(update.effective_user.id if update.effective_user else "")

    if user_id != admin_id:
        await query.answer("Access Denied.", show_alert=True)
        return
    await query.answer()

    if data.startswith("act_"):
        user_id = str(update.effective_user.id if update.effective_user else "")
        from config import TELEGRAM_CHAT_ID
        admin_id = str(TELEGRAM_CHAT_ID or "771305593").strip()
        if user_id != admin_id:
            await query.answer("Access Denied.", show_alert=True)
            return

        import admin_panel
        if data == "act_refresh" or data == "act_back_users":
            text, kb = admin_panel.build_admin_overview()
            await query.edit_message_text(text, reply_markup=kb, parse_mode="HTML")
            return

        if data == "act_view_banned":
            text, kb = admin_panel.build_banned_users_overview()
            await query.edit_message_text(text, reply_markup=kb, parse_mode="HTML")
            return

        if data.startswith("act_user_"):
            target_uid = data.replace("act_user_", "").strip()
            text, kb = admin_panel.build_user_action_menu(target_uid)
            await query.edit_message_text(text, reply_markup=kb, parse_mode="HTML")
            return

        parts = data.split("_")
        if len(parts) >= 4:
            act_key = f"{parts[1]}_{parts[2]}"
            target_uid = parts[3]
            ok, res_msg = await admin_panel.execute_action(context.bot, act_key, target_uid)
            await query.answer(res_msg, show_alert=True)
            text, kb = admin_panel.build_user_action_menu(target_uid)
            status_emoji = "✅" if ok else "⚠️"
            await query.edit_message_text(f"{status_emoji} <b>{res_msg}</b>\n\n" + text, reply_markup=kb, parse_mode="HTML")
            return


    if data == "ch_sync":
        await channel_manager.sync_channel_admins(context.bot)
        await query.answer("Channel admins synced successfully!", show_alert=True)
        return

    parts = data.split("_")
    if len(parts) >= 4:
        act, ch_alias, uid = parts[1], parts[2], parts[3]
        ch_id = "-1004332146822" if "scan" in ch_alias else "-1004463573705"
        ch_title = channel_manager.CHANNELS.get(ch_id, "Channel")

        if act == "k":
            ok, res = await channel_manager.kick_channel_member(context.bot, ch_id, uid)
            act_text = "Kicked"
        else:
            ok, res = await channel_manager.ban_channel_member(context.bot, ch_id, uid)
            act_text = "Banned"

        if ok:
            await query.edit_message_text(
                f"✅ User <code>{uid}</code> has been <b>{act_text}</b> from <b>{ch_title}</b>.",
                parse_mode="HTML"
            )
        else:
            await query.answer(f"Failed: {res}", show_alert=True)


async def on_channel_chat_member_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Real-time listener for users joining, leaving, or being promoted in channels."""
    result = update.chat_member
    if not result:
        return
    chat_id = str(result.chat.id)
    if chat_id not in channel_manager.CHANNELS:
        return
    u = result.new_chat_member.user
    if u.is_bot:
        return
    status = result.new_chat_member.status
    channel_manager.track_member_update(
        chat_id=chat_id,
        user_id=str(u.id),
        username=u.username,
        first_name=u.first_name,
        status=status
    )

async def cmd_resume_bot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin command: Resumes bots."""
    user_id = str(update.effective_user.id if update.effective_user else "")
    from config import TELEGRAM_CHAT_ID
    admin_id = str(TELEGRAM_CHAT_ID or "771305593")
    if user_id != admin_id:
        return
    if os.path.exists("STOP_BOT.flag"):
        try:
            os.remove("STOP_BOT.flag")
        except Exception:
            pass
    await update.message.reply_text("✅ <b>BOT RESUMED</b>\n\nSTOP_BOT lock cleared. Scanners are active.", parse_mode="HTML")


def get_application() -> Application:
    """Returns singleton Application instance configured with interactive handlers."""
    global _app_instance
    if _app_instance is None:
        _app_instance = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
        
        from telegram.ext import MessageHandler, filters, ChatMemberHandler
        
        # Core bot command handlers
        _app_instance.add_handler(CommandHandler(["start", "help", "status", "menu", "front", "dashboard"], cmd_start))
        _app_instance.add_handler(CommandHandler(["accounts", "account"], cmd_accounts))
        _app_instance.add_handler(CommandHandler(["trades", "trade", "history", "closed", "ledger"], cmd_trades))
        _app_instance.add_handler(CommandHandler(["sync", "syncaccounts", "copysync"], cmd_sync))
        _app_instance.add_handler(CommandHandler(["setchannel", "linkchannel"], cmd_setchannel))
        _app_instance.add_handler(CommandHandler(["today", "report", "stats"], cmd_today))
        _app_instance.add_handler(CommandHandler(["getid", "channelid", "id"], cmd_getid))
        _app_instance.add_handler(CommandHandler(["positions", "paper", "wallet"], cmd_positions))
        _app_instance.add_handler(CommandHandler(["del", "delete", "purge"], cmd_delete))
        _app_instance.add_handler(CommandHandler(["stop", "kill", "halt", "pause"], cmd_stop_bot))
        _app_instance.add_handler(CommandHandler(["startbot", "resume", "resumebot"], cmd_resume_bot))
        _app_instance.add_handler(CommandHandler(["radar", "radars", "coiling", "squeezes"], cmd_radar))
        _app_instance.add_handler(CommandHandler(["web", "site", "dashboardlink", "link", "url", "portfolio"], cmd_web))

        # Account Filter Callback Handler (Seamless multi-account toggling)
        _app_instance.add_handler(CallbackQueryHandler(on_account_filter_callback, pattern=r"^acc_"))

        # Channel member management handlers
        _app_instance.add_handler(CommandHandler(["admin", "users", "channels", "channelusers", "channelmembers", "members"], cmd_channels))
        _app_instance.add_handler(MessageHandler(filters.Regex(r"^/(rm|ban|unban)_(scan|scanner|cross|alpha)_\d+"), cmd_quick_channel_action))
        _app_instance.add_handler(CommandHandler(["kick", "kickchannel", "removechanneluser", "banchannel"], cmd_kick_or_ban))
        _app_instance.add_handler(MessageHandler(filters.Regex(r"^/(kick|ban)_(scanner|cross)_\d+"), cmd_quick_channel_action))
        _app_instance.add_handler(CallbackQueryHandler(on_channel_member_callback, pattern=r"^(act_|ch_)"))
        _app_instance.add_handler(ChatMemberHandler(on_channel_chat_member_update, ChatMemberHandler.CHAT_MEMBER))

        _app_instance.add_handler(MessageHandler(filters.FORWARDED, on_forwarded_message))
        _app_instance.add_handler(MessageHandler(filters.ChatType.CHANNEL, on_any_channel_message))
        
        # User persistent keyboard button taps (Private DM)
        _app_instance.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, on_user_quick_button_text))

        # Auto-detect channel posts and membership updates
        _app_instance.add_handler(MessageHandler(filters.ALL, on_channel_activity))
        _app_instance.add_handler(ChatMemberHandler(on_channel_activity))
        
    return _app_instance

async def start_telegram_bot_service():
    """Starts the Telegram application polling service asynchronously."""
    app = get_application()
    logger.info("Initializing Telegram Interactive Bot Application...")
    await app.initialize()
    await app.start()

    # Configure permanent Telegram [Menu] button and chat-scoped commands
    try:
        from telegram import BotCommand, BotCommandScopeChat, MenuButtonCommands
        admin_commands = [
            BotCommand("start", "🏠 Front Page Dashboard"),
            BotCommand("positions", "🟢 Live Active Trades"),
            BotCommand("trades", "📜 Closed Trades Ledger"),
            BotCommand("radar", "📡 Active Pre-Squeeze Radars"),
            BotCommand("web", "🌐 Personal Web Dashboard"),
            BotCommand("accounts", "💼 Account Overview"),
            BotCommand("today", "📊 Today's Signals Summary"),
            BotCommand("help", "ℹ️ Help & Status"),
        ]
        client_commands = [
            BotCommand("start", "🏠 Front Page Dashboard"),
            BotCommand("positions", "🟢 Live Active Trades"),
            BotCommand("trades", "📜 Closed Trades Ledger"),
            BotCommand("web", "🌐 Personal Web Dashboard"),
            BotCommand("help", "ℹ️ Help & Status"),
        ]
        await app.bot.set_my_commands(client_commands)
        await app.bot.set_my_commands(client_commands, scope=BotCommandScopeChat(chat_id=1010973596))
        await app.bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=771305593))
        await app.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        await app.bot.set_chat_menu_button(chat_id=1010973596, menu_button=MenuButtonCommands())
        await app.bot.set_chat_menu_button(chat_id=771305593, menu_button=MenuButtonCommands())
        logger.info("Permanent Telegram Menu button & scoped commands registered for @Ema_signals_alerts_bot")
    except Exception as e_cmd:
        logger.warning(f"Could not set permanent bot commands: {e_cmd}")

    await app.updater.start_polling(
        allowed_updates=["message", "channel_post", "my_chat_member", "chat_member", "callback_query"],
        drop_pending_updates=False
    )
    logger.info("Telegram Interactive Bot Polling STARTED (commands & interactive filters active).")

async def stop_telegram_bot_service():
    """Stops the Telegram application polling service cleanly."""
    global _app_instance
    if _app_instance:
        logger.info("Stopping Telegram Interactive Bot Service...")
        try:
            if _app_instance.updater and _app_instance.updater.is_running:
                await _app_instance.updater.stop()
            if _app_instance.is_running:
                await _app_instance.stop()
                await _app_instance.shutdown()
        except Exception as e:
            logger.error(f"Error stopping Telegram application: {e}")
        logger.info("Telegram Bot Service STOPPED.")


# ── STAGE 1: PRE-SQUEEZE RADAR BROADCAST (WATCHLIST COILING WITH PROPER TICKS) ──

async def send_pre_squeeze_radar_alert(radar_data: dict):
    """
    Sends an institutional Stage 1: Watchlist Coiling notification with verified ticks.
    Broadcasts to EMA Scanner Channel, Admin DM, and Filter Bot subscribers.
    Preserves EMA Crossover Channel for trade entries only.
    """
    symbol = radar_data.get("symbol", "")
    direction = str(radar_data.get("direction", "BUY")).upper()
    squeeze_type = radar_data.get("squeeze_type", "SHORT SQUEEZE")
    funding_pct = float(radar_data.get("funding_pct", 0.0))
    oi_change_1h = float(radar_data.get("oi_change_1h", 0.0))
    compression_pct = float(radar_data.get("compression_pct", 0.0))
    vol_24h_usd = float(radar_data.get("vol_24h_usd", 0.0))
    ttm_squeeze = bool(radar_data.get("ttm_squeeze", False))
    bb_width = float(radar_data.get("bb_width", 0.0))
    trigger_entry = float(radar_data.get("trigger_entry", 0.0))
    invalidation_sl = float(radar_data.get("invalidation_sl", 0.0))
    tf_states = radar_data.get("tf_states") or {}

    from fetcher import get_market_session_info
    session_info = radar_data.get("session_info") or get_market_session_info()
    session_tag = session_info.get("tag", "🌐 Global Session")

    display_sym = format_display_symbol(symbol)
    status_icon = "🚀" if direction == "BUY" else "🩸"
    
    if direction == "BUY":
        direction_tag = "SHORT SQUEEZE COILING"
        action_plan = "🟢 Preparing BUY / LONG when Breakout Trigger breaks"
        mechanism = "Trapped shorts paying funding under resistance. Breakout will trigger forced short coverings & liquidations (violently driving price upward)!"
        funding_tag = "Trapped Shorts"
    else:
        direction_tag = "LONG SQUEEZE COILING"
        action_plan = "🔴 Preparing SELL / SHORT when Breakdown Trigger breaks"
        mechanism = "Trapped longs paying funding above support. Breakdown will trigger forced long liquidations (cascading price downward)!"
        funding_tag = "Trapped Longs"

    oi_sign = "+" if oi_change_1h >= 0 else ""
    vol_str = f"${vol_24h_usd/1e6:.1f}M" if vol_24h_usd >= 1e6 else f"${vol_24h_usd:,.0f}"
    ttm_tag = "TTM Squeeze ON (BB inside Keltner)" if ttm_squeeze else f"BB Width Pinch ({bb_width:.2f}%)"

    h1_st = str(tf_states.get("1H", "Neutral")).capitalize()
    h4_st = str(tf_states.get("4H", "Neutral")).capitalize()
    i_1h = "🟢" if h1_st == "Bullish" else ("🔴" if h1_st == "Bearish" else "⚪")
    i_4h = "🟢" if h4_st == "Bullish" else ("🔴" if h4_st == "Bearish" else "⚪")

    sq_tf = radar_data.get("tf_label", "1H")
    text = (
        f"📡 <b>PRE-SQUEEZE RADAR (Coiling Watchlist)</b>\n"
        f"⚠️ <i>[WATCHLIST RADAR ONLY — NO AUTO-ORDER SUBMITTED YET]</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🪙 <b>Pair:</b> <code>{display_sym}</code> ({sq_tf} Base)\n"
        f"⚡ <b>Setup:</b> {status_icon} <b>{direction_tag}</b>\n"
        f"🎯 <b>Planned Trade:</b> <b>{action_plan}</b>\n\n"
        f"🧲 <b>Market Dynamic:</b>\n"
        f"<i>{mechanism}</i>\n\n"
        f"📋 <b>Institutional Coiling Checklist:</b>\n"
        f"✅ <b>[1] Active Market:</b> Liquid (24h Vol {vol_str} &gt; $2.5M)\n"
        f"✅ <b>[2] Range Compression:</b> <code>{compression_pct:.2f}%</code> (Tight Coiling)\n"
        f"✅ <b>[3] Volatility Pinch:</b> {ttm_tag}\n"
        f"✅ <b>[4] Smart Money OI:</b> <code>{oi_sign}{oi_change_1h:.1f}%</code> (1H Accumulation)\n"
        f"✅ <b>[5] Leverage Bias:</b> <code>{funding_pct:+.4f}%</code> ({funding_tag})\n"
        f"✅ <b>[6] Trend Alignment:</b> {i_1h} 1H {h1_st} | {i_4h} 4H {h4_st}\n\n"
        f"🎯 <b>Action Trigger Levels:</b>\n"
        f"{'🟢' if direction == 'BUY' else '🔴'} <b>{'Breakout' if direction == 'BUY' else 'Breakdown'} Trigger:</b> <code>{format_price(trigger_entry, symbol)}</code>\n"
        f"🛑 <b>Base Invalidation (SL):</b> <code>{format_price(invalidation_sl, symbol)}</code>\n\n"
        f"💡 <b>Execution Strategy:</b>\n"
        f"⚠️ <b>Status:</b> Watching only (Stage 1). No order placed on Shark Exchange yet.\n"
        f"Trade order will execute automatically as soon as the 1H candle confirms a clean breakout beyond <code>{format_price(trigger_entry, symbol)}</code> with whale CVD buying!\n"
        f"━━━━━━━━━━━━━━━━━━━━━━"
    )

    EMA_SCANNER_CHANNEL = "-1004332146822"
    from config import TELEGRAM_CHAT_ID
    admin_id = str(TELEGRAM_CHAT_ID or "771305593")

    # Send to Scanner Channel (Admin receives via Filter Bot dispatch below, preventing duplicate notification)
    try:
        await send_text_to_chat(EMA_SCANNER_CHANNEL, text)
    except Exception as e:
        logger.error(f"Failed to dispatch radar alert to {EMA_SCANNER_CHANNEL}: {e}")

    try:
        from filter_bot import dispatch_filtered_alert
        f_alert_data = {
            "symbol": symbol,
            "tf_label": radar_data.get("tf_label", "1H"),
            "signal": direction,
            "is_squeeze": True,
            "is_dedicated_squeeze": True,
            "cross_type": "Pre-Squeeze Radar",
            "aligned_count": 4
        }
        await dispatch_filtered_alert(f_alert_data, text)
    except Exception as e_f:
        logger.error(f"Error dispatching radar to filter subscribers: {e_f}")


async def send_radar_status_update(radar_data: dict, status: str, reason: str, candle_close: float = None):
    """
    Broadcasts a real-time status update when an active Pre-Squeeze Radar setup:
    1. FAILS (Fakeout wick rejection / lack of volume / CVD selling into breakout)
    2. INVALIDATES (Price breaches the invalidation SL structure level)
    3. EXPIRES (Coiling window elapsed without breakout)

    Suppresses Telegram status blasts for silent background-only radars (is_broadcast=False)
    that were never alerted to users.
    """
    symbol = radar_data.get("symbol", "")
    if not radar_data.get("is_broadcast"):
        logger.debug(f"Suppressing radar {status} alert for background-only symbol {symbol} (never broadcast)")
        return
    direction = str(radar_data.get("direction", "BUY")).upper()
    trigger_entry = float(radar_data.get("trigger_entry", 0.0))
    invalidation_sl = float(radar_data.get("invalidation_sl", 0.0))
    sq_tf = radar_data.get("tf_label", "1H")
    display_sym = format_display_symbol(symbol)

    direction_tag = "SHORT SQUEEZE" if direction == "BUY" else "LONG SQUEEZE"

    if status == "FAILED":
        header = "⚠️ <b>PRE-SQUEEZE RADAR: BREAKOUT FAILED (Rejection)</b>"
        icon = "❌"
        action_note = "<b>Capital Protection Guard:</b>\nBreakout conditions rejected. No order placed on Shark Exchange. Safe!"
        levels_str = (
            f"🎯 <b>Breakout Trigger:</b> <code>{format_price(trigger_entry, symbol)}</code>\n"
            f"📉 <b>Candle Close:</b> <code>{format_price(candle_close or trigger_entry, symbol)}</code>\n"
        )
    elif status == "INVALIDATED":
        header = "🛑 <b>PRE-SQUEEZE RADAR: SETUP INVALIDATED</b>"
        icon = "🛑"
        action_note = "<b>Watchlist Action:</b>\nCoiling structure collapsed. Radar removed from watchlist. Zero trade taken!"
        levels_str = (
            f"🛑 <b>Invalidation Level:</b> <code>{format_price(invalidation_sl, symbol)}</code>\n"
            f"📉 <b>Breached Price:</b> <code>{format_price(candle_close or invalidation_sl, symbol)}</code>\n"
        )
    else:  # EXPIRED
        header = "⏱️ <b>PRE-SQUEEZE RADAR: TIMED OUT / EXPIRED</b>"
        icon = "⏳"
        action_note = "<b>Watchlist Action:</b>\nConsolidation lost momentum after 4 hours without breakout. Symbol removed from active radar."
        levels_str = (
            f"🎯 <b>Untriggered Level:</b> <code>{format_price(trigger_entry, symbol)}</code>\n"
        )

    text = (
        f"{header}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🪙 <b>Pair:</b> <code>{display_sym}</code> ({sq_tf})\n"
        f"⚡ <b>Setup:</b> {direction_tag}\n"
        f"{levels_str}\n"
        f"{icon} <b>Diagnostic:</b>\n"
        f"<i>{reason}</i>\n\n"
        f"🛡️ {action_note}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━"
    )

    EMA_SCANNER_CHANNEL = "-1004332146822"
    from config import TELEGRAM_CHAT_ID
    admin_id = str(TELEGRAM_CHAT_ID or "771305593")

    # Send to Scanner Channel
    try:
        await send_text_to_chat(EMA_SCANNER_CHANNEL, text)
    except Exception as e:
        logger.error(f"Failed to dispatch radar status update to {EMA_SCANNER_CHANNEL}: {e}")

    # Always ensure Admin receives it directly
    try:
        if admin_id and admin_id != EMA_SCANNER_CHANNEL:
            await send_text_to_chat(admin_id, text)
    except Exception as e:
        logger.error(f"Failed to dispatch radar status update to Admin DM {admin_id}: {e}")

    # Dispatch to Filter Bot subscribers
    try:
        from filter_bot import dispatch_filtered_alert
        f_alert_data = {
            "symbol": symbol,
            "tf_label": sq_tf,
            "signal": direction,
            "is_squeeze": True,
            "is_dedicated_squeeze": True,
            "cross_type": f"Pre-Squeeze Radar ({status})",
            "aligned_count": 4
        }
        await dispatch_filtered_alert(f_alert_data, text)
    except Exception as e_f:
        logger.error(f"Error dispatching radar update to filter subscribers: {e_f}")


async def send_circuit_breaker_alert(paused_until_ts: float, streak_count: int, trigger_symbol: str = "", pause_minutes: int = 120) -> None:
    """
    Sends high-priority Telegram alert when max consecutive SLs/BEs (default 5 in a row) occur,
    pausing trading for 2 hours (120 minutes).
    """
    try:
        import zoneinfo
        tz_ist = zoneinfo.ZoneInfo("Asia/Kolkata")
    except Exception:
        tz_ist = timezone(timedelta(hours=5, minutes=30))
    
    resume_dt = datetime.fromtimestamp(paused_until_ts, tz=tz_ist)
    resume_str = resume_dt.strftime("%d %b, %I:%M %p IST")
    mins = max(1, int(pause_minutes or 120))
    if mins % 60 == 0:
        hrs = mins // 60
        dur_label = f"{hrs} HOUR{'S' if hrs != 1 else ''} ({mins} MIN)"
    else:
        dur_label = f"{mins} MIN"

    sym_txt = f"🪙 Trigger Coin: <b>{trigger_symbol}</b>\n" if trigger_symbol else ""
    msg = (
        f"🚨 <b>RISK CIRCUIT BREAKER TRIGGERED</b> 🚨\n\n"
        f"⚠️ <b>{int(streak_count)} Consecutive Stop Losses Hit!</b>\n"
        f"{sym_txt}"
        f"🛑 Consecutive SL/BE Streak: <b>{int(streak_count)}/5 Trades</b>\n\n"
        f"⏸️ <b>TRADING IS PAUSED FOR {dur_label}</b>\n"
        f"⏰ Trading Resumes At: <code>{resume_str}</code>\n\n"
        f"🛡️ <i>Capital Preservation Shield: All new scanner entries, crossovers, and breakout limit orders are paused for {mins} minutes (BE exits count toward the streak; only genuine TP wins reset). Active positions remain protected by exchange TP/SL brackets.</i>"
    )
    try:
        await send_text_alert(msg)
    except Exception as e:
        logger.error(f"Failed to send circuit breaker alert: {e}")


def build_market_inactivity_message(diag: dict = None) -> str:
    """
    Builds a clear, data-backed Telegram update explaining why no trade executed
    over an extended quiet market period (2.5h+) and confirming nonstop scanning.
    """
    import html as _html
    from market_cache import summarize_market_regime_snapshot
    from indicators import get_btc_shock_context
    from state import get_all_active_radars, is_trading_paused, get_circuit_breaker_status

    diag = diag or {}
    idle_secs = max(0.0, float(diag.get("idle_secs") or 9000.0))
    idle_hrs = int(idle_secs // 3600)
    idle_mins = int((idle_secs % 3600) // 60)
    idle_disp = f"{idle_hrs}h {idle_mins}m" if idle_hrs > 0 else f"{idle_mins}m"

    scans_completed = int(diag.get("scans_completed") or 0)
    pairs_scanned = int(diag.get("pairs_scanned") or 0)
    open_pos_cnt = int(diag.get("active_open_positions") or 0)
    rej_counts = diag.get("rejection_counts") or {}
    samples = diag.get("recent_samples") or []

    regime = summarize_market_regime_snapshot()
    shock_ctx = get_btc_shock_context()
    is_cb_paused, cb_rem_secs, _ = is_trading_paused()
    cb_state = get_circuit_breaker_status()
    active_radars = get_all_active_radars() or {}

    reasons = []
    if is_cb_paused:
        reasons.append(
            f"<b>Risk Circuit Breaker Pause:</b> {int(cb_state.get('consecutive_sl_count', 5))} consecutive SLs hit — "
            f"1-hour capital shield active ({cb_rem_secs / 60:.0f}m left until resume)."
        )

    if shock_ctx.get("active"):
        shock_dir = _html.escape(str(shock_ctx.get("direction") or "HIGH VOL"), quote=False)
        if shock_ctx.get("is_clean_cascade"):
            reasons.append(
                f"<b>BTC Volatility Shock ({shock_dir} Cascade):</b> Altcoins capped under strict exposure shield to prevent multi-SL whipsaws."
            )
        else:
            reasons.append(
                f"<b>BTC Choppy Volatility Shock ({shock_ctx.get('remaining_min', 0):.0f}m left):</b> Altcoin execution paused to avoid whipsaw stop-losses."
            )

    btc_tfs = regime.get("btc_trends") or {}
    total_cached = int(regime.get("total_coins") or 0)
    split_cnt = int(regime.get("htf_split_count") or 0)
    aligned_cnt = int(regime.get("aligned_3star_count") or 0)
    ob_cnt = int(regime.get("overbought_count") or 0)
    os_cnt = int(regime.get("oversold_count") or 0)
    chop_cnt = int(regime.get("choppy_adx_count") or 0)

    if total_cached > 0:
        btc_1h = _html.escape(str(btc_tfs.get("1H", "?")), quote=False)
        btc_4h = _html.escape(str(btc_tfs.get("4H", "?")), quote=False)
        btc_1d = _html.escape(str(btc_tfs.get("1D", "?")), quote=False)
        if btc_1h != "?" or btc_4h != "?":
            reasons.append(
                f"<b>BTC Structure Split:</b> 1H <code>{btc_1h}</code> vs 4H <code>{btc_4h}</code> / 1D <code>{btc_1d}</code> "
                f"— opposing higher timeframes."
            )
        if split_cnt > 0:
            reasons.append(
                f"<b>HTF Counter-Trend Market:</b> <code>{split_cnt}/{total_cached}</code> scanned pairs show conflicting timeframes "
                f"(only <code>{aligned_cnt}</code> coin(s) cleanly 3★ aligned)."
            )
        ext_parts = []
        if ob_cnt > 0:
            ext_parts.append(f"<code>{ob_cnt}</code> overbought (RSI&gt;62)")
        if os_cnt > 0:
            ext_parts.append(f"<code>{os_cnt}</code> oversold (RSI&lt;38)")
        if chop_cnt > 0:
            ext_parts.append(f"<code>{chop_cnt}</code> low-trend chop (ADX&lt;20)")
        if ext_parts:
            reasons.append(f"<b>Overextended / Choppy Zone:</b> {', '.join(ext_parts)}.")

    rej_labels = []
    if rej_counts.get("low_stars"):
        rej_labels.append(f"{rej_counts['low_stars']} setup(s) &lt; 3★ alignment")
    if rej_counts.get("rsi_or_score"):
        rej_labels.append(f"{rej_counts['rsi_or_score']} blocked by extended RSI / AI Score &lt;= 77")
    if rej_counts.get("btc_gate"):
        rej_labels.append(f"{rej_counts['btc_gate']} blocked by BTC Micro-Gate")
    if rej_counts.get("funding_shield"):
        rej_labels.append(f"{rej_counts['funding_shield']} blocked by crowded Funding Rate")
    if rej_counts.get("risk_cap"):
        rej_labels.append(f"{rej_counts['risk_cap']} capped by risk shield")

    if rej_labels:
        sample_txt = ""
        if samples:
            safe_samples = ", ".join(_html.escape(str(s), quote=False) for s in samples[:3])
            sample_txt = f" <i>(e.g. {safe_samples})</i>"
        reasons.append(f"<b>Quality Filters Active:</b> {', '.join(rej_labels)}{sample_txt}.")
    elif not is_cb_paused and not shock_ctx.get("active"):
        reasons.append(
            "<b>No Clean Crossovers / Breakouts:</b> Market is consolidating with zero fresh high-conviction EMA crosses, "
            "1H Squeeze breakouts, or 15M Runaway momentum."
        )

    if len(active_radars) > 0:
        reasons.append(
            f"<b>Coiling Watchlist Active:</b> Tracking <code>{len(active_radars)}</code> 1H Pre-Squeeze setup(s) waiting for volume breakout."
        )

    reason_bullets = "\n".join(f"• {r}" for r in reasons[:6])
    pairs_disp = pairs_scanned or total_cached or "all Top 25+ Crypto &amp; Commodities"
    scan_line = (
        f"Actively scanning <b>{pairs_disp} pairs</b> every second "
        f"(<code>{scans_completed}</code> full scans completed cleanly)."
        if scans_completed > 0
        else f"Actively scanning <b>{pairs_disp} pairs</b> continuously every few seconds."
    )
    pos_line = f"\n📌 <b>Live Open Positions:</b> <code>{open_pos_cnt}</code> active position(s) managed by TP/SL monitor." if open_pos_cnt > 0 else ""

    return (
        f"📡 <b>LIVE MARKET SCANNER UPDATE: NO NEW TRADES ({idle_disp})</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⏳ <b>Quiet Window:</b> No trade triggered in the last <b>{idle_disp}</b>\n"
        f"🔍 <b>Engine Status:</b> {scan_line}{pos_line}\n\n"
        f"📉 <b>Why Market Is Currently Unfavorable:</b>\n"
        f"{reason_bullets}\n\n"
        f"🛡️ <b>Strict Quality Protection:</b>\n"
        f"We only execute clean <b>3★–4★ aligned</b> setups, verified <b>1H Squeeze Breakouts</b>, or <b>15M Runaway Momentum</b> — "
        f"protecting capital from low-probability counter-trend traps.\n\n"
        f"✅ <i>Scanner is running nonstop every second. As soon as favorable market alignment confirms, live trades &amp; alerts will resume automatically!</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )


async def send_market_inactivity_notice(diag: dict = None) -> list:
    """
    Broadcasts the market inactivity/unfavorable-conditions notice to all users:
    - EMA Cross & EMA Scanner Telegram channels
    - Master Admin & all configured Shark account users
    - Filter Bot subscribers (@Alpha_Crypto_SignalBot)
    """
    from config import TELEGRAM_CHAT_ID, TELEGRAM_SIGNAL_CHANNEL_ID, TELEGRAM_SCANNER_CHANNEL_ID
    from executor import executor

    msg = build_market_inactivity_message(diag)

    targets = [
        TELEGRAM_SIGNAL_CHANNEL_ID or "-1004463573705",
        TELEGRAM_SCANNER_CHANNEL_ID or "-1004332146822",
        str(TELEGRAM_CHAT_ID or "771305593").strip(),
    ]
    for acc in executor.get_all_configured_accounts():
        acc_chat = str(getattr(acc, "telegram_chat_id", "") or "").strip()
        if acc_chat:
            targets.append(acc_chat)

    dedup_targets = list(dict.fromkeys([t for t in targets if t]))
    delivered = []
    for chat_id in dedup_targets:
        try:
            sent = await send_text_to_chat(chat_id, msg)
            if sent is not None:
                delivered.append(chat_id)
        except Exception as e_tx:
            logger.warning(f"Failed sending market inactivity notice to {chat_id}: {e_tx}")

    try:
        from filter_bot import broadcast_market_status
        admin_id = str(TELEGRAM_CHAT_ID or "771305593").strip()
        sub_count = await broadcast_market_status(msg, exclude_chat_ids={admin_id})
        if sub_count > 0:
            delivered.append(f"filter_subs:{sub_count}")
    except Exception as e_fb:
        logger.warning(f"Failed broadcasting market inactivity notice to filter subscribers: {e_fb}")

    logger.info(f"📢 Dispatched market inactivity update to: {delivered}")
    return delivered
