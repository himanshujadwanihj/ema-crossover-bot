import pandas as pd
import numpy as np
from datetime import datetime, timezone, timedelta
import asyncio
import aiohttp
import logging
import warnings
# Suppress pandas/yfinance FutureWarning spam in Railway logs (Bug #12 fix)
warnings.filterwarnings("ignore", category=FutureWarning)
from dynamic_config import get_dyn_config

logger = logging.getLogger("indicators")

def _compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    if df is None:
        return None
    if 'ema_9' in df.columns:
        return df
    df = df.copy()
    close = df['close']

    # Required EMAs & SMAs
    df['ema_9'] = close.ewm(span=9, adjust=False).mean()
    df['ema_26'] = close.ewm(span=26, adjust=False).mean()
    df['ema_34'] = close.ewm(span=34, adjust=False).mean()
    df['ema_89'] = close.ewm(span=89, adjust=False).mean()
    df['ema_200'] = close.ewm(span=200, adjust=False).mean()
    df['sma_200'] = close.rolling(window=200).mean()

    # Volume 20 SMA
    df['vol_sma_20'] = df['volume'].rolling(20).mean()

    # Relative Strength Index (RSI 14)
    delta = close.diff()
    gain = delta.where(delta > 0, 0).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
    rs = gain / loss.replace(0, 1e-9)
    rsi_raw = 100 - (100 / (1 + rs))
    df['rsi'] = rsi_raw.where(~((gain == 0) & (loss == 0)), 50.0)

    # ADX 14 & ATR 14 (keep intermediate scratch series local to cut DataFrame column bloat)
    prev_close = close.shift(1)
    tr = pd.concat([
        (df['high'] - df['low']).abs(),
        (df['high'] - prev_close).abs(),
        (df['low'] - prev_close).abs(),
    ], axis=1).max(axis=1)
    plus_dm = df['high'].diff().clip(lower=0)
    minus_dm = (-df['low'].diff()).clip(lower=0)
    plus_dm_clean = plus_dm.where(plus_dm > minus_dm, 0)
    minus_dm_clean = minus_dm.where(minus_dm > plus_dm, 0)
    tr_14 = tr.rolling(14).sum().replace(0, 1)
    plus_di_14 = 100 * (plus_dm_clean.rolling(14).sum() / tr_14)
    minus_di_14 = 100 * (minus_dm_clean.rolling(14).sum() / tr_14)
    dx = 100 * (plus_di_14 - minus_di_14).abs() / (plus_di_14 + minus_di_14).replace(0, 1)
    df['adx'] = dx.rolling(14).mean()
    df['atr'] = tr.rolling(14).mean()

    # MACD
    macd_line = close.ewm(span=12, adjust=False).mean() - df['ema_26']
    df['macd_line'] = macd_line
    df['macd_signal'] = macd_line.ewm(span=9, adjust=False).mean()

    return df

_GOLD_BASES = {"XAU", "XAUT", "GOLD"}
_COMMODITY_BASES = {"XAG", "SILVER", "CL", "OIL", "CRUDEOIL", "WTI", "BRENT", "BZ", "NATGAS", "COPPER", "BRONZE", "HG", "XPT", "XPD"}


def _sl_asset_base(symbol: str) -> str:
    from config import extract_base_asset
    return extract_base_asset(symbol)


def get_sl_cap_percent(symbol: str) -> float:
    if not symbol:
        return 0.0160
    base = _sl_asset_base(symbol)
    if base in _GOLD_BASES:
        return 0.0120  # 1.20% max SL for Gold (~$45 at $3750; clears 1H sweep wicks)
    elif base in _COMMODITY_BASES:
        return 0.0150  # 1.50% max SL for Silver / Oil / Gas / Metals
    elif base == "BTC":
        return 0.0140  # 1.40% max SL for BTC (tight structural SL keeps 1.8R-2.5R TP reachable)
    elif base == "ETH":
        return 0.0150  # 1.50% max SL for ETH
    elif base == "SOL":
        return 0.0160  # 1.60% max SL for SOL
    else:
        return 0.0160  # 1.60% max SL for Altcoins (prevents 2.25% stretched SL & huge uneven losses)

def get_min_sl_percent(symbol: str, tf_label: str = "") -> float:
    if not symbol:
        return 0.0110
    base = _sl_asset_base(symbol)
    tf_u = str(tf_label or "").upper().replace("MIN", "M").strip()
    if base in _GOLD_BASES:
        # 5M/15M Gold scalps keep 0.70% floor; 1H/4H/1D Gold swings get 0.85% cushion above session wicks
        if tf_u and tf_u not in ("3M", "5M", "15M"):
            return 0.0085
        return 0.0070
    elif base in _COMMODITY_BASES:
        return 0.0075  # 0.75% min SL for Silver / Oil / Gas / Metals
    elif base == "BTC":
        return 0.0065  # 0.65% min SL for BTC
    elif base == "ETH":
        return 0.0080  # 0.80% min SL for ETH
    elif base == "SOL":
        return 0.0110  # 1.10% min SL for SOL
    else:
        return 0.0110  # 1.10% min SL for Altcoins (avoids micro-wick stopouts)


def clamp_sl_to_asset_bounds(symbol: str, ref_price: float, sl_price: float, direction: str, tf_label: str = "") -> float:
    """Clamps an SL price into the asset's [get_min_sl_percent, get_sl_cap_percent] distance from ref_price."""
    ref = float(ref_price or 0.0)
    if ref <= 0:
        return float(sl_price or 0.0)
    is_buy = str(direction or "").upper() in ("BUY", "LONG")
    min_pct = get_min_sl_percent(symbol, tf_label=tf_label)
    max_pct = get_sl_cap_percent(symbol)
    sl_val = float(sl_price or 0.0)
    if sl_val <= 0 or (is_buy and sl_val >= ref) or ((not is_buy) and sl_val <= ref):
        dist = ref * min(max(0.015, min_pct), max_pct)
    else:
        dist = min(max(abs(ref - sl_val), ref * min_pct), ref * max_pct)
    return (ref - dist) if is_buy else (ref + dist)


def is_choppy_adx_regime(
    adx1: float = None,
    adx1_prev: float = None,
    entry_adx: float = None,
) -> bool:
    """
    Classifies coin regime as CHOPPY (True) vs TRENDING (False) via 1H ADX (B10 rule):
      1) current 1H ADX < 25.0 (weak trend),
      2) current 1H ADX < entry_adx - 1.5 while < 32.0 (momentum faded since entry), or
      3) current 1H ADX < adx1_prev - 0.8 while < 28.0 (steep hourly rollover).
    """
    def _valid_adx(v):
        try:
            fv = float(v)
            if fv == fv and fv > 0.0:
                return fv
        except (TypeError, ValueError):
            pass
        return None

    c_adx = _valid_adx(adx1)
    e_adx = _valid_adx(entry_adx)
    p_adx = _valid_adx(adx1_prev)

    if c_adx is None:
        return bool(e_adx is not None and e_adx < 25.0)
    if c_adx < 25.0:
        return True
    if e_adx is not None and c_adx < (e_adx - 1.5) and c_adx < 32.0:
        return True
    if p_adx is not None and c_adx < (p_adx - 0.8) and c_adx < 28.0:
        return True
    return False


FULL_TRAIL_DEFAULT_TARGET_R = 1.8
FULL_TRAIL_CHOP_TARGET_R = 1.6
FULL_TRAIL_BREAKOUT_TARGET_R = 2.5
FULL_TRAIL_BREAKOUT_CHOP_R = 2.0
FULL_TRAIL_DEFAULT_TRIGGER_R = 1.25
FULL_TRAIL_DEFAULT_LOCK_R = 1.02
FULL_TRAIL_TREND_GAP_R = 0.45
FULL_TRAIL_CHOP_GAP_R = 0.35
FULL_TRAIL_BTC3M_TREND_GAP_R = 0.50
MID_PROFIT_LOCK_TRIGGER_R = 1.05
MID_PROFIT_LOCK_R = 0.55
MIN_LP_FRONTRUN_R = 1.35
MIN_BREAKOUT_LP_FRONTRUN_R = 1.50


def infer_tf_label_from_state(state_entry: dict | None) -> str:
    """Best-effort timeframe label ('1H', '4H', '15M', '5M', '3M') from state metadata."""
    if not isinstance(state_entry, dict):
        return ""
    explicit = str(state_entry.get("tf_label") or "").strip().upper()
    if explicit in ("3M", "5M", "15M", "30M", "1H", "4H", "1D", "1W"):
        return explicit
    uk = str(state_entry.get("unique_key") or "").upper()
    for tf_cand in ("15M", "30M", "5M", "3M", "1H", "4H", "1D", "1W"):
        if uk.startswith(tf_cand + "_") or f"_{tf_cand}_" in uk or uk.startswith(tf_cand + "|"):
            return tf_cand
    return ""


def _infer_1h_chop_regime(tf_data: dict = None, df: pd.DataFrame = None) -> bool | None:
    """Infers Chop vs Trend regime from 1H (or entry timeframe) closed ADX slope."""
    src_df = None
    if isinstance(tf_data, dict):
        src_df = tf_data.get("1H") if tf_data.get("1H") is not None else tf_data.get("1h")
    if src_df is None:
        src_df = df
    if src_df is None or len(src_df) < 3:
        return None
    try:
        ind_df = _compute_indicators(src_df)
        if "adx" not in ind_df.columns:
            return None
        v_cur = ind_df["adx"].iloc[-2]
        v_prv = ind_df["adx"].iloc[-3]
        adx1 = float(v_cur) if not pd.isna(v_cur) else None
        adx1_prev = float(v_prv) if not pd.isna(v_prv) else None
        if adx1 is None:
            return None
        return is_choppy_adx_regime(adx1=adx1, adx1_prev=adx1_prev, entry_adx=adx1)
    except Exception:
        return None


def _resolve_runner_cap_r(
    symbol: str = "",
    *,
    setup_kind: str = "standard",
    is_choppy: bool | None = None,
    tf_data: dict | None = None,
    df: pd.DataFrame | None = None,
    explicit_target_r: float | None = None,
) -> float:
    """Resolves realistic full-exit TP cap: 1.6R chop / 1.8R trend (standard), 2.0R chop / 2.5R trend (breakout)."""
    if explicit_target_r is not None:
        try:
            exp_r = float(explicit_target_r)
            if exp_r > 0:
                return round(exp_r, 2)
        except (TypeError, ValueError):
            pass
    chop = is_choppy
    if chop is None:
        chop = _infer_1h_chop_regime(tf_data=tf_data, df=df)
    is_brk = str(setup_kind or "standard").lower() in ("breakout", "squeeze", "runaway", "t5", "btc3m")
    if is_brk:
        return FULL_TRAIL_BREAKOUT_CHOP_R if chop else FULL_TRAIL_BREAKOUT_TARGET_R
    return FULL_TRAIL_CHOP_TARGET_R if chop else FULL_TRAIL_DEFAULT_TARGET_R


def resolve_full_trail_gap_r(
    *,
    is_choppy: bool = False,
    is_btc_3m: bool = False,
    explicit_gap_r: float = 0.0,
) -> float:
    """Resolve breathing cushion (in R) behind peak price during 1:1+ runner trailing."""
    exp = float(explicit_gap_r or 0.0)
    if exp > 0:
        return min(exp, FULL_TRAIL_CHOP_GAP_R) if is_choppy else exp
    if is_choppy:
        return FULL_TRAIL_CHOP_GAP_R
    return FULL_TRAIL_BTC3M_TREND_GAP_R if is_btc_3m else FULL_TRAIL_TREND_GAP_R


def build_full_trail_runner_fields(
    entry: float,
    sl: float,
    signal: str,
    symbol: str,
    *,
    target_r: float | None = None,
    setup_kind: str = "standard",
    is_choppy: bool | None = None,
    tf_data: dict | None = None,
    df: pd.DataFrame | None = None,
    tp_override: float | None = None,
) -> dict:
    """Computes realistic runner TP cap (1.6-2.5R, or 1H/4H LP Front-Run >= 1.35R) & 1:1+ trailing metadata."""
    from executor import round_price
    sig_u = "BUY" if str(signal or "").upper() in ("BUY", "LONG") else "SELL"
    risk = abs(float(entry) - float(sl)) if (entry and sl and entry != sl) else (float(entry or 0.0) * get_min_sl_percent(symbol))
    eff_target_r = _resolve_runner_cap_r(
        symbol, setup_kind=setup_kind, is_choppy=is_choppy, tf_data=tf_data, df=df, explicit_target_r=target_r,
    )
    tp_cap = round_price(
        symbol,
        (float(entry) + eff_target_r * risk)
        if sig_u == "BUY"
        else (float(entry) - eff_target_r * risk),
    )
    tp_src = "Runner Cap"
    is_brk = str(setup_kind or "standard").lower() in ("breakout", "squeeze", "runaway", "t5", "btc3m")
    min_lp_r = MIN_BREAKOUT_LP_FRONTRUN_R if is_brk else MIN_LP_FRONTRUN_R

    if tp_override is not None and float(tp_override or 0.0) > 0 and entry and risk > 0:
        ovr = round_price(symbol, float(tp_override))
        valid_dir = (ovr > float(entry)) if sig_u == "BUY" else (ovr < float(entry))
        if valid_dir:
            ovr_r = round(abs(ovr - float(entry)) / risk, 2)
            if (min_lp_r - 0.02) <= ovr_r <= max(eff_target_r + 0.02, FULL_TRAIL_BREAKOUT_TARGET_R + 0.1):
                tp_cap = ovr
                eff_target_r = ovr_r
                tp_src = "LP Front-Run"
    elif (tf_data is not None or df is not None) and target_r is None and entry and risk > 0:
        bsl_tp, ssl_tp = _collect_external_liquidity_pools(df, symbol=symbol, tf_data=tf_data, for_tp=True)
        min_d = min_lp_r * risk
        max_d = eff_target_r * risk
        if sig_u == "BUY":
            cands = [p * 0.9975 for p in bsl_tp if (float(entry) + min_d) <= (p * 0.9975) <= (float(entry) + max_d)]
            if cands:
                tp_cap = round_price(symbol, min(cands))
                eff_target_r = round(abs(tp_cap - float(entry)) / risk, 2)
                tp_src = "LP Front-Run"
        else:
            cands = [p * 1.0025 for p in ssl_tp if (float(entry) - max_d) <= (p * 1.0025) <= (float(entry) - min_d)]
            if cands:
                tp_cap = round_price(symbol, max(cands))
                eff_target_r = round(abs(tp_cap - float(entry)) / risk, 2)
                tp_src = "LP Front-Run"

    return {
        "tp1": tp_cap,
        "tp2": tp_cap,
        "tp": tp_cap,
        "target_r": eff_target_r,
        "rr": eff_target_r,
        "rr1": FULL_TRAIL_DEFAULT_TRIGGER_R,
        "rr2": eff_target_r,
        "lbl1": f"{FULL_TRAIL_DEFAULT_TRIGGER_R:g}R Lock +{FULL_TRAIL_DEFAULT_LOCK_R:g}R (Min 1:1)",
        "lbl2": f"{eff_target_r:g}R {tp_src}",
        "full_trail_mode": True,
        "trail_trigger_r": FULL_TRAIL_DEFAULT_TRIGGER_R,
        "trail_lock_r": FULL_TRAIL_DEFAULT_LOCK_R,
        "trail_gap_r": 0.0,
    }


def resolve_regime_auto_be_params(
    target_r: float = 1.5,
    *,
    is_choppy: bool = False,
    is_btc_or_eth_squeeze: bool = False,
    explicit_auto_be_r: float = 0.0,
    is_eth_tight_squeeze: bool = False,
    is_full_trail: bool = False,
) -> tuple[float, float]:
    """
    Returns (auto_be_r, be_buffer_pct) under B10 regime rules:
    - Choppy: +0.75R (scaled for >=2R targets unless full-trail) locking +0.22% Cash-in-Hand.
    - Trending: +0.85R (1.5R), +1.20R (BTC/ETH 1H Squeeze), +1.15R (>=2.0R) locking +0.12% CTC.
    """
    if is_eth_tight_squeeze:
        return 0.0, 0.0012
    exp_r = float(explicit_auto_be_r or 0.0)
    if is_full_trail:
        if is_choppy:
            return (exp_r if exp_r > 0 else 0.75), 0.0022
        return (exp_r if exp_r > 0 else 0.85), 0.0012
    t_r = float(target_r or 1.5)
    scale = (t_r / 1.5) if t_r > 0 else 1.0
    if is_choppy:
        if exp_r > 0:
            return min(exp_r, round(0.75 * scale, 2)), 0.0022
        return round(0.75 * scale, 2), 0.0022
    if exp_r > 0:
        return exp_r, 0.0012
    if is_btc_or_eth_squeeze:
        return 1.2, 0.0012
    if t_r >= 2.0:
        return 1.15, 0.0012
    return 0.85, 0.0012


def _compute_atr_from_df(df: pd.DataFrame, entry: float) -> float:
    """Computes latest closed ATR value from dataframe, falling back cleanly if short."""
    if df is not None and "atr" in df.columns:
        val = df["atr"].iloc[-2] if len(df) >= 2 and not pd.isna(df["atr"].iloc[-2]) else df["atr"].iloc[-1]
        if not pd.isna(val) and float(val) > 0:
            return float(val)
    if df is not None and len(df) >= 14:
        tr0 = abs(df["high"] - df["low"])
        tr1 = abs(df["high"] - df["close"].shift(1))
        tr2 = abs(df["low"] - df["close"].shift(1))
        tr = pd.concat([tr0, tr1, tr2], axis=1).max(axis=1)
        rolled = tr.rolling(14).mean().iloc[-1]
        if not pd.isna(rolled) and float(rolled) > 0:
            return float(rolled)
    return float(entry) * 0.006 if entry and entry > 0 else 0.0


def _infer_tf_label_from_df(df: pd.DataFrame = None) -> str:
    """Infers canonical timeframe label (5M, 15M, 30M, 1H, 4H, 1D) from DataFrame index spacing."""
    if df is None or len(df) < 2:
        return ""
    try:
        recent_n = min(10, len(df))
        diffs_sec = pd.Series(df.index[-recent_n:]).diff().dropna().dt.total_seconds().abs()
        mins = float(diffs_sec.median()) / 60.0 if len(diffs_sec) > 0 else abs((pd.Timestamp(df.index[-1]) - pd.Timestamp(df.index[-2])).total_seconds()) / 60.0
        if mins <= 4:
            return "3M"
        if mins <= 10:
            return "5M"
        if mins <= 22:
            return "15M"
        if mins <= 45:
            return "30M"
        if mins <= 120:
            return "1H"
        if mins <= 360:
            return "4H"
        return "1D"
    except Exception:
        return ""


def _collect_external_liquidity_pools(
    df: pd.DataFrame,
    symbol: str = "ALT/USDT",
    tf_data: dict = None,
    extra_levels: list = None,
    for_tp: bool = False,
) -> tuple[list[float], list[float]]:
    """
    Extracts structural Buy-Side (swing high) and Sell-Side (swing low) liquidity pools.
    - for_tp=False (SL): entry-timeframe local lookback (16 bars <=30M, 26 bars >30M) so old/higher-TF wicks don't over-stretch SL.
    - for_tp=True (TP Front-Run): checks df + 30M + 1H + 4H swing walls so TPs fill ahead of 1H/4H liquidity sweeps.
    """
    bsl_levels: list[float] = []
    ssl_levels: list[float] = []

    inf_tf = _infer_tf_label_from_df(df)
    is_intraday_scalp = inf_tf in ("3M", "5M", "15M", "30M")
    sl_lookback = 16 if is_intraday_scalp else 26

    if df is not None and len(df) >= 6:
        tail_n = 48 if for_tp else sl_lookback
        sub = df.iloc[-(tail_n + 1):-1] if len(df) > tail_n else df.iloc[:-1]
        highs = sub["high"].astype(float).values
        lows = sub["low"].astype(float).values
        for k in range(2, len(sub) - 2):
            if highs[k] > highs[k - 1] and highs[k] > highs[k - 2] and highs[k] > highs[k + 1] and highs[k] > highs[k + 2]:
                bsl_levels.append(float(highs[k]))
            if lows[k] < lows[k - 1] and lows[k] < lows[k - 2] and lows[k] < lows[k + 1] and lows[k] < lows[k + 2]:
                ssl_levels.append(float(lows[k]))

        from config import is_btc_or_eth_symbol
        if is_btc_or_eth_symbol(symbol) and (for_tp or not is_intraday_scalp):
            try:
                t_df = sub.copy()
                if not isinstance(t_df.index, pd.DatetimeIndex):
                    t_df.index = pd.to_datetime(t_df.index)
                t_df["hour"] = t_df.index.hour
                t_df["date"] = t_df.index.date
                asian = t_df[(t_df["hour"] >= 0) & (t_df["hour"] < 4)]
                if not asian.empty:
                    bsl_levels.extend(float(v) for v in asian.groupby("date")["high"].max().values)
                    ssl_levels.extend(float(v) for v in asian.groupby("date")["low"].min().values)
                london = t_df[(t_df["hour"] >= 7) & (t_df["hour"] < 11)]
                if not london.empty:
                    bsl_levels.extend(float(v) for v in london.groupby("date")["high"].max().values)
                    ssl_levels.extend(float(v) for v in london.groupby("date")["low"].min().values)
            except Exception:
                pass

    if tf_data is not None and for_tp:
        for t_key, lb in (("30M", 48), ("1H", 48), ("4H", 40)):
            r_df = tf_data.get(t_key) if tf_data.get(t_key) is not None else tf_data.get(t_key.lower())
            if r_df is not None and len(r_df) >= 12:
                r_sub = r_df.iloc[-(lb + 1):-1] if len(r_df) > lb else r_df.iloc[:-1]
                r_highs = r_sub["high"].astype(float).values
                r_lows = r_sub["low"].astype(float).values
                for k in range(2, len(r_sub) - 2):
                    if r_highs[k] > r_highs[k - 1] and r_highs[k] > r_highs[k - 2] and r_highs[k] > r_highs[k + 1] and r_highs[k] > r_highs[k + 2]:
                        bsl_levels.append(float(r_highs[k]))
                    if r_lows[k] < r_lows[k - 1] and r_lows[k] < r_lows[k - 2] and r_lows[k] < r_lows[k + 1] and r_lows[k] < r_lows[k + 2]:
                        ssl_levels.append(float(r_lows[k]))

    if extra_levels:
        for lv in extra_levels:
            try:
                fv = float(lv)
                if fv > 0:
                    bsl_levels.append(fv)
                    ssl_levels.append(fv)
            except (TypeError, ValueError):
                pass

    return bsl_levels, ssl_levels


def compute_atr_liquidity_sl(
    df: pd.DataFrame,
    signal: str,
    entry: float,
    default_sl: float,
    symbol: str = "ALT/USDT",
    tf_data: dict = None,
    atr_override: float = None,
    ema26_override: float = None,
    extra_levels: list = None,
    tf_label: str = "",
) -> float:
    """
    Computes structural Stop-Loss combining:
    1) Minimum ATR floor (1.25x ATR or asset min SL %, with 0.85% Gold 1H/4H floor vs 0.70% scalp),
    2) Recent 5-bar structural sweep + 0.35x ATR buffer (plus forming wick extreme if supplied),
    3) 26 EMA invalidation + 0.35x ATR buffer, and
    4) Entry-timeframe local external Liquidity Pool (SSL for BUY, BSL for SELL) within asset risk cap.
    Finally clamps to [get_min_sl_percent, get_sl_cap_percent] and applies Liquidation Shield.
    """
    from executor import enforce_sl_above_liquidation, round_price

    sig_u = "BUY" if str(signal or "").upper() in ("BUY", "LONG") else "SELL"
    entry = float(entry or 0.0)
    if entry <= 0:
        return float(default_sl or 0.0)

    eff_tf = str(tf_label or "").strip() or _infer_tf_label_from_df(df)
    min_pct = get_min_sl_percent(symbol, tf_label=eff_tf)
    max_pct = get_sl_cap_percent(symbol)
    atr_val = float(atr_override) if (atr_override is not None and float(atr_override) > 0) else _compute_atr_from_df(df, entry)
    atr_buf = max(0.35 * atr_val, entry * 0.0020) if atr_val > 0 else (entry * 0.0025)
    atr_risk_floor = max(1.25 * atr_val, entry * min_pct) if atr_val > 0 else (entry * min_pct)

    bsl_levels, ssl_levels = _collect_external_liquidity_pools(
        df, symbol=symbol, tf_data=tf_data, extra_levels=extra_levels, for_tp=False
    )

    ema_26_val = float(ema26_override) if (ema26_override is not None and float(ema26_override) > 0) else None
    if ema_26_val is None and df is not None and "ema_26" in df.columns and not pd.isna(df["ema_26"].iloc[-1]):
        ema_26_val = float(df["ema_26"].iloc[-1])

    if sig_u == "BUY":
        if ema_26_val is None and default_sl and float(default_sl) < entry:
            ema_26_val = float(default_sl)
        lows = df.iloc[:-1]["low"].astype(float).values if (df is not None and len(df) >= 6) else []
        recent_lows = list(lows[-5:]) if len(lows) >= 5 else [entry * (1.0 - min_pct)]
        extra_lows = [float(lv) for lv in (extra_levels or []) if lv is not None and 0 < float(lv) < entry]
        sweep_sl = float(min(recent_lows + extra_lows)) - atr_buf
        atr_sl = entry - atr_risk_floor
        candidates = [sweep_sl, atr_sl]
        if ema_26_val:
            candidates.append(ema_26_val - atr_buf)

        max_sl_floor = entry * (1.0 - max_pct)
        valid_lp = [
            p - atr_buf for p in ssl_levels
            if 0 < p < (entry * 0.999) and (p - atr_buf) >= max_sl_floor * 0.998
        ]
        if valid_lp:
            candidates.append(min(valid_lp))

        sl = min(candidates)
        if ema_26_val:
            sl = min(sl, ema_26_val - atr_buf)
        sl = clamp_sl_to_asset_bounds(symbol, entry, sl, "BUY", tf_label=eff_tf)
        sl = enforce_sl_above_liquidation(symbol, entry, sl, "BUY", 10.0)
        if round_price(symbol, sl) >= round_price(symbol, entry):
            sl = entry * (1.0 - min_pct)
        return sl

    # SELL
    if ema_26_val is None and default_sl and float(default_sl) > entry:
        ema_26_val = float(default_sl)
    highs = df.iloc[:-1]["high"].astype(float).values if (df is not None and len(df) >= 6) else []
    recent_highs = list(highs[-5:]) if len(highs) >= 5 else [entry * (1.0 + min_pct)]
    extra_highs = [float(lv) for lv in (extra_levels or []) if lv is not None and float(lv) > entry]
    sweep_sl = float(max(recent_highs + extra_highs)) + atr_buf
    atr_sl = entry + atr_risk_floor
    candidates = [sweep_sl, atr_sl]
    if ema_26_val:
        candidates.append(ema_26_val + atr_buf)

    max_sl_ceil = entry * (1.0 + max_pct)
    valid_lp = [
        p + atr_buf for p in bsl_levels
        if p > (entry * 1.001) and (p + atr_buf) <= max_sl_ceil * 1.002
    ]
    if valid_lp:
        candidates.append(max(valid_lp))

    sl = max(candidates)
    if ema_26_val:
        sl = max(sl, ema_26_val + atr_buf)
    sl = clamp_sl_to_asset_bounds(symbol, entry, sl, "SELL", tf_label=eff_tf)
    sl = enforce_sl_above_liquidation(symbol, entry, sl, "SELL", 10.0)
    if round_price(symbol, sl) <= round_price(symbol, entry):
        sl = entry * (1.0 + min_pct)
    return sl


def find_liquidity_pool_targets(
    df: pd.DataFrame,
    signal: str,
    entry: float,
    default_sl: float,
    symbol: str = "ALT/USDT",
    tf_data: dict = None,
    target_r: float = None,
    setup_kind: str = "standard",
    is_choppy: bool = None,
    extra_levels: list = None,
    tf_label: str = "",
) -> tuple:
    """
    Finds structural Take-Profit target (front-running external 1H/4H BSL/SSL liquidity pools in
    [1.35R, cap_r] for standard or [1.50R, cap_r] for breakout, else clean regime cap) and local SL.
    Returns (sl, (tp1, tp2), (rr1, rr2), (lbl1, lbl2))
    """
    from executor import round_price

    eff_tf = str(tf_label or "").strip() or _infer_tf_label_from_df(df)
    sig_u = "BUY" if str(signal or "").upper() in ("BUY", "LONG") else "SELL"
    sl = compute_atr_liquidity_sl(
        df, sig_u, entry, default_sl, symbol=symbol, tf_data=tf_data, extra_levels=extra_levels, tf_label=eff_tf
    )
    risk = abs(entry - sl)
    if risk == 0:
        risk = entry * get_min_sl_percent(symbol, tf_label=eff_tf)

    cap_r = _resolve_runner_cap_r(
        symbol, setup_kind=setup_kind, is_choppy=is_choppy, tf_data=tf_data, df=df, explicit_target_r=target_r,
    )
    bsl_levels, ssl_levels = _collect_external_liquidity_pools(df, symbol=symbol, tf_data=tf_data, for_tp=True)
    is_brk = str(setup_kind or "standard").lower() in ("breakout", "squeeze", "runaway", "t5", "btc3m")
    min_tp_dist = (MIN_BREAKOUT_LP_FRONTRUN_R if is_brk else MIN_LP_FRONTRUN_R) * risk
    max_tp_dist = cap_r * risk

    if sig_u == "BUY":
        pool_cands = [
            p * 0.9975 for p in bsl_levels
            if (entry + min_tp_dist) <= (p * 0.9975) <= (entry + max_tp_dist)
        ]
        raw_tp = min(pool_cands) if pool_cands else (entry + max_tp_dist)
        tp_src = "LP Front-Run" if pool_cands else "Runner Cap"
    else:
        pool_cands = [
            p * 1.0025 for p in ssl_levels
            if (entry - max_tp_dist) <= (p * 1.0025) <= (entry - min_tp_dist)
        ]
        raw_tp = max(pool_cands) if pool_cands else (entry - max_tp_dist)
        tp_src = "LP Front-Run" if pool_cands else "Runner Cap"

    clean_tp1 = round_price(symbol, raw_tp)
    clean_tp2 = clean_tp1
    actual_cap_r = round(abs(clean_tp1 - entry) / risk, 2)

    lbl1 = f"{FULL_TRAIL_DEFAULT_TRIGGER_R:g}R Lock +{FULL_TRAIL_DEFAULT_LOCK_R:g}R (Min 1:1) | {actual_cap_r:g}R {tp_src}"
    lbl2 = f"{actual_cap_r:g}R {tp_src}"
    return sl, (clean_tp1, clean_tp2), (FULL_TRAIL_DEFAULT_TRIGGER_R, actual_cap_r), (lbl1, lbl2)

def analyze_crossovers(df: pd.DataFrame, symbol: str = "ALT/USDT", tf_data: dict = None) -> list:
    """
    Scans for various famous crossovers on the last completed candle.
    Returns a list of signal dicts with dynamic Liquidity Pool TP & SL.
    """
    if df is None or len(df) < 50:
        return []
    
    df = _compute_indicators(df)
    row = df.iloc[-2]
    prev = df.iloc[-3]
    
    signals = []
    
    # Base SL uses EMA 26 (placed slightly below for BUY, above for SELL)
    buy_sl = row['ema_26'] * 0.998
    sell_sl = row['ema_26'] * 1.002
    
    # Validation: SL must be logical (BUY SL < Price, SELL SL > Price)
    if buy_sl >= row['close']:
        buy_sl = min(df.iloc[-4]['low'], df.iloc[-3]['low'], df.iloc[-2]['low']) * 0.998
        if buy_sl >= row['close']:
            buy_sl = row['close'] * 0.96
            
    if sell_sl <= row['close']:
        sell_sl = max(df.iloc[-4]['high'], df.iloc[-3]['high'], df.iloc[-2]['high']) * 1.002
        if sell_sl <= row['close']:
            sell_sl = row['close'] * 1.04
    
    # 0. Core Strategy Filters (Volume + Trend Strength - Universal ADX >= 20 floor)
    cfg = get_dyn_config()
    vol_thresh = cfg.get('VOLUME_MULTIPLIER', 1.2)
    adx_thresh = max(float(cfg.get('ADX_THRESHOLD', 20.0) or 20.0), 20.0)

    vol_sma = row.get('vol_sma_20', 0) if not pd.isna(row.get('vol_sma_20')) else 0
    prev_vol_sma = prev.get('vol_sma_20', 0) if not pd.isna(prev.get('vol_sma_20')) else 0

    vol_valid = True
    if vol_sma > 0:
        vol_valid = (row['volume'] > vol_sma * vol_thresh) or (prev_vol_sma > 0 and prev['volume'] > prev_vol_sma * vol_thresh)

    adx_val = row.get('adx', 25.0)
    adx_valid = True if pd.isna(adx_val) else (adx_val >= adx_thresh)

    # Candle Expansion Check (Reject Dojis/High Wicks - Body must be >= X% of total candle range)
    candle_range = max(row['high'] - row['low'], 1e-9)
    candle_body = abs(row['close'] - row['open'])
    body_ratio_thresh = cfg.get('BODY_RATIO', 0.25)
    expansion_valid = (candle_body / candle_range) >= body_ratio_thresh

    # RSI Precision Momentum Check (Prevents entering at exhausted overbought peaks or oversold bottoms)
    rsi_val = row.get('rsi', 50.0)
    rsi_min = cfg.get('RSI_MIN', 42.0)
    rsi_max = cfg.get('RSI_MAX', 62.0)
    rsi_bullish = True if pd.isna(rsi_val) else (42.0 <= rsi_val <= 62.0)
    rsi_bearish = True if pd.isna(rsi_val) else (38.0 <= rsi_val <= 58.0)

    # 200 SMA Baseline Filter (Price must be above 200 SMA for BUY, below for SELL)
    sma_200 = row.get('sma_200')
    sma_200_bullish = True if pd.isna(sma_200) else (row['close'] > sma_200)
    sma_200_bearish = True if pd.isna(sma_200) else (row['close'] < sma_200)

    # 3.5% EMA 26 Proximity Filter (reject extreme vertical spikes while allowing fast trend crosses)
    ema_26 = row.get('ema_26')
    proximity_valid = True if (pd.isna(ema_26) or row['close'] <= 0) else (abs(row['close'] - ema_26) / row['close'] <= 0.035)

    # Anti-Chop Filter: Adaptive EMA 9 & EMA 26 spread check by timeframe
    ema_9 = row.get('ema_9')
    anti_chop_valid = True
    if not pd.isna(ema_9) and not pd.isna(ema_26) and row['close'] > 0:
        bar_mins = 60
        if len(df) >= 2:
            try:
                sample_diffs = pd.Series(df.index[-min(6, len(df)):]).diff().dropna().dt.total_seconds() / 60.0
                if not sample_diffs.empty:
                    bar_mins = int(round(float(sample_diffs.median())))
            except Exception:
                bar_mins = 60
        if bar_mins <= 15:
            min_spread = 0.00012  # 0.012% for 15M (allows high-value assets: Gold, BTC, ETH, US Stocks)
        elif bar_mins <= 30:
            min_spread = 0.00030  # 0.030% for 30M
        else:
            min_spread = 0.00080  # 0.080% for 1H, 4H, 1D (strictly blocks flat horizontal chop like LINK)
        anti_chop_valid = (abs(ema_9 - ema_26) / row['close']) >= min_spread

    # Enforce ADX > 15 and candle body >= 25% alongside anti-chop & proximity to reject flat-chop/doji signals.
    # Volume & 200 SMA remain weighted downstream by signal_analyser so early crosses & CFD commodities aren't starved.
    valid_setup = anti_chop_valid and proximity_valid and adx_valid and expansion_valid

    # Helper function to append signal with dynamic Liquidity TPs and EMA 9 Pullback Limit Entry
    def add_signal(cross_name, sig_type):
        # Optimal Pullback Tap Entry: Place Entry LIMIT order exactly at the 9 EMA line to catch the retest tap
        ema9_px = float(row.get('ema_9', row['close']))
        opt_entry = float(ema9_px)
        def_sl = buy_sl if sig_type == "BUY" else sell_sl

        dyn_sl, (tp1, tp2), (rr1, rr2), (lbl1, lbl2) = find_liquidity_pool_targets(df, sig_type, opt_entry, def_sl, symbol=symbol, tf_data=tf_data)
        c_open = float(row.get('open', 0))
        c_close = float(row.get('close', 0))
        c_high = float(row.get('high', 0))
        c_low = float(row.get('low', 0))
        c_range = max(c_high - c_low, 1e-8)
        body_ratio = abs(c_close - c_open) / c_range
        prev_vol_sma_val = prev.get('vol_sma_20')
        vol_sma_out = (
            float(prev_vol_sma_val)
            if (prev_vol_sma_val is not None and not pd.isna(prev_vol_sma_val))
            else (float(row.get('vol_sma_20', 0)) if not pd.isna(row.get('vol_sma_20', 0)) else 0.0)
        )

        from config import safe_float as safe_float_fn
        signals.append({
            "type": cross_name,
            "signal": sig_type,
            "price": opt_entry,
            "sl": dyn_sl,
            "tp1": tp1,
            "tp2": tp2,
            "rr1": rr1,
            "rr2": rr2,
            "lbl1": lbl1,
            "lbl2": lbl2,
            "rsi": float(rsi_val) if not pd.isna(rsi_val) else None,
            "adx": float(adx_val) if not pd.isna(adx_val) else 25.0,
            "volume": safe_float_fn(row.get('volume')),
            "volume_sma": vol_sma_out,
            "macd_line": safe_float_fn(row.get('macd_line')),
            "macd_signal": safe_float_fn(row.get('macd_signal')),
            "body_ratio": body_ratio,
            # Backward compatibility single fields
            "tp": tp1,
            "rr": rr2,
            "tp_label": lbl1
        })

    # 1. Base Strategy: 9/26 EMA Cross
    # Emit whenever structural quality holds; RSI [42..62] / [38..58] & AI Score > 77 bypass
    # are enforced downstream in telegram_bot.queue_alert and main._check_auto_trade_eligibility.
    if valid_setup:
        if prev['ema_9'] <= prev['ema_26'] and row['ema_9'] > row['ema_26']:
            add_signal("9/26 EMA Cross", "BUY")
        elif prev['ema_9'] >= prev['ema_26'] and row['ema_9'] < row['ema_26']:
            add_signal("9/26 EMA Cross", "SELL")
        
    return signals

def get_trend_state(df: pd.DataFrame) -> str:
    if df is None or len(df) < 50: return "neutral"
    df = _compute_indicators(df)
    row = df.iloc[-2] if len(df) >= 2 else df.iloc[-1] # Check last completed candle
    if row['ema_9'] > row['ema_26']: return "bullish"
    elif row['ema_9'] < row['ema_26']: return "bearish"
    return "neutral"

def find_last_crossover_time(df: pd.DataFrame, signal: str, cross_type: str = "9/26 EMA Cross") -> str:
    """Finds the most recent crossover time of the specified type and direction."""
    if df is None or len(df) < 30: return "Unknown"
    df = _compute_indicators(df)
    
    # Iterate backwards starting from the most recently completed candle
    for i in range(len(df)-2, 1, -1):
        row = df.iloc[i]
        prev = df.iloc[i-1]
        
        if cross_type == "9/26 EMA Cross":
            if signal == "BUY" and prev['ema_9'] <= prev['ema_26'] and row['ema_9'] > row['ema_26']: return str(df.index[i])
            if signal == "SELL" and prev['ema_9'] >= prev['ema_26'] and row['ema_9'] < row['ema_26']: return str(df.index[i])
            
    return "Not recently"

def get_macro_structure(df: pd.DataFrame) -> str:
    if df is None or len(df) < 20: return "Unknown"
    df = _compute_indicators(df)
    row = df.iloc[-2] if len(df) >= 2 else df.iloc[-1]
    
    c = row['close']
    e9 = row.get('ema_9')
    e26 = row.get('ema_26')
    e34 = row.get('ema_34')
    e89 = row.get('ema_89')
    e200 = row.get('ema_200')
    
    # 1. Primary Check (Coins with >= 200 daily candles)
    if e200 is not None and not pd.isna(e200):
        if c > e34 and e34 > e89 and e89 > e200:
            return "Strong Bullish"
        elif c < e34 and e34 < e89 and e89 < e200:
            return "Strong Bearish"
        elif c > e200:
            return "Bullish Bias"
        elif c < e200:
            return "Bearish Bias"
            
    # 2. Secondary Fallback (Newer Altcoins with 50 to 199 daily candles)
    if e89 is not None and not pd.isna(e89):
        if c > e26 and e26 > e89:
            return "Bullish Trend"
        elif c < e26 and e26 < e89:
            return "Bearish Trend"
            
    if e34 is not None and not pd.isna(e34):
        if c > e9 and e9 > e34:
            return "Bullish Trend"
        elif c < e9 and e9 < e34:
            return "Bearish Trend"
            
    return "Ranging / Mixed"


import zoneinfo
from datetime import datetime, timezone

def _fmt_p(p: float) -> str:
    if p is None: return "0.00"
    if p >= 1000: return f"{p:,.2f}"
    elif p >= 1: return f"{p:.4f}"
    elif p >= 0.0001: return f"{p:.6f}"
    else: return f"{p:.8f}"

_btc_shock_until = None
_btc_shock_state = {
    "until": None,
    "direction": None,
    "is_clean_cascade": False,
    "body_ratio": 0.0,
    "range_pct": 0.0,
    "body_pct": 0.0,
}


def get_btc_shock_context() -> dict:
    """Return active BTC 15M Volatility Shock metadata (direction & cascade quality)."""
    global _btc_shock_until
    now_utc = datetime.now(timezone.utc)
    until = _btc_shock_state.get("until") or _btc_shock_until
    if until is not None and now_utc < until:
        rem = (until - now_utc).total_seconds() / 60.0
        return {
            "active": True,
            "remaining_min": rem,
            "direction": _btc_shock_state.get("direction"),
            "is_clean_cascade": bool(_btc_shock_state.get("is_clean_cascade", False)),
            "body_ratio": float(_btc_shock_state.get("body_ratio", 0.0)),
            "range_pct": float(_btc_shock_state.get("range_pct", 0.0)),
            "body_pct": float(_btc_shock_state.get("body_pct", 0.0)),
        }
    _btc_shock_until = None
    _btc_shock_state["until"] = None
    _btc_shock_state["direction"] = None
    _btc_shock_state["is_clean_cascade"] = False
    return {
        "active": False,
        "remaining_min": 0.0,
        "direction": None,
        "is_clean_cascade": False,
        "body_ratio": 0.0,
        "range_pct": 0.0,
        "body_pct": 0.0,
    }


async def check_btc_volatility_shock(session: aiohttp.ClientSession, semaphore: asyncio.Semaphore) -> tuple[bool, float]:
    """
    Checks BTC/USDT 15M candles for sharp upside/downside price moves (whipsaws/liquidation wicks).
    If candle range % >= 1.5% or abs(open - close) % >= 1.2%:
        Activates 30-minute Volatility Shock mode:
        - Clean Cascade (body_ratio >= 0.45): pauses standard altcoin trades; allows shock-aligned 15M Runaway Chaser only.
        - Two-Sided Whipsaw (body_ratio < 0.45): pauses all crypto entries completely.
    Returns (is_shock_active, remaining_minutes)
    """
    global _btc_shock_until
    now_utc = datetime.now(timezone.utc)

    ctx = get_btc_shock_context()
    if ctx["active"]:
        return True, ctx["remaining_min"]

    try:
        from fetcher import fetch_ohlcv_async
        from config import OHLCV_LIMIT
        df_btc = await fetch_ohlcv_async(session, "BTC/USDT", "15m", OHLCV_LIMIT, semaphore)
        if df_btc is None or len(df_btc) < 2:
            return False, 0.0

        row = df_btc.iloc[-2]  # Latest completed 15M candle
        live_row = df_btc.iloc[-1]  # Live forming 15M candle (catches flash spikes mid-bar)
        o = float(row['open'])
        h = float(row['high'])
        l = float(row['low'])
        c = float(row['close'])
        lo = float(live_row['open'])
        lh = float(live_row['high'])
        ll = float(live_row['low'])
        lc = float(live_row['close'])

        if o > 0 and l > 0:
            candle_range_pct = ((h - l) / o) * 100.0
            body_move_pct = (abs(c - o) / o) * 100.0
            body_ratio = abs(c - o) / max(h - l, 1e-8)

            live_range_pct = ((lh - ll) / lo) * 100.0 if (lo > 0 and ll > 0) else 0.0
            live_body_pct = (abs(lc - lo) / lo) * 100.0 if lo > 0 else 0.0
            live_body_ratio = abs(lc - lo) / max(lh - ll, 1e-8) if lo > 0 else 0.0

            # Rolling 1H (4x15m) & 2H (8x15m) directional velocity catches steady squeezes without a single giant 15m bar
            ret_1h = ((c - float(df_btc.iloc[-6]['open'])) / float(df_btc.iloc[-6]['open'])) * 100.0 if len(df_btc) >= 6 and float(df_btc.iloc[-6]['open']) > 0 else 0.0
            ret_2h = ((c - float(df_btc.iloc[-10]['open'])) / float(df_btc.iloc[-10]['open'])) * 100.0 if len(df_btc) >= 10 and float(df_btc.iloc[-10]['open']) > 0 else 0.0

            closed_bar_shock = (body_move_pct >= 1.15 or candle_range_pct >= 1.75)
            forming_bar_shock = (live_body_pct >= 1.25 or live_range_pct >= 1.85)
            single_bar_shock = closed_bar_shock or forming_bar_shock
            rolling_shock = (abs(ret_1h) >= 1.75 or abs(ret_2h) >= 2.50)

            if single_bar_shock or rolling_shock:
                new_until = now_utc + timedelta(minutes=30)
                dom_ret = ret_1h if abs(ret_1h) >= 1.75 else ret_2h
                if forming_bar_shock and not closed_bar_shock:
                    bar_dir = "BUY" if lc > lo else "SELL"
                    body_move_pct = live_body_pct
                    candle_range_pct = live_range_pct
                    body_ratio = live_body_ratio
                else:
                    bar_dir = "BUY" if c > o else "SELL"
                rolling_dir = "BUY" if dom_ret > 0 else "SELL"
                if (
                    single_bar_shock
                    and rolling_shock
                    and bar_dir != rolling_dir
                    and abs(dom_ret) >= 1.75
                    and body_move_pct < abs(dom_ret)
                ):
                    # Counter-trend bounce/snapback smaller than rolling shock is two-sided whipsaw, never clean cascade
                    shock_dir = rolling_dir
                    is_clean_cascade = False
                elif single_bar_shock:
                    shock_dir = bar_dir
                    is_clean_cascade = bool(body_ratio >= 0.45)
                else:
                    shock_dir = rolling_dir
                    is_clean_cascade = bool(body_ratio >= 0.35 or abs(dom_ret) >= 3.5)
                    body_move_pct = max(body_move_pct, abs(dom_ret))
                    candle_range_pct = max(candle_range_pct, abs(dom_ret))

                if _btc_shock_until is None or new_until > _btc_shock_until:
                    _btc_shock_until = new_until
                    _btc_shock_state.update({
                        "until": new_until,
                        "direction": shock_dir,
                        "is_clean_cascade": is_clean_cascade,
                        "body_ratio": body_ratio,
                        "range_pct": candle_range_pct,
                        "body_pct": body_move_pct,
                    })

                    try:
                        from telegram_bot import send_text_to_chat
                        from config import TELEGRAM_CHAT_ID
                        try:
                            import zoneinfo
                            ist_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
                        except Exception:
                            import dateutil.tz
                            ist_tz = dateutil.tz.gettz("Asia/Kolkata")
                        until_ist = new_until.astimezone(ist_tz).strftime("%H:%M:%S IST")

                        if is_clean_cascade:
                            action_txt = (
                                f"Standard Altcoins PAUSED 30m; Clean {shock_dir} Cascade ({body_ratio:.0%} body) — "
                                f"aligned 15M Runaway Chaser ONLY (max 2/cycle, max 2 risk)."
                            )
                        else:
                            action_txt = (
                                f"Two-sided Liquidation Whipsaw ({body_ratio:.0%} body) — "
                                f"ALL new crypto entries PAUSED for 30 minutes."
                            )

                        alert_msg = (
                            f"⚡ <b>BTC VOLATILITY SHOCK SHIELD ACTIVATED</b> 🛡️\n\n"
                            f"• <b>BTC 15M Move:</b> {candle_range_pct:.2f}% Range (Body: {body_move_pct:.2f}% | {shock_dir})\n"
                            f"• <b>Reason:</b> Extreme volatility detected. Protecting altcoins from simultaneous SLs.\n"
                            f"• <b>Action:</b> {action_txt}\n"
                            f"• <b>Resumes:</b> {until_ist}\n\n"
                            f"<i>ℹ️ Active position TP/SL guards & Anti-Shock BE Shield remain FULLY ARMED.</i>"
                        )
                        if TELEGRAM_CHAT_ID:
                            asyncio.create_task(send_text_to_chat(str(TELEGRAM_CHAT_ID), alert_msg))
                    except Exception as tel_err:
                        logger.error(f"Failed to send BTC shock Telegram alert: {tel_err}")

                    logger.warning(
                        f"⚡ BTC Volatility Shock triggered! Range={candle_range_pct:.2f}%, Move={body_move_pct:.2f}%, "
                        f"Dir={shock_dir}, Cascade={is_clean_cascade} ({body_ratio:.0%}). Until {new_until.isoformat()}"
                    )

                rem = (_btc_shock_until - now_utc).total_seconds() / 60.0
                return True, rem
    except Exception as e:
        logger.error(f"Error in check_btc_volatility_shock: {e}")

    ctx_after = get_btc_shock_context()
    if ctx_after["active"]:
        return True, ctx_after["remaining_min"]

    return False, 0.0


def evaluate_watchlist_coiling_candidate(symbol: str, df_tf, micro: dict = None, tf_states: dict = None, tf_label: str = "1H", tf_data: dict = None) -> dict:
    """
    Performs institutional 6-point verification for Stage 1: Watchlist Coiling / Pre-Squeeze Radar (1H TF & Above).
    Uses completed closed candles, 1H+4H trend / meaningful funding alignment, BTC Micro-Gate pre-check,
    and ATR-buffered invalidation SL so normal wicks do not falsely kill valid squeezes.
    """
    if df_tf is None or len(df_tf) < 26:
        return {"eligible": False, "reason": "Insufficient candles"}

    try:
        import zoneinfo
        from datetime import datetime, timezone
        from config import US_STOCK_TOKENS, is_btc_or_eth_symbol, is_weekend_analysis_blocked
        import pandas as pd

        if is_weekend_analysis_blocked(symbol):
            return {"eligible": False, "reason": "Commodity/US equity market closed on weekend"}

        # Always evaluate on COMPLETED closed candles (exclude live forming bar iloc[-1])
        df_eval = df_tf.iloc[:-1] if len(df_tf) >= 26 else df_tf
        is_btc_eth = is_btc_or_eth_symbol(symbol)

        # ── TICK 1: ACTIVE MARKET & LIQUIDITY CHECK ──
        sym_clean = symbol.upper().strip()
        sym_base = sym_clean.split("/")[0].replace("USDT", "")

        stock_tokens = set(US_STOCK_TOKENS)
        stock_tokens.update({"INTC", "AMD", "BABA", "DIS", "PYPL", "BA", "XOM", "SOXL", "SNDK", "SPY", "QQQ"})
        if sym_base in stock_tokens:
            tz_ist = zoneinfo.ZoneInfo("Asia/Kolkata")
            now_ist = datetime.now(timezone.utc).astimezone(tz_ist)
            if now_ist.weekday() >= 5:
                return {"eligible": False, "reason": "US stock closed on weekend"}

        n_bars = 24 if tf_label.upper() == "1H" else 96
        vol_slice = df_eval['volume'].iloc[-n_bars:] if len(df_eval) >= n_bars else df_eval['volume']
        price_slice = df_eval['close'].iloc[-n_bars:] if len(df_eval) >= n_bars else df_eval['close']
        vol_24h_usd = float((vol_slice * price_slice).sum())

        is_gold = "XAU" in sym_clean or "GOLD" in sym_clean
        is_gold_or_stock = is_gold or (sym_base in stock_tokens)
        if not is_gold_or_stock and vol_24h_usd < 2_500_000.0:
            return {"eligible": False, "reason": f"24h volume ${vol_24h_usd/1e6:.1f}M below $2.5M threshold"}

        # ── TICK 2: VOLATILITY SQUEEZE PINCH (TTM Squeeze or BB Width Pinch <= 4.5%) ──
        close = df_eval['close']
        bb_mid = close.rolling(20).mean()
        bb_std = close.rolling(20).std()
        bb_upper = bb_mid + (2.0 * bb_std)
        bb_lower = bb_mid - (2.0 * bb_std)
        bb_width_pct = float((bb_upper.iloc[-1] - bb_lower.iloc[-1]) / bb_mid.iloc[-1]) * 100.0

        kc_mid = close.ewm(span=20, adjust=False).mean()
        high_low = df_eval['high'] - df_eval['low']
        high_close = (df_eval['high'] - close.shift(1)).abs()
        low_close = (df_eval['low'] - close.shift(1)).abs()
        tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
        atr_20 = tr.rolling(20).mean()
        atr_14_ser = tr.rolling(14).mean()
        kc_upper = kc_mid + (1.5 * atr_20)
        kc_lower = kc_mid - (1.5 * atr_20)

        ttm_squeeze = bool((bb_lower.iloc[-1] >= kc_lower.iloc[-1]) and (bb_upper.iloc[-1] <= kc_upper.iloc[-1]))
        max_bb_width = 4.50 if tf_label.upper() == "1H" else 2.50
        is_bb_pinched = bb_width_pct <= max_bb_width

        if not (ttm_squeeze or is_bb_pinched):
            return {"eligible": False, "reason": f"No squeeze pinch (TTM: {ttm_squeeze}, BB width: {bb_width_pct:.2f}%)"}

        # ── TICK 3: GENUINE RANGE COMPRESSION (12 closed 1H bars) ──
        recent_12 = df_eval.iloc[-12:]
        range_high = float(recent_12['high'].max())
        range_low = float(recent_12['low'].min())
        curr_price = float(df_eval['close'].iloc[-1])
        if curr_price <= 0:
            return {"eligible": False, "reason": "Invalid price"}

        compression_pct = ((range_high - range_low) / curr_price) * 100.0
        if is_btc_eth and tf_label.upper() == "1H":
            # Backtest-verified tight compression band for BTC/ETH 1H squeezes (0.60% - 4.50%)
            min_comp = 0.60
            max_comp = 4.50
        else:
            min_comp = 0.40 if tf_label.upper() == "1H" else 0.30
            max_comp = (6.00 if ttm_squeeze else 5.00) if tf_label.upper() == "1H" else 2.50

        if compression_pct < min_comp:
            return {"eligible": False, "reason": f"Dead flatline (compression {compression_pct:.2f}% < {min_comp}%)"}
        if compression_pct > max_comp:
            return {"eligible": False, "reason": f"Not coiled (compression {compression_pct:.2f}% > {max_comp}%)"}

        # ── TICK 4: SMART MONEY ACCUMULATION (Neutral/Positive OI; reject only heavy dumping < -1.50%) ──
        micro = micro or {}
        oi_change_1h = float(micro.get("oi_change_1h_pct", 0.0))
        if not is_gold_or_stock and oi_change_1h < -1.50:
            return {"eligible": False, "reason": f"Heavy OI outflow {oi_change_1h:+.2f}% < -1.50%"}

        # ── TICK 5: TREND & LEVERAGE ALIGNMENT ──
        # BTC & ETH require strict 1H+4H+1D triple HTF alignment; Altcoins/Commodities keep 1H+4H or funding dislocation.
        funding_pct = float(micro.get("funding_pct", 0.0))
        tf_states = tf_states or {}
        h1_trend = str(tf_states.get("1H", "neutral")).lower()
        h4_trend = str(tf_states.get("4H", "neutral")).lower()
        d1_trend = str(tf_states.get("1D", "neutral")).lower()

        if is_btc_eth:
            if h1_trend == "bullish" and h4_trend == "bullish" and d1_trend == "bullish":
                direction = "BUY"
                squeeze_type = "🚀 SHORT SQUEEZE (1H+4H+1D Bullish Base)"
            elif h1_trend == "bearish" and h4_trend == "bearish" and d1_trend == "bearish":
                direction = "SELL"
                squeeze_type = "🩸 LONG SQUEEZE (1H+4H+1D Bearish Breakdown)"
            else:
                return {"eligible": False, "reason": f"BTC/ETH require 1H+4H+1D alignment (1H={h1_trend}, 4H={h4_trend}, 1D={d1_trend})"}
        elif h1_trend == "bullish" and h4_trend == "bullish":
            direction = "BUY"
            squeeze_type = "🚀 SHORT SQUEEZE (Bullish Trend Base)"
        elif h1_trend == "bearish" and h4_trend == "bearish":
            direction = "SELL"
            squeeze_type = "🩸 LONG SQUEEZE (Bearish Trend Breakdown)"
        elif funding_pct <= -0.0250:
            direction = "BUY"
            squeeze_type = "🚀 SHORT SQUEEZE (Heavy Trapped Shorts)"
        elif funding_pct >= 0.0250:
            direction = "SELL"
            squeeze_type = "🩸 LONG SQUEEZE (Heavy Trapped Longs)"
        else:
            return {"eligible": False, "reason": f"No 1H+4H alignment (1H={h1_trend}, 4H={h4_trend}) or extreme funding"}

        # Pre-check Stage 1 with BTC Micro-Gate so Stage 1 only tracks setups Stage 2 can actually take
        try:
            from market_cache import is_btc_safe_for_altcoins
            btc_ok, btc_reason = is_btc_safe_for_altcoins(direction, symbol, tf_data)
            if not btc_ok:
                return {"eligible": False, "reason": f"BTC Micro-Gate mismatch: {btc_reason}"}
        except Exception:
            pass

        # ── TICK 6: OUTER BREAKOUT TRIGGER & ATR/STRUCTURE-SAFE INVALIDATION ──
        atr_val = float(atr_14_ser.iloc[-1]) if not pd.isna(atr_14_ser.iloc[-1]) else (curr_price * 0.01)
        inv_buffer = max(curr_price * 0.008, 0.60 * atr_val)
        if direction == "BUY":
            trigger_entry = range_high * 1.001
            invalidation_sl = range_low - inv_buffer
        else:
            trigger_entry = range_low * 0.999
            invalidation_sl = range_high + inv_buffer

        # Coiling Quality Score (Positive OI gets bonus, flat OI remains eligible)
        coiling_score = (max_comp - compression_pct) * 2.0 + min(max(oi_change_1h, 0.0), 5.0) * 1.5 + (2.0 if ttm_squeeze else 0.0)

        return {
            "eligible": True,
            "symbol": symbol,
            "tf_label": tf_label.upper(),
            "direction": direction,
            "squeeze_type": squeeze_type,
            "funding_pct": funding_pct,
            "oi_change_1h": oi_change_1h,
            "compression_pct": round(compression_pct, 2),
            "vol_24h_usd": vol_24h_usd,
            "ttm_squeeze": ttm_squeeze,
            "bb_width": round(bb_width_pct, 2),
            "range_high": range_high,
            "range_low": range_low,
            "trigger_entry": trigger_entry,
            "invalidation_sl": invalidation_sl,
            "curr_price": curr_price,
            "tf_states": tf_states,
            "coiling_score": round(coiling_score, 2),
            "session_info": micro.get("session_info")
        }
    except Exception as e:
        logger.warning(f"Error evaluating watchlist coiling for {symbol}: {e}")
        return {"eligible": False, "reason": str(e)}


def evaluate_btc_3m_15m_setup(
    df_3m: pd.DataFrame,
    df_15m: pd.DataFrame,
    df_1h: pd.DataFrame = None,
    *,
    symbol: str = "BTC/USDT",
    now_utc: datetime = None,
    max_candle_age_secs: int = 210,
) -> dict | None:
    """
    BTC-only 15m Trend + 3m EMA 9/26 Crossover Engine (backtested PF 1.66-2.38, MaxSL<=3):
      - Alignment: Closed 15m EMA9/26 trend must match 3m crossover direction (BUY/SELL).
      - Quality: |EMA9-EMA26|/close >= 0.012%, 3m ADX >= 20, Body >= 25%,
        Volume > 1.2x SMA20, MACD aligned, 3m RSI in [42..62] (BUY) or [38..58] (SELL).
      - SL: Closed 15m 26 EMA +/- 0.35 * 15m ATR, clamped within BTC [0.65%, 1.60%].
      - Exit policy: B10 Early BE (+0.75R/+0.85R), then at +1.5R lock +1.0R & full-trail -0.75R
        with a hard 5.0R exchange cap so runners are never cut short at 1.5R.
    """
    if df_3m is None or df_15m is None or len(df_3m) < 50 or len(df_15m) < 50:
        return None

    df3 = _compute_indicators(df_3m)
    df15 = _compute_indicators(df_15m)

    if max_candle_age_secs is not None:
        ref_now = now_utc or datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=timezone.utc)
        ts_open = pd.Timestamp(df3.index[-2])
        if ts_open.tzinfo is None:
            ts_open = ts_open.tz_localize("UTC")
        else:
            ts_open = ts_open.tz_convert("UTC")
        age_secs = (ref_now - (ts_open.to_pydatetime() + timedelta(minutes=3))).total_seconds()
        if age_secs < 0 or age_secs > max_candle_age_secs:
            return None

    prev3 = df3.iloc[-3]
    curr3 = df3.iloc[-2]
    curr15 = df15.iloc[-2]

    p9, p26 = float(prev3["ema_9"]), float(prev3["ema_26"])
    r9, r26 = float(curr3["ema_9"]), float(curr3["ema_26"])
    e9_15, e26_15 = float(curr15["ema_9"]), float(curr15["ema_26"])
    if any(np.isnan(v) for v in (p9, p26, r9, r26, e9_15, e26_15)):
        return None

    t15 = "bullish" if e9_15 > e26_15 else ("bearish" if e9_15 < e26_15 else "neutral")
    if p9 <= p26 and r9 > r26 and t15 == "bullish":
        signal = "BUY"
    elif p9 >= p26 and r9 < r26 and t15 == "bearish":
        signal = "SELL"
    else:
        return None

    entry_raw = float(curr3["close"])
    if entry_raw <= 0:
        return None
    if abs(r9 - r26) / entry_raw < 0.00012:
        return None

    adx3 = float(curr3.get("adx", 25.0))
    if np.isnan(adx3):
        adx3 = 25.0
    if adx3 < 20.0:
        return None

    hi3, lo3, op3 = float(curr3["high"]), float(curr3["low"]), float(curr3["open"])
    body_ratio = abs(entry_raw - op3) / max(hi3 - lo3, 1e-8)
    if body_ratio < 0.25:
        return None

    vol3 = float(curr3.get("volume", 0.0))
    vsma3 = float(curr3.get("vol_sma_20", 0.0))
    if not np.isnan(vsma3) and vsma3 > 0 and vol3 <= 1.2 * vsma3:
        return None

    macd_l = float(curr3.get("macd_line", 0.0))
    macd_s = float(curr3.get("macd_signal", 0.0))
    if np.isnan(macd_l) or np.isnan(macd_s):
        return None
    if (signal == "BUY" and macd_l <= macd_s) or (signal == "SELL" and macd_l >= macd_s):
        return None

    rsi3 = float(curr3.get("rsi", 50.0))
    if np.isnan(rsi3):
        return None
    if signal == "BUY" and not (42.0 <= rsi3 <= 62.0):
        return None
    if signal == "SELL" and not (38.0 <= rsi3 <= 58.0):
        return None

    atr15 = float(curr15.get("atr", np.nan))
    if np.isnan(atr15) or atr15 <= 0:
        atr15 = entry_raw * 0.003

    raw_sl = (e26_15 - 0.35 * atr15) if signal == "BUY" else (e26_15 + 0.35 * atr15)
    from executor import round_price
    entry = round_price(symbol, entry_raw)
    sl = round_price(symbol, clamp_sl_to_asset_bounds(symbol, entry, raw_sl, signal))
    if (signal == "BUY" and sl >= entry) or (signal == "SELL" and sl <= entry):
        sl = round_price(symbol, clamp_sl_to_asset_bounds(symbol, entry, 0.0, signal))

    risk = abs(entry - sl)
    if risk <= 0:
        return None

    tp_15r = round_price(symbol, (entry + 1.5 * risk) if signal == "BUY" else (entry - 1.5 * risk))

    adx1h_cur = None
    adx1h_prev = None
    if df_1h is not None and len(df_1h) >= 3:
        df1h = _compute_indicators(df_1h)
        if "adx" in df1h.columns:
            v_cur = df1h["adx"].iloc[-2]
            v_prv = df1h["adx"].iloc[-3]
            adx1h_cur = float(v_cur) if not pd.isna(v_cur) else None
            adx1h_prev = float(v_prv) if not pd.isna(v_prv) else None
    is_choppy = is_choppy_adx_regime(adx1=adx1h_cur, adx1_prev=adx1h_prev, entry_adx=adx1h_cur)
    cap_r_3m = _resolve_runner_cap_r(symbol, setup_kind="breakout", is_choppy=is_choppy)
    tp_cap = round_price(symbol, (entry + cap_r_3m * risk) if signal == "BUY" else (entry - cap_r_3m * risk))

    return {
        "symbol": symbol,
        "signal": signal,
        "entry": entry,
        "sl": sl,
        "tp1": tp_cap,
        "tp2": tp_cap,
        "tp_trigger_15r": tp_15r,
        "target_r": cap_r_3m,
        "auto_be_r": 0.75 if is_choppy else 0.85,
        "is_choppy_entry": is_choppy,
        "entry_adx_1h": adx1h_cur,
        "full_trail_mode": True,
        "trail_trigger_r": FULL_TRAIL_DEFAULT_TRIGGER_R,
        "trail_lock_r": FULL_TRAIL_DEFAULT_LOCK_R,
        "trail_gap_r": 0.0,
        "rsi": rsi3,
        "adx": adx3,
        "volume": vol3,
        "volume_sma": vsma3,
        "macd_line": macd_l,
        "macd_signal_val": macd_s,
        "body_ratio": body_ratio,
        "candle_ts": str(df3.index[-2]),
    }


def compute_full_trail_step_sl(
    direction: str,
    entry_price: float,
    risk_step: float,
    mark_price: float,
    current_sl: float,
    peak_r: float,
    *,
    trigger_r: float = FULL_TRAIL_DEFAULT_TRIGGER_R,
    lock_r: float = FULL_TRAIL_DEFAULT_LOCK_R,
    gap_r: float = FULL_TRAIL_TREND_GAP_R,
    min_mark_gap_pct: float = 0.0015,
    already_armed: bool = False,
) -> tuple[float | None, float, bool]:
    """
    Computes next monotonic SL for 1:1+ Full-Trail positions:
      - Tracks highest favorable excursion `new_peak_r`.
      - Once price clears 1R + breathing space (`max(trigger_r, lock_r + 0.20%/sl_pct)`),
        immediately locks at least `lock_r` (+1.02R, guaranteeing >= 1:1 net after fees).
      - Trails upward at `max(lock_r, new_peak_r - gap_r)` with breathing space and clamps
        at least `min_mark_gap_pct` behind `mark_price` so Shark never rejects (error 3011).
    Returns (new_sl_or_None, new_peak_r, is_armed).
    """
    if entry_price <= 0 or risk_step <= 0 or mark_price <= 0:
        return None, float(peak_r or 0.0), bool(already_armed)

    is_buy = str(direction).upper() in ("BUY", "LONG")
    prog_r = ((mark_price - entry_price) / risk_step) if is_buy else ((entry_price - mark_price) / risk_step)
    new_peak = max(float(peak_r or 0.0), prog_r)
    sl_pct = risk_step / entry_price
    min_arm_r = float(lock_r) + ((float(min_mark_gap_pct) + 0.0005) / max(sl_pct, 1e-6))
    eff_trigger_r = max(float(trigger_r), min_arm_r)
    armed = bool(already_armed) or (new_peak >= eff_trigger_r)
    if not armed:
        return None, new_peak, False

    desired_r = max(float(lock_r), new_peak - float(gap_r))
    # Use a tight 0.02% gate for the initial jump that locks 1:1, then a wider anti-churn step afterward.
    lock_floor_px = (entry_price + float(lock_r) * risk_step) if is_buy else (entry_price - float(lock_r) * risk_step)
    needs_initial_lock = (
        current_sl <= 0
        or (is_buy and current_sl < lock_floor_px * 0.9998)
        or ((not is_buy) and current_sl > lock_floor_px * 1.0002)
    )
    step_pct = 0.0002 if needs_initial_lock else min(0.0012, max(0.0005, 0.15 * sl_pct))

    if is_buy:
        raw_sl = entry_price + desired_r * risk_step
        max_safe = mark_price * (1.0 - float(min_mark_gap_pct))
        cand_sl = min(raw_sl, max_safe)
        if cand_sl <= entry_price:
            return None, new_peak, True
        if current_sl > 0 and cand_sl <= current_sl * (1.0 + step_pct):
            return None, new_peak, True
        return cand_sl, new_peak, True

    raw_sl = entry_price - desired_r * risk_step
    min_safe = mark_price * (1.0 + float(min_mark_gap_pct))
    cand_sl = max(raw_sl, min_safe)
    if cand_sl >= entry_price:
        return None, new_peak, True
    if current_sl > 0 and cand_sl >= current_sl * (1.0 - step_pct):
        return None, new_peak, True
    return cand_sl, new_peak, True


def compute_mid_profit_lock_sl(
    direction: str,
    entry_price: float,
    risk_step: float,
    mark_price: float,
    current_sl: float,
    *,
    trigger_r: float = MID_PROFIT_LOCK_TRIGGER_R,
    lock_r: float = MID_PROFIT_LOCK_R,
    min_mark_gap_pct: float = 0.0015,
    allow_below_entry: bool = False,
) -> float | None:
    """
    Smooth Step 2 Profit-Lock (+1.05R -> +0.55R) bridging Auto-BE and +1.25R 1:1+ Runner Arming.
    Guarantees monotonic advancement and stays >= min_mark_gap_pct behind live mark_price.
    """
    if entry_price <= 0 or risk_step <= 0 or mark_price <= 0:
        return None
    is_buy = str(direction or "").upper() in ("BUY", "LONG")
    prog_r = ((mark_price - entry_price) / risk_step) if is_buy else ((entry_price - mark_price) / risk_step)
    sl_pct = risk_step / entry_price
    eff_trigger_r = max(float(trigger_r), float(lock_r) + ((float(min_mark_gap_pct) + 0.0005) / max(sl_pct, 1e-6)))
    if prog_r < eff_trigger_r:
        return None

    if is_buy:
        raw_sl = entry_price + float(lock_r) * risk_step
        cand_sl = min(raw_sl, mark_price * (1.0 - float(min_mark_gap_pct)))
        if (not allow_below_entry) and cand_sl <= entry_price:
            return None
        if current_sl > 0 and cand_sl <= current_sl * 1.0002:
            return None
        return cand_sl

    raw_sl = entry_price - float(lock_r) * risk_step
    cand_sl = max(raw_sl, mark_price * (1.0 + float(min_mark_gap_pct)))
    if (not allow_below_entry) and cand_sl >= entry_price:
        return None
    if current_sl > 0 and cand_sl >= current_sl * 0.9998:
        return None
    return cand_sl


def compute_pre_tp_stagnation_sl(
    direction: str,
    entry_price: float,
    risk_step: float,
    mark_price: float,
    current_sl: float,
    age_minutes: float,
    peak_r: float = 0.0,
    *,
    tf_label: str = "",
    adx1: float | None = None,
    adx1_prev: float | None = None,
    entry_adx: float | None = None,
    is_choppy_entry: bool | None = None,
    min_mark_gap_pct: float = 0.0020,
) -> float | None:
    """
    Pre-TP Dead-Trade Stagnation Tightener:
    After 12-16 closed bars on the entry timeframe, if the position never crossed +0.35R
    and 1H ADX is weak (<25) or fading, tightens SL from -1.0R up to -0.35R (or +0.05R scratch
    if live mark >= +0.15R), keeping min_mark_gap_pct behind mark_price to prevent 3011 errors.
    """
    if entry_price <= 0 or risk_step <= 0 or mark_price <= 0 or age_minutes <= 0:
        return None

    tf_u = str(tf_label or "").upper().replace("MIN", "M").strip()
    bar_mins_map = {
        "3M": 48.0,    # 16 bars
        "5M": 120.0,   # 24 bars (give 5M setups 2h before stagnation cap)
        "15M": 240.0,  # 16 bars
        "30M": 360.0,  # 12 bars
    }
    min_age_mins = bar_mins_map.get(tf_u, 720.0)  # 12 bars on 1H / 4H / default
    if float(age_minutes) < min_age_mins:
        return None

    is_buy = str(direction or "").upper() in ("BUY", "LONG")
    prog_r = ((mark_price - entry_price) / risk_step) if is_buy else ((entry_price - mark_price) / risk_step)
    eff_peak_r = max(float(peak_r or 0.0), prog_r)
    if eff_peak_r >= 0.35:
        return None

    def _valid(v):
        try:
            fv = float(v)
            if fv == fv and fv > 0.0:
                return fv
        except (TypeError, ValueError):
            pass
        return None

    c_adx = _valid(adx1)
    p_adx = _valid(adx1_prev)
    e_adx = _valid(entry_adx)
    if c_adx is not None:
        fading_or_weak = (
            c_adx < 25.0
            or (p_adx is not None and c_adx < p_adx - 0.5)
            or (e_adx is not None and c_adx < e_adx - 1.0)
        )
    else:
        fading_or_weak = bool(is_choppy_entry)
    if not fading_or_weak:
        return None

    desired_r = 0.05 if prog_r >= 0.15 else -0.35
    if is_buy:
        raw_sl = entry_price + desired_r * risk_step
        cand_sl = min(raw_sl, mark_price * (1.0 - float(min_mark_gap_pct)))
        if current_sl > 0 and cand_sl <= current_sl * 1.0010:
            return None
        return cand_sl

    raw_sl = entry_price - desired_r * risk_step
    cand_sl = max(raw_sl, mark_price * (1.0 + float(min_mark_gap_pct)))
    if current_sl > 0 and cand_sl >= current_sl * 0.9990:
        return None
    return cand_sl


def compute_failed_breakout_early_cut_sl(
    direction: str,
    entry_price: float,
    risk_step: float,
    mark_price: float,
    current_sl: float,
    age_minutes: float,
    *,
    tf_label: str = "",
    two_bar_below_ema26: bool = False,
    two_bar_above_ema26: bool = False,
    min_mark_gap_pct: float = 0.0020,
) -> float | None:
    """
    Failed-Breakout Early Cut:
    Once >= 2 entry-timeframe bars have elapsed since position open, if 2 consecutive
    closed candles reclaim the wrong side of EMA26 while the trade is losing (-0.15R to -0.92R),
    tightens SL from -1.0R up to -0.45R (staying min_mark_gap_pct behind mark_price).
    """
    if entry_price <= 0 or risk_step <= 0 or mark_price <= 0 or age_minutes <= 0:
        return None
    tf_u = str(tf_label or "").upper().replace("MIN", "M").strip()
    bar_mins = {"3M": 3.0, "5M": 5.0, "15M": 15.0, "30M": 30.0, "1H": 60.0, "4H": 240.0, "1D": 1440.0}.get(tf_u, 60.0)
    if float(age_minutes) < (2.0 * bar_mins):
        return None

    is_buy = str(direction or "").upper() in ("BUY", "LONG")
    reclaimed_wrong = two_bar_below_ema26 if is_buy else two_bar_above_ema26
    if not reclaimed_wrong:
        return None

    prog_r = ((mark_price - entry_price) / risk_step) if is_buy else ((entry_price - mark_price) / risk_step)
    if prog_r >= -0.15 or prog_r <= -0.92:
        return None

    if is_buy:
        raw_sl = entry_price - 0.45 * risk_step
        cand_sl = min(raw_sl, mark_price * (1.0 - float(min_mark_gap_pct)))
        if current_sl > 0 and cand_sl <= current_sl * 1.0010:
            return None
        return cand_sl

    raw_sl = entry_price + 0.45 * risk_step
    cand_sl = max(raw_sl, mark_price * (1.0 + float(min_mark_gap_pct)))
    if current_sl > 0 and cand_sl >= current_sl * 0.9990:
        return None
    return cand_sl


def evaluate_sl_protection_plan(
    *,
    direction: str,
    entry_price: float,
    risk_step: float,
    mark_price: float,
    live_sl_price: float,
    shock_risk_step: float = 0.0,
    tp1: float = 0.0,
    state_entry: dict | None = None,
    peak_r_cached: float = 0.0,
    age_minutes: float | None = None,
    is_commodity: bool = False,
    is_stock: bool = False,
    is_btc_or_eth: bool = False,
    adx1: float | None = None,
    adx1_prev: float | None = None,
    shock_ctx: dict | None = None,
    sweep_ctx: dict | None = None,
    reclaim_snap: dict | None = None,
    tf_label: str = "1H",
    night_active: bool = False,
    cont_entry_sl: float = 0.0,
    lock_ages: dict[str, float] | None = None,
    done_locks: set[str] | None = None,
) -> dict:
    """
    Unified SL & Profit-Lock Decision Engine:
    Evaluates all trailing, sweep, auto-BE, night, continuation, and early-cut rules in one pure pass
    and returns candidate actions ordered so the highest protective SL wins monotonically.
    """
    empty_res = {"new_peak_r": float(peak_r_cached or 0.0), "persist_peak": False, "was_armed": False, "candidates": []}
    if entry_price <= 0 or risk_step <= 0 or mark_price <= 0:
        return empty_res

    st = state_entry or {}
    ages = lock_ages or {}
    done = done_locks or set()
    is_buy = str(direction or "").upper() in ("BUY", "LONG")
    dir_norm = "BUY" if is_buy else "SELL"

    is_at_be = (live_sl_price > 0 and entry_price > 0) and (
        (live_sl_price >= entry_price * 0.9995) if is_buy else (live_sl_price <= entry_price * 1.0005)
    )
    tp1_hit = bool(st.get("tp1_hit"))
    trail_stage = int(st.get("trail_stage") or 0)
    st_sig = str(st.get("direction") or st.get("signal") or "").upper()
    st_dir_ok = (not st_sig) or ((st_sig in ("BUY", "LONG")) == is_buy)
    uk = str(st.get("unique_key") or "")
    is_btc_3m = ("3M_BTC_SCALP" in uk)

    prog_r = ((mark_price - entry_price) if is_buy else (entry_price - mark_price)) / risk_step
    prog_pct = ((mark_price - entry_price) / entry_price) if is_buy else ((entry_price - mark_price) / entry_price)
    prev_peak_r = max(
        float(peak_r_cached or 0.0),
        float(st.get("full_trail_peak_r") or 0.0) if st_dir_ok else 0.0,
    )
    was_armed = bool(st_dir_ok and st.get("full_trail_armed"))
    choppy_regime = (
        bool(st["is_choppy_entry"])
        if (adx1 is None and st and st.get("is_choppy_entry") is not None)
        else is_choppy_adx_regime(adx1=adx1, adx1_prev=adx1_prev, entry_adx=st.get("entry_adx"))
    )
    implied_tp_r = (abs(float(tp1) - entry_price) / risk_step) if (tp1 and entry_price > 0 and risk_step > 0) else 0.0
    st_target_raw = float(st.get("target_r") or 0.0)
    is_full_trail = bool(
        st.get("full_trail_mode")
        or is_btc_3m
        or st_target_raw >= 1.35
        or implied_tp_r >= 1.35
    )
    sw_opp = (not is_commodity and not is_stock) and bool(
        (is_buy and (sweep_ctx or {}).get("sweep_down"))
        or ((not is_buy) and (sweep_ctx or {}).get("sweep_up"))
    )

    candidates = []
    has_be_or_profit_trigger = False
    new_peak_r = max(prev_peak_r, prog_r)

    # 1. Full 1:1+ Runner Trail
    if is_full_trail:
        trig_r_ft = float(st.get("trail_trigger_r") or FULL_TRAIL_DEFAULT_TRIGGER_R)
        lock_r_ft = float(st.get("trail_lock_r") or FULL_TRAIL_DEFAULT_LOCK_R)
        gap_r_ft = resolve_full_trail_gap_r(
            is_choppy=choppy_regime,
            is_btc_3m=is_btc_3m,
            explicit_gap_r=float(st.get("trail_gap_r") or 0.0),
        )
        if sw_opp:
            gap_r_ft = min(gap_r_ft, 0.25)
        cand_ft_sl, computed_peak, _ = compute_full_trail_step_sl(
            direction=dir_norm,
            entry_price=entry_price,
            risk_step=risk_step,
            mark_price=mark_price,
            current_sl=live_sl_price,
            peak_r=prev_peak_r,
            trigger_r=trig_r_ft,
            lock_r=lock_r_ft,
            gap_r=gap_r_ft,
            already_armed=was_armed,
        )
        new_peak_r = max(new_peak_r, computed_peak)
        if cand_ft_sl is not None and ages.get("_full_trail", float("inf")) >= 12.0:
            has_be_or_profit_trigger = True
            candidates.append({
                "rule": "full_trail",
                "priority": 100,
                "target_sl": float(cand_ft_sl),
                "lock_suffix": "_full_trail",
                "extra_lock_suffixes": ["_continuation_trail"],
                "is_trailed": True,
                "persist_be_hit": True,
                "state_updates": {
                    "be_hit": True,
                    "be_hit_time_shield": True,
                    "full_trail_armed": True,
                    "full_trail_peak_r": round(new_peak_r, 3),
                },
                "meta": {
                    "new_peak_r": new_peak_r,
                    "prev_peak_r": prev_peak_r,
                    "was_armed": was_armed,
                    "gap_r": gap_r_ft,
                },
            })

    if was_armed and is_at_be:
        has_be_or_profit_trigger = True

    # 2. BTC 15M Sweep Shield & Mid-Profit Lock
    if sw_opp and ages.get("_btc_sweep_lock", float("inf")) >= 20.0 and prog_r >= 0.75:
        sw_lock_r = MID_PROFIT_LOCK_R if prog_r >= 0.90 else 0.35
        cand_sw = compute_mid_profit_lock_sl(
            direction=dir_norm, entry_price=entry_price, risk_step=risk_step,
            mark_price=mark_price, current_sl=live_sl_price,
            trigger_r=0.75, lock_r=sw_lock_r, allow_below_entry=False,
        )
        if cand_sw is not None:
            has_be_or_profit_trigger = True
            candidates.append({
                "rule": "btc_sweep",
                "priority": 90,
                "target_sl": float(cand_sw),
                "lock_suffix": "_btc_sweep_lock",
                "extra_lock_suffixes": ["_auto_be"],
                "is_trailed": True,
                "persist_be_hit": True,
                "state_updates": {
                    "continuation_trailed": True,
                    "chop_be_locked": False,
                    "be_hit": True,
                    "be_hit_time_shield": True,
                },
                "meta": {"prog_r": prog_r, "desc": f"BTC 15M LIQUIDITY-SWEEP SHIELD ({sw_lock_r:+.2f}R LOCKED)"},
            })
    elif sw_opp and ages.get("_btc_sweep_pre", float("inf")) >= 20.0 and (prog_r >= 0.40 or new_peak_r >= 0.45) and prog_pct >= 0.0030:
        sl_pct_sw = max(risk_step / max(entry_price, 1e-9), 1e-6)
        sw_be_r = min(0.25, 0.0012 / sl_pct_sw)
        cand_sw_pre = compute_mid_profit_lock_sl(
            direction=dir_norm, entry_price=entry_price, risk_step=risk_step,
            mark_price=mark_price, current_sl=live_sl_price,
            trigger_r=0.20, lock_r=sw_be_r, min_mark_gap_pct=0.0015, allow_below_entry=False,
        )
        if cand_sw_pre is not None:
            has_be_or_profit_trigger = True
            candidates.append({
                "rule": "btc_sweep_pre",
                "priority": 85,
                "target_sl": float(cand_sw_pre),
                "lock_suffix": "_btc_sweep_pre",
                "extra_lock_suffixes": ["_auto_be"],
                "is_trailed": True,
                "persist_be_hit": True,
                "state_updates": {
                    "continuation_trailed": True,
                    "chop_be_locked": False,
                    "be_hit": True,
                    "be_hit_time_shield": True,
                },
                "meta": {"prog_r": prog_r, "desc": "BTC 15M SWEEP CTC BREAKEVEN LOCK (+0.12% PROTECTED)"},
            })

    is_mid_eligible = bool(
        is_full_trail and (
            st.get("full_trail_mode") or is_btc_3m or st_target_raw <= 0.0
        )
    )
    if is_mid_eligible and prog_r >= MID_PROFIT_LOCK_TRIGGER_R and ages.get("_mid_lock", float("inf")) >= 20.0:
        cand_mid = compute_mid_profit_lock_sl(
            direction=dir_norm, entry_price=entry_price, risk_step=risk_step,
            mark_price=mark_price, current_sl=live_sl_price,
            trigger_r=MID_PROFIT_LOCK_TRIGGER_R, lock_r=MID_PROFIT_LOCK_R,
        )
        if cand_mid is not None:
            has_be_or_profit_trigger = True
            candidates.append({
                "rule": "mid_lock",
                "priority": 92,
                "target_sl": float(cand_mid),
                "lock_suffix": "_mid_lock",
                "extra_lock_suffixes": ["_auto_be"],
                "is_trailed": True,
                "persist_be_hit": True,
                "state_updates": {
                    "continuation_trailed": True,
                    "chop_be_locked": False,
                    "be_hit": True,
                    "be_hit_time_shield": True,
                },
                "meta": {"prog_r": prog_r, "desc": f"MID-PROFIT LOCK ARMED (+{MID_PROFIT_LOCK_R:.2f}R @ +{MID_PROFIT_LOCK_TRIGGER_R:g}R)"},
            })

    # 3. BE Shields (Auto-BE / Chop Cash-Lock, Night BE, Anti-Shock BE)
    if (not is_at_be) and (not tp1_hit) and trail_stage <= 0:
        eff_target_r = st_target_raw if st_target_raw > 0 else (
            FULL_TRAIL_BREAKOUT_TARGET_R
            if ("3M_BTC_SCALP" in uk or "1H_RangeBreak" in uk or "Squeeze" in uk or "RunawayChase" in uk)
            else (FULL_TRAIL_DEFAULT_TARGET_R if st.get("full_trail_mode") else 1.5)
        )
        is_full_trail_be = bool(
            st.get("full_trail_mode")
            or is_btc_3m
            or ((not st) and implied_tp_r >= MIN_LP_FRONTRUN_R)
            or st_target_raw in (
                FULL_TRAIL_CHOP_TARGET_R, FULL_TRAIL_DEFAULT_TARGET_R,
                FULL_TRAIL_BREAKOUT_CHOP_R, FULL_TRAIL_BREAKOUT_TARGET_R,
            )
        )
        auto_be_r, be_buf_pct = resolve_regime_auto_be_params(
            target_r=eff_target_r,
            is_choppy=choppy_regime,
            is_btc_or_eth_squeeze=bool(is_btc_or_eth and ("1H_SqueezeBreakout" in uk or "1H_RangeBreak" in uk)),
            explicit_auto_be_r=float(st.get("auto_be_r") or 0.0),
            is_eth_tight_squeeze=bool(("15M_TightSqueeze" in uk) or st.get("is_eth_tight_squeeze")),
            is_full_trail=is_full_trail_be,
        )
        if auto_be_r > 0 and prog_r >= auto_be_r and ages.get("_auto_be", float("inf")) > 120.0:
            has_be_or_profit_trigger = True
            is_chop_lock = bool(choppy_regime and be_buf_pct >= 0.0020)
            be_sl_t = entry_price * ((1.0 + be_buf_pct) if is_buy else (1.0 - be_buf_pct))
            candidates.append({
                "rule": "auto_be",
                "priority": 80,
                "target_sl": float(be_sl_t),
                "lock_suffix": "_auto_be",
                "extra_lock_suffixes": [],
                "is_trailed": True,
                "persist_be_hit": True,
                "state_updates": {"be_hit": True, "be_hit_time_shield": True, "chop_be_locked": is_chop_lock},
                "meta": {
                    "auto_be_r": auto_be_r,
                    "is_chop_lock": is_chop_lock,
                    "lock_hdr": "CHOP CASH-LOCK" if is_chop_lock else "AUTO-BREAKEVEN",
                    "lock_note": "+0.22% Cash-in-Hand" if is_chop_lock else "+0.12% Fee-Buffered BE",
                },
            })

        if night_active and prog_r >= 0.50 and ages.get("_night_be", float("inf")) > 120.0:
            has_be_or_profit_trigger = True
            night_sl_t = entry_price * (1.0012 if is_buy else 0.9988)
            candidates.append({
                "rule": "night_be",
                "priority": 75,
                "target_sl": float(night_sl_t),
                "lock_suffix": "_night_be",
                "extra_lock_suffixes": [],
                "is_trailed": True,
                "persist_be_hit": True,
                "state_updates": {"be_hit": True, "be_hit_time_shield": True, "night_be_locked": True},
                "meta": {},
            })

        s_ctx = shock_ctx or {}
        if (
            (not is_commodity and not is_stock)
            and s_ctx.get("active")
            and s_ctx.get("direction")
            and s_ctx.get("direction") != dir_norm
            and ages.get("_shock_be", float("inf")) > 120.0
        ):
            s_step = shock_risk_step if shock_risk_step > 0 else risk_step
            shock_reached = (
                (is_buy and mark_price >= entry_price + 0.70 * s_step)
                or ((not is_buy) and mark_price <= entry_price - 0.70 * s_step)
            )
            if shock_reached:
                has_be_or_profit_trigger = True
                shock_sl_t = entry_price * (1.0005 if is_buy else 0.9995)
                candidates.append({
                    "rule": "shock_be",
                    "priority": 70,
                    "target_sl": float(shock_sl_t),
                    "lock_suffix": "_shock_be",
                    "extra_lock_suffixes": [],
                    "is_trailed": True,
                    "persist_be_hit": True,
                    "state_updates": {"be_hit": True, "be_hit_time_shield": True},
                    "meta": {"shock_dir": s_ctx.get("direction")},
                })

    # 4. Continuation Entry-SL Ratchet (0.50% safe cushion)
    st_pending = (not st) or str(st.get("outcome") or "PENDING").upper() == "PENDING"
    if cont_entry_sl > 0 and st_dir_ok and st_pending and ages.get("_cont_entry_sl", float("inf")) > 120.0:
        cushion_ok = (mark_price >= cont_entry_sl * 1.005) if is_buy else (mark_price <= cont_entry_sl * 0.995)
        tighter_ok = (
            live_sl_price <= 0
            or (is_buy and cont_entry_sl > live_sl_price * 1.002)
            or ((not is_buy) and cont_entry_sl < live_sl_price * 0.998)
        )
        if cushion_ok and tighter_ok:
            cont_is_be = (is_buy and cont_entry_sl >= entry_price * 0.9995) or ((not is_buy) and cont_entry_sl <= entry_price * 1.0005)
            candidates.append({
                "rule": "cont_entry_sl",
                "priority": 65,
                "target_sl": float(cont_entry_sl),
                "lock_suffix": "_cont_entry_sl",
                "extra_lock_suffixes": ["_continuation_trail"],
                "is_trailed": cont_is_be,
                "persist_be_hit": False,
                "state_updates": {"cur_sl": float(cont_entry_sl), "continuation_trailed": True},
                "meta": {},
            })

    # 5. Early Loss-Cutting Capital Shields (only when NOT at BE, NOT tp1_hit, NOT triggered for BE/trail this tick)
    if (not is_btc_3m) and (not tp1_hit) and (not is_at_be) and (not has_be_or_profit_trigger) and age_minutes is not None:
        if "_failed_reclaim_done" not in done and reclaim_snap:
            cand_fb = compute_failed_breakout_early_cut_sl(
                direction=dir_norm,
                entry_price=entry_price,
                risk_step=risk_step,
                mark_price=mark_price,
                current_sl=live_sl_price,
                age_minutes=age_minutes,
                tf_label=tf_label,
                two_bar_below_ema26=bool(reclaim_snap.get("two_bar_below_ema26")),
                two_bar_above_ema26=bool(reclaim_snap.get("two_bar_above_ema26")),
            )
            if cand_fb is not None:
                candidates.append({
                    "rule": "failed_breakout",
                    "priority": 40,
                    "target_sl": float(cand_fb),
                    "lock_suffix": "_failed_reclaim_done",
                    "extra_lock_suffixes": [],
                    "is_trailed": False,
                    "persist_be_hit": False,
                    "state_updates": {"early_cut_locked": True},
                    "meta": {"tf_label": tf_label},
                })

        if "_stagnation_done" not in done:
            cand_stag = compute_pre_tp_stagnation_sl(
                direction=dir_norm,
                entry_price=entry_price,
                risk_step=risk_step,
                mark_price=mark_price,
                current_sl=live_sl_price,
                age_minutes=age_minutes,
                peak_r=new_peak_r,
                tf_label=tf_label,
                adx1=adx1,
                adx1_prev=adx1_prev,
                entry_adx=st.get("entry_adx"),
                is_choppy_entry=st.get("is_choppy_entry"),
            )
            if cand_stag is not None:
                cand_stag_be = (is_buy and cand_stag >= entry_price) or ((not is_buy) and cand_stag <= entry_price)
                candidates.append({
                    "rule": "stagnation",
                    "priority": 30,
                    "target_sl": float(cand_stag),
                    "lock_suffix": "_stagnation_done",
                    "extra_lock_suffixes": [],
                    "is_trailed": cand_stag_be,
                    "persist_be_hit": False,
                    "state_updates": {"early_cut_locked": True},
                    "meta": {"age_minutes": age_minutes, "peak_r": new_peak_r},
                })

    # Rank: most favorable protective SL first; tie-break by explicit rule priority
    candidates.sort(
        key=lambda c: (c["target_sl"] if is_buy else -c["target_sl"], c["priority"]),
        reverse=True,
    )
    persist_peak = bool((was_armed or new_peak_r >= 0.35) and new_peak_r >= prev_peak_r + 0.15)
    return {
        "new_peak_r": new_peak_r,
        "persist_peak": persist_peak,
        "was_armed": was_armed,
        "sw_opp": sw_opp,
        "candidates": candidates,
    }
