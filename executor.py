# -*- coding: utf-8 -*-
"""
executor.py — Automated Trade Execution & Order Bracket Engine for Shark Exchange (India).

Enforces Master Production Strategy:
1. Fixed 10x Leverage on all executed trades.
2. Dynamic 4.0% Available (Free) Margin Sizing per trade (Min ₹500 floor).
3. Single Target Bracket Structure (User Directive: 100% Full Profit Booking at TP1):
   - 1 Entry Limit Order at Entry Price (30-min fill timeout).
   - TP1 (100% Full Position Quantity) @ exact Target R (1.5R for retest/cross/reversal, 2.2R for breakdown/breakout).
   - 1 Stop-Loss STOP_LIMIT Order placed strictly with 26 EMA buffer (+0.25*ATR).
4. 100% Cash-In-Wallet Exit:
   - Positions close 100% at TP1 with zero runner retracement and zero trailing giveback.
   - 20-Hour Position Timeout: Squares off stagnant trades at live market price.
5. Strict Single Order Margin Shield:
   - Maximum 1 active order or open position per coin across exchange.
   - Rejects duplicate signal orders for the same coin to prevent multiple margin blocks.
6. Uncapped Concurrent Portfolio:
   - Driven dynamically by broker free margin availability (zero artificial trade count caps).
7. 15-Second Background Auto-Healing Loop:
   - Verifies bracket integrity and restores any missing SL/TP orders automatically.
8. Liquidation Shield:
   - SL mathematically clamped >= 2.5% inside exchange liquidation price.
"""


import os
import re
import math
import time
import hmac
import hashlib
import json
import logging
import asyncio
import aiohttp
from datetime import datetime, timezone, timedelta
import random

# Runtime contract capability caches shared across Shark accounts
_SYMBOL_MAX_PRICE_DECIMALS: dict[str, int] = {}
_SYMBOL_MAX_QTY_DECIMALS: dict[str, int] = {}
_SYMBOL_MIN_ORDER_QTY_OVERRIDES: dict[str, float] = {}
_UNSUPPORTED_SHARK_CONTRACTS: dict[str, float] = {}
_UNSUPPORTED_CONTRACT_TTL_SECONDS = 21600.0
_SUPPORTED_SHARK_CONTRACTS: set[str] = set()
_SUPPORTED_SHARK_CONTRACTS_TS: float = 0.0
_SUPPORTED_CONTRACTS_TTL_SECONDS = 3600.0
_SUPPORTED_CONTRACTS_FETCH_LOCKS: dict[int, asyncio.Lock] = {}
_UNSUPPORTED_CONTRACT_RE = re.compile(r"(?:['\"]?error['\"]?\s*[:=]\s*['\"]?2303['\"]?|contract\s+pair\s+not\s+found)", re.IGNORECASE)
_PRICE_PRECISION_RE = re.compile(r"price\s+precision\s+should\s+be\s+less\s+than\s+(\d+)", re.IGNORECASE)
_QTY_PRECISION_RE = re.compile(r"quantity\s+precision\s+should\s+be\s+less\s+than\s+(\d+)", re.IGNORECASE)
_MIN_QTY_RE = re.compile(r"(?:min(?:imum)?\s+(?:order\s+)?(?:quantity|size|amount)\s*(?:is|should\s+be\s*(?:>=|greater\s+than\s+or\s+equal\s+to)?)?\s*[:=]?\s*([0-9]*\.?[0-9]+))", re.IGNORECASE)


def clear_shark_contract_caches() -> None:
    global _SUPPORTED_SHARK_CONTRACTS_TS
    _SYMBOL_MAX_PRICE_DECIMALS.clear()
    _SYMBOL_MAX_QTY_DECIMALS.clear()
    _SYMBOL_MIN_ORDER_QTY_OVERRIDES.clear()
    _UNSUPPORTED_SHARK_CONTRACTS.clear()
    _SUPPORTED_SHARK_CONTRACTS.clear()
    _SUPPORTED_SHARK_CONTRACTS_TS = 0.0


def is_unsupported_shark_contract(symbol: str) -> bool:
    clean_sym = clean_contract_symbol(symbol)
    if not clean_sym:
        return False
    ts = _UNSUPPORTED_SHARK_CONTRACTS.get(clean_sym)
    if ts is not None:
        if (time.monotonic() - ts) >= _UNSUPPORTED_CONTRACT_TTL_SECONDS:
            _UNSUPPORTED_SHARK_CONTRACTS.pop(clean_sym, None)
        else:
            return True
    if _SUPPORTED_SHARK_CONTRACTS and (time.monotonic() - _SUPPORTED_SHARK_CONTRACTS_TS) < _SUPPORTED_CONTRACTS_TTL_SECONDS:
        if clean_sym not in _SUPPORTED_SHARK_CONTRACTS:
            return True
    return False


def _parse_shark_exchange_info_contracts(payload) -> set[str]:
    """Extracts active listed contract symbols from Shark /v1/exchange/exchangeInfo."""
    raw_list: list = []
    if isinstance(payload, list):
        raw_list = payload
    elif isinstance(payload, dict):
        inner = payload.get("data") if isinstance(payload.get("data"), (dict, list)) else payload
        if isinstance(inner, list):
            raw_list = inner
        elif isinstance(inner, dict):
            for key in ("contracts", "symbols", "instruments", "markets"):
                if isinstance(inner.get(key), list):
                    raw_list = inner[key]
                    break
    inactive_statuses = {"DELISTED", "INACTIVE", "DISABLED", "CLOSED", "SETTLED", "BREAK", "HALT"}
    loaded: set[str] = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        sym_raw = item.get("name") or item.get("symbol") or item.get("contractName") or ""
        sym_name = clean_contract_symbol(str(sym_raw))
        if not sym_name:
            continue
        status_val = str(item.get("status") or item.get("contractStatus") or "").strip().upper()
        if status_val in inactive_statuses:
            continue
        loaded.add(sym_name)
    return loaded


async def refresh_shark_supported_contracts(session, force: bool = False) -> bool:
    """Refreshes the positive cache of listed Shark contracts from public exchangeInfo."""
    global _SUPPORTED_SHARK_CONTRACTS_TS
    if not isinstance(session, aiohttp.ClientSession):
        return False
    if (
        not force
        and _SUPPORTED_SHARK_CONTRACTS
        and (time.monotonic() - _SUPPORTED_SHARK_CONTRACTS_TS) < _SUPPORTED_CONTRACTS_TTL_SECONDS
    ):
        return True
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = 0
    lock = _SUPPORTED_CONTRACTS_FETCH_LOCKS.get(loop_id)
    if lock is None:
        lock = asyncio.Lock()
        _SUPPORTED_CONTRACTS_FETCH_LOCKS[loop_id] = lock
    async with lock:
        if (
            not force
            and _SUPPORTED_SHARK_CONTRACTS
            and (time.monotonic() - _SUPPORTED_SHARK_CONTRACTS_TS) < _SUPPORTED_CONTRACTS_TTL_SECONDS
        ):
            return True
        try:
            url = f"{os.getenv('SHARK_BASE_URL', 'https://api.sharkexchange.in').rstrip('/')}/v1/exchange/exchangeInfo"
            async with session.get(
                url,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status != 200:
                    return False
                data = await resp.json(content_type=None)
            loaded = _parse_shark_exchange_info_contracts(data)
            if len(loaded) >= 10:
                _SUPPORTED_SHARK_CONTRACTS.clear()
                _SUPPORTED_SHARK_CONTRACTS.update(loaded)
                _SUPPORTED_SHARK_CONTRACTS_TS = time.monotonic()
                return True
        except Exception as exc:
            logging.getLogger("binance_ema_bot").debug(f"Shark exchangeInfo refresh skipped: {exc}")
    return False


def mark_unsupported_shark_contract(symbol: str) -> None:
    clean_sym = clean_contract_symbol(symbol)
    if clean_sym:
        _UNSUPPORTED_SHARK_CONTRACTS[clean_sym] = time.monotonic()


def _is_contract_not_found_error(err_data) -> bool:
    return bool(err_data and _UNSUPPORTED_CONTRACT_RE.search(str(err_data)))


def _extract_max_price_decimals(err_data):
    if not err_data:
        return None
    m = _PRICE_PRECISION_RE.search(str(err_data))
    return max(0, int(m.group(1)) - 1) if m else None


def _extract_max_qty_decimals(err_data):
    if not err_data:
        return None
    m = _QTY_PRECISION_RE.search(str(err_data))
    return max(0, int(m.group(1)) - 1) if m else None


def _extract_min_order_qty(err_data):
    if not err_data or "3010" not in str(err_data):
        return None
    m = _MIN_QTY_RE.search(str(err_data))
    if not m:
        return None
    try:
        val = float(m.group(1))
        return val if val > 0 else None
    except (ValueError, TypeError):
        return None


def _is_shark_order_accepted(status: int, data) -> tuple:
    resp_obj = data.get("data") if (isinstance(data, dict) and isinstance(data.get("data"), dict)) else data
    accepted = (
        status in (200, 201)
        and isinstance(resp_obj, dict)
        and not (isinstance(data, dict) and data.get("error"))
        and not resp_obj.get("error")
        and (bool(resp_obj.get("id")) or bool(resp_obj.get("orderId")) or bool(resp_obj.get("clientOrderId")))
    )
    return accepted, resp_obj

from config import (
    SHARK_API_KEY,
    SHARK_API_SECRET,
    SHARK_BASE_URL,
    AUTO_TRADING_ENABLED,
    AUTO_TRADE_EXCLUDED_SYMBOLS,
    AUTO_TRADE_MARGIN_INR,
    AUTO_TRADE_MARGIN_PCT,
    AUTO_TRADE_LEVERAGE,
    AUTO_TRADE_RISK_PER_TRADE_PCT,
    AUTO_TRADE_MIN_MARGIN_INR,
    AUTO_TRADE_MAX_MARGIN_PCT,
    AUTO_TRADE_MAX_CONCURRENT,
    US_STOCK_TOKENS,
    TELEGRAM_CHAT_ID,
    clean_contract_symbol,
    to_shark_symbol,
    get_symbol_price_multiplier,
    is_night_maintenance_window,
)
from telegram_bot import format_price, send_text_alert, send_text_to_chat
from exchange_adapter import SharkExchangeAdapter, sanitize_payload
from saas_db import get_saas_db

logger = logging.getLogger("executor")

USD_INR_RATE = 102.0  # Shark Exchange native USDT/INR conversion rate


def _order_sl_price(o: dict) -> float:
    return float(o.get("stopLossPrice") or o.get("stopPrice") or o.get("price") or 0)


def _is_sl_order(o: dict) -> bool:
    typ_u = str(o.get("type") or "").upper()
    if typ_u == "LIMIT":
        return False
    place_u = str(o.get("placeType") or "").upper()
    return (
        typ_u in ("STOP_MARKET", "STOP_LIMIT", "STOP")
        or o.get("subType") == "STOP_LOSS"
        or (place_u == "POSITION" and bool(o.get("stopLossPrice") or o.get("stopPrice")))
    )


def _is_tp_order(o: dict, exit_side: str | None = None, include_link: bool = False) -> bool:
    place_u = str(o.get("placeType") or "").upper()
    if place_u == "ORDER_FORM":
        return False
    if exit_side is not None and str(o.get("side") or "").upper() != exit_side.upper():
        return False
    typ_u = str(o.get("type") or "").upper()
    sub_u = str(o.get("subType") or "").upper()
    is_pos_limit = typ_u == "LIMIT" and (place_u == "POSITION" or bool(o.get("reduceOnly")) or sub_u == "PRIMARY")
    return is_pos_limit or sub_u == "TAKE_PROFIT" or (include_link and o.get("linkType") in ("ORDER_TP", "ORDER_TP_SL"))


def _extract_sl_orders(orders: list) -> list:
    return [o for o in orders if _is_sl_order(o)]


def _extract_tp_orders(orders: list, exit_side: str | None = None, include_link: bool = False) -> list:
    return [o for o in orders if _is_tp_order(o, exit_side=exit_side, include_link=include_link)]


def is_us_stock_token(symbol: str) -> bool:
    """Identifies US stock tokens / synthetic equities using exact base-asset matching.
    Avoids substring collisions: SHIB≠SHI, ARB≠AR, METAM≠META, TRB≠TR, BNB≠BN etc.
    """
    clean = clean_contract_symbol(symbol).replace("USDT", "").replace("USD", "").replace("FDUSD", "").upper()
    us_set = set(US_STOCK_TOKENS)
    # Exact match (e.g. META, NVDA, MSTR, SPYB)
    if clean in us_set:
        return True
    # B-suffix synthetic strip: NVDAB→NVDA, TSLABUSDT already cleaned to TSLAB→TSLA
    if len(clean) > 2 and clean.endswith("B") and clean[:-1] in us_set:
        return True
    return False


def classify_realized_pnl_outcome(
    pnl_inr: float,
    entry_price: float = 0.0,
    qty: float = 0.0,
    usd_inr_rate: float = USD_INR_RATE,
) -> str:
    """Classifies a closed position's PnL as 'BE', 'WIN', or 'SL' using a 4%-scaled fee/slippage band."""
    pnl_val = float(pnl_inr or 0.0)
    notional_inr = (
        float(entry_price or 0.0) * abs(float(qty or 0.0)) * float(usd_inr_rate or 102.0)
        if (entry_price and entry_price > 0 and qty and abs(qty) > 0)
        else 0.0
    )
    be_thresh = max(15.0, min(45.0, round(notional_inr * 0.0018, 2))) if notional_inr > 0 else 15.0
    if abs(pnl_val) <= be_thresh:
        return "BE"
    return "WIN" if pnl_val > be_thresh else "SL"


def classify_closed_position_risk(
    pnl_inr: float,
    entry_price: float = 0.0,
    qty: float = 0.0,
    usd_inr_rate: float = USD_INR_RATE,
    initial_sl: float = 0.0,
    tp1_hit: bool = False,
    tp2_hit: bool = False,
    is_chop_cash_locked: bool = False,
    is_continuation_trailed: bool = False,
) -> dict:
    """
    Classifies a closed Shark position's risk outcome across 5 buckets:
    - WIN: TP hit or profit >= 0.65R (resets CB SL streak; no 3h cooldown).
    - TRAIL_LOCK: Positive Next-Trail cut beyond BE (0.18%..0.65R) — neutral on CB & no 3h cooldown.
    - CHOP_LOCK: Sub-0.65R initial Chop Cash-Lock exit without higher trail — CB SL (+1), no 3h cooldown.
    - BE: Flat fee-buffered breakeven close — CB SL (+1), no 3h cooldown.
    - SL: Pure red stop-loss — CB SL (+1) and arms 3h same-direction cooldown.
    """
    pnl_val = float(pnl_inr or 0.0)
    pnl_cls = classify_realized_pnl_outcome(pnl_val, entry_price, qty, usd_inr_rate)
    rate_val = float(usd_inr_rate or USD_INR_RATE or 102.0)
    risk_unit = (
        abs(float(entry_price) - float(initial_sl))
        if (entry_price and initial_sl and float(entry_price) > 0 and float(initial_sl) > 0 and float(initial_sl) != float(entry_price))
        else 0.0
    )
    expected_1r_inr = risk_unit * abs(float(qty or 0.0)) * rate_val if (risk_unit > 0 and qty and abs(qty) > 0) else 0.0
    is_sub_065r = bool(expected_1r_inr > 0 and pnl_val < (0.65 * expected_1r_inr))
    if tp1_hit or tp2_hit or (pnl_cls == "WIN" and not is_sub_065r):
        return {"bucket": "WIN", "outcome_tag": "SHARK_WIN", "is_sl_outcome": False, "is_pure_sl": False, "cb_neutral": False}
    if pnl_cls == "WIN" and is_sub_065r and (is_continuation_trailed or not is_chop_cash_locked):
        return {"bucket": "TRAIL_LOCK", "outcome_tag": "SHARK_TRAIL_LOCK", "is_sl_outcome": False, "is_pure_sl": False, "cb_neutral": True}
    if is_chop_cash_locked and is_sub_065r:
        return {"bucket": "CHOP_LOCK", "outcome_tag": "SHARK_CHOP_LOCK", "is_sl_outcome": True, "is_pure_sl": False, "cb_neutral": False}
    if pnl_cls == "BE":
        return {"bucket": "BE", "outcome_tag": "SHARK_BE", "is_sl_outcome": True, "is_pure_sl": False, "cb_neutral": False}
    return {"bucket": "SL", "outcome_tag": "SHARK_SL", "is_sl_outcome": True, "is_pure_sl": True, "cb_neutral": False}


_PRICE_2DEC_BASES = frozenset({
    "ETH", "SOL", "BNB", "XAU", "XAUT", "GOLD", "XAG", "SILVER",
    "CL", "OIL", "CRUDEOIL", "WTI", "BRENT", "BZ", "XPT", "XPD",
    "LTC", "BCH", "AAVE", "ETC",
})
_PRICE_3DEC_BASES = frozenset({"COPPER", "BRONZE", "HG", "NATGAS"})
_QTY_INT_BASES = frozenset({
    "NEAR", "AVAX", "PENDLE", "TIA", "SEI", "ONDO", "RENDER", "FET", "ENA",
    "EIGEN", "RAY", "DOGE", "ADA", "XRP", "SUI", "ARB", "OP", "DOT", "ATOM",
    "APT", "ETC", "LINK", "UNI", "POL", "JUP", "SHIB", "TRX", "PEPE",
    "BONK", "FLOKI", "CAT", "RATS", "SATS", "BABYDOGE", "MUBARAK", "RAYSOL",
})
_QTY_1DEC_COMM_BASES = frozenset({"XAG", "SILVER", "CL", "OIL", "CRUDEOIL", "WTI", "BRENT", "COPPER", "BRONZE", "HG"})
_QTY_1DEC_STOCK_BASES = frozenset({"AAPL", "NVDA", "TSLA", "MSTR", "AMZN", "META", "MSFT", "GOOGL", "SPY", "QQQ", "COIN", "AMD"})
_QTY_1DEC_HIGH_BASES = frozenset({"AAVE", "BCH", "COMP", "QNT", "ZEC"})


def round_price(symbol: str, price: float):
    """
    Rounds price according to Shark Exchange precision rules:
    - BTC: max 1 decimal
    - ETH, SOL, BNB, XAU, CL, LTC, BCH, AAVE, ETC: max 2 decimals
    - Silver/Copper/NatGas: max 3 decimals
    - Mid-tier (>= 10): max 2 decimals; ($1–$10 coins incl. LINK/AVAX/DOT/NEAR/ATOM): max 3 decimals
    - Low-cost altcoins: max 4+ decimals
    """
    if price is None:
        return 0.0
    from config import extract_base_asset
    clean = clean_contract_symbol(symbol)
    base = extract_base_asset(clean)
    try:
        p = float(price)
    except (ValueError, TypeError):
        return 0.0
    if base == "BTC":
        rounded = round(p, 1)
    elif base in _PRICE_2DEC_BASES:
        rounded = round(p, 2)
    elif base in _PRICE_3DEC_BASES:
        rounded = round(p, 3)
    elif p >= 1000:
        rounded = round(p, 1)
    elif p >= 10:
        rounded = round(p, 2)
    elif p >= 1.0:
        rounded = round(p, 3)
    elif p >= 0.01:
        rounded = round(p, 4)
    elif p >= 0.0001:
        rounded = round(p, 6)
    else:
        rounded = round(p, 9)

    max_dec = _SYMBOL_MAX_PRICE_DECIMALS.get(clean)
    if max_dec is not None:
        rounded = round(float(rounded), max(0, int(max_dec)))

    if isinstance(rounded, float) and rounded.is_integer():
        return int(rounded)
    return rounded



def enforce_sl_above_liquidation(
    symbol: str,
    entry: float,
    sl: float,
    direction: str,
    leverage: float = 10.0,
    exchange_liq_price: float = None,
    is_trailed: bool = False
) -> float:
    """
    STRICT LIQUIDATION SHIELD:
    Guarantees that Stop-Loss is ALWAYS placed SAFELY INSIDE the liquidation threshold:
    - BUY (LONG): SL must be strictly ABOVE Liquidation Price (by at least 2.5% safety buffer).
    - SELL (SHORT): SL must be strictly BELOW Liquidation Price (by at least 2.5% safety buffer).

    Prevents positions from ever being liquidated before Stop-Loss triggers,
    and prevents exchanges from rejecting SL orders that are worse than liquidation price.
    """
    try:
        entry = float(entry)
        sl = float(sl)
        lev = max(float(leverage or 10.0), 1.0)
        is_buy = str(direction).upper() in ("BUY", "LONG")

        # Maintenance Margin Rate (~0.005 to 0.01)
        mmr = 0.008

        # Calculate theoretical liquidation price if exchange_liq_price not provided
        if exchange_liq_price and float(exchange_liq_price) > 0:
            liq_price = float(exchange_liq_price)
        else:
            if is_buy:
                liq_price = entry * (1.0 - (1.0 / lev) + mmr)
            else:
                liq_price = entry * (1.0 + (1.0 / lev) - mmr)

        # Max allowable adverse price move before SL must trigger (leaves at least 2.5% safety buffer before liquidation)
        max_adverse_pct = max(0.02, (1.0 / lev) - 0.025)

        if is_buy:
            # If SL is trailed into profit or breakeven, ensure strictly above or at entry
            if is_trailed:
                if liq_price > 0:
                    sl = max(sl, liq_price * 1.025)
                return round_price(symbol, max(sl, entry))

            # For BUY initial SL: SL must be strictly ABOVE liquidation price and strictly BELOW entry!
            safe_floor_from_liq = liq_price * 1.025
            safe_floor_from_entry = entry * (1.0 - max_adverse_pct)
            min_allowed_sl = max(safe_floor_from_liq, safe_floor_from_entry)

            if sl <= min_allowed_sl or sl <= liq_price:
                logger.warning(
                    f"🛡️ LIQUIDATION SHIELD CLAMP [BUY]: Clamping SL from {sl} to safe floor {min_allowed_sl} "
                    f"(Liq: {liq_price:.4f}, Entry: {entry:.4f}, Lev: {lev}x)"
                )
                sl = min_allowed_sl

            if sl >= entry:
                sl = entry * 0.990
        else:
            # If SL is trailed into profit or breakeven for SELL, ensure strictly below or at entry
            if is_trailed:
                if liq_price > 0:
                    sl = min(sl, liq_price * 0.975)
                return round_price(symbol, min(sl, entry))

            # For SELL initial SL: SL must be strictly BELOW liquidation price and strictly ABOVE entry!
            safe_ceil_from_liq = liq_price * 0.975
            safe_ceil_from_entry = entry * (1.0 + max_adverse_pct)
            max_allowed_sl = min(safe_ceil_from_liq, safe_ceil_from_entry)

            if sl >= max_allowed_sl or sl >= liq_price:
                logger.warning(
                    f"🛡️ LIQUIDATION SHIELD CLAMP [SELL]: Clamping SL from {sl} to safe ceiling {max_allowed_sl} "
                    f"(Liq: {liq_price:.4f}, Entry: {entry:.4f}, Lev: {lev}x)"
                )
                sl = max_allowed_sl

            if sl <= entry:
                sl = entry * 1.010

        return round_price(symbol, sl)
    except Exception as e:
        logger.error(f"Error in enforce_sl_above_liquidation for {symbol}: {e}")
        return round_price(symbol, sl)


def evaluate_continuation_entry_sl_target(
    direction: str,
    current_sl: float,
    new_sl: float,
    new_entry: float,
    pos_entry: float,
    mark_p: float,
    cushion_pct: float = 0.005,
) -> tuple[float | None, float | None]:
    """
    Computes (immediate_sl, deferred_entry_sl) on a same-direction continuation signal:
    - Tightens SL monotonically (never loosens existing SL or Breakeven).
    - Promotes SL to new_entry (even if between initial SL and original entry cost) once live
      market price is at least `cushion_pct` (0.50%) safely past new_entry; otherwise defers it.
    """
    is_buy = str(direction or "").upper() in ("BUY", "LONG")
    sign = 1.0 if is_buy else -1.0
    cur_sl = float(current_sl or 0.0)
    cand_new_sl = float(new_sl or 0.0)
    cand_entry = float(new_entry or 0.0)
    cost = float(pos_entry or 0.0)
    mkt = float(mark_p or 0.0)

    def _is_tighter(a: float, b: float, tol: float = 0.002) -> bool:
        if a <= 0:
            return False
        if b <= 0:
            return True
        return (a >= b * (1.0 + tol)) if is_buy else (a <= b * (1.0 - tol))

    def _mkt_beyond(level: float, req_cushion: float) -> bool:
        if level <= 0 or mkt <= 0:
            return False
        return (mkt >= level * (1.0 + req_cushion)) if is_buy else (mkt <= level * (1.0 - req_cushion))

    cands = []
    if cand_new_sl > 0 and (mkt <= 0 or _mkt_beyond(cand_new_sl, 0.002)):
        cands.append(cand_new_sl)

    entry_locked_now = cand_entry > 0 and _mkt_beyond(cand_entry, cushion_pct)
    if entry_locked_now:
        cands.append(cand_entry)

    if cost > 0:
        be_px = cost * (1.0 + 0.0008 * sign)
        if _mkt_beyond(be_px, cushion_pct):
            cands.append(be_px)

    best_raw = (max(cands) if is_buy else min(cands)) if cands else None
    immediate_sl = best_raw if (best_raw and _is_tighter(best_raw, cur_sl)) else None

    if is_buy:
        effective_floor = max(cur_sl, immediate_sl or 0.0)
    else:
        pos_vals = [x for x in (cur_sl, immediate_sl) if x and x > 0]
        effective_floor = min(pos_vals) if pos_vals else 0.0

    deferred_entry_sl = None
    if cand_entry > 0 and not entry_locked_now and _is_tighter(cand_entry, effective_floor):
        deferred_entry_sl = cand_entry

    return immediate_sl, deferred_entry_sl


# Shark Exchange strict minimum order quantities per asset (verified on live exchange)
SHARK_MIN_ORDER_QTY = {
    "BTC": 0.002,     # Shark min: 0.002 BTC (0.001 rejected with Error 3010)
    "ETH": 0.02,      # Shark min: 0.02 ETH (0.01 rejected with Error 3010)
    "SOL": 0.1,       # Shark min: 0.1 SOL (0.01/0.05 rejected with Error 3010)
    "XAU": 0.005,     # Shark min: 0.005 XAU (0.001 rejected with Error 3010)
    "PAXG": 0.005,    # Shark min: 0.005 PAXG
    "BNB": 0.01,      # Shark min: 0.01 BNB
    "XAG": 0.1,       # Shark min: 0.1 XAG (Silver)
    "LTC": 1.0,       # Shark min: 1.0 LTC (0.5 rejected with Error 3010)
}

def get_exchange_min_qty(symbol: str) -> float:
    """Returns the strict minimum allowable order quantity on Shark Exchange."""
    from config import extract_base_asset
    clean = clean_contract_symbol(symbol).upper()
    if clean in _SYMBOL_MIN_ORDER_QTY_OVERRIDES:
        return _SYMBOL_MIN_ORDER_QTY_OVERRIDES[clean]
    base = extract_base_asset(clean)
    if base in SHARK_MIN_ORDER_QTY:
        return SHARK_MIN_ORDER_QTY[base]
    if base in ('AVAX', 'PENDLE', 'TIA', 'SEI', 'ONDO', 'RENDER', 'FET', 'ENA', 'EIGEN', 'RAY', 'RAYSOL'):
        return 1.0
    return 0.1


def round_coin_qty(symbol: str, qty: float, price: float = 0.0) -> float:
    """Helper to round quantity according to symbol lot sizes on Shark Exchange."""
    if qty is None:
        return 0.0
    from config import extract_base_asset
    clean_sym = clean_contract_symbol(symbol).upper()
    base = extract_base_asset(clean_sym, strip_multiplier=True)
    stock_base = base[:-1] if (base.endswith('B') and len(base) > 3 and base[:-1] in _QTY_1DEC_STOCK_BASES) else base
    try:
        f_qty = float(qty)
    except (ValueError, TypeError):
        return 0.0

    # Zero / negative qty: always return 0.0 so upstream guards (if qty > 0) work correctly
    if f_qty <= 0:
        return 0.0

    if base == 'BTC':
        rounded = max(0.002, round(f_qty, 3))
    elif base == 'ETH':
        rounded = max(0.02, round(f_qty, 3))
    elif base in ('XAU', 'XAUT', 'GOLD', 'PAXG'):
        rounded = max(0.005, round(f_qty, 3))
    elif base == 'NATGAS':
        rounded = max(1, int(round(f_qty)))
    elif base == 'SOL':
        rounded = max(0.1, round(f_qty, 2))
    elif base == 'BNB':
        rounded = max(0.01, round(f_qty, 2))
    elif base in _QTY_1DEC_COMM_BASES:
        rounded = max(0.1, round(f_qty, 1))
    elif stock_base in _QTY_1DEC_STOCK_BASES:
        rounded = max(0.1, round(f_qty, 1))
    elif base in ('TAO', 'MKR'):
        rounded = max(0.01, round(f_qty, 2))
    elif base in _QTY_1DEC_HIGH_BASES:
        rounded = max(0.1, round(f_qty, 1))
    elif base == 'LTC':
        rounded = max(1.0, round(f_qty, 1))
    elif base in _QTY_INT_BASES:
        rounded = max(1, int(round(f_qty)))
    elif price >= 100:
        rounded = max(0.1, round(f_qty, 1))
    elif price >= 30:
        rounded = max(0.1, round(f_qty, 1))
    elif f_qty < 1.0:
        # High-value assets where notional size is under 1 unit (e.g. 0.15 TAO, 0.11 ZEC)
        rounded = max(0.01, round(f_qty, 2)) if f_qty < 0.1 else max(0.1, round(f_qty, 1))
    else:
        # Standard low-priced altcoins (< $30): whole integers (0 decimals)
        rounded = max(1, int(round(f_qty)))

    min_exchange_q = get_exchange_min_qty(clean_sym)
    if min_exchange_q > 0 and rounded < min_exchange_q:
        rounded = min_exchange_q

    max_q_dec = _SYMBOL_MAX_QTY_DECIMALS.get(clean_sym)
    if max_q_dec is not None:
        d_cap = max(0, int(max_q_dec))
        rounded = round(float(rounded), d_cap)
        if rounded <= 0 and f_qty > 0:
            rounded = 1 if d_cap == 0 else round(10.0 ** (-d_cap), d_cap)

    if isinstance(rounded, float) and rounded.is_integer():
        return int(rounded)
    return rounded


import asyncio
_global_execution_lock = None

def _resolve_target_r(state_entry: dict) -> float:
    """Resolve target R-multiple (explicit state override, 1.8R standard / 2.5R Breakout & BTC-3M Full-Trail defaults)."""
    from indicators import FULL_TRAIL_BREAKOUT_TARGET_R, FULL_TRAIL_DEFAULT_TARGET_R
    if not state_entry:
        return 1.5
    if state_entry.get("target_r") is not None:
        try:
            exp_r = float(state_entry["target_r"])
            if exp_r > 0:
                return exp_r
        except (TypeError, ValueError):
            pass
    uk = str(state_entry.get("unique_key", ""))
    if "3M_BTC_SCALP" in uk or "1H_RangeBreak" in uk or "Squeeze" in uk or "RunawayChase" in uk:
        return FULL_TRAIL_BREAKOUT_TARGET_R
    if state_entry.get("full_trail_mode"):
        return FULL_TRAIL_DEFAULT_TARGET_R
    return 1.5

def _get_execution_lock():
    global _global_execution_lock
    if _global_execution_lock is None:
        _global_execution_lock = asyncio.Lock()
    return _global_execution_lock

class SharkExchangeExecutor:
    """
    Handles Futures trade execution, leverage configuration, multi-order TP/SL brackets,
    and trailing SL updates directly on Shark Exchange Native API (India).
    """

    def __init__(
        self,
        name="Main_Account",
        api_key=None,
        api_secret=None,
        base_url=None,
        telegram_chat_id=None,
        user_id=None,
        account_id=None,
        exchange="shark",
        margin_mode="pct",
        risk_pct=None,
        fixed_margin_inr=None,
        leverage=None,
        max_concurrent_trades=None,
        max_daily_loss_inr=0.0,
        proxy_url=None,
        is_primary_risk_source: bool = True,
        auto_close_opposite_flips: bool = True,
    ):
        self.name = name
        self._exec_lock = None
        self.user_id = int(user_id) if user_id is not None else None
        self.account_id = int(account_id) if account_id is not None else None
        self.is_primary_risk_source = bool(is_primary_risk_source) and (self.user_id is None and self.account_id is None)
        self.auto_close_opposite_flips = bool(auto_close_opposite_flips)
        self.exchange = (exchange or "shark").lower()
        # Never inherit global admin keys for DB-backed customer accounts
        if self.account_id is not None or api_key is not None:
            self.api_key = (api_key or "").strip()
            self.api_secret = (api_secret or "").strip()
        else:
            self.api_key = (os.getenv("SHARK_API_KEY", SHARK_API_KEY) or "").strip()
            self.api_secret = (os.getenv("SHARK_API_SECRET", SHARK_API_SECRET) or "").strip()

        self.base_url = base_url or os.getenv("SHARK_BASE_URL", SHARK_BASE_URL)
        if self.account_id is not None or telegram_chat_id is not None:
            self.telegram_chat_id = str(telegram_chat_id or "").strip()
        else:
            self.telegram_chat_id = str(os.getenv("TELEGRAM_CHAT_ID", TELEGRAM_CHAT_ID) or "").strip()

        # Platform-defined uniform trading policy across all accounts:
        # 10x fixed leverage & 4.0% available wallet margin per trade
        self.margin_mode = "pct"
        self.risk_pct = float(AUTO_TRADE_MARGIN_PCT)
        self.fixed_margin_inr = float(AUTO_TRADE_MARGIN_INR or 2000.0)
        self.margin_inr = self.fixed_margin_inr
        self.leverage = int(AUTO_TRADE_LEVERAGE or 10)
        self.max_concurrent_trades = AUTO_TRADE_MAX_CONCURRENT
        self.max_daily_loss_inr = float(max_daily_loss_inr or 0.0)
        self.excluded_symbols = AUTO_TRADE_EXCLUDED_SYMBOLS
        self.usd_inr_rate = USD_INR_RATE
        self.adapter = SharkExchangeAdapter(
            api_key=self.api_key,
            api_secret=self.api_secret,
            base_url=self.base_url,
            proxy_url=proxy_url,
        )
        self._tp_order_count_cache = {}
        self._tp_sl_heal_lock = {}
        self._tp_place_locks = {}
        self._sl_place_locks = {}
        self._full_trail_peak_cache = {}
        self._last_placed_sl = {}
        self._already_cancelled = set()  # order IDs cancelled this session — prevents repeat cancel loops
        self._session_active_symbols = {}  # symbol -> added_timestamp (strict in-memory active slot shield)
        self._pending_entry_orders = {}  # symbol -> {clientOrderId, placed_at, orderId, price, side, qty}
        self._expected_trade_meta = {}  # symbol -> expected signal metadata seeded before exchange response/state commit
        self._known_live_positions = {}  # symbol -> dict of open positions
        self._known_open_orders_by_sym = {}  # clean_sym -> open orders seen on last sync
        self._notified_closed_ids = set()  # set of closed positionIds already notified to Telegram
        self._tp_touch_timer = {}  # symbol -> timestamp when mark price first reached TP1 (Maker Grace Period)
        self._tp_touch_target = {}  # symbol -> TP1 price armed in _tp_touch_timer
        self._notified_filled_positions = set()  # set of positionIds already notified of entry fill to Telegram
        self._bot_closed_pos_ids = set()  # positionIds intentionally closed via close_position_market
        self._bot_closed_order_ids = set()  # orderIds/clientOrderIds created by close_position_market
        self._bot_closed_symbols_ts = {}  # clean_sym -> epoch ts of last bot-initiated market close
        self._monitor_manual_close = False  # Disabled by default; only enabled when MIRROR_ANUJ_MANUAL_CLOSE_TO_MAIN=true
        self._pending_manual_close_events = []  # confirmed manual closes queued for MultiAccountExecutor mirror
        self._manual_close_probe_queue = {}  # clean_sym -> probe state for brief Shark order-history sync lag
        self._consumed_manual_exit_order_ids = set()  # exit order IDs already processed as manual closes
        self._last_positions_fetch_ok = True
        self._last_orders_fetch_ok = True
        self._consec_api_fail_count = 0
        self._sweep_first_seen = {}  # order/symbol key -> UTC datetime fallback if exchange payload omits timestamp
        self._missing_ts_logged = set()
        self._worker_error_alert_ts = {}  # error_key -> last Telegram alert epoch sec (rate-limited)
        self._orders_cache = (0.0, None)  # (ts, data) short-TTL read cache invalidated immediately on mutations
        self._positions_cache = (0.0, None)
        try:
            from exchange_adapter import invalidate_shark_cache
            invalidate_shark_cache(self.api_key)
        except Exception:
            pass
        self._leverage_confirmed = {}  # clean_sym -> (leverage, monotonic_ts) cached per session to avoid pre-order POST latency
        self._last_sync_at = 0.0
        self._was_idle = False
        self._last_order_placed_at = 0.0
        self._bg_tasks = set()
        self._recent_closed_ts = {}  # clean_sym -> epoch sec when closed on exchange (guards parity re-entry)
        self._initial_risk_cache = {}  # clean_sym -> per-account immutable setup & pre-BE SL baseline

    def _auth_stream_state(self) -> tuple[dict[str, tuple[float, str]], dict[str, asyncio.Event]]:
        """Lazily initializes auth-stream remark and rejection event stores."""
        remarks = self.__dict__.get("_order_failed_remarks")
        if remarks is None:
            remarks = {}
            self.__dict__["_order_failed_remarks"] = remarks
        events = self.__dict__.get("_order_failed_events")
        if events is None:
            events = {}
            self.__dict__["_order_failed_events"] = events
        return remarks, events

    def _register_pending_order_event(self, client_order_id: str) -> asyncio.Event | None:
        """Creates an Event signaled immediately if auth-stream reports orderFailed."""
        cid = str(client_order_id or "").strip()
        if not cid:
            return None
        remarks, events = self._auth_stream_state()
        now = time.time()
        for k in list(remarks.keys()):
            if (now - float(remarks[k][0])) > 600.0:
                remarks.pop(k, None)
                events.pop(k, None)
        ev = events.get(cid)
        if ev is None:
            ev = asyncio.Event()
            events[cid] = ev
        if cid in remarks:
            ev.set()
        return ev

    def _record_order_failed_remark(self, client_order_id: str, remark: str) -> None:
        cid = str(client_order_id or "").strip()
        if not cid:
            return
        remarks, events = self._auth_stream_state()
        remarks[cid] = (time.time(), str(remark or "").strip())
        ev = events.get(cid)
        if ev is not None:
            ev.set()

    def _consume_order_failed_remark(self, client_order_id: str) -> str:
        cid = str(client_order_id or "").strip()
        if not cid:
            return ""
        remarks, events = self._auth_stream_state()
        events.pop(cid, None)
        entry = remarks.pop(cid, None)
        return entry[1] if entry else ""

    async def _ensure_auth_stream(self, session) -> None:
        """Ensures background Shark /auth-stream WebSocket is listening for orderFailed remarks."""
        if os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes"):
            return
        if not isinstance(session, aiohttp.ClientSession) or not self.is_configured():
            return
        task = self.__dict__.get("_auth_stream_task")
        if task is not None and not task.done():
            return
        self.__dict__["_auth_stream_stop"] = False
        try:
            self.__dict__["_auth_stream_task"] = asyncio.create_task(self._auth_stream_loop())
        except Exception as exc:
            logger.debug(f"[{getattr(self, 'account_label', 'Account')}] auth-stream start skipped: {exc}")

    async def stop_auth_stream(self) -> None:
        """Stops the background Shark auth-stream listener cleanly."""
        self.__dict__["_auth_stream_stop"] = True
        task = self.__dict__.get("_auth_stream_task")
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except Exception:
                pass
        self.__dict__["_auth_stream_task"] = None

    async def _auth_stream_loop(self) -> None:
        """Maintains a Socket.IO v4 session on fawss-uds.sharkexchange.in to capture orderFailed remarks."""
        label = getattr(self, "account_label", "Account")
        backoff = 5.0
        logged_connect = False
        while not self.__dict__.get("_auth_stream_stop", False):
            try:
                async with aiohttp.ClientSession() as ws_sess:
                    st, res = await self.shark_post(ws_sess, "/v1/retail/listen-key", {})
                    listen_key = ""
                    if st in (200, 201) and isinstance(res, dict):
                        data_obj = res.get("data") if isinstance(res.get("data"), dict) else res
                        listen_key = str(data_obj.get("listenKey") or res.get("listenKey") or "").strip()
                    if not listen_key:
                        await asyncio.sleep(backoff)
                        backoff = min(60.0, backoff * 1.5)
                        continue
                    ws_host = getattr(self, "fawss_host", None) or os.getenv("SHARK_FAWSS_HOST", "fawss-uds.sharkexchange.in")
                    ws_url = f"wss://{ws_host}/socket.io/?EIO=4&transport=websocket"
                    ns_prefix = f"/auth-stream/{listen_key}"
                    started_at = time.monotonic()
                    async with ws_sess.ws_connect(
                        ws_url,
                        headers={"User-Agent": "Mozilla/5.0"},
                        timeout=30.0,
                        heartbeat=20.0,
                    ) as ws:
                        backoff = 5.0
                        async for msg in ws:
                            if self.__dict__.get("_auth_stream_stop", False):
                                return
                            if msg.type != aiohttp.WSMsgType.TEXT:
                                if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                    break
                                continue
                            raw = msg.data or ""
                            if raw.startswith("0"):
                                await ws.send_str(f"40{ns_prefix},")
                            elif raw == "2" or raw.startswith("2"):
                                await ws.send_str("3")
                            elif raw.startswith(f"40{ns_prefix}"):
                                if not logged_connect:
                                    logger.info(f"🔌 [{label}] Shark auth-stream connected for live order diagnostics.")
                                    logged_connect = True
                            elif raw.startswith(f"42{ns_prefix},"):
                                body = raw[len(f"42{ns_prefix},"):]
                                try:
                                    arr = json.loads(body)
                                except Exception:
                                    arr = None
                                if isinstance(arr, list) and len(arr) >= 2 and isinstance(arr[1], dict):
                                    ev_name = str(arr[0] or "")
                                    ev_data = arr[1]
                                    ev_status = str(ev_data.get("status") or "").upper()
                                    if ev_name in ("orderFailed", "orderInsufficientMargin") or ev_status in ("REJECTED", "EXPIRED"):
                                        cid = str(ev_data.get("clientOrderId") or "")
                                        remark = str(
                                            ev_data.get("remark")
                                            or ev_data.get("reason")
                                            or ev_data.get("message")
                                            or ev_name
                                        ).strip()
                                        if cid:
                                            self._record_order_failed_remark(cid, remark)
                                        logger.warning(
                                            f"⚠️ [{label}] Shark auth-stream {ev_name}: sym={ev_data.get('symbol')} "
                                            f"cid={cid} status={ev_status or '?'} remark={remark}"
                                        )
                            if (time.monotonic() - started_at) > 3000.0:
                                break
            except asyncio.CancelledError:
                return
            except Exception as exc:
                if backoff <= 5.0:
                    logger.warning(f"[{label}] Shark auth-stream reconnect in {backoff:.0f}s: {exc}")
                else:
                    logger.debug(f"[{label}] Shark auth-stream reconnect in {backoff:.0f}s: {exc}")
            if self.__dict__.get("_auth_stream_stop", False):
                return
            await asyncio.sleep(backoff)
            backoff = min(60.0, backoff * 1.5)

    async def get_shark_bbo(self, session, symbol: str) -> tuple[float | None, float | None]:
        """Fetches live Shark best bid & best ask from public /v1/market/depth/{symbol}."""
        clean_sym = clean_contract_symbol(symbol)
        if not clean_sym or not isinstance(session, aiohttp.ClientSession):
            return None, None
        url = f"{self.base_url}/v1/market/depth/{clean_sym}"
        for attempt in range(2):
            try:
                async with session.get(
                    url,
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=aiohttp.ClientTimeout(total=4),
                ) as resp:
                    if resp.status != 200:
                        if attempt == 0:
                            await asyncio.sleep(0.12)
                            continue
                        return None, None
                    raw = await resp.json(content_type=None)
                data = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else (raw if isinstance(raw, dict) else {})
                bids_raw = data.get("b") or data.get("bids") or []
                asks_raw = data.get("a") or data.get("asks") or []
                bid_prices: list[float] = []
                for row in bids_raw:
                    try:
                        p = float(row[0])
                        if p > 0:
                            bid_prices.append(p)
                    except Exception:
                        continue
                ask_prices: list[float] = []
                for row in asks_raw:
                    try:
                        p = float(row[0])
                        if p > 0:
                            ask_prices.append(p)
                    except Exception:
                        continue
                best_bid = max(bid_prices) if bid_prices else None
                best_ask = min(ask_prices) if ask_prices else None
                if best_bid is not None and best_ask is not None and best_bid <= best_ask:
                    return best_bid, best_ask
                if attempt == 0:
                    await asyncio.sleep(0.12)
                    continue
                return None, None
            except Exception as exc:
                if attempt == 0:
                    await asyncio.sleep(0.12)
                    continue
                logger.debug(f"[{getattr(self, 'account_label', 'Account')}] Shark BBO lookup failed for {clean_sym}: {exc}")
                return None, None
        return None, None

    @staticmethod
    def _compute_chase_entry_from_bbo(
        symbol: str,
        side: str,
        signal_entry: float,
        sl_price: float,
        best_bid: float | None,
        best_ask: float | None,
        max_chase_slippage_pct: float = 0.0035,
    ) -> tuple[float, str | None]:
        """Anchors a RunawayChase LIMIT entry cleanly to Shark BBO within slippage & SL bounds."""
        clean_sym = clean_contract_symbol(symbol)
        base_rounded = round_price(clean_sym, signal_entry)
        if signal_entry <= 0:
            return base_rounded, None
        side_up = "BUY" if str(side).upper() in ("BUY", "LONG") else "SELL"
        top = best_ask if side_up == "BUY" else best_bid
        if top is None or top <= 0:
            return base_rounded, None
        drift_pct = (top - signal_entry) / signal_entry if side_up == "BUY" else (signal_entry - top) / signal_entry
        if drift_pct > max_chase_slippage_pct:
            return base_rounded, (
                f"Shark BBO {top} already drifted {drift_pct*100:+.2f}% past signal entry "
                f"{signal_entry} (cap +{max_chase_slippage_pct*100:.2f}%)"
            )
        if drift_pct < -0.03:
            return base_rounded, None
        if side_up == "BUY":
            raw_anchor = min(top * 1.0008, signal_entry * (1.0 + max_chase_slippage_pct))
            anchored = round_price(clean_sym, raw_anchor)
            if anchored > signal_entry * (1.0 + max_chase_slippage_pct):
                anchored = round_price(clean_sym, min(top, signal_entry * (1.0 + max_chase_slippage_pct)))
            if sl_price > 0 and anchored <= sl_price:
                return base_rounded, None
            return anchored, None
        raw_anchor = max(top * 0.9992, signal_entry * (1.0 - max_chase_slippage_pct))
        anchored = round_price(clean_sym, raw_anchor)
        if anchored < signal_entry * (1.0 - max_chase_slippage_pct):
            anchored = round_price(clean_sym, max(top, signal_entry * (1.0 - max_chase_slippage_pct)))
        if sl_price > 0 and anchored >= sl_price:
            return base_rounded, None
        return anchored, None

    @staticmethod
    def _evaluate_async_reject_recovery(
        side: str,
        order_price: float,
        sl_price: float,
        tp1_price: float,
        best_bid: float | None,
        best_ask: float | None,
        remark: str = "",
        is_runaway_chase: bool = False,
        max_chase_slippage_pct: float = 0.0035,
        max_limit_slippage_pct: float = 0.0015,
    ) -> tuple[bool, float | None, str]:
        """Decides whether an async REJECTED LIMIT order can safely fall back to MARKET."""
        remark_up = str(remark or "").upper()
        hard_refusals = (
            "INSUFFICIENT",
            "MARGIN",
            "BALANCE",
            "RISK LIMIT",
            "MAX POSITION",
            "LEVERAGE",
            "LIQUIDAT",
            "REDUCE ONLY",
            "INVALID",
            "PRECISION",
            "MIN QTY",
            "MIN NOTIONAL",
            "SUSPENDED",
            "HALT",
            "CLOSED",
            "NOT FOUND",
            "2303",
            "DISABLED",
        )
        if any(tok in remark_up for tok in hard_refusals):
            return False, None, f"Hard broker refusal ({remark})"

        side_up = "BUY" if str(side).upper() in ("BUY", "LONG") else "SELL"
        ref_mkt = best_ask if side_up == "BUY" else best_bid
        if ref_mkt is None or ref_mkt <= 0 or order_price <= 0:
            return False, None, "Shark live BBO unavailable for safe MARKET slippage check"

        if best_bid is not None and best_ask is not None and best_bid > 0 and best_ask >= best_bid:
            spread_pct = (best_ask - best_bid) / ref_mkt
            if spread_pct > 0.004:
                return False, ref_mkt, f"Shark book spread too wide ({spread_pct*100:.2f}% > 0.40%) for safe MARKET fallback"

        adverse_slip = (ref_mkt - order_price) / order_price if side_up == "BUY" else (order_price - ref_mkt) / order_price
        max_adv = max_chase_slippage_pct if is_runaway_chase else max_limit_slippage_pct
        if adverse_slip < -0.02:
            return False, ref_mkt, f"Shark book quote anomaly ({adverse_slip*100:+.2f}% vs limit {order_price})"
        if adverse_slip > max_adv:
            return False, ref_mkt, (
                f"Shark BBO {ref_mkt} drifted {adverse_slip*100:+.2f}% past limit {order_price} "
                f"(max {max_adv*100:.2f}%)"
            )

        if sl_price > 0:
            if side_up == "BUY" and ref_mkt <= sl_price * 1.002:
                return False, ref_mkt, f"Shark BBO {ref_mkt} is already within 0.2% of SL {sl_price}"
            if side_up == "SELL" and ref_mkt >= sl_price * 0.998:
                return False, ref_mkt, f"Shark BBO {ref_mkt} is already within 0.2% of SL {sl_price}"

        if sl_price > 0 and tp1_price > 0:
            orig_risk = abs(order_price - sl_price)
            orig_reward = abs(tp1_price - order_price)
            orig_rr = (orig_reward / orig_risk) if orig_risk > 0 else 1.5
            if side_up == "BUY":
                new_risk = ref_mkt - sl_price
                new_reward = tp1_price - ref_mkt
            else:
                new_risk = sl_price - ref_mkt
                new_reward = ref_mkt - tp1_price
            if new_risk <= 0 or new_reward <= 0:
                return False, ref_mkt, f"TP/SL bracket would invert at MARKET {ref_mkt}"
            min_rr = min(1.15, max(0.80, orig_rr * 0.85))
            if (new_reward / new_risk) < min_rr:
                return False, ref_mkt, f"Post-slippage R:R {(new_reward / new_risk):.2f} below {min_rr:.2f} floor"

        return True, ref_mkt, "Eligible for BBO-guarded MARKET recovery after async LIMIT rejection"

    def _invalidate_order_caches(self) -> None:
        self._orders_cache = (0.0, None)
        self._positions_cache = (0.0, None)
        try:
            from exchange_adapter import invalidate_shark_cache
            invalidate_shark_cache(self.api_key)
        except Exception:
            pass

    def _can_mutate_global_state(self) -> bool:
        """Only the primary non-tenant account may mutate global CB, cooldowns, and state JSON."""
        return (
            bool(getattr(self, "is_primary_risk_source", True))
            and getattr(self, "user_id", None) is None
            and getattr(self, "account_id", None) is None
        )

    def _reset_symbol_locks(self, symbol: str) -> None:
        """Clears per-position monitors/locks on close or new order so back-to-back trades start clean."""
        clean_sym = clean_contract_symbol(symbol)
        if not clean_sym:
            return
        self._tp_order_count_cache.pop(clean_sym, None)
        self._tp_touch_timer.pop(clean_sym, None)
        self._tp_touch_target.pop(clean_sym, None)
        self._full_trail_peak_cache.pop(clean_sym, None)
        self._last_placed_sl.pop(clean_sym, None)
        self.__dict__.get("_initial_risk_cache", {}).pop(clean_sym, None)
        for suffix in ("_enforced_tp1", "_tp1_realigned", "_tp", "_sl", "_sl_adjust", "_sl_scalein", "_shock_be", "_auto_be", "_night_be", "_stagnation_done", "_failed_reclaim_done", "_btc_sweep_pre", "_btc_sweep_lock", "_mid_lock", "_continuation_trail", "_cont_entry_sl", "_deferred_cont_entry_sl", "_full_trail", "_market_placing", "_dir_mismatch_BUY", "_dir_mismatch_SELL"):
            self._tp_sl_heal_lock.pop(clean_sym + suffix, None)

    async def _alert_critical_worker_error(self, error_key: str, context: str, err: Exception, cooldown_sec: float = 900.0) -> None:
        """Rate-limited Telegram admin alert so silent background worker failures are immediately visible."""
        now_ts = time.time()
        last_ts = self._worker_error_alert_ts.get(error_key, 0.0)
        if (now_ts - last_ts) < cooldown_sec:
            return
        self._worker_error_alert_ts[error_key] = now_ts
        if os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes") or self.user_id is not None:
            logger.warning(f"Suppressed admin worker error Telegram alert for {self.name} ({context}): {err}")
            self._audit("worker_error", "error", f"{context}: {err}")
            return
        try:
            err_msg = f"{type(err).__name__}: {err}"
            await self.send_alert(
                f"🚨 <b>BOT WORKER ERROR ({context})</b>\n"
                f"<code>{err_msg[:350]}</code>\n"
                f"<i>Check Railway logs immediately. Rate-limited 1x/15m per error type.</i>"
            )
        except Exception:
            pass

    def _audit(self, action: str, status: str, message: str, symbol: str = "", signal: str = "") -> None:
        if not self.user_id:
            return
        try:
            get_saas_db().log_audit(
                user_id=self.user_id,
                account_id=self.account_id,
                symbol=symbol,
                signal=signal,
                action=action,
                status=status,
                message=message,
            )
        except Exception as e:
            logger.debug(f"Audit log error for {self.name}: {e}")

    def _load_account_symbol_state(self, symbol: str) -> dict:
        clean_sym = to_shark_symbol(symbol)
        if self.account_id is not None:
            try:
                row = get_saas_db().get_active_trade_state(self.account_id, clean_sym)
                if row:
                    e_px = float(row.get("entry_price") or 0.0)
                    isl_px = float(row.get("initial_sl") or 0.0)
                    tp1_px = float(row.get("tp1") or 0.0)
                    r_u = abs(e_px - isl_px) if (e_px > 0 and isl_px > 0 and e_px != isl_px) else 0.0
                    imp_r = round(abs(tp1_px - e_px) / r_u, 2) if (r_u > 0 and tp1_px > 0) else 0.0
                    from indicators import FULL_TRAIL_DEFAULT_TARGET_R
                    stored_tr = float(row.get("target_r") or 0.0)
                    eff_tr = stored_tr if stored_tr > 0 else (imp_r if imp_r > 0 else FULL_TRAIL_DEFAULT_TARGET_R)
                    st_entry_dict = {
                        "entry": e_px,
                        "entry_price": e_px,
                        "initial_sl": isl_px,
                        "cur_sl": row.get("cur_sl") or 0.0,
                        "tp1": tp1_px,
                        "tp2": row.get("tp2") or 0.0,
                        "tp1_hit": bool(row.get("tp1_hit")),
                        "tp1_hit_at": row.get("tp1_hit_at") or "",
                        "direction": row.get("direction") or "",
                        "signal": row.get("direction") or "",
                        "total_qty": row.get("quantity") or 0.0,
                        "target_r": eff_tr,
                        "full_trail_mode": bool(row.get("full_trail_mode")) or eff_tr >= 1.35,
                        "trail_trigger_r": float(row.get("trail_trigger_r") or 1.25),
                        "trail_lock_r": float(row.get("trail_lock_r") or 1.02),
                        "trail_gap_r": float(row.get("trail_gap_r") or 0.0),
                        "full_trail_armed": bool(row.get("full_trail_armed")),
                        "full_trail_peak_r": float(row.get("full_trail_peak_r") or 0.0),
                        "continuation_trailed": bool(row.get("continuation_trailed")),
                        "continuation_entry_sl": float(row.get("continuation_entry_sl") or 0.0),
                        "be_hit": bool(row.get("be_hit")),
                        "chop_be_locked": bool(row.get("chop_be_locked")),
                        "early_cut_locked": bool(row.get("early_cut_locked")),
                        "shark_order_placed": True,
                        "limit_placed_at": row.get("opened_at") or "",
                    }
                    if float(row.get("entry_adx") or 0.0) > 0:
                        st_entry_dict["entry_adx"] = float(row.get("entry_adx"))
                    if row.get("is_choppy_entry") in (0, 1):
                        st_entry_dict["is_choppy_entry"] = bool(int(row.get("is_choppy_entry")))
                    if row.get("auto_be_r") is not None and float(row.get("auto_be_r")) >= 0.0:
                        st_entry_dict["auto_be_r"] = float(row.get("auto_be_r"))
                    if str(row.get("tf_label") or "").strip():
                        st_entry_dict["tf_label"] = str(row.get("tf_label")).strip()
                    if str(row.get("unique_key") or "").strip():
                        st_entry_dict["unique_key"] = str(row.get("unique_key")).strip()
                    return st_entry_dict
            except Exception as e:
                logger.debug(f"Tenant state read error for {clean_sym}: {e}")
        # Only fall back to legacy global state file for unlinked/primary account
        if self.user_id is None or self.account_id is None:
            from state import get_latest_symbol_state
            return get_latest_symbol_state(clean_sym)
        return {}

    @staticmethod
    def _parse_any_ts_sec(raw_ts) -> float | None:
        """Parses epoch seconds/ms/us or ISO timestamps into UTC epoch seconds."""
        if raw_ts is None or raw_ts == "":
            return None
        try:
            if isinstance(raw_ts, (int, float)):
                val = float(raw_ts)
            else:
                s_val = str(raw_ts).strip()
                if not s_val:
                    return None
                if s_val.replace(".", "", 1).isdigit():
                    val = float(s_val)
                else:
                    dt = datetime.fromisoformat(s_val.replace("Z", "+00:00").replace(" ", "T"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return dt.timestamp()
            if val > 1e14:
                val /= 1e6
            elif val > 1e11:
                val /= 1000.0
            return val if val > 0 else None
        except Exception:
            return None

    def _is_bot_initiated_close(self, clean_sym: str, pos_id: str = "") -> bool:
        """Returns True when this symbol/positionId was recently closed by the bot itself."""
        if pos_id and str(pos_id) in getattr(self, "_bot_closed_pos_ids", ()):
            return True
        bot_ts = float((getattr(self, "_bot_closed_symbols_ts", {}) or {}).get(clean_sym) or 0.0)
        return bot_ts > 0.0 and (time.time() - bot_ts) < 180.0

    def _classify_manual_close_event(
        self,
        sym: str,
        prev_pos: dict | None,
        prev_orders: list | None,
        closed_row: dict | None,
        order_history_rows: list,
    ) -> tuple[dict | None, bool]:
        """
        Determines whether a recently closed position on this account was manually closed on Shark.
        Returns (manual_close_event_dict | None, conclusive_non_manual: bool).
        Strictly ignores SL, TP LIMIT, liquidation, and bot-initiated market closes.
        """
        pos_id = str(
            (closed_row or {}).get("positionId")
            or (closed_row or {}).get("id")
            or (prev_pos or {}).get("positionId")
            or (prev_pos or {}).get("id")
            or ""
        ).strip()
        if self._is_bot_initiated_close(sym, pos_id):
            return None, True

        pos_dir, pos_qty = self._resolve_pos_dir_and_qty(closed_row or prev_pos)
        if pos_dir not in ("BUY", "SELL"):
            return None, False
        exit_side = "SELL" if pos_dir == "BUY" else "BUY"
        opened_ts = self._parse_any_ts_sec(
            (prev_pos or {}).get("createdAt")
            or (prev_pos or {}).get("createdTime")
            or (prev_pos or {}).get("time")
            or (closed_row or {}).get("createdAt")
        )

        known_sl_ids: set[str] = set()
        known_tp_ids: set[str] = set()
        for o_prev in (prev_orders or []):
            if not isinstance(o_prev, dict):
                continue
            ids_o = [
                str(o_prev.get(k) or "").strip()
                for k in ("id", "orderId", "clientOrderId")
                if str(o_prev.get(k) or "").strip()
            ]
            sub_u = str(o_prev.get("subType") or "").strip().upper()
            lnk_u = str(o_prev.get("linkType") or "").strip().upper()
            typ_u = str(o_prev.get("type") or "").strip().upper()
            plc_u = str(o_prev.get("placeType") or "").strip().upper()
            if (
                sub_u in ("STOP_LOSS", "SL")
                or lnk_u == "ORDER_SL"
                or typ_u in ("STOP_MARKET", "STOP_LIMIT", "STOP", "TRAILING_STOP_MARKET")
            ):
                known_sl_ids.update(ids_o)
            elif (
                sub_u in ("TAKE_PROFIT", "TP")
                or lnk_u == "ORDER_TP"
                or (plc_u == "POSITION" and typ_u == "LIMIT" and bool(o_prev.get("reduceOnly", True)))
            ):
                known_tp_ids.update(ids_o)

        now_ts = time.time()
        candidates = []
        for idx_r, ord_row in enumerate(order_history_rows or []):
            if not isinstance(ord_row, dict):
                continue
            if clean_contract_symbol(self.clean_sym(ord_row)) != sym:
                continue
            if str(ord_row.get("status") or "").strip().upper() != "FILLED":
                continue
            if str(ord_row.get("side") or "").strip().upper() != exit_side:
                continue
            ord_ts = self._parse_any_ts_sec(
                ord_row.get("updatedAt") or ord_row.get("createdAt") or ord_row.get("transactTime") or ord_row.get("time")
            )
            if ord_ts is not None:
                if (now_ts - ord_ts) > 900.0:
                    continue
                if opened_ts is not None and ord_ts < (opened_ts - 5.0):
                    continue
            candidates.append((ord_ts if ord_ts is not None else -float(idx_r), -idx_r, ord_row))

        if not candidates:
            return None, False

        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        consumed_ids = self.__dict__.setdefault("_consumed_manual_exit_order_ids", set())
        bot_ord_ids = self.__dict__.get("_bot_closed_order_ids") or set()

        for _, _, ord_row in candidates:
            oid = str(ord_row.get("orderId") or ord_row.get("id") or "").strip()
            cid = str(ord_row.get("clientOrderId") or "").strip()
            exit_ord_key = oid or cid
            if exit_ord_key and exit_ord_key in consumed_ids:
                return None, True
            if (oid and oid in bot_ord_ids) or (cid and cid in bot_ord_ids):
                return None, True

            typ_u = str(ord_row.get("type") or "").strip().upper()
            sub_u = str(ord_row.get("subType") or "").strip().upper()
            lnk_u = str(ord_row.get("linkType") or "").strip().upper()
            dev_u = str(ord_row.get("deviceType") or "").strip().upper()
            plc_u = str(ord_row.get("placeType") or "").strip().upper()

            is_sl = bool(
                (oid and oid in known_sl_ids)
                or (cid and cid in known_sl_ids)
                or sub_u in ("STOP_LOSS", "SL")
                or lnk_u == "ORDER_SL"
                or typ_u in ("STOP_MARKET", "STOP_LIMIT", "STOP", "TRAILING_STOP_MARKET", "TAKE_PROFIT_MARKET")
            )
            if is_sl:
                return None, True

            is_liq = bool("LIQUIDAT" in sub_u or "ADL" in sub_u or "AUTO_DELEVERAGE" in sub_u or "LIQUIDAT" in plc_u)
            if is_liq:
                return None, True

            is_tp = bool(
                (oid and oid in known_tp_ids)
                or (cid and cid in known_tp_ids)
                or sub_u in ("TAKE_PROFIT", "TP")
                or lnk_u == "ORDER_TP"
            )
            if is_tp:
                return None, True

            is_manual_market = (typ_u == "MARKET")
            is_manual_ui_limit = (
                typ_u == "LIMIT"
                and dev_u in ("ANDROID", "IOS", "MOBILE", "WEB", "BROWSER")
                and plc_u == "ORDER_FORM"
            )
            if is_manual_market or is_manual_ui_limit:
                if exit_ord_key:
                    if len(consumed_ids) > 1000:
                        consumed_ids.clear()
                    consumed_ids.add(exit_ord_key)
                exit_px = float(ord_row.get("avgPrice") or ord_row.get("price") or 0.0)
                return {
                    "source_account": self.name,
                    "symbol": sym,
                    "direction": pos_dir,
                    "pos_id": pos_id,
                    "exit_order_id": exit_ord_key,
                    "exit_type": typ_u,
                    "device_type": dev_u or "UNKNOWN",
                    "exit_price": exit_px,
                    "qty": pos_qty,
                    "pnl_inr": float((closed_row or {}).get("realizedProfitInMarginAsset") or 0.0),
                    "detected_at": time.time(),
                }, True
            return None, True

        return None, False

    async def _check_manual_close_probes(self, session: aiohttp.ClientSession) -> None:
        """Resolves queued close events on partner account using Shark order history."""
        probe_q = self.__dict__.setdefault("_manual_close_probe_queue", {})
        if not probe_q:
            return
        if not session or not (isinstance(session, aiohttp.ClientSession) or hasattr(self.shark_get, "assert_awaited")):
            probe_q.clear()
            return
        try:
            st_h, res_h = await self.shark_get(session, "/v1/order/order-history", {"pageSize": 25})
        except Exception:
            st_h, res_h = 0, None
        rows_h = []
        if st_h == 200:
            rows_h = res_h if isinstance(res_h, list) else (res_h.get("data") or res_h.get("orders") or [] if isinstance(res_h, dict) else [])

        pending_events = self.__dict__.setdefault("_pending_manual_close_events", [])
        now_ts = time.time()
        for q_sym in list(probe_q.keys()):
            item = probe_q.get(q_sym) or {}
            item["attempts"] = int(item.get("attempts") or 0) + 1
            if st_h == 200:
                ev, conclusive = self._classify_manual_close_event(
                    q_sym,
                    item.get("prev_pos"),
                    item.get("prev_orders"),
                    item.get("closed_row"),
                    rows_h,
                )
                if ev is not None:
                    pending_events.append(ev)
                    probe_q.pop(q_sym, None)
                    logger.warning(
                        f"🚨 MANUAL CLOSE DETECTED [{self.name}] {q_sym} [{ev['direction']}] "
                        f"via order #{ev.get('exit_order_id') or '?'} ({ev['exit_type']}, device={ev['device_type']})."
                    )
                    continue
                if conclusive:
                    probe_q.pop(q_sym, None)
                    continue
            if item["attempts"] >= 4 or (now_ts - float(item.get("queued_ts") or now_ts)) > 30.0:
                probe_q.pop(q_sym, None)

    @staticmethod
    def _is_closed_or_cancelled_state(st: dict | None) -> bool:
        """Returns True if a persisted trade state already closed or cancelled."""
        if not st or not isinstance(st, dict):
            return False
        status_u = str(st.get("status") or "").strip().upper()
        if status_u in ("CLOSED", "CANCELLED", "CANCELED"):
            return True
        outcome_u = str(st.get("outcome") or "").strip().upper()
        return bool(
            outcome_u in (
                "LOSS", "WIN", "SL", "SL_HIT", "TP1", "TP2", "TP3",
                "TP1_HIT", "TP1_HIT_100_PERCENT", "TP2_EXIT", "PROFIT_LOCK_WIN",
                "BREAKEVEN", "BE", "CTC", "CLOSED", "EXPIRED_TIME",
                "MANUAL_CLOSE", "SIGNAL_ONLY_UNSUPPORTED",
            )
            or outcome_u.startswith("CANCEL")
            or outcome_u.startswith("SHARK_")
        )

    @staticmethod
    def _is_initial_risk_side_sl(direction: str, sl_price: float, entry_price: float) -> bool:
        """True iff sl_price sits strictly on the initial-risk side of entry_price (never BE or profit-locked)."""
        if sl_price <= 0 or entry_price <= 0:
            return False
        is_buy = str(direction or "").upper() in ("BUY", "LONG")
        return (sl_price < entry_price * 0.9995) if is_buy else (sl_price > entry_price * 1.0005)

    def _record_initial_risk_snapshot(
        self,
        symbol: str,
        direction: str,
        entry_price: float,
        initial_sl: float = 0.0,
        tp1: float = 0.0,
        state_entry: dict | None = None,
        target_r: float | None = None,
        tf_label: str = "",
        overwrite_sl: bool = False,
    ) -> None:
        """Caches per-account immutable setup & pre-BE initial_sl so Primary closes never wipe Secondary risk."""
        clean_sym = clean_contract_symbol(symbol)
        if not clean_sym or entry_price <= 0:
            return
        norm_dir = "BUY" if str(direction or "").upper() in ("BUY", "LONG") else "SELL"
        cache = self.__dict__.setdefault("_initial_risk_cache", {})
        prev = cache.get(clean_sym)
        if not isinstance(prev, dict) or prev.get("direction") != norm_dir:
            prev = {"direction": norm_dir}
            cache[clean_sym] = prev
        prev["entry"] = float(entry_price)
        for cand_sl in (initial_sl, (state_entry or {}).get("initial_sl")):
            try:
                sl_f = float(cand_sl or 0.0)
            except (TypeError, ValueError):
                sl_f = 0.0
            if sl_f > 0 and self._is_initial_risk_side_sl(norm_dir, sl_f, float(entry_price)):
                if overwrite_sl or not prev.get("initial_sl"):
                    prev["initial_sl"] = sl_f
        try:
            eff_tp1 = float(tp1 or (state_entry or {}).get("tp1") or 0.0)
        except (TypeError, ValueError):
            eff_tp1 = 0.0
        if eff_tp1 > 0:
            prev["tp1"] = eff_tp1
            prev["tp2"] = eff_tp1
            prev["tp3"] = eff_tp1
        try:
            eff_tr = float(target_r or (state_entry or {}).get("target_r") or 0.0)
        except (TypeError, ValueError):
            eff_tr = 0.0
        if eff_tr > 0:
            prev["target_r"] = eff_tr
        if tf_label:
            prev["tf_label"] = str(tf_label).upper()
        if isinstance(state_entry, dict):
            for k in (
                "unique_key", "tf_label", "is_choppy_entry", "entry_adx",
                "full_trail_mode", "trail_trigger_r", "trail_lock_r",
                "trail_gap_r", "auto_be_r", "is_eth_tight_squeeze",
            ):
                if k in state_entry and state_entry[k] is not None and state_entry[k] != "":
                    prev[k] = state_entry[k]

    def _get_cached_setup_state(self, symbol: str, direction: str) -> dict | None:
        """Returns a fresh copy of cached immutable setup metadata for an active live position."""
        clean_sym = clean_contract_symbol(symbol)
        if not clean_sym:
            return None
        norm_dir = "BUY" if str(direction or "").upper() in ("BUY", "LONG") else "SELL"
        cached = (self.__dict__.get("_initial_risk_cache") or {}).get(clean_sym)
        if not isinstance(cached, dict) or cached.get("direction") != norm_dir:
            return None
        return dict(cached)

    def _recover_immutable_setup_for_secondary(
        self,
        symbol: str,
        direction: str,
        pos_time: datetime | None,
        entry_price: float,
    ) -> dict | None:
        """Recovers immutable trade setup (initial_sl/target_r/tf_label) on Secondary when Primary closed the shared state."""
        if self._can_mutate_global_state() or getattr(self, "account_id", None) is not None or pos_time is None:
            return None
        clean_sym = clean_contract_symbol(symbol)
        if not clean_sym or entry_price <= 0:
            return None
        try:
            from state import get_latest_symbol_state
            st = get_latest_symbol_state(clean_sym)
        except Exception:
            return None
        if not isinstance(st, dict) or not st.get("shark_order_placed"):
            return None
        out_u = str(st.get("outcome") or "").strip().upper()
        if out_u.startswith("CANCEL"):
            return None
        if not self._is_state_direction_match(st, direction):
            return None
        st_entry_px = float(st.get("entry") or st.get("entry_price") or st.get("price") or 0.0)
        if st_entry_px > 0 and abs(st_entry_px - entry_price) / entry_price > 0.02:
            return None
        st_ts_sec = self._parse_any_ts_sec(st.get("limit_placed_at") or st.get("opened_at") or st.get("sent_at"))
        if st_ts_sec is None or abs(pos_time.timestamp() - st_ts_sec) > 3600.0:
            return None
        self._record_initial_risk_snapshot(clean_sym, direction, entry_price, state_entry=st)
        return self._get_cached_setup_state(clean_sym, direction)

    def _resolve_position_risk_baseline(
        self,
        sym: str,
        direction: str,
        entry_price: float,
        live_sl_order_p: float,
        state_entry: dict | None,
        tp1: float | None = None,
    ) -> tuple[float, float, float, float, bool]:
        """Resolves (orig_sl_stored, risk_step, orig_risk_step, be_risk_step, sl_already_protected) safely."""
        cached_risk = self._get_cached_setup_state(sym, direction) or {}
        eff_state = state_entry or cached_risk
        sl_already_protected = self._has_trailed_or_be_sl(sym, direction, entry_price, live_sl_order_p, state_entry)
        orig_cand = float((state_entry or {}).get("initial_sl") or cached_risk.get("initial_sl") or 0.0)
        orig_sl_stored = orig_cand if self._is_initial_risk_side_sl(direction, orig_cand, entry_price) else 0.0
        live_is_initial = self._is_initial_risk_side_sl(direction, live_sl_order_p, entry_price)

        if orig_sl_stored > 0:
            orig_risk_step = abs(entry_price - orig_sl_stored)
            if sl_already_protected or not live_is_initial:
                return orig_sl_stored, orig_risk_step, orig_risk_step, orig_risk_step, sl_already_protected
            risk_step = abs(entry_price - live_sl_order_p)
            be_risk_step = min(risk_step, orig_risk_step) if (risk_step > 0 and orig_risk_step > 0) else (risk_step or orig_risk_step)
            return orig_sl_stored, risk_step, orig_risk_step, be_risk_step, sl_already_protected

        if not sl_already_protected and live_is_initial:
            risk_step = abs(entry_price - live_sl_order_p)
            return 0.0, risk_step, risk_step, risk_step, sl_already_protected

        eff_tp = float(tp1 or eff_state.get("tp1") or 0.0)
        is_buy = str(direction or "").upper() in ("BUY", "LONG")
        tp_valid_profit = bool(
            eff_tp > 0 and entry_price > 0 and (
                (is_buy and eff_tp > entry_price * 1.001)
                or ((not is_buy) and eff_tp < entry_price * 0.999)
            )
        )
        if tp_valid_profit:
            inferred_r = max(1.0, float(_resolve_target_r(eff_state) or 1.5))
            risk_step = abs(eff_tp - entry_price) / inferred_r
        else:
            from indicators import get_min_sl_percent, infer_tf_label_from_state
            risk_step = entry_price * max(0.015, get_min_sl_percent(sym, tf_label=infer_tf_label_from_state(eff_state)))
        return 0.0, risk_step, risk_step, risk_step, sl_already_protected

    @staticmethod
    def _is_state_direction_match(st: dict | None, live_direction: str) -> bool:
        """Returns True iff state dict belongs to the same direction (or omits direction)."""
        if not st or not isinstance(st, dict):
            return False
        st_sig = str(st.get("direction") or st.get("signal") or "").upper()
        if not st_sig:
            return True
        live_buy = str(live_direction or "").upper() in ("BUY", "LONG")
        return (st_sig in ("BUY", "LONG")) == live_buy

    def _load_direction_matched_state(self, symbol: str, live_direction: str) -> dict | None:
        """Loads fresh trade metadata / persisted state strictly matching the live position direction."""
        clean_sym = clean_contract_symbol(symbol)
        if not clean_sym:
            return None
        live_dir = "BUY" if str(live_direction or "").upper() in ("BUY", "LONG") else "SELL"
        exp = getattr(self, "_expected_trade_meta", {}).get(clean_sym)
        st = self._load_account_symbol_state(clean_sym)
        st_usable = bool(st) and not self._is_closed_or_cancelled_state(st)
        if exp and self._is_state_direction_match(exp, live_dir) and (time.time() - float(exp.get("placed_ts") or 0.0)) <= 180.0:
            exp_key = str(exp.get("unique_key") or "").strip()
            st_key = str((st or {}).get("unique_key") or "").strip()
            st_is_stale = False
            if st_usable and not exp_key:
                raw_ts = st.get("limit_placed_at") or st.get("opened_at")
                if raw_ts:
                    try:
                        from datetime import datetime, timezone, timedelta
                        dt_st = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                        if dt_st.tzinfo is None:
                            dt_st = dt_st.replace(tzinfo=timezone.utc)
                        if dt_st.timestamp() < (float(exp.get("placed_ts") or 0.0) - 5.0):
                            st_is_stale = True
                    except Exception:
                        pass
            if (
                not st_usable
                or not self._is_state_direction_match(st, live_dir)
                or (exp_key and st_key != exp_key)
                or st_is_stale
            ):
                return dict(exp)
        if st_usable and self._is_state_direction_match(st, live_dir):
            return st
        return None

    @staticmethod
    def _resolve_pos_dir_and_qty(pos: dict | None) -> tuple[str, float]:
        """Extracts normalized ('BUY'|'SELL'|'', abs_qty) from a Shark position payload."""
        if not pos or not isinstance(pos, dict):
            return "", 0.0
        pos_qty = float(pos.get("quantity") or pos.get("positionAmount") or pos.get("amount") or 0.0)
        raw_dir = str(pos.get("positionType") or pos.get("positionSide") or pos.get("side") or pos.get("type") or "").upper()
        if raw_dir in ("LONG", "BUY"):
            return "BUY", abs(pos_qty)
        if raw_dir in ("SHORT", "SELL"):
            return "SELL", abs(pos_qty)
        if pos_qty < 0:
            return "SELL", abs(pos_qty)
        if pos_qty > 0:
            return "BUY", abs(pos_qty)
        return "", 0.0

    async def _report_direction_mismatch_if_needed(
        self,
        session: aiohttp.ClientSession,
        sym: str,
        live_direction: str,
        entry_price: float,
        pos_qty_abs: float,
        prev_pos: dict | None,
        raw_state: dict | None,
    ) -> bool:
        """Alerts immediately if a live position flips side mid-trade or opposes an active bot signal, and auto-closes SaaS flips when enabled."""
        if pos_qty_abs <= 0 or entry_price <= 0:
            return False
        prev_dir, prev_qty = self._resolve_pos_dir_and_qty(prev_pos)
        flipped_live = bool(prev_dir and prev_qty > 0 and prev_dir != live_direction)
        opposes_active = False
        expected_dir = prev_dir if flipped_live else ""
        if (not flipped_live) and raw_state and isinstance(raw_state, dict):
            outcome_u = str(raw_state.get("outcome") or "").upper()
            status_u = str(raw_state.get("status") or "").upper()
            is_open_state = (outcome_u in ("", "PENDING", "OPEN")) and (status_u in ("", "PENDING", "OPEN"))
            if is_open_state and not self._is_state_direction_match(raw_state, live_direction):
                is_recent = True
                raw_ts = (
                    raw_state.get("placed_ts")
                    or raw_state.get("limit_placed_at")
                    or raw_state.get("opened_at")
                    or raw_state.get("sent_at")
                    or raw_state.get("updated_at")
                )
                if raw_ts is not None:
                    try:
                        if isinstance(raw_ts, (int, float)):
                            is_recent = (time.time() - float(raw_ts)) <= 86400.0
                        else:
                            dt_s = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                            if dt_s.tzinfo is None:
                                dt_s = dt_s.replace(tzinfo=timezone.utc)
                            is_recent = (datetime.now(timezone.utc) - dt_s).total_seconds() <= 86400.0
                    except Exception:
                        pass
                if is_recent:
                    opposes_active = True
                    st_sig_u = str(raw_state.get("direction") or raw_state.get("signal") or "").upper()
                    expected_dir = "BUY" if st_sig_u in ("BUY", "LONG") else "SELL"

        if not flipped_live and not opposes_active:
            return False

        now_t = time.time()
        should_auto_close = (
            self.account_id is not None
            and bool(getattr(self, "auto_close_opposite_flips", True))
            and session is not None
            and (isinstance(session, aiohttp.ClientSession) or hasattr(self.close_position_market, "assert_awaited"))
        )
        ac_lock_key = f"{sym}_autoclose_flip_{live_direction}"
        last_ac_ts = float(self._tp_sl_heal_lock.get(ac_lock_key) or 0.0)
        can_attempt_ac = should_auto_close and (now_t - last_ac_ts) >= 120.0

        lock_key = f"{sym}_dir_mismatch_{live_direction}"
        last_alert_ts = float(self._tp_sl_heal_lock.get(lock_key) or 0.0)
        if (now_t - last_alert_ts) < 1800.0 and not can_attempt_ac:
            return False

        source_note = ""
        is_android_app = False
        if session is not None and (isinstance(session, aiohttp.ClientSession) or hasattr(self.shark_get, "assert_awaited")):
            try:
                st_h, res_h = await self.shark_get(session, "/v1/order/order-history", {"pageSize": 20})
                rows_h = res_h if isinstance(res_h, list) else (res_h.get("data") or res_h.get("orders") or [] if isinstance(res_h, dict) else [])
                match_h = next(
                    (
                        r for r in rows_h
                        if clean_contract_symbol(self.clean_sym(r)) == sym
                        and str(r.get("status") or "").upper() == "FILLED"
                        and str(r.get("subType") or "PRIMARY").upper() == "PRIMARY"
                        and str(r.get("side") or "").upper() == live_direction
                    ),
                    None,
                )
                if match_h:
                    dev_t = str(match_h.get("deviceType") or "UNKNOWN").upper()
                    is_android_app = (dev_t == "ANDROID")
                    oid_h = match_h.get("id") or match_h.get("orderId") or "?"
                    qty_h = match_h.get("executedQty") or match_h.get("leveragedQty") or "?"
                    px_h = match_h.get("avgPrice") or match_h.get("price") or "?"
                    source_note = f"\n<b>Last Trigger Order:</b> <code>#{oid_h}</code> {live_direction} {qty_h} @ {px_h} (<code>device={dev_t}</code>)"
            except Exception as e_hist:
                logger.debug(f"Flip source lookup skipped for {sym}: {e_hist}")

        ac_closed = False
        if can_attempt_ac:
            self._tp_sl_heal_lock[ac_lock_key] = now_t
            logger.critical(
                f"🛑 SAAS FLIP GUARD AUTO-CLOSING [{self.name}] {sym}: Live={live_direction} (qty={pos_qty_abs} @ {entry_price}) "
                f"vs Expected={expected_dir}"
            )
            ac_closed = bool(
                await self.close_position_market(
                    session,
                    sym,
                    reason=f"FLIP GUARD AUTO-CLOSE (Expected {expected_dir or 'BOT_SIDE'}, got {live_direction})",
                )
            )
            if ac_closed:
                self._recent_closed_ts[sym] = time.time()
                self._known_live_positions.pop(sym, None)
                if hasattr(self, "_expected_trade_meta"):
                    self._expected_trade_meta.pop(sym, None)
                self._session_active_symbols.pop(sym, None)
                self._persist_account_trade_state(sym, expected_dir or live_direction, "closed")

        if (now_t - last_alert_ts) < 1800.0 and not ac_closed:
            return ac_closed
        self._tp_sl_heal_lock[lock_key] = now_t

        action_note = (
            "\n🛑 <b>Action Taken:</b> Auto-closed flipped position at market via <b>Flip Guard</b>."
            if ac_closed
            else (
                "\n<i>Likely reversed via Shark App Reverse/2x order on mobile (2x opposite MARKET flips 1x into opposite side). Use Reduce-Only/Close (1x) instead.</i>"
                if is_android_app
                else "\n<i>Position opposes bot's active direction; isolated SL/TP kept for this live side so Main SL will not clash. Review on Shark Exchange immediately.</i>"
            )
        )
        logger.critical(
            f"🚨 DIRECTION MISMATCH [{self.name}] {sym}: Live={live_direction} (qty={pos_qty_abs} @ {entry_price}) "
            f"vs Expected={expected_dir}{source_note}"
        )
        await self.send_alert(
            f"🚨 <b>DIRECTION MISMATCH / POSITION FLIP DETECTED</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>Asset:</b> {sym} | <b>Live on Shark:</b> {live_direction} (Qty={pos_qty_abs} @ {format_price(entry_price)})\n"
            f"<b>Expected Bot Side:</b> {expected_dir or 'UNKNOWN'}{source_note}{action_note}"
        )
        return ac_closed

    def _persist_account_trade_state(self, symbol: str, direction: str, status: str, **kwargs) -> None:
        clean_sym = to_shark_symbol(symbol)
        if self.account_id is not None and self.user_id is not None:
            try:
                get_saas_db().upsert_trade_state(
                    user_id=self.user_id,
                    account_id=self.account_id,
                    symbol=clean_sym,
                    direction=direction,
                    status=status,
                    **kwargs,
                )
            except Exception as e:
                logger.debug(f"Tenant state persist error for {clean_sym}: {e}")

    async def send_alert(self, message: str):
        """Sends isolated alert to this specific account's Telegram DM and CCs Master Admin."""
        if not self.telegram_chat_id and self.user_id is not None:
            return
        from telegram_bot import send_text_to_chat
        target = str(self.telegram_chat_id or os.getenv("TELEGRAM_CHAT_ID", "")).strip()
        if not target:
            return
        acc_tag = f"👤 <b>Account:</b> <code>{self.name}</code>\n"
        tagged_msg = acc_tag + message
        master_admin = str(os.getenv("TELEGRAM_CHAT_ID", "")).strip()

        async def _deliver():
            coros = []
            async def _send_primary():
                try:
                    await send_text_to_chat(target, tagged_msg)
                except Exception as e:
                    logger.error(f"Failed to send alert to {target} for {self.name}: {e}")
            coros.append(_send_primary())
            if master_admin and target != master_admin:
                async def _send_cc():
                    try:
                        cc_msg = f"📋 <b>[Admin CC: {self.name}]</b>\n" + message
                        await send_text_to_chat(master_admin, cc_msg)
                    except Exception as e_cc:
                        logger.debug(f"Failed to CC master admin: {e_cc}")
                coros.append(_send_cc())
            await asyncio.gather(*coros, return_exceptions=True)

        is_saas_web = os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes")
        if is_saas_web:
            bg_task = asyncio.create_task(_deliver())
            bg_set = getattr(self, "_bg_tasks", None)
            if isinstance(bg_set, set):
                bg_set.add(bg_task)
                bg_task.add_done_callback(bg_set.discard)
            return
        await _deliver()

    def is_configured(self) -> bool:
        """Returns True if API keys are configured and auto trading is enabled."""
        auto_enabled = os.getenv("AUTO_TRADING_ENABLED", "true").lower() in ("true", "1", "yes")
        return auto_enabled and self.adapter.is_configured()

    def _get_headers(self, sig: str) -> dict:
        """Generates standard authenticated headers for Shark Exchange."""
        return self.adapter._headers(sig)

    def clean_sym(self, obj) -> str:
        """Extract and clean symbol from a position or order dict, normalized to Shark contract format."""
        if isinstance(obj, dict):
            raw = obj.get("contractPair") or obj.get("symbol") or obj.get("contractName") or ""
        else:
            raw = str(obj)
        return to_shark_symbol(raw)

    def extract_order_qty(self, obj: dict) -> float:
        """Extracts order quantity across all exchange field conventions (e.g. orderAmount, quantity, origQty)."""
        if not isinstance(obj, dict):
            return 0.0
        for k in ("orderAmount", "quantity", "origQty", "amount", "size", "holdQty", "positionAmount", "volume"):
            val = obj.get(k)
            if val is not None:
                try:
                    v = float(val)
                    if abs(v) > 0:
                        return abs(v)
                except Exception:
                    pass
        return 0.0

    @staticmethod
    def _build_delete_params(order: dict) -> dict | None:
        """Builds a delete-order payload preferring clientOrderId with orderId fallback."""
        if not isinstance(order, dict):
            return None
        cid = order.get("clientOrderId")
        if cid:
            return {"clientOrderId": str(cid)}
        oid = order.get("orderId") or order.get("id")
        if oid:
            return {"orderId": str(oid)}
        return None

    async def shark_get(self, session: aiohttp.ClientSession, endpoint: str, params: dict = None) -> tuple:
        """Executes an authenticated GET request via SharkExchangeAdapter."""
        return await self.adapter.signed_get(session, endpoint, params)

    async def shark_post(self, session: aiohttp.ClientSession, endpoint: str, payload: dict, _retries: int = 3, _retry_on_exc: bool = True) -> tuple:
        """Executes an authenticated POST request via SharkExchangeAdapter and clears local read caches on mutation."""
        res = await self.adapter.signed_post(session, endpoint, payload, _retries=_retries, _retry_on_exc=_retry_on_exc)
        if isinstance(res, tuple) and res[0] in (200, 201):
            self._orders_cache = (0.0, None)
            self._positions_cache = (0.0, None)
        return res

    async def shark_delete(self, session: aiohttp.ClientSession, endpoint: str, payload: dict) -> tuple:
        """Executes an authenticated DELETE request via SharkExchangeAdapter and clears local read caches on mutation."""
        res = await self.adapter.signed_delete(session, endpoint, payload)
        if isinstance(res, tuple) and res[0] in (200, 201):
            self._orders_cache = (0.0, None)
            self._positions_cache = (0.0, None)
        return res

    @staticmethod
    def _extract_numeric_field(data: dict, keys: tuple, default: float = 0.0) -> float:
        """Reads first non-empty field without letting an explicit 0.0 fall through to later keys."""
        if not isinstance(data, dict):
            return default
        for k in keys:
            val = data.get(k)
            if val is not None and str(val).strip() != "":
                try:
                    return float(val)
                except (ValueError, TypeError):
                    continue
        return default

    async def get_available_margin_inr(self, session: aiohttp.ClientSession) -> float | None:
        """Fetches available (free) margin in INR from Shark Exchange futures wallet for dynamic 4.0% sizing.
        Returns None on API/network failure so execution fails closed instead of misreporting ₹0.00.
        """
        if not self.is_configured() or not session:
            return None
        try:
            status, resp = await self.shark_get(session, "/v1/wallet/futures-wallet/details")
            if status == 200 and isinstance(resp, dict):
                data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
                is_inr = str(data.get("marginAsset", "")).upper() == "INR" or "inrBalance" in data
                raw_avail = self._extract_numeric_field(
                    data,
                    ("marginBalance", "withdrawableBalance", "availableBalance", "walletBalance", "inrBalance"),
                    default=0.0,
                )
                avail_inr = max(0.0, raw_avail if is_inr else (raw_avail * self.usd_inr_rate))
                return avail_inr
            logger.warning(f"Wallet margin check failed (status={status}) for {self.name}: {resp}")
        except Exception as e:
            logger.error(f"Error fetching available margin for dynamic sizing: {e}")
        return None

    def calculate_position_size(self, symbol: str, entry_price: float, sl_price: float = None, available_margin_inr: float = None, adx: float = None, is_choppy: bool = None) -> tuple:
        """
        Calculates position quantities with regime-adaptive available margin sizing:
        4.0% in Trending markets vs 3.0% (0.75x) when Choppy 1H ADX regime is active (B10 rule).
        Enforces exchange minimum lot floors for BTC, ETH, SOL, XAU so orders are never rejected with Error 3010.
        Unified 100% Full Exit at TP1 (zero runner retracement; tp2_qty=0.0, tp3_qty=0.0 retained for tuple compat).
        Returns (total_qty, tp1_qty, tp2_qty, tp3_qty, margin_usdt, notional_usdt).
        """
        clean_sym = clean_contract_symbol(symbol)
        from indicators import is_choppy_adx_regime
        from market_cache import get_symbol_1h_adx_snapshot

        adx1_cur, adx1_prev = get_symbol_1h_adx_snapshot(clean_sym)
        choppy_entry = (
            bool(is_choppy)
            if is_choppy is not None
            else is_choppy_adx_regime(adx1=adx1_cur, adx1_prev=adx1_prev, entry_adx=adx)
        )
        margin_mult = 0.625 if choppy_entry else 1.0  # 2.5% margin in Chop vs 4.0% in Trend
        if available_margin_inr is not None and float(available_margin_inr) > 0:
            margin_inr = round(
                max(float(AUTO_TRADE_MIN_MARGIN_INR), float(available_margin_inr) * float(AUTO_TRADE_MARGIN_PCT) * margin_mult),
                2,
            )
        elif self.margin_inr and float(self.margin_inr) > 0:
            margin_inr = (
                round(max(float(AUTO_TRADE_MIN_MARGIN_INR), float(self.margin_inr) * margin_mult), 2)
                if choppy_entry
                else float(self.margin_inr)
            )
        else:
            margin_inr = (
                round(max(float(AUTO_TRADE_MIN_MARGIN_INR), float(AUTO_TRADE_MARGIN_INR) * margin_mult), 2)
                if choppy_entry
                else float(AUTO_TRADE_MARGIN_INR)
            )

        min_lot = get_exchange_min_qty(clean_sym)
        # Enforce Minimum Margin floor for high-priced coins (BTC, ETH, etc.) to ensure total_qty >= exchange min lot
        if entry_price > 0 and min_lot > 0:
            min_notional_usdt = min_lot * entry_price
            min_required_margin_inr = (min_notional_usdt / self.leverage) * self.usd_inr_rate * 1.05  # 5% safety buffer
            if margin_inr < min_required_margin_inr:
                logger.info(
                    f"Boosting margin for {clean_sym} from ₹{margin_inr:.2f} to ₹{min_required_margin_inr:.2f} "
                    f"to strictly satisfy Shark minimum order size {min_lot}"
                )
                margin_inr = round(min_required_margin_inr, 2)

        notional_inr = margin_inr * self.leverage
        margin_usdt = margin_inr / self.usd_inr_rate
        notional_usdt = margin_usdt * self.leverage

        if entry_price <= 0:
            return 0.0, 0.0, 0.0, 0.0, margin_usdt, notional_usdt

        raw_total_qty = notional_usdt / entry_price
        total_qty = round_coin_qty(clean_sym, raw_total_qty, price=entry_price)

        if min_lot > 0 and total_qty < min_lot:
            total_qty = min_lot

        # USER DIRECTIVE: 100% Full Profit Booking at TP1 (1.5R Target)
        # Eliminates runner retracement, guarantees 100% full cash profit lock into wallet.
        tp1_qty = total_qty
        tp2_qty = 0.0
        tp3_qty = 0.0

        return total_qty, tp1_qty, 0.0, 0.0, margin_usdt, notional_usdt

    async def update_leverage(self, session: aiohttp.ClientSession, symbol: str, leverage: int = 10) -> bool:
        """Configures symbol leverage to 10x on Shark Exchange (cached for 6h per symbol/account)."""
        clean_sym = to_shark_symbol(symbol)
        if "PAXG" in clean_sym.upper() or is_unsupported_shark_contract(clean_sym):
            return False
        cached = self._leverage_confirmed.get(clean_sym)
        if cached and cached[0] == int(leverage) and (time.monotonic() - cached[1]) < 21600:
            return True
        status, data = await self.shark_post(session, "/v1/exchange/update/leverage", {
            "contractName": clean_sym,
            "leverage": leverage
        })
        if status in (200, 201):
            self._leverage_confirmed[clean_sym] = (int(leverage), time.monotonic())
            logger.info(f"Updated Shark leverage for {clean_sym} to {leverage}x")
            return True
        if status >= 400 and _is_contract_not_found_error(data):
            mark_unsupported_shark_contract(clean_sym)
            logger.info(f"⚠️ Contract {clean_sym} is not listed on Shark Exchange (Error 2303). Skipping Shark execution for 6h.")
            return False
        logger.warning(f"Failed to update Shark leverage for {clean_sym}: {data}")
        return False

    async def _post_order_with_precision_heal(
        self,
        session: aiohttp.ClientSession,
        clean_sym: str,
        payload: dict,
        *,
        raw_entry: float = None,
        raw_sl: float = None,
        raw_qty: float = None,
        retry_on_exc: bool = True,
    ) -> tuple:
        """Submits /v1/order/place-order and auto-heals Shark 3007 price & 3008 qty precision caps once."""
        status, data = await self.shark_post(session, "/v1/order/place-order", payload, _retry_on_exc=retry_on_exc)
        accepted, resp_obj = _is_shark_order_accepted(status, data)
        if accepted:
            return status, data, accepted, resp_obj

        if _is_contract_not_found_error(data):
            mark_unsupported_shark_contract(clean_sym)
            return status, data, False, resp_obj

        if not payload.get("reduceOnly"):
            learned_min = _extract_min_order_qty(data)
            if learned_min is not None:
                _SYMBOL_MIN_ORDER_QTY_OVERRIDES[clean_sym] = max(
                    _SYMBOL_MIN_ORDER_QTY_OVERRIDES.get(clean_sym, 0.0), learned_min
                )

        changed = False
        p_dec = _extract_max_price_decimals(data)
        if p_dec is not None:
            _SYMBOL_MAX_PRICE_DECIMALS[clean_sym] = p_dec
            changed = True
        q_dec = _extract_max_qty_decimals(data)
        if q_dec is not None:
            _SYMBOL_MAX_QTY_DECIMALS[clean_sym] = q_dec
            changed = True

        if not changed:
            return status, data, False, resp_obj

        if p_dec is not None:
            if "price" in payload and payload["price"] is not None:
                px_src = float(raw_entry if raw_entry is not None else payload["price"])
                payload["price"] = round_price(clean_sym, px_src)
            if "stopLossPrice" in payload and payload["stopLossPrice"] is not None:
                sl_src = float(raw_sl if raw_sl is not None else payload["stopLossPrice"])
                new_sl = round_price(clean_sym, sl_src)
                if payload.get("price") and new_sl == payload["price"] and not payload.get("reduceOnly"):
                    tick = 10.0 ** (-max(0, int(p_dec)))
                    side_u = str(payload.get("side") or "").upper()
                    new_sl = round_price(clean_sym, float(payload["price"]) - tick if side_u == "BUY" else float(payload["price"]) + tick)
                payload["stopLossPrice"] = new_sl

        if q_dec is not None and "quantity" in payload and payload["quantity"] is not None:
            q_src = float(raw_qty if raw_qty is not None else payload["quantity"])
            if payload.get("reduceOnly"):
                scale = 10 ** max(0, int(q_dec))
                floored = math.floor(q_src * scale) / scale
                payload["quantity"] = int(floored) if q_dec == 0 else round(floored, int(q_dec))
            else:
                payload["quantity"] = round_coin_qty(clean_sym, q_src, price=float(payload.get("price") or raw_entry or 0))

        logger.warning(
            f"🔄 Retrying {clean_sym} order with Shark precision cap (price={payload.get('price')}, "
            f"sl={payload.get('stopLossPrice')}, qty={payload.get('quantity')})"
        )
        status, data = await self.shark_post(session, "/v1/order/place-order", payload, _retry_on_exc=retry_on_exc)
        accepted, resp_obj = _is_shark_order_accepted(status, data)
        return status, data, accepted, resp_obj

    async def get_open_orders(self, session: aiohttp.ClientSession, symbol: str = None) -> list:
        """Queries active open orders from Shark Exchange (with 2s read cache invalidated on writes)."""
        now_ts = time.time()
        c_ts, c_data = self._orders_cache
        if c_data is not None and (now_ts - c_ts) < 8.0:
            self._last_orders_fetch_ok = True
            data = c_data
        else:
            status, response = await self.shark_get(session, "/v1/order/open-orders")
            self._last_orders_fetch_ok = (status == 200)
            if status != 200:
                logger.warning(f"Shark get_open_orders returned non-200 status {status}: {response}")
                return []
            if isinstance(response, list):
                data = response
            elif isinstance(response, dict):
                data = response.get("data", [])
            else:
                data = []
            if not isinstance(data, list):
                data = []
            self._orders_cache = (now_ts, data)
        if symbol:
            target_sym = to_shark_symbol(symbol)
            return [o for o in data if to_shark_symbol(self.clean_sym(o)) == target_sym]
        return data

    async def get_open_positions(self, session: aiohttp.ClientSession) -> list:
        """Queries active open positions from Shark Exchange (with 2s read cache invalidated on writes)."""
        now_ts = time.time()
        p_ts, p_data = self._positions_cache
        if p_data is not None and (now_ts - p_ts) < 8.0:
            self._last_positions_fetch_ok = True
            return p_data
        status, response = await self.shark_get(session, "/v1/positions/OPEN")
        self._last_positions_fetch_ok = (status == 200)
        if status == 200:
            if isinstance(response, list):
                data = response
            elif isinstance(response, dict):
                data = response.get("data") or response.get("positions") or response.get("list") or []
            else:
                data = []
            if isinstance(data, list):
                result = []
                for p in data:
                    if not isinstance(p, dict):
                        continue
                    qty = 0.0
                    for k in ("quantity", "holdQty", "positionAmount", "amount", "size", "volume", "openQty", "posQty"):
                        val = p.get(k)
                        if val is not None:
                            try:
                                v = float(val)
                                if abs(v) > 0:
                                    qty = abs(v)
                                    break
                            except Exception:
                                pass
                    if qty > 0:
                        result.append(p)
                self._positions_cache = (now_ts, result)
                return result
        logger.warning(f"Shark get_open_positions returned non-200 status {status}: {response}")
        return []

    async def get_open_position(self, session: aiohttp.ClientSession, symbol: str) -> dict:
        """Gets single active open position for symbol."""
        shark_sym = to_shark_symbol(symbol)
        positions = await self.get_open_positions(session)
        if not positions:
            return None
        for p in positions:
            p_sym = to_shark_symbol(p.get("contractPair") or p.get("symbol") or p.get("contractName") or "")
            if p_sym == shark_sym:
                return p
        return None

    async def has_active_same_dir_position(self, session: aiohttp.ClientSession, symbol: str, signal: str) -> bool:
        """Returns True if an open position on Shark already exists for symbol in the exact same direction."""
        if not self.is_configured():
            return False
        pos = await self.get_open_position(session, symbol)
        if not pos:
            return False
        qty = abs(float(pos.get("quantity") or pos.get("positionAmount") or pos.get("holdQty") or pos.get("amount") or pos.get("size") or 0))
        if qty <= 0:
            return False
        pos_dir_raw = str(pos.get("positionType") or pos.get("positionSide") or pos.get("side") or "").upper()
        pos_dir = "BUY" if pos_dir_raw in ("LONG", "BUY") else "SELL"
        sig_dir = "BUY" if str(signal or "").upper() in ("BUY", "LONG") else "SELL"
        return pos_dir == sig_dir

    async def has_active_trade_on_exchange(self, session: aiohttp.ClientSession, symbol: str, signal: str = None) -> bool:
        """
        SINGLE ORDER SHIELD & TREND SCALE-IN ENGINE:
        Checks if symbol already has an active open position or pending entry order on Shark Exchange.
        - Prevents duplicate entries on the same symbol while allowing unlimited concurrent trades across different symbols.
        - TREND SCALE-IN (PYRAMIDING): If an existing position has already secured TP1 (70% profit booked,
          only 30% runner remaining, tp1_hit == True) AND the new signal is in the SAME direction,
          AND no pending entry limit order is currently resting on exchange, allows scaling in!
        """
        if not self.is_configured():
            return False

        clean_sym = to_shark_symbol(symbol)
        if "PAXG" in clean_sym.upper():
            return True  # Block any PAXG trade attempt

        # 1. Fetch Exchange State
        positions = await self.get_open_positions(session)
        open_orders = await self.get_open_orders(session)

        if not self._last_positions_fetch_ok or not self._last_orders_fetch_ok:
            logger.warning(f"has_active_trade_on_exchange: API fetch failed for {clean_sym}. Shielding against duplicate submission.")
            return True

        # Symbols with an active open position on exchange
        position_symbols = set()
        for p in positions:
            s_clean = to_shark_symbol(p.get("contractPair") or p.get("symbol") or p.get("contractName") or "")
            if s_clean:
                position_symbols.add(s_clean)

        # Symbols with a pending ENTRY limit order on exchange
        pending_entry_symbols = set()
        for o in open_orders:
            is_reduce_only = o.get("reduceOnly", False)
            order_type     = str(o.get("type") or "").upper()
            place_type     = str(o.get("placeType") or "").upper()
            sub_type       = str(o.get("subType") or "").upper()
            # Position-bound bracket orders (SL/TP) should not count as entry orders
            if is_reduce_only or place_type == "POSITION" or sub_type in ("STOP_LOSS", "TAKE_PROFIT") or order_type in ("STOP_MARKET", "STOP_LIMIT", "STOP"):
                continue
            if order_type == "LIMIT" and place_type in ("ORDER_FORM", ""):
                sym_raw = to_shark_symbol(o.get("symbol") or o.get("contractPair") or "")
                if sym_raw:
                    pending_entry_symbols.add(sym_raw)

        # Clean up stale in-memory active symbols (older than 120s and no longer on exchange)
        now_ts = time.time()
        unexpired_local = set()
        for sym_k, ts_val in list(self._session_active_symbols.items()):
            if sym_k in position_symbols or sym_k in pending_entry_symbols or (now_ts - ts_val < 120.0):
                unexpired_local.add(sym_k)
            else:
                self._session_active_symbols.pop(sym_k, None)

        # TREND SCALE-IN ENGINE:
        # If position exists on exchange, but NO pending entry order is resting:
        if clean_sym in position_symbols and clean_sym not in pending_entry_symbols and signal:
            sig_upper = str(signal).upper()
            sig_dir = "BUY" if sig_upper in ("BUY", "LONG") else "SELL"

            pos_obj = None
            for p in positions:
                if to_shark_symbol(p.get("contractPair") or p.get("symbol") or p.get("contractName") or "") == clean_sym:
                    pos_obj = p
                    break

            if pos_obj:
                pos_dir_raw = str(pos_obj.get("positionType") or pos_obj.get("positionSide") or pos_obj.get("side") or pos_obj.get("type") or "").upper()
                pos_dir = "BUY" if pos_dir_raw in ("LONG", "BUY") else "SELL"

                # If new signal is in the SAME direction as existing position
                if pos_dir == sig_dir:
                    st_entry = self._load_account_symbol_state(clean_sym)
                    tp1_hit = bool(st_entry and st_entry.get("tp1_hit"))
                    realized_pnl = float(pos_obj.get("realizedProfitInMarginAsset") or pos_obj.get("realizedProfit") or 0.0)
                    pos_e_sc = float(pos_obj.get("entryPrice") or pos_obj.get("avgPrice") or 0.0)
                    pos_q_sc = abs(float(pos_obj.get("quantity") or pos_obj.get("positionAmount") or 0.0))

                    # Only allow scale-in if genuine profit above BE band was already secured
                    if tp1_hit or classify_realized_pnl_outcome(realized_pnl, pos_e_sc, pos_q_sc, self.usd_inr_rate) == "WIN":
                        logger.info(
                            f"🚀 TREND SCALE-IN PERMITTED: {clean_sym} [{sig_dir}] has secured profit "
                            f"(Realized PnL: ₹{realized_pnl:,.2f}). Allowing scale-in entry order to ride the trend!"
                        )
                        return False

        # Merge Exchange state with local in-memory active slots set (Zero Race Condition Shield)
        active_symbols = position_symbols | pending_entry_symbols | unexpired_local
        if active_symbols:
            logger.info(f"Exchange active symbols check: positions={position_symbols} pending={pending_entry_symbols} local={unexpired_local}")
        else:
            logger.debug("Exchange active symbols check: clean (0 active)")

        # Check if active trade or pending order already exists for this exact symbol (duplicate guard)
        if clean_sym in active_symbols:
            logger.warning(f"SINGLE ORDER SHIELD: Active trade or order already exists for {clean_sym}. Skipping duplicate.")
            return True

        return False

    async def get_directional_risk_slots(
        self,
        session: aiohttp.ClientSession,
        signal: str,
        max_at_risk: int = 5,
        batch_submitted_syms: list = None,
        symbol: str = "",
    ) -> dict:
        """
        Evaluates same-direction concurrent trade slots, keeping Commodities (max 2)
        strictly isolated from Crypto (max 5), and exempting any active position whose
        live Stop-Loss on Shark Exchange is already moved to Breakeven or Profit-Lock.
        """
        from config import is_btc_symbol
        from market_cache import is_commodity_symbol

        if symbol and is_btc_symbol(symbol):
            return {
                "allowed": True,
                "at_risk_count": 0,
                "at_risk_syms": [],
                "breakeven_syms": [],
                "reason": "OK (BTC Exempt from Directional Cap)",
            }

        cand_dir = "BUY" if str(signal).upper() in ("BUY", "LONG") else "SELL"
        cand_label = "LONG" if cand_dir == "BUY" else "SHORT"
        has_asset_scope = bool(symbol and str(symbol).strip())
        target_is_comm = bool(has_asset_scope and is_commodity_symbol(symbol))
        positions = await self.get_open_positions(session)
        open_orders = await self.get_open_orders(session)

        orders_by_sym = {}
        for o in open_orders:
            s_o = self.clean_sym(o)
            if s_o:
                orders_by_sym.setdefault(s_o, []).append(o)

        at_risk_syms = []
        breakeven_syms = []

        for p in positions:
            p_sym = self.clean_sym(p)
            if not p_sym:
                continue
            if has_asset_scope and is_commodity_symbol(p_sym) != target_is_comm:
                continue
            p_q = 0.0
            for qk in ("quantity", "holdQty", "openQty", "posQty", "size", "amount", "positionAmount"):
                val = p.get(qk)
                if val is not None:
                    try:
                        fv = abs(float(val))
                        if fv > 0:
                            p_q = fv
                            break
                    except Exception:
                        pass
            if p_q <= 0:
                continue

            p_dr = str(p.get("positionType") or p.get("positionSide") or p.get("side") or "").upper()
            p_d = "BUY" if p_dr in ("LONG", "BUY") else "SELL"
            if p_d != cand_dir:
                continue

            entry_p = float(p.get("entryPrice") or p.get("avgPrice") or 0)
            if entry_p <= 0:
                pos_sz = abs(float(p.get("positionSize") or 0))
                if pos_sz > 0 and p_q > 0:
                    entry_p = pos_sz / p_q

            # Extract all live SL prices attached to this position
            sl_prices = []
            for o_ord in orders_by_sym.get(p_sym, []):
                typ_u = str(o_ord.get("type") or "").upper()
                sub_u = str(o_ord.get("subType") or "").upper()
                lnk_u = str(o_ord.get("linkType") or "").upper()
                place_u = str(o_ord.get("placeType") or "").upper()
                is_sl = (
                    typ_u in ("STOP_MARKET", "STOP_LIMIT", "STOP")
                    or sub_u == "STOP_LOSS"
                    or lnk_u == "ORDER_SL"
                    or (place_u == "POSITION" and (o_ord.get("stopLossPrice") or o_ord.get("stopPrice")))
                ) and not (place_u == "ORDER_FORM" and typ_u == "LIMIT")
                if is_sl:
                    px = float(o_ord.get("stopLossPrice") or o_ord.get("stopPrice") or o_ord.get("triggerPrice") or o_ord.get("price") or 0)
                    if px > 0:
                        sl_prices.append(px)

            # Position is Breakeven / Zero-Risk ONLY if it has an active live SL on exchange
            # placed at or beyond Entry (0.05% tolerance for exchange price tick rounding).
            is_breakeven = False
            if entry_p > 0 and sl_prices:
                if cand_dir == "BUY":
                    worst_sl = min(sl_prices)
                    if worst_sl >= entry_p * 0.9995:
                        is_breakeven = True
                else:
                    worst_sl = max(sl_prices)
                    if worst_sl <= entry_p * 1.0005:
                        is_breakeven = True

            if is_breakeven:
                breakeven_syms.append(p_sym)
            else:
                at_risk_syms.append(p_sym)

        # Also include unfilled resting LIMIT entry orders in the same direction & asset class
        for o_ent in open_orders:
            place_u = str(o_ent.get("placeType") or "").upper()
            sub_u = str(o_ent.get("subType") or "").upper()
            typ_u = str(o_ent.get("type") or "").upper()
            if (
                place_u == "POSITION"
                or o_ent.get("reduceOnly")
                or sub_u in ("STOP_LOSS", "TAKE_PROFIT")
                or typ_u in ("STOP_MARKET", "STOP_LIMIT", "STOP")
            ):
                continue
            o_sym = self.clean_sym(o_ent)
            if not o_sym or o_sym in at_risk_syms or o_sym in breakeven_syms:
                continue
            if has_asset_scope and is_commodity_symbol(o_sym) != target_is_comm:
                continue
            o_side = str(o_ent.get("side") or "").upper()
            o_dir = "BUY" if o_side in ("BUY", "LONG") else ("SELL" if o_side in ("SELL", "SHORT") else "")
            if o_dir == cand_dir:
                at_risk_syms.append(o_sym)

        # Account for new same-direction & same-asset-class trades already submitted earlier in this batch loop
        extra_syms = [
            s for s in (batch_submitted_syms or [])
            if s not in at_risk_syms
            and s not in breakeven_syms
            and (not has_asset_scope or is_commodity_symbol(s) == target_is_comm)
        ]
        all_at_risk = at_risk_syms + extra_syms
        at_risk_count = len(all_at_risk)
        allowed = at_risk_count < max_at_risk

        bucket_lbl = "COMMODITY " if target_is_comm else ("CRYPTO " if has_asset_scope else "")
        be_note = f" | Breakeven-exempt (Zero-Risk): {len(breakeven_syms)} ({', '.join(breakeven_syms)})" if breakeven_syms else ""
        reason = (
            f"Directional Limit Reached (Already {at_risk_count}/{max_at_risk} at-risk {bucket_lbl}{cand_label} trades: "
            f"{', '.join(all_at_risk)}{be_note}). Max {max_at_risk} at-risk {bucket_lbl}{cand_label} trades allowed at a time."
        )
        return {
            "allowed": allowed,
            "at_risk_count": at_risk_count,
            "max_at_risk": max_at_risk,
            "at_risk_syms": all_at_risk,
            "breakeven_syms": breakeven_syms,
            "reason": reason,
        }

    async def trail_position_on_new_signal(
        self,
        session: aiohttp.ClientSession,
        symbol: str,
        sig_dir: str,
        pos_obj: dict,
        entry: float,
        sl: float,
        tp1: float,
        preserve_tp: bool = False,
    ) -> bool:
        """
        TREND CONTINUATION TRAIL ENGINE (User Directive):
        When a new signal arrives for an active open position in the SAME direction:
        - Trails the Stop-Loss forward to the tighter/safer structural SL (locking in profit / reducing risk).
        - Trails the Take-Profit limit order forward (extending the target deeper into the trend, min 1.5R).
        - Preserves 100% position size on the TP limit order.
        - Sends Telegram alert detailing the trailed SL and extended TP levels.
        """
        clean_sym = clean_contract_symbol(symbol)
        pos_id = pos_obj.get("positionId")
        pos_qty = abs(float(pos_obj.get("quantity") or pos_obj.get("positionAmount") or 0))
        pos_entry = float(pos_obj.get("entryPrice") or 0)
        exit_side = "SELL" if sig_dir == "BUY" else "BUY"

        if pos_qty <= 0:
            return False

        try:
            # 1. Fetch current open orders for this symbol
            cur_orders = await self.get_open_orders(session, symbol=clean_sym)
            sl_orders = _extract_sl_orders(cur_orders)
            tp_orders = _extract_tp_orders(cur_orders)

            current_sl = _order_sl_price(sl_orders[0]) if sl_orders else 0
            current_tp = float(tp_orders[0].get("price") or 0) if tp_orders else 0

            # Scale prices if needed for 1000x multiplier contracts
            mult = get_symbol_price_multiplier(clean_sym, entry)
            if mult != 1.0:
                entry = entry * mult
                sl = sl * mult
                tp1 = tp1 * mult

            clean_new_sl = round_price(clean_sym, sl)
            clean_new_tp = round_price(clean_sym, tp1)

            sl_updated = False
            tp_updated = False

            # Cooldown guard: do not trail orders more than once every 3 minutes per symbol
            last_trail_time = self._tp_sl_heal_lock.get(clean_sym + "_continuation_trail", 0)
            if time.time() - last_trail_time < 180:
                logger.info(f"Continuation trail for {clean_sym} on cooldown ({int(time.time() - last_trail_time)}s < 180s) — skipping.")
                return True

            # Fetch live market price so 0.50% safety cushion is respected before locking new_entry as SL
            mark_p = float(pos_obj.get("markPrice") or pos_obj.get("lastPrice") or 0.0)
            if mark_p <= 0:
                for o_m in cur_orders:
                    mp_c = float(o_m.get("curMarketPrice") or 0.0)
                    if mp_c > 0:
                        mark_p = mp_c
                        break
            if mark_p <= 0:
                try:
                    from web_dashboard import fetch_live_market_price
                    mark_p = float(await fetch_live_market_price(session, clean_sym) or 0.0)
                except Exception:
                    pass

            # Monotonic SL evaluation: locks BE / new_sl / new_entry (when >= 0.50% past entry) or defers new_entry
            imm_sl_raw, deferred_entry_raw = evaluate_continuation_entry_sl_target(
                direction=sig_dir,
                current_sl=current_sl,
                new_sl=clean_new_sl,
                new_entry=entry,
                pos_entry=pos_entry,
                mark_p=mark_p,
                cushion_pct=0.005,
            )
            target_new_sl = round_price(clean_sym, imm_sl_raw) if imm_sl_raw else 0.0
            deferred_cont_sl = round_price(clean_sym, deferred_entry_raw) if deferred_entry_raw else 0.0

            if pos_entry > 0 and mark_p > 0:
                move_pct = ((mark_p - pos_entry) / pos_entry) if sig_dir == "BUY" else ((pos_entry - mark_p) / pos_entry)
                if move_pct >= 0.0040:
                    profit_floor_sl = round_price(clean_sym, pos_entry * (1.0012 if sig_dir == "BUY" else 0.9988))
                    if sig_dir == "BUY" and profit_floor_sl < mark_p * 0.9985:
                        if target_new_sl <= 0 or profit_floor_sl > target_new_sl:
                            target_new_sl = profit_floor_sl
                    elif sig_dir == "SELL" and profit_floor_sl > mark_p * 1.0015:
                        if target_new_sl <= 0 or profit_floor_sl < target_new_sl:
                            target_new_sl = profit_floor_sl

            sl_step_ratio = 1.001 if (
                pos_entry > 0 and target_new_sl > 0 and (
                    (sig_dir == "BUY" and target_new_sl >= pos_entry * 0.9995)
                    or (sig_dir == "SELL" and target_new_sl <= pos_entry * 1.0005)
                )
            ) else 1.002
            if target_new_sl > 0 and (
                current_sl == 0
                or (sig_dir == "BUY" and target_new_sl >= current_sl * sl_step_ratio)
                or (sig_dir == "SELL" and target_new_sl <= current_sl * (2.0 - sl_step_ratio))
            ):
                clean_new_sl = target_new_sl
                is_be_or_profit = (pos_entry > 0) and (
                    (sig_dir == "BUY" and clean_new_sl >= pos_entry * 0.9995)
                    or (sig_dir == "SELL" and clean_new_sl <= pos_entry * 1.0005)
                )
                logger.info(f"🔄 CONTINUATION TRAIL SL: {clean_sym} [{sig_dir}] SL {current_sl} → {clean_new_sl}")
                sl_ok = await self.modify_stop_loss(session, clean_sym, sig_dir, clean_new_sl, pos_qty, is_trailed=is_be_or_profit)
                if sl_ok:
                    sl_updated = True
                    self._tp_sl_heal_lock[clean_sym + "_continuation_trail"] = time.time()

            # USER DIRECTIVE (Updated):
            # When a new continuation signal arrives, ALWAYS update/trail both SL AND TP:
            # - For BUY: new TP >= current_tp * 1.002 (extends target upwards into trend)
            # - For SELL: new TP <= current_tp * 0.998 (extends target downwards into trend)
            # - If TP is missing (current_tp == 0), restore it immediately.
            _st_trail = self._load_account_symbol_state(clean_sym) or {}
            is_full_trail_pos = bool(_st_trail.get("full_trail_mode") or float(_st_trail.get("target_r") or 0.0) >= 1.35)
            is_better_tp = False
            if current_tp == 0:
                is_better_tp = True
            elif is_full_trail_pos or preserve_tp:
                is_better_tp = False
            elif sig_dir == "BUY" and clean_new_tp >= current_tp * 1.002:
                is_better_tp = True
            elif sig_dir == "SELL" and clean_new_tp <= current_tp * 0.998:
                is_better_tp = True

            if is_better_tp:
                async with self._get_symbol_lock("_tp_place_locks", clean_sym):
                    logger.info(f"🔄 CONTINUATION TRAIL TP: {clean_sym} [{sig_dir}] TP {current_tp} → {clean_new_tp}")
                    # Cancel existing TP orders
                    for o in tp_orders:
                        del_p = self._build_delete_params(o)
                        if del_p:
                            await self.shark_delete(session, "/v1/order/delete-order", del_p)

                    # Place new single 100% TP order at clean_new_tp
                    tp_payload = {
                        "placeType": "POSITION",
                        "positionId": pos_id,
                        "reduceOnly": True,
                        "type": "LIMIT",
                        "side": exit_side,
                        "symbol": clean_sym,
                        "quantity": pos_qty,
                        "price": clean_new_tp
                    }
                    st_tp, res_tp = await self.shark_post(
                        session, "/v1/order/place-order", tp_payload, _retry_on_exc=False
                    )
                    self._orders_cache = (0.0, None)
                    if st_tp in (200, 201):
                        tp_updated = True
                        logger.info(f"Placed trailed 100% TP for {clean_sym} at {clean_new_tp} qty={pos_qty}")
                    elif isinstance(st_tp, int) and (st_tp in (408, 429) or st_tp >= 500):
                        try:
                            rechk_tps = _extract_tp_orders(
                                await self.get_open_orders(session, symbol=clean_sym) or [],
                                exit_side=exit_side, include_link=True,
                            )
                            if rechk_tps:
                                tp_updated = True
                                logger.info(f"Trailed TP for {clean_sym} confirmed live on exchange after status {st_tp}.")
                        except Exception:
                            pass
                    if not tp_updated and st_tp not in (200, 201) and current_tp > 0:
                        logger.warning(f"Failed placing trailed TP {clean_new_tp} for {clean_sym}: {res_tp} — restoring previous TP {current_tp}")
                        tp_payload["price"] = round_price(clean_sym, current_tp)
                        await self.shark_post(session, "/v1/order/place-order", tp_payload, _retry_on_exc=False)

            # Persist deferred new-signal entry SL milestone monotonically for same-direction open trade
            cont_target_saved = False
            if deferred_cont_sl > 0:
                from state import update_latest_shark_state
                st_prev = self._load_account_symbol_state(clean_sym)
                prev_sig = str((st_prev or {}).get("direction") or (st_prev or {}).get("signal") or "").upper()
                prev_dir_ok = (not prev_sig) or ((prev_sig in ("BUY", "LONG")) == (sig_dir == "BUY"))
                prev_pending = (not st_prev) or (str(st_prev.get("outcome") or "PENDING").upper() == "PENDING")
                prev_milestone = float((st_prev or {}).get("continuation_entry_sl") or 0.0) if (prev_dir_ok and prev_pending) else 0.0
                if (
                    prev_milestone <= 0
                    or (sig_dir == "BUY" and deferred_cont_sl > prev_milestone * 1.001)
                    or (sig_dir == "SELL" and deferred_cont_sl < prev_milestone * 0.999)
                ):
                    if self._can_mutate_global_state():
                        update_latest_shark_state(clean_sym, {
                            "continuation_trailed": True,
                            "continuation_entry_sl": deferred_cont_sl,
                        })
                    self._tp_sl_heal_lock[clean_sym + "_deferred_cont_entry_sl"] = deferred_cont_sl
                    cont_target_saved = True

            if sl_updated or tp_updated:
                self._tp_sl_heal_lock[clean_sym + "_continuation_trail"] = time.time()
                if tp_updated:
                    self._tp_sl_heal_lock[clean_sym + "_tp1_realigned"] = True
                if self.account_id is not None:
                    self._persist_account_trade_state(
                        clean_sym,
                        sig_dir,
                        "open",
                        cur_sl=clean_new_sl if sl_updated else 0.0,
                        tp1=clean_new_tp if tp_updated else 0.0,
                        quantity=pos_qty,
                        continuation_trailed=True,
                        continuation_entry_sl=deferred_cont_sl if cont_target_saved else 0.0,
                    )
                    self._audit(
                        "trail",
                        "trailed",
                        f"SL->{clean_new_sl if sl_updated else current_sl}, TP->{clean_new_tp if tp_updated else current_tp}",
                        symbol=clean_sym,
                        signal=sig_dir,
                    )
                if self._can_mutate_global_state():
                    from state import update_latest_shark_state
                    st_updates = {"continuation_trailed": True}
                    if sl_updated:
                        st_updates["cur_sl"] = clean_new_sl
                    if tp_updated:
                        st_updates["tp1"] = clean_new_tp
                        st_updates["tp2"] = clean_new_tp
                        st_updates["tp3"] = clean_new_tp
                    update_latest_shark_state(clean_sym, st_updates)

                from telegram_bot import send_text_alert
                sl_info = f"🛡️ <b>SL Trailed:</b> ${current_sl} → <b>${clean_new_sl}</b> (Risk Locked)\n" if sl_updated else f"🛡️ <b>SL:</b> ${current_sl}\n"
                if cont_target_saved and not sl_updated:
                    sl_info = f"🛡️ <b>SL:</b> ${current_sl} <i>(Armed Entry-SL ${deferred_cont_sl} @ 0.50% cushion)</i>\n"
                tp_info = f"🎯 <b>100% TP Trailed:</b> ${current_tp} → <b>${clean_new_tp}</b> (Full Exit Extended)\n" if tp_updated else f"🎯 <b>100% TP:</b> ${current_tp}\n"
                msg = (
                    f"🔄 <b>TREND CONTINUATION: SAME COIN TRAIL UPDATE</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"<b>Asset:</b> {clean_sym} [{sig_dir}]\n"
                    f"<b>Entry Price:</b> ${format_price(pos_entry, clean_sym)}\n"
                    f"{sl_info}"
                    f"{tp_info}"
                    f"<b>Quantity:</b> {pos_qty} (100% Position Exit @ Trailed TP)\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"<i>New continuation signal detected. SL locked in tighter & 100% TP extended to capture full trend profit!</i>"
                )
                await self.send_alert(msg)
                return True
            else:
                if cont_target_saved:
                    self._tp_sl_heal_lock[clean_sym + "_continuation_trail"] = time.time()
                    if self.account_id is not None:
                        self._persist_account_trade_state(
                            clean_sym,
                            sig_dir,
                            "open",
                            quantity=pos_qty,
                            continuation_trailed=True,
                            continuation_entry_sl=deferred_cont_sl,
                        )
                    logger.info(f"Continuation signal for {clean_sym}: armed deferred Entry-SL {deferred_cont_sl} (waiting for 0.50% cushion).")
                    return True
                logger.info(f"Continuation signal for {clean_sym} evaluated: current SL ({current_sl}) and TP ({current_tp}) are already optimal.")
                return True
        except Exception as e:
            logger.error(f"Error in trail_position_on_new_signal for {clean_sym}: {e}")
            return False

    async def get_wallet_balance_summary(self, session: aiohttp.ClientSession) -> str:
        """Queries Shark Exchange Futures Wallet Details and returns formatted Telegram string."""
        if not self.is_configured() or not session:
            return ""
        try:
            status, resp = await self.shark_get(session, "/v1/wallet/futures-wallet/details")
            if status == 200 and isinstance(resp, dict):
                data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
                is_inr = str(data.get("marginAsset", "")).upper() == "INR" or "inrBalance" in data
                raw_total = self._extract_numeric_field(data, ("walletBalance", "inrBalance", "totalBalance"), default=0.0)
                raw_avail = self._extract_numeric_field(data, ("marginBalance", "withdrawableBalance", "availableBalance"), default=raw_total)
                raw_locked = self._extract_numeric_field(data, ("lockedBalance", "lockedBalanceIsolated"), default=max(0.0, raw_total - raw_avail))
                if is_inr:
                    inr_total = raw_total
                    inr_avail = raw_avail
                    inr_locked = raw_locked
                    usdt_total = inr_total / self.usd_inr_rate
                    usdt_avail = inr_avail / self.usd_inr_rate
                    usdt_locked = inr_locked / self.usd_inr_rate
                else:
                    usdt_total = raw_total
                    usdt_avail = raw_avail
                    usdt_locked = raw_locked
                    inr_total = usdt_total * self.usd_inr_rate
                    inr_avail = usdt_avail * self.usd_inr_rate
                    inr_locked = usdt_locked * self.usd_inr_rate
                return (
                    f"💼 <b>Shark Exchange Futures Wallet:</b>\n"
                    f"  • Total Balance:    <b>₹{inr_total:,.2f} INR</b>  (${usdt_total:.2f} USDT)\n"
                    f"  • Available Margin: <b>₹{inr_avail:,.2f} INR</b>  (${usdt_avail:.2f} USDT)\n"
                    f"  • Margin In-Use:     <b>₹{inr_locked:,.2f} INR</b>  (${usdt_locked:.2f} USDT)"
                )
        except Exception as e:
            logger.error(f"Error fetching Shark wallet balance summary: {e}")
        return ""

    async def cancel_over_limit_pending_orders(self, session: aiohttp.ClientSession) -> None:
        """Disabled: Portfolio cap removed per user directive."""
        return

    async def execute_signal_trade(
        self,
        session: aiohttp.ClientSession,
        symbol: str,
        signal: str,
        entry: float,
        sl: float,
        tp1: float,
        tp2: float,
        tp3: float = None,
        aligned_count: int = 4,
        adx: float = None,
        allow_during_maintenance: bool = False,
        force_market: bool = False,
        is_choppy: bool = None,
        preserve_tp: bool = False,
        target_r: float = None,
        full_trail_mode: bool = None,
        trail_trigger_r: float = None,
        trail_lock_r: float = None,
        trail_gap_r: float = None,
        auto_be_r: float = None,
        tf_label: str = "",
        unique_key: str = "",
        is_runaway_chase: bool = False,
        _bbo_pre_anchored: bool = False,
    ) -> dict:
        if not hasattr(self, "_exec_lock") or self._exec_lock is None:
            self._exec_lock = asyncio.Lock()
        async with self._exec_lock:
            res = await self._execute_signal_trade_internal(
                session, symbol, signal, entry, sl, tp1, tp2, tp3,
                aligned_count=aligned_count, adx=adx,
                allow_during_maintenance=allow_during_maintenance,
                force_market=force_market,
                is_choppy=is_choppy,
                preserve_tp=preserve_tp,
                target_r=target_r,
                full_trail_mode=full_trail_mode,
                trail_trigger_r=trail_trigger_r,
                trail_lock_r=trail_lock_r,
                trail_gap_r=trail_gap_r,
                auto_be_r=auto_be_r,
                tf_label=tf_label,
                unique_key=unique_key,
                is_runaway_chase=is_runaway_chase,
                _bbo_pre_anchored=_bbo_pre_anchored,
            )
            return res

    async def _execute_signal_trade_internal(
        self,
        session: aiohttp.ClientSession,
        symbol: str,
        signal: str,
        entry: float,
        sl: float,
        tp1: float,
        tp2: float,
        tp3: float = None,
        aligned_count: int = 4,
        adx: float = None,
        allow_during_maintenance: bool = False,
        force_market: bool = False,
        is_choppy: bool = None,
        preserve_tp: bool = False,
        target_r: float = None,
        full_trail_mode: bool = None,
        trail_trigger_r: float = None,
        trail_lock_r: float = None,
        trail_gap_r: float = None,
        auto_be_r: float = None,
        tf_label: str = "",
        unique_key: str = "",
        is_runaway_chase: bool = False,
        _bbo_pre_anchored: bool = False,
    ) -> dict:
        """
        Executes a new trade on Shark Exchange from a bot signal.
        - Enforces configured dynamic leverage (default 10x) & 4.0% free-margin sizing (Min ₹500).
        - Enforces Single Order Margin Shield (rejects duplicate margin blocks).
        - Submits Entry Limit Order with Stop-Loss attached.
        """
        clean_sym = to_shark_symbol(symbol)
        if "PAXG" in clean_sym.upper():
            logger.info(f"EXCLUSION: {clean_sym} blocked per user directive. Only XAUUSDT is allowed for Gold.")
            return {"status": "skipped", "reason": "PAXG trading is permanently blocked. Only XAUUSDT is allowed for Gold."}
        await refresh_shark_supported_contracts(session)
        await self._ensure_auth_stream(session)
        if is_unsupported_shark_contract(clean_sym):
            return {"status": "skipped", "reason": f"{clean_sym} is not listed on Shark Exchange (Error 2303 — signal only).", "unsupported_contract": True}

        # Scale prices if needed for 1000x / 1Mx multiplier contracts (e.g. 1000PEPE, 1000SHIB, 1000BONK, 1MBABYDOGE)
        multiplier = get_symbol_price_multiplier(clean_sym, entry)
        if multiplier != 1.0:
            logger.info(f"⚡ MULTIPLIER APPLIED: Scaling {clean_sym} prices by {multiplier}x (Entry: {entry} -> {entry * multiplier})")
            entry = entry * multiplier
            sl = sl * multiplier
            tp1 = tp1 * multiplier
            if tp2: tp2 = tp2 * multiplier
            if tp3: tp3 = tp3 * multiplier

        if is_runaway_chase and (not force_market) and (not _bbo_pre_anchored):
            bid_bbo, ask_bbo = await self.get_shark_bbo(session, clean_sym)
            anchored_entry, bbo_skip = self._compute_chase_entry_from_bbo(
                clean_sym, signal, entry, sl, bid_bbo, ask_bbo
            )
            if bbo_skip:
                logger.info(f"⏭️ CHASE BBO SKIP: {clean_sym} [{signal}] — {bbo_skip}")
                return {"status": "skipped", "reason": bbo_skip}
            if anchored_entry > 0:
                if abs(anchored_entry - entry) / max(entry, 1e-12) > 1e-6:
                    logger.info(
                        f"🎯 CHASE BBO ANCHORED: {clean_sym} [{signal}] "
                        f"signal={entry} -> shark={anchored_entry} (bid={bid_bbo}, ask={ask_bbo})"
                    )
                entry = anchored_entry

        # 1. BTC / ETH / Commodities Weekend Rule (Weekdays Mon-Fri Allowed; Sat-Sun Execution Blocked)
        from config import is_weekend_trading_blocked
        if is_weekend_trading_blocked(clean_sym):
            logger.info(f"WEEKEND EXCLUSION: {clean_sym} [{signal}] skipped on Saturday/Sunday per user directive. Analysis alert only.")
            return {"status": "skipped", "reason": f"{clean_sym} trading is paused on weekends (Sat/Sun). Weekdays only."}
        elif clean_sym.upper().replace("USDT", "").replace("USD", "") in ("BTC", "ETH") or any(m in clean_sym.upper() for m in ("XAU", "GOLD", "XAUT", "XAG", "CL", "NATGAS")):
            logger.info(f"⚡ WEEKDAY EXECUTION: {clean_sym} [{signal}] active for Shark execution on Weekdays (Mon-Fri).")

        # 2. US Stock Tokens: AUTO-TRADING STOPPED per User Directive
        # Signals continue to be broadcast to Telegram, but automatic execution is disabled.
        # NOTE: Use exact base-asset match (not substring startswith/endswith) to prevent collision with real crypto:
        #       e.g. METAM is a real crypto NOT Meta stock, ARB is NOT AMRB, BNB is NOT blank etc.
        is_us_stock = is_us_stock_token(symbol)
        if is_us_stock:
            logger.info(f"AUTO-TRADE EXCLUSION: {symbol} is a US Stock token. Skipping auto-trade per user directive. Telegram alert only.")
            return {"status": "skipped", "reason": f"{symbol} is a US stock (auto-trade disabled per directive, alerts only)"}

        # 3. GLOBAL KILL SWITCH, SUBSCRIPTION ENTITLEMENT, DAILY LOSS & MAINTENANCE GUARD
        try:
            if get_saas_db().is_global_trading_paused():
                reason_gs = "Global Admin Kill Switch active — new entries paused."
                self._audit("entry", "skipped", reason_gs, symbol=clean_sym, signal=signal)
                return {"status": "skipped", "reason": reason_gs}
        except Exception:
            pass

        if self.user_id is not None:
            try:
                db = get_saas_db()
                ent = db.get_entitlements(self.user_id)
                if not ent.get("has_autotrade"):
                    reason_sub = f"Auto-Trade subscription inactive ({ent.get('status', 'expired')})."
                    self._audit("entry", "skipped", reason_sub, symbol=clean_sym, signal=signal)
                    return {"status": "skipped", "reason": reason_sub}
                if self.max_daily_loss_inr > 0:
                    today_loss = db.get_today_realized_loss_inr(self.user_id)
                    if today_loss >= self.max_daily_loss_inr:
                        reason_dl = f"Daily loss limit reached (₹{today_loss:,.0f} >= ₹{self.max_daily_loss_inr:,.0f})."
                        self._audit("entry", "skipped", reason_dl, symbol=clean_sym, signal=signal)
                        return {"status": "skipped", "reason": reason_dl}
            except Exception as e_ent:
                logger.debug(f"Entitlement check skipped for {self.name}: {e_ent}")

        if not allow_during_maintenance:
            from config import is_night_maintenance_window, is_pre_night_purge_window
            if is_night_maintenance_window():
                logger.info(f"🌙 NIGHT MAINTENANCE ACTIVE: Blocked execution for {clean_sym} [{signal}] (12:30 AM - 05:30 AM IST).")
                return {"status": "skipped", "reason": "Night Maintenance Mode active (12:30 AM - 05:30 AM IST) — Auto-execution paused."}
            if (not force_market) and is_pre_night_purge_window():
                logger.info(f"🌙 PRE-NIGHT PURGE BUFFER (12:15-12:30 AM IST): Skipped new LIMIT order for {clean_sym} [{signal}] before 12:30 AM purge.")
                return {"status": "skipped", "reason": "Pre-Night Purge Buffer active (12:15 AM - 12:30 AM IST) — Avoiding LIMIT entry right before 12:30 AM purge."}

        from state import is_trading_paused
        is_paused, rem_secs, pause_reason = is_trading_paused()
        if is_paused:
            logger.warning(f"⏸️ CIRCUIT BREAKER ACTIVE: Blocked execution for {clean_sym}. {pause_reason} ({rem_secs/60:.1f}m remaining).")
            return {"status": "skipped", "reason": f"Circuit Breaker Active ({rem_secs/60:.1f}m remaining): {pause_reason}"}

        if not self.is_configured():
            logger.info(f"AUTO-TRADING NOT CONFIGURED: Keys or toggle not set. Skipping execution for {clean_sym}.")
            return {"status": "skipped", "reason": "Exchange executor not configured or disabled"}

        # 2. Single Order Margin Shield Guard & Trend Continuation Trailing (fail CLOSED on API errors)
        try:
            active_pos = await self.get_open_position(session, clean_sym)
            if not self._last_positions_fetch_ok:
                logger.warning(f"Position fetch failed before {clean_sym} execution — shielding against duplicate entry.")
                return {"status": "skipped", "reason": f"Position check failed for {clean_sym} (shielding duplicate order)"}
            if active_pos:
                pos_qty = abs(float(active_pos.get("quantity") or active_pos.get("positionAmount") or active_pos.get("holdQty") or active_pos.get("amount") or active_pos.get("size") or 0))
                if pos_qty > 0:
                    pos_dir_raw = str(active_pos.get("positionType") or active_pos.get("positionSide") or active_pos.get("side") or "").upper()
                    pos_dir = "BUY" if pos_dir_raw in ("LONG", "BUY") else "SELL"
                    sig_dir = "BUY" if str(signal).upper() in ("BUY", "LONG") else "SELL"

                    if pos_dir == sig_dir:
                        # USER DIRECTIVE: Same coin continuation trade -> Trail SL and Trail TP forward!
                        logger.info(f"🔄 SAME COIN CONTINUATION: {clean_sym} [{sig_dir}]. Trailing open position SL and TP forward!")
                        await self.trail_position_on_new_signal(
                            session, clean_sym, sig_dir, active_pos, entry, sl, tp1, preserve_tp=preserve_tp
                        )
                        return {"status": "trailed", "reason": f"Trailed active {clean_sym} position on trend continuation signal"}
                    else:
                        logger.info(f"Opposite signal {sig_dir} for active {pos_dir} position on {clean_sym}. Shielding active trade.")
                        return {"status": "skipped", "reason": f"Opposite signal on active {clean_sym} position"}

            if await self.has_active_trade_on_exchange(session, clean_sym, signal=signal):
                if not self._last_positions_fetch_ok or not self._last_orders_fetch_ok:
                    return {"status": "skipped", "reason": f"Shark Exchange API verification failed for {clean_sym} (fail-closed shield to prevent duplicate order)"}
                return {"status": "skipped", "reason": f"Active trade or orders already exist on Shark for {clean_sym}"}

            if self.user_id is not None and self.max_concurrent_trades > 0:
                from market_cache import is_commodity_symbol
                user_cap = min(int(self.max_concurrent_trades), 2) if is_commodity_symbol(clean_sym) else int(self.max_concurrent_trades)
                slot_chk = await self.get_directional_risk_slots(
                    session, signal=signal, max_at_risk=user_cap, symbol=clean_sym
                )
                if not slot_chk.get("allowed", True):
                    self._audit("entry", "skipped", slot_chk["reason"], symbol=clean_sym, signal=signal)
                    return {"status": "skipped", "reason": slot_chk["reason"]}
        except Exception as e:
            logger.error(f"Error checking exchange state for {clean_sym}: {e}")
            return {"status": "skipped", "reason": f"Exchange state verification error for {clean_sym}: {e}"}

        # 3. Position Sizing (Exact 4.0% Dynamic sizing on AVAILABLE Free Margin on Broker)
        avail_margin_inr = await self.get_available_margin_inr(session)
        if avail_margin_inr is None:
            logger.warning(f"WALLET MARGIN CHECK FAILED for {clean_sym} — aborting execution safely (fail-closed).")
            return {"status": "skipped", "reason": f"Wallet margin API check failed for {clean_sym} (fail-closed safety guard)"}
        if avail_margin_inr < float(AUTO_TRADE_MIN_MARGIN_INR):
            logger.warning(f"INSUFFICIENT AVAILABLE MARGIN ON BROKER: Only ₹{avail_margin_inr:,.2f} INR free (Min ₹{AUTO_TRADE_MIN_MARGIN_INR:,.0f} required). Skipping {clean_sym}.")
            bal_summary = await self.get_wallet_balance_summary(session)
            bal_block = f"\n\n{bal_summary}" if bal_summary else ""
            msg = (
                f"⚠️ <b>SHARK AUTO-ORDER MARGIN ALERT</b>\n\n"
                f"Signal for <b>{clean_sym}</b> [{signal}] could not be executed.\n"
                f"<b>Reason:</b> Insufficient Free Margin in Shark Futures Wallet (Current: ₹{avail_margin_inr:,.2f} INR).\n"
                f"<b>Minimum Required:</b> ₹{AUTO_TRADE_MIN_MARGIN_INR:,.0f} INR (4.0% dynamic sizing floor).\n"
                f"<i>Please deposit/transfer funds into your Shark Exchange Futures Wallet.</i>{bal_block}"
            )
            await self.send_alert(msg)
            return {"status": "skipped", "reason": f"Insufficient available margin on broker (₹{avail_margin_inr:,.2f} INR)"}
        total_qty, tp1_qty, tp2_qty, tp3_qty, margin_usdt, notional_usdt = self.calculate_position_size(
            clean_sym, entry, sl_price=sl, available_margin_inr=avail_margin_inr, adx=adx, is_choppy=is_choppy
        )
        if total_qty <= 0:
            logger.error(f"Position size calculation resulted in 0 quantity for {clean_sym}.")
            return {"status": "error", "reason": "Invalid position size calculation"}
        if entry > 0 and self.leverage > 0:
            notional_usdt = total_qty * entry
            margin_usdt = notional_usdt / self.leverage
        est_margin_inr = round(margin_usdt * self.usd_inr_rate, 2)
        max_slot_inr = max(float(AUTO_TRADE_MIN_MARGIN_INR), float(avail_margin_inr) * float(AUTO_TRADE_MAX_MARGIN_PCT))
        if est_margin_inr > float(avail_margin_inr) * 0.95:
            logger.warning(
                f"INSUFFICIENT FREE MARGIN FOR MIN LOT: {clean_sym} needs ₹{est_margin_inr:,.2f} INR "
                f"(Free: ₹{avail_margin_inr:,.2f} INR). Skipping safely."
            )
            return {"status": "skipped", "reason": f"Min-lot margin ₹{est_margin_inr:,.0f} exceeds free margin ₹{avail_margin_inr:,.0f} INR"}
        if est_margin_inr > max_slot_inr:
            logger.warning(
                f"MARGIN CONCENTRATION SHIELD: {clean_sym} min-lot requires ₹{est_margin_inr:,.2f} INR "
                f"(> {AUTO_TRADE_MAX_MARGIN_PCT*100:.0f}% cap ₹{max_slot_inr:,.2f} INR). Skipping cleanly."
            )
            return {"status": "skipped", "reason": f"Min-lot margin ₹{est_margin_inr:,.0f} exceeds {AUTO_TRADE_MAX_MARGIN_PCT*100:.0f}% concentration cap ₹{max_slot_inr:,.0f} INR"}

        clean_entry = round_price(clean_sym, entry)
        clean_sl = round_price(clean_sym, sl)
        clean_tp1 = round_price(clean_sym, tp1)
        clean_tp2 = round_price(clean_sym, tp2)
        clean_tp3 = round_price(clean_sym, tp3) if tp3 is not None else clean_tp2

        side = "BUY" if signal.upper() in ("BUY", "LONG") else "SELL"

        # Strict Direction SL Guarantee & Liquidation Shield (SL MUST ALWAYS be above Liq for BUY / below Liq for SELL)
        clean_sl = enforce_sl_above_liquidation(clean_sym, clean_entry, clean_sl, side, self.leverage)
        if side == "BUY" and clean_sl >= clean_entry:
            clean_sl = round_price(clean_sym, clean_entry * 0.995)
        elif side == "SELL" and clean_sl <= clean_entry:
            clean_sl = round_price(clean_sym, clean_entry * 1.005)

        # 4. Set Leverage on Shark Exchange to 10x
        await self.update_leverage(session, clean_sym, self.leverage)
        if is_unsupported_shark_contract(clean_sym):
            return {"status": "skipped", "reason": f"{clean_sym} is not listed on Shark Exchange (Error 2303 — signal only).", "unsupported_contract": True}

        # 5. Place Entry Limit Order with Stop-Loss attached (2-TP 70/30 orders placed upon fill)
        # NOTE: Shark Exchange forbids clientOrderId in place-order payloads ('property clientOrderId should not exist')
        # Shark generates its own clientOrderId upon placement and returns it in response.
        order_payload = {
            "placeType": "ORDER_FORM",
            "symbol": clean_sym,
            "side": side,
            "type": "MARKET" if force_market else "LIMIT",
            "quantity": total_qty,
            "reduceOnly": False,
            "stopLossPrice": clean_sl
        }
        if not force_market:
            order_payload["price"] = clean_entry

        from indicators import FULL_TRAIL_DEFAULT_TARGET_R
        r_est_persist = float(target_r or 0.0)
        if r_est_persist <= 0 and clean_entry > 0 and clean_sl > 0 and clean_entry != clean_sl and clean_tp1 > 0:
            r_est_persist = round(abs(clean_tp1 - clean_entry) / abs(clean_entry - clean_sl), 2)
        if r_est_persist <= 0:
            r_est_persist = FULL_TRAIL_DEFAULT_TARGET_R
        ft_mode_persist = bool(full_trail_mode) if full_trail_mode is not None else (r_est_persist >= 1.35)
        self._expected_trade_meta[clean_sym] = {
            "entry": clean_entry,
            "entry_price": clean_entry,
            "initial_sl": clean_sl,
            "cur_sl": clean_sl,
            "tp1": clean_tp1,
            "tp2": clean_tp2 or clean_tp1,
            "tp3": clean_tp3 or clean_tp1,
            "direction": side,
            "signal": side,
            "target_r": r_est_persist,
            "full_trail_mode": ft_mode_persist,
            "trail_trigger_r": float(trail_trigger_r or 1.25),
            "trail_lock_r": float(trail_lock_r or 1.02),
            "trail_gap_r": float(trail_gap_r or 0.0),
            "auto_be_r": float(auto_be_r) if auto_be_r is not None else None,
            "tf_label": str(tf_label or ""),
            "unique_key": str(unique_key or ""),
            "placed_ts": time.time(),
        }
        if force_market:
            self._tp_sl_heal_lock[clean_sym + "_market_placing"] = time.time()

        actual_margin_inr = round(margin_usdt * self.usd_inr_rate, 0)
        logger.info(
            f"SUBMITTING SHARK ORDER: {clean_sym} [{side}] Qty={total_qty} Price={clean_entry} "
            f"SL={clean_sl} Lev={self.leverage}x Margin=₹{actual_margin_inr:.0f}"
        )

        # Never blindly retry POST place-order after an unknown socket timeout (risk of double execution)
        status, data, is_order_accepted, resp_obj = await self._post_order_with_precision_heal(
            session,
            clean_sym,
            order_payload,
            raw_entry=entry,
            raw_sl=sl,
            raw_qty=total_qty,
            retry_on_exc=False,
        )
        if not is_order_accepted:
            self._expected_trade_meta.pop(clean_sym, None)
            self._tp_sl_heal_lock.pop(clean_sym + "_market_placing", None)
        if not is_order_accepted and is_unsupported_shark_contract(clean_sym):
            return {"status": "skipped", "reason": f"{clean_sym} is not listed on Shark Exchange (Error 2303 — signal only).", "unsupported_contract": True}
        total_qty = order_payload["quantity"]
        tp1_qty = total_qty
        clean_sl = float(order_payload.get("stopLossPrice") or clean_sl)
        if not force_market and order_payload.get("price") is not None:
            clean_entry = order_payload["price"]
        clean_tp1 = round_price(clean_sym, tp1)
        clean_tp2 = round_price(clean_sym, tp2)
        clean_tp3 = round_price(clean_sym, tp3) if tp3 is not None else clean_tp2
        if is_order_accepted and clean_sym in self._expected_trade_meta:
            self._expected_trade_meta[clean_sym].update({
                "entry": clean_entry,
                "entry_price": clean_entry,
                "initial_sl": clean_sl,
                "cur_sl": clean_sl,
                "tp1": clean_tp1,
                "tp2": clean_tp2 or clean_tp1,
                "tp3": clean_tp3 or clean_tp1,
                "placed_ts": time.time(),
            })

        if is_order_accepted:
            order_id = (
                resp_obj.get("orderId")
                or resp_obj.get("id")
                or (data.get("orderId") if isinstance(data, dict) else None)
                or (data.get("id") if isinstance(data, dict) else None)
                or "CONFIRMED"
            )
            actual_cid = (
                resp_obj.get("clientOrderId")
                or (data.get("clientOrderId") if isinstance(data, dict) else None)
                or ""
            )
            # Detect Shark matching-engine asynchronous REJECTED orders (~60-140ms after HTTP 200/201 acceptance)
            recovered_from_async_reject = False
            ord_chk: dict = {}
            _reject_status = str(resp_obj.get("status") or "").upper()
            _reject_filled = float(resp_obj.get("executedQty") or resp_obj.get("filledQty") or 0.0)
            if (
                _reject_status not in ("REJECTED", "EXPIRED", "CANCELED", "CANCELLED")
                and (not force_market)
                and actual_cid
                and (isinstance(session, aiohttp.ClientSession) or hasattr(self.shark_get, "assert_awaited"))
            ):
                try:
                    if isinstance(session, aiohttp.ClientSession):
                        fail_ev = self._register_pending_order_event(str(actual_cid))
                        if fail_ev is not None:
                            try:
                                await asyncio.wait_for(fail_ev.wait(), timeout=0.35)
                            except asyncio.TimeoutError:
                                pass
                        else:
                            await asyncio.sleep(0.35)
                    else:
                        await asyncio.sleep(0.05)
                    chk_st, chk_raw = await self.shark_get(session, "/v1/order", {"clientOrderId": str(actual_cid)})
                    if chk_st == 200 and isinstance(chk_raw, dict):
                        ord_chk = chk_raw.get("data") if isinstance(chk_raw.get("data"), dict) else chk_raw
                        _reject_status = str(ord_chk.get("status") or "").upper()
                        _reject_filled = float(ord_chk.get("executedQty") or ord_chk.get("filledQty") or 0.0)
                except Exception as e_chk:
                    logger.debug(f"Post-place order verify skipped for {clean_sym}: {e_chk}")

            _reject_remark = self._consume_order_failed_remark(str(actual_cid))
            if not _reject_remark and isinstance(ord_chk, dict):
                _reject_remark = str(
                    ord_chk.get("remark")
                    or ord_chk.get("reason")
                    or ord_chk.get("rejectReason")
                    or ""
                ).strip()

            if _reject_status in ("REJECTED", "EXPIRED", "CANCELED", "CANCELLED") and _reject_filled <= 0.0:
                logger.warning(
                    f"⚠️ SHARK ASYNC ORDER {_reject_status}: {clean_sym} [{side}] "
                    f"OrderID={order_id} ClientID={actual_cid} Remark={_reject_remark or 'none'} "
                    f"Payload={ord_chk or resp_obj}"
                )
                rec_reason = ""
                if not force_market:
                    bid_rec, ask_rec = await self.get_shark_bbo(session, clean_sym)
                    can_recover, rec_ref_price, rec_reason = self._evaluate_async_reject_recovery(
                        side=side,
                        order_price=float(clean_entry),
                        sl_price=float(clean_sl),
                        tp1_price=float(clean_tp1),
                        best_bid=bid_rec,
                        best_ask=ask_rec,
                        remark=_reject_remark,
                        is_runaway_chase=bool(is_runaway_chase),
                    )
                    if can_recover and rec_ref_price:
                        rec_sl = enforce_sl_above_liquidation(
                            clean_sym, round_price(clean_sym, rec_ref_price), clean_sl, side, self.leverage
                        )
                        mkt_payload = {
                            "placeType": "ORDER_FORM",
                            "symbol": clean_sym,
                            "side": side,
                            "type": "MARKET",
                            "quantity": total_qty,
                            "reduceOnly": False,
                            "stopLossPrice": rec_sl,
                        }
                        self._tp_sl_heal_lock[clean_sym + "_market_placing"] = time.time()
                        m_st, m_data, m_ok, m_resp = await self._post_order_with_precision_heal(
                            session,
                            clean_sym,
                            mkt_payload,
                            raw_entry=rec_ref_price,
                            raw_sl=rec_sl,
                            raw_qty=total_qty,
                            retry_on_exc=False,
                        )
                        if m_ok:
                            m_oid = (
                                m_resp.get("orderId")
                                or m_resp.get("id")
                                or (m_data.get("orderId") if isinstance(m_data, dict) else None)
                                or (m_data.get("id") if isinstance(m_data, dict) else None)
                                or "CONFIRMED"
                            )
                            m_cid = str(
                                m_resp.get("clientOrderId")
                                or (m_data.get("clientOrderId") if isinstance(m_data, dict) else None)
                                or ""
                            )
                            m_status = str(m_resp.get("status") or "").upper()
                            m_filled = float(m_resp.get("executedQty") or m_resp.get("filledQty") or 0.0)
                            if (
                                m_status not in ("REJECTED", "EXPIRED", "CANCELED", "CANCELLED")
                                and m_cid
                                and isinstance(session, aiohttp.ClientSession)
                            ):
                                try:
                                    m_ev = self._register_pending_order_event(m_cid)
                                    if m_ev is not None:
                                        try:
                                            await asyncio.wait_for(m_ev.wait(), timeout=0.30)
                                        except asyncio.TimeoutError:
                                            pass
                                    else:
                                        await asyncio.sleep(0.25)
                                    m_chk_st, m_chk_raw = await self.shark_get(session, "/v1/order", {"clientOrderId": m_cid})
                                    if m_chk_st == 200 and isinstance(m_chk_raw, dict):
                                        m_ord = m_chk_raw.get("data") if isinstance(m_chk_raw.get("data"), dict) else m_chk_raw
                                        m_status = str(m_ord.get("status") or "").upper()
                                        m_filled = float(m_ord.get("executedQty") or m_ord.get("filledQty") or 0.0)
                                        if float(m_ord.get("avgPrice") or 0.0) > 0:
                                            m_resp = m_ord
                                except Exception:
                                    pass
                            _m_rem = self._consume_order_failed_remark(m_cid)
                            if m_status not in ("REJECTED", "EXPIRED", "CANCELED", "CANCELLED") or m_filled > 0.0:
                                orig_order_id = order_id
                                recovered_from_async_reject = True
                                force_market = True
                                order_id = m_oid
                                actual_cid = m_cid or actual_cid
                                resp_obj = m_resp
                                total_qty = mkt_payload["quantity"]
                                tp1_qty = total_qty
                                clean_sl = float(mkt_payload.get("stopLossPrice") or rec_sl)
                                avg_p = float(m_resp.get("avgPrice") or m_resp.get("price") or 0.0)
                                clean_entry = round_price(clean_sym, avg_p if avg_p > 0 else rec_ref_price)
                                if clean_sym in self._expected_trade_meta:
                                    self._expected_trade_meta[clean_sym].update({
                                        "entry": clean_entry,
                                        "entry_price": clean_entry,
                                        "initial_sl": clean_sl,
                                        "cur_sl": clean_sl,
                                        "placed_ts": time.time(),
                                    })
                                logger.warning(
                                    f"✅ ASYNC REJECT RECOVERED VIA MARKET: {clean_sym} [{side}] "
                                    f"RejectedLimit={orig_order_id} -> MarketOrderID={order_id} Price={clean_entry}"
                                )
                            else:
                                self._tp_sl_heal_lock.pop(clean_sym + "_market_placing", None)
                                rec_reason = f"MARKET recovery also {m_status or 'rejected'}{f' ({_m_rem})' if _m_rem else ''}"
                        else:
                            self._tp_sl_heal_lock.pop(clean_sym + "_market_placing", None)
                            rec_reason = f"MARKET recovery HTTP {m_st}"

                if not recovered_from_async_reject:
                    self._expected_trade_meta.pop(clean_sym, None)
                    self._pending_entry_orders.pop(clean_sym, None)
                    self._session_active_symbols.pop(clean_sym, None)
                    self._tp_sl_heal_lock.pop(clean_sym + "_market_placing", None)
                    err_parts = [f"Order {order_id} asynchronously {_reject_status} by Shark Exchange matching engine."]
                    if _reject_remark:
                        err_parts.append(f"Remark: {_reject_remark}.")
                    if rec_reason:
                        err_parts.append(f"Recovery: {rec_reason}.")
                    err_rj = " ".join(err_parts)
                    self._audit("entry", "error", err_rj, symbol=clean_sym, signal=side)
                    rem_line = f"\n<b>Broker Remark:</b> {_reject_remark}" if _reject_remark else ""
                    rec_line = f"\n<b>Auto-Recovery Guard:</b> {rec_reason}" if rec_reason else ""
                    await self.send_alert(
                        f"⚠️ <b>SHARK ORDER {_reject_status} BY EXCHANGE</b>\n\n"
                        f"<b>Asset:</b> {clean_sym} [{side}]\n"
                        f"<b>Order ID:</b> <code>{order_id}</code> | <b>Price:</b> {format_price(clean_entry)}"
                        f"{rem_line}{rec_line}\n"
                        f"<i>Shark matching engine rejected the entry right after API acceptance; slot cleared cleanly.</i>"
                    )
                    return {"status": "error", "reason": err_rj, "order_id": order_id, "client_order_id": actual_cid}

            used_margin_inr = round(margin_usdt * self.usd_inr_rate, 2)
            logger.info(f"SHARK ORDER PLACED SUCCESSFULLY: {clean_sym} OrderID={order_id} ClientID={actual_cid}")
            self._was_idle = False
            self._last_order_placed_at = time.monotonic()
            self._tp_sl_heal_lock.pop(clean_sym + "_continuation_trail", None)
            self._tp_sl_heal_lock.pop(clean_sym + "_tp1_realigned", None)
            self._reset_symbol_locks(clean_sym)
            if not force_market:
                self._orders_cache = (0.0, None)
            self._session_active_symbols[clean_sym] = time.time()
            if not force_market:
                self._pending_entry_orders[clean_sym] = {
                    "clientOrderId": actual_cid,
                    "orderId": order_id,
                    "placed_at": time.time(),
                    "symbol": clean_sym,
                    "price": clean_entry,
                    "side": side,
                    "qty": total_qty
                }
            self._persist_account_trade_state(
                clean_sym,
                side,
                "open" if force_market else "resting",
                client_order_id=str(actual_cid),
                entry_price=clean_entry,
                initial_sl=clean_sl,
                cur_sl=clean_sl,
                tp1=clean_tp1,
                tp2=clean_tp2,
                quantity=total_qty,
                target_r=r_est_persist,
                full_trail_mode=ft_mode_persist,
                trail_trigger_r=float(trail_trigger_r or 1.25),
                trail_lock_r=float(trail_lock_r or 1.02),
                trail_gap_r=float(trail_gap_r or 0.0),
                entry_adx=float(adx or 0.0),
                is_choppy_entry=is_choppy,
                auto_be_r=float(auto_be_r) if auto_be_r is not None else None,
                tf_label=str(tf_label or ""),
                unique_key=str(unique_key or ""),
            )
            self._audit(
                "entry",
                "success",
                f"Placed {'market' if force_market else 'limit'} {side} @ {clean_entry}, qty={total_qty}, SL={clean_sl}, TP={clean_tp1}",
                symbol=clean_sym,
                signal=side,
            )
            logger.info(f"STRICT SLOT RESERVED: {clean_sym} added to local active slots set (Total active: {len(self._session_active_symbols)})")

            if force_market:
                try:
                    for _wait_mkt in (0.45, 0.75):
                        await asyncio.sleep(_wait_mkt)
                        self._invalidate_order_caches()
                        if await self.place_tp_limits(
                            session, clean_sym, side, clean_entry, clean_tp1, clean_tp2,
                            tp3=clean_tp3, initial_sl=clean_sl, adx=adx, target_r=r_est_persist, tf_label=tf_label,
                        ):
                            break
                except Exception as e_mkt_tp:
                    logger.debug(f"Immediate market TP placement deferred to monitor for {clean_sym}: {e_mkt_tp}")
                finally:
                    self._tp_sl_heal_lock.pop(clean_sym + "_market_placing", None)

            from indicators import MIN_LP_FRONTRUN_R
            risk_step_est = abs(clean_entry - clean_sl) if (clean_entry and clean_sl and clean_entry != clean_sl) else (clean_entry * 0.015)
            r_ratio_est = round(abs(clean_tp1 - clean_entry) / max(risk_step_est, 1e-8), 1) if (clean_tp1 and clean_entry) else 2.5
            r_label = f"{r_ratio_est:.1f}R"
            trail_note = " | 1:1+ Trail" if r_ratio_est >= MIN_LP_FRONTRUN_R else ""

            # Dispatch wallet summary + Telegram confirmation off the critical order path for zero batch delay
            async def _dispatch_exec_alert():
                try:
                    bal_summary = await self.get_wallet_balance_summary(session)
                    bal_block = f"\n\n{bal_summary}" if bal_summary else ""
                    title_txt = "MARKET ORDER EXECUTED" if force_market else "LIMIT ORDER PLACED"
                    entry_lbl = "Est. Market Entry:" if force_market else "Entry Limit:"
                    status_txt = (
                        (
                            f"Status: Market position opened (auto-recovered from async LIMIT reject). {r_label}{trail_note} Maker Limit TP armed."
                            if recovered_from_async_reject
                            else f"Status: Market position opened immediately. {r_label}{trail_note} Maker Limit TP armed."
                        )
                        if force_market
                        else f"Status: Entry limit resting on order book. {r_label}{trail_note} Maker Limit TP armed."
                    )
                    exec_card = (
                        f"🦈 <b>REAL LIVE TRADE: {title_txt} (SHARK EXCHANGE)</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"<b>Asset:</b> {clean_sym} [{side}]\n"
                        f"<b>{entry_lbl}</b> {format_price(clean_entry)}\n"
                        f"<b>Position Qty:</b> {total_qty}\n"
                        f"<b>Margin Used:</b> ₹{actual_margin_inr:,.0f} INR (~${margin_usdt:.2f} USDT)\n"
                        f"<b>Leverage:</b> {self.leverage}x Fixed\n"
                        f"<b>Notional:</b> ~${notional_usdt:.2f} USDT\n\n"
                        f"🎯 <b>Take-Profit Target ({r_label}):</b> {format_price(clean_tp1)} (100% Full Booking{trail_note})\n"
                        f"🛡️ <b>Stop-Loss Limit:</b> {format_price(clean_sl)}{bal_block}\n\n"
                        f"<i>{status_txt}</i>"
                    )
                    await self.send_alert(exec_card)
                except Exception as e_al:
                    logger.debug(f"Async exec alert dispatch error for {clean_sym}: {e_al}")

            alert_task = asyncio.create_task(_dispatch_exec_alert())
            self._bg_tasks.add(alert_task)
            alert_task.add_done_callback(self._bg_tasks.discard)

            return {
                "status": "success",
                "symbol": clean_sym,
                "order_id": order_id,
                "client_order_id": actual_cid,
                "total_qty": total_qty,
                "tp1_qty": tp1_qty,
                "tp2_qty": tp2_qty,
                "tp3_qty": tp3_qty,
                "entry": clean_entry,
                "sl": clean_sl,
                "tp1": clean_tp1,
                "tp2": clean_tp2,
                "tp3": clean_tp3,
                "filled_immediately": bool(force_market),
                "recovered_from_async_reject": bool(recovered_from_async_reject),
            }
        else:
            err_msg = str(data)
            logger.error(f"Shark order placement failed for {clean_sym} (Status {status}): {err_msg}")
            self._audit("entry", "error", f"HTTP {status}: {err_msg}", symbol=clean_sym, signal=side)
            if "leverage" in err_msg.lower():
                self._leverage_confirmed.pop(clean_sym, None)
            
            # If rejected due to insufficient margin, notify account owner + Admin CC cleanly
            if "3018" in err_msg or "Insufficient margin" in err_msg:
                req_margin_inr = round(margin_usdt * self.usd_inr_rate, 2)
                msg = (
                    f"⚠️ <b>SHARK AUTO-ORDER MARGIN ALERT</b>\n\n"
                    f"Signal for <b>{clean_sym}</b> [{side}] could not be executed.\n"
                    f"<b>Reason:</b> Insufficient Margin in Shark Futures Wallet.\n"
                    f"<b>Required:</b> ₹{actual_margin_inr:,.0f} INR.\n"
                    f"<i>Please deposit/transfer funds into your Shark Exchange Futures Wallet.</i>"
                )
                await self.send_alert(msg)

            return {"status": "error", "reason": err_msg, "http_status": status}

    async def place_tp_limits(
        self,
        session: aiohttp.ClientSession,
        symbol: str,
        direction: str,
        entry: float,
        tp1: float,
        tp2: float,
        tp3: float = None,
        initial_sl: float = None,
        adx: float = None,
        target_r: float = None,
        tf_label: str = "",
    ) -> bool:
        """
        Called when entry order is filled.
        Locates active position on Shark Exchange and attaches 1 SL + 100% TP1 LIMIT order
        via placeType: 'POSITION'.
        """
        if not self.is_configured() or not session:
            return False

        clean_sym = clean_contract_symbol(symbol)
        async with self._get_symbol_lock("_tp_place_locks", clean_sym):
            return await self._place_tp_limits_locked(
                session, symbol, direction, entry, tp1, tp2,
                tp3=tp3, initial_sl=initial_sl, adx=adx, target_r=target_r, tf_label=tf_label,
            )

    def _get_symbol_lock(self, map_attr: str, clean_sym: str) -> asyncio.Lock:
        lock_map = getattr(self, map_attr, None)
        if lock_map is None:
            lock_map = {}
            setattr(self, map_attr, lock_map)
        sym_lock = lock_map.get(clean_sym)
        if sym_lock is None:
            sym_lock = asyncio.Lock()
            lock_map[clean_sym] = sym_lock
        return sym_lock

    async def _has_live_sl_on_exchange(
        self, session: aiohttp.ClientSession, clean_sym: str, min_qty: float = 0.0
    ) -> dict | None:
        """Checks live open orders to prevent duplicate SL retries after transient HTTP timeouts."""
        try:
            ords = await self.get_open_orders(session, symbol=clean_sym)
            sls = _extract_sl_orders(ords or [])
            if sls and sum(self.extract_order_qty(o) for o in sls) >= max(0.0, float(min_qty or 0.0) * 0.90):
                return sls[0]
        except Exception as e:
            logger.debug(f"Live SL pre-check skipped for {clean_sym}: {e}")
        return None

    async def _purge_excess_protective_orders(
        self,
        session: aiohttp.ClientSession,
        sym: str,
        orders_list: list,
        pos_qty_abs: float,
        *,
        kind: str = "TP",
        direction: str = "",
        live_liq: float = 0.0,
    ) -> list:
        """Cancels duplicate/oversized SL or TP orders while keeping the best single covering order."""
        if pos_qty_abs <= 0 or len(orders_list) <= 1:
            return orders_list
        total_qty = sum(self.extract_order_qty(o) for o in orders_list)
        cap_mult = 1.10 if kind == "SL" else 1.15
        if total_qty <= (pos_qty_abs * cap_mult):
            return orders_list

        dir_u = str(direction or "").upper()

        def _keep_key(ord_obj):
            q_val = self.extract_order_qty(ord_obj)
            exact_match = 0 if abs(q_val - pos_qty_abs) <= (pos_qty_abs * 0.05) else 1
            unsafe_liq = 0
            if kind == "SL" and live_liq > 0:
                px_sl = float(ord_obj.get("stopLossPrice") or ord_obj.get("stopPrice") or ord_obj.get("price") or 0)
                if px_sl > 0 and ((dir_u == "BUY" and px_sl <= live_liq) or (dir_u == "SELL" and px_sl >= live_liq)):
                    unsafe_liq = 1
            ts_s = str(ord_obj.get("createTime") or ord_obj.get("createdAt") or ord_obj.get("time") or "9999")
            oid_s = str(ord_obj.get("orderId") or ord_obj.get("id") or ord_obj.get("clientOrderId") or "")
            return (exact_match, unsafe_liq, ts_s, oid_s)

        sorted_ords = sorted(orders_list, key=_keep_key)
        kept = list(sorted_ords)
        rem_qty = total_qty
        for dup_ord in reversed(sorted_ords[1:]):
            if rem_qty <= (pos_qty_abs * 1.05):
                break
            del_p = self._build_delete_params(dup_ord)
            if not del_p:
                continue
            try:
                st_dup, _ = await self.shark_delete(session, "/v1/order/delete-order", del_p)
                if st_dup in (200, 201):
                    q_dup = self.extract_order_qty(dup_ord)
                    rem_qty = max(0.0, rem_qty - q_dup)
                    kept.remove(dup_ord)
                    logger.warning(
                        f"🧹 {sym}: Cancelled duplicate {kind} order {del_p} (qty={q_dup}, "
                        f"remaining_{kind.lower()}_qty={rem_qty} vs pos={pos_qty_abs})"
                    )
            except Exception as dup_err:
                logger.debug(f"Duplicate {kind} cancel failed for {sym} {del_p}: {dup_err}")
        return kept

    async def _place_tp_limits_locked(
        self,
        session: aiohttp.ClientSession,
        symbol: str,
        direction: str,
        entry: float,
        tp1: float,
        tp2: float,
        tp3: float = None,
        initial_sl: float = None,
        adx: float = None,
        target_r: float = None,
        tf_label: str = "",
    ) -> bool:
        clean_sym = clean_contract_symbol(symbol)
        try:
            from indicators import (
                MIN_LP_FRONTRUN_R,
                clamp_sl_to_asset_bounds,
                get_min_sl_percent,
                get_sl_cap_percent,
                infer_tf_label_from_state,
            )
            st_entry_check = self._load_direction_matched_state(clean_sym, direction) or {}
            eff_tf_pl = str(tf_label or "").strip().upper() or infer_tf_label_from_state(st_entry_check)
            min_sl_pct_asset = get_min_sl_percent(clean_sym, tf_label=eff_tf_pl)
            max_sl_pct_asset = get_sl_cap_percent(clean_sym)

            # Fetch open orders & open position concurrently in 1 RTT
            open_ords, pos = await asyncio.gather(
                self.get_open_orders(session, symbol=clean_sym),
                self.get_open_position(session, clean_sym),
            )
            actual_sl = initial_sl
            sl_ords = _extract_sl_orders(open_ords)
            orig_exch_sl = _order_sl_price(sl_ords[0]) if sl_ords else 0.0
            if (not actual_sl or actual_sl == entry) and orig_exch_sl > 0:
                actual_sl = orig_exch_sl
            if not actual_sl or actual_sl == entry:
                if st_entry_check:
                    actual_sl = float(st_entry_check.get("cur_sl") or st_entry_check.get("initial_sl") or st_entry_check.get("sl") or 0)
            # Last resort: asset-capped fallback buffer (never breakeven, never exceeds cap)
            if not actual_sl or actual_sl == entry:
                fb_pct = min(max(0.015, min_sl_pct_asset), max_sl_pct_asset)
                if direction.upper() in ("BUY", "LONG"):
                    actual_sl = entry * (1.0 - fb_pct)
                else:
                    actual_sl = entry * (1.0 + fb_pct)
                logger.warning(f"place_tp_limits: Could not find initial_sl for {clean_sym}, using {fb_pct*100:.2f}% asset fallback: {actual_sl}")

            if pos:
                pos_id = pos.get("positionId")
                actual_qty = abs(float(pos.get("quantity") or pos.get("positionAmount") or pos.get("amount") or 0.0))
                # Use actual fill price from exchange if available (handles slippage)
                fill_price = float(pos.get("entryPrice") or pos.get("avgPrice") or entry)

                # Authoritative direction from live position
                pos_dir_raw = str(pos.get("positionType") or pos.get("positionSide") or pos.get("side") or pos.get("type") or "").upper()
                if pos_dir_raw in ("LONG", "BUY"):
                    pos_direction = "BUY"
                elif pos_dir_raw in ("SHORT", "SELL"):
                    pos_direction = "SELL"
                else:
                    pos_direction = direction

                st_sig_chk = str((st_entry_check or {}).get("direction") or (st_entry_check or {}).get("signal") or "").upper()
                st_dir_matches = (not st_sig_chk) or ((st_sig_chk in ("BUY", "LONG")) == (pos_direction == "BUY"))
                if not st_dir_matches:
                    st_entry_check = {}
                    eff_tf_pl = str(tf_label or "").strip().upper()
                    min_sl_pct_asset = get_min_sl_percent(clean_sym, tf_label=eff_tf_pl)
                is_cont_trailed = bool(st_entry_check and st_entry_check.get("continuation_trailed"))
                is_already_be = self._is_sl_at_breakeven(pos_direction, actual_sl, fill_price) or bool(
                    st_entry_check and (
                        st_entry_check.get("be_hit")
                        or st_entry_check.get("be_hit_time_shield")
                        or st_entry_check.get("night_be_locked")
                    )
                )

                if not is_cont_trailed and not is_already_be and fill_price > 0:
                    actual_sl = clamp_sl_to_asset_bounds(clean_sym, fill_price, actual_sl, pos_direction, tf_label=eff_tf_pl)
                    if orig_exch_sl > 0:
                        orig_dist = abs(fill_price - orig_exch_sl)
                        out_of_bounds = orig_dist < (fill_price * min_sl_pct_asset * 0.99) or orig_dist > (fill_price * max_sl_pct_asset * 1.01)
                        if out_of_bounds and actual_qty > 0:
                            logger.info(f"place_tp_limits: Adjusting slipped exchange SL on {clean_sym} from {orig_exch_sl} -> {actual_sl} (fill@{fill_price})")
                            await self.modify_stop_loss(session, clean_sym, pos_direction, actual_sl, actual_qty)

                # Enforce Liquidation Shield on actual_sl before placing brackets
                live_liq = float(pos.get("liquidationPrice") or pos.get("liqPrice") or pos.get("forceClosePrice") or 0)
                actual_sl = enforce_sl_above_liquidation(clean_sym, fill_price, actual_sl, pos_direction, self.leverage, live_liq, is_trailed=is_already_be)

                # Resolve target R cleanly: explicit arg -> state -> implied passed TP (never overwrite valid 1.35R+ LP/runner TP!)
                orig_entry_ref = float(entry or fill_price or 0.0)
                orig_risk_ref = abs(orig_entry_ref - actual_sl) if (orig_entry_ref and actual_sl and orig_entry_ref != actual_sl) else 0.0
                passed_tp_r = 0.0
                if tp1 and float(tp1) > 0 and orig_risk_ref > 0:
                    valid_tp_dir = (float(tp1) > orig_entry_ref) if pos_direction == "BUY" else (float(tp1) < orig_entry_ref)
                    if valid_tp_dir:
                        passed_tp_r = abs(float(tp1) - orig_entry_ref) / orig_risk_ref

                eff_target_r = 1.5
                st_has_target = bool(
                    st_entry_check and (
                        st_entry_check.get("target_r") is not None
                        or st_entry_check.get("full_trail_mode")
                        or "3M_BTC_SCALP" in str(st_entry_check.get("unique_key") or "")
                    )
                )
                if target_r is not None and float(target_r or 0.0) > 0:
                    eff_target_r = round(float(target_r), 2)
                elif st_has_target:
                    eff_target_r = _resolve_target_r(st_entry_check)
                elif passed_tp_r >= MIN_LP_FRONTRUN_R:
                    eff_target_r = round(passed_tp_r, 2)
                elif st_entry_check:
                    eff_target_r = _resolve_target_r(st_entry_check)
                target_r = eff_target_r

                trailed_tp_candidate = float((st_entry_check.get("tp1") if st_entry_check else 0) or tp1 or 0)
                orig_st_sl_risk = float((st_entry_check.get("initial_sl") if st_entry_check else 0) or 0)
                use_orig_risk_sl = (
                    (is_cont_trailed or is_already_be)
                    and orig_st_sl_risk > 0
                    and (
                        (pos_direction == "BUY" and orig_st_sl_risk < fill_price)
                        or (pos_direction == "SELL" and orig_st_sl_risk > fill_price)
                    )
                )
                sl_for_risk = orig_st_sl_risk if use_orig_risk_sl else actual_sl

                # Validate & recalculate TPs if state TPs clash with live position direction (e.g. stale signal in state)
                risk = abs(fill_price - sl_for_risk) if (sl_for_risk and sl_for_risk != fill_price) else (fill_price * 0.015)
                if pos_direction == "BUY":
                    if actual_sl >= fill_price and not is_cont_trailed and not is_already_be:
                        actual_sl = round_price(clean_sym, fill_price - risk)
                    if (is_cont_trailed or is_already_be) and trailed_tp_candidate > fill_price:
                        tp1 = round_price(clean_sym, trailed_tp_candidate)
                    else:
                        tp1 = round_price(clean_sym, fill_price + target_r * risk)
                else:  # SHORT
                    if actual_sl <= fill_price and not is_cont_trailed and not is_already_be:
                        actual_sl = round_price(clean_sym, fill_price + risk)
                    if (is_cont_trailed or is_already_be) and 0 < trailed_tp_candidate < fill_price:
                        tp1 = round_price(clean_sym, trailed_tp_candidate)
                    else:
                        tp1 = round_price(clean_sym, fill_price - target_r * risk)
                tp2 = tp1
                tp3 = tp1
                self._tp_touch_timer.pop(clean_sym, None)
                self._tp_touch_target.pop(clean_sym, None)

                # Update state so downstream monitoring uses unified 100% TP1 (per-tenant DB isolated)
                self._record_initial_risk_snapshot(
                    clean_sym,
                    pos_direction,
                    fill_price or entry or 0.0,
                    initial_sl=actual_sl if not (is_cont_trailed or is_already_be) else 0.0,
                    tp1=tp1,
                    state_entry=st_entry_check,
                    target_r=target_r,
                    tf_label=eff_tf_pl,
                )
                keep_orig_init_sl = (is_cont_trailed or is_already_be) and bool(st_entry_check and st_entry_check.get("initial_sl"))
                if self.account_id is not None:
                    self._persist_account_trade_state(
                        clean_sym,
                        pos_direction,
                        "open",
                        entry_price=fill_price,
                        initial_sl=actual_sl if not keep_orig_init_sl else 0.0,
                        cur_sl=actual_sl,
                        tp1=tp1,
                        tp2=tp1,
                        quantity=actual_qty,
                        target_r=float(target_r or 0.0),
                        full_trail_mode=bool(target_r >= 1.35 or (st_entry_check and st_entry_check.get("full_trail_mode"))),
                    )
                if self._can_mutate_global_state():
                    from state import update_latest_shark_state
                    st_updates = {"tp1": tp1, "tp2": tp1, "tp3": tp1}
                    if not keep_orig_init_sl:
                        st_updates["initial_sl"] = actual_sl
                    update_latest_shark_state(clean_sym, st_updates)

                if pos_id and actual_qty > 0:
                    logger.info(f"place_tp_limits: Placing SL={actual_sl} + 100% TP1={tp1} ({target_r:.1f}R) for {clean_sym} fill@{fill_price} qty={actual_qty}")
                    return await self.execute_fill_protection(
                        session, clean_sym, pos_direction, pos_id, actual_qty,
                        sl=actual_sl, tp1=tp1, tp2=tp1, tp3=tp1, adx=adx, fill_price=fill_price,
                        prefetched_open_orders=open_ords,
                    )
            logger.info(f"place_tp_limits: No live position on Shark for {clean_sym} (paper/pending fill).")
        except Exception as e:
            logger.error(f"Error in place_tp_limits for {clean_sym}: {e}")
        return False

    async def execute_fill_protection(
        self,
        session: aiohttp.ClientSession,
        symbol: str,
        direction: str,
        pos_id: str,
        actual_qty: float,
        sl: float,
        tp1: float,
        tp2: float,
        tp3: float = None,
        adx: float = None,
        fill_price: float = None,
        prefetched_open_orders: list = None,
    ) -> bool:
        """
        Attaches a single 100% TP1 (LIMIT reduce-only) and 1 Stop-Loss order (STOP_MARKET reduce-only)
        directly to the open position using placeType: 'POSITION' (requires zero additional margin).
        """
        clean_sym = clean_contract_symbol(symbol)
        exit_side = "SELL" if direction.upper() in ("BUY", "LONG") else "BUY"

        clean_sl = round_price(clean_sym, sl)
        clean_tp1 = round_price(clean_sym, tp1)

        # Unified 100% Full Profit Booking Model at TP1 (no runner retracement)
        tp1_qty = actual_qty

        sl_payload = {
            "placeType": "POSITION",
            "positionId": pos_id,
            "reduceOnly": True,
            "type": "STOP_MARKET",
            "side": exit_side,
            "symbol": clean_sym,
            "quantity": actual_qty,
            "stopLossPrice": clean_sl
        }
        tp1_valid = (exit_side == "SELL" and clean_tp1 > clean_sl) or (exit_side == "BUY" and clean_tp1 < clean_sl)
        tp1_payload = {
            "placeType": "POSITION",
            "positionId": pos_id,
            "reduceOnly": True,
            "type": "LIMIT",
            "side": exit_side,
            "symbol": clean_sym,
            "quantity": tp1_qty,
            "price": clean_tp1
        }

        existing_tps = _extract_tp_orders(prefetched_open_orders, include_link=True) if prefetched_open_orders is not None else None
        existing_sls = _extract_sl_orders(prefetched_open_orders) if prefetched_open_orders is not None else []
        has_valid_existing_sl = False
        for o_sl in existing_sls:
            o_sl_px = _order_sl_price(o_sl)
            o_sl_qty = abs(float(o_sl.get("quantity") or o_sl.get("origQty") or actual_qty))
            if (
                o_sl_px > 0
                and clean_sl > 0
                and abs(o_sl_px - clean_sl) / max(clean_sl, 1e-8) <= 0.0015
                and o_sl_qty >= actual_qty * 0.99
            ):
                has_valid_existing_sl = True
                clean_sl = o_sl_px
                break
        can_parallel_bracket = (not has_valid_existing_sl and existing_tps is not None and len(existing_tps) == 0 and tp1_qty > 0 and tp1_valid)

        tp1_order_placed = False
        if has_valid_existing_sl:
            logger.info(f"Fill Protection: Valid SL already on exchange for {clean_sym} @ {clean_sl} (Skipped duplicate SL POST).")
            try:
                cur_orders = existing_tps if existing_tps is not None else _extract_tp_orders(
                    await self.get_open_orders(session, symbol=clean_sym), include_link=True
                )
                if (
                    tp1_valid
                    and tp1_qty > 0
                    and len(cur_orders) == 1
                    and abs(float(cur_orders[0].get("price") or cur_orders[0].get("limitPrice") or 0) - clean_tp1) / max(clean_tp1, 1e-8) <= 0.0015
                    and abs(self.extract_order_qty(cur_orders[0]) - tp1_qty) <= max(tp1_qty, 1e-8) * 0.02
                ):
                    tp1_order_placed = True
                    logger.info(
                        f"Fill Protection: Valid 100% TP1 already on exchange for {clean_sym} "
                        f"@ {clean_tp1} qty={tp1_qty} (Skipped duplicate TP POST)."
                    )
                else:
                    del_tasks = []
                    for o in cur_orders:
                        del_p = self._build_delete_params(o)
                        if del_p:
                            logger.info(f"Purging old TP order {del_p} for {clean_sym} to enforce clean 100% TP1")
                            del_tasks.append(self.shark_delete(session, "/v1/order/delete-order", del_p))
                    if del_tasks:
                        await asyncio.gather(*del_tasks, return_exceptions=True)
            except Exception as e_clean:
                logger.debug(f"TP bracket cleanup check error for {clean_sym}: {e_clean}")
            if not tp1_order_placed and tp1_qty > 0:
                if not tp1_valid:
                    logger.warning(f"TP1 price {clean_tp1} appears invalid for {clean_sym} {exit_side} — skipping")
                else:
                    st, res, _, _ = await self._post_order_with_precision_heal(
                        session, clean_sym, tp1_payload, raw_entry=tp1, raw_qty=actual_qty, retry_on_exc=False
                    )
                    if st in (200, 201):
                        tp1_order_placed = True
                        clean_tp1 = tp1_payload["price"]
                        logger.info(f"100% TP1 placed for {clean_sym} at {clean_tp1} qty={tp1_payload['quantity']} (LIMIT)")
                    else:
                        logger.warning(f"TP1 failed for {clean_sym}: {res}")
        elif can_parallel_bracket:
            # Fast-path: no stale TPs to purge -> place SL & 100% TP1 concurrently in 1 RTT
            (status_sl, res_sl, _, _), (st, res, _, _) = await asyncio.gather(
                self._post_order_with_precision_heal(session, clean_sym, sl_payload, raw_sl=sl, raw_qty=actual_qty, retry_on_exc=False),
                self._post_order_with_precision_heal(session, clean_sym, tp1_payload, raw_entry=tp1, raw_qty=actual_qty, retry_on_exc=False),
            )
            if status_sl == 400 and isinstance(res_sl, dict) and res_sl.get("error") in ("3023", "3025"):
                logger.info(f"Fill Protection: SL already exists for {clean_sym} (Skipped redundant placement).")
            elif status_sl not in (200, 201):
                live_sl_after_err = (
                    await self._has_live_sl_on_exchange(session, clean_sym, min_qty=actual_qty)
                    if (isinstance(status_sl, int) and (status_sl in (408, 429) or status_sl >= 500))
                    else None
                )
                if live_sl_after_err is not None:
                    logger.info(f"Fill Protection: SL already active on exchange for {clean_sym} after status {status_sl} (Skipped retry).")
                else:
                    logger.warning(f"Fill Protection SL initial attempt failed for {clean_sym} (Status {status_sl}): {res_sl}. Retrying SL away from market...")
                    safe_retry_sl = clean_sl * 0.997 if direction.upper() in ("BUY", "LONG") else clean_sl * 1.003
                    sl_payload["stopLossPrice"] = round_price(clean_sym, safe_retry_sl)
                    st_retry, res_retry, _, _ = await self._post_order_with_precision_heal(
                        session, clean_sym, sl_payload, raw_sl=safe_retry_sl, raw_qty=actual_qty, retry_on_exc=False
                    )
                    if st_retry in (200, 201):
                        clean_sl = sl_payload["stopLossPrice"]
                        logger.info(f"Fill Protection SL emergency retry SUCCESS for {clean_sym} at {clean_sl}")
                    else:
                        logger.error(f"🚨 CRITICAL: Fill Protection SL FAILED for {clean_sym} after retry: {res_retry}")
            else:
                clean_sl = sl_payload["stopLossPrice"]
                logger.info(f"Fill Protection SL for {clean_sym}: Status {status_sl} - {res_sl}")

            if st in (200, 201):
                tp1_order_placed = True
                clean_tp1 = tp1_payload["price"]
                logger.info(f"100% TP1 placed for {clean_sym} at {clean_tp1} qty={tp1_payload['quantity']} (LIMIT)")
            else:
                logger.warning(f"TP1 failed for {clean_sym}: {res}")
        else:
            # 1. Place Stop-Loss Order (Shark POSITION bracket SL)
            status_sl, res_sl, _, _ = await self._post_order_with_precision_heal(
                session, clean_sym, sl_payload, raw_sl=sl, raw_qty=actual_qty, retry_on_exc=False
            )
            if status_sl == 400 and isinstance(res_sl, dict) and res_sl.get("error") in ("3023", "3025"):
                logger.info(f"Fill Protection: SL already exists for {clean_sym} (Skipped redundant placement).")
            elif status_sl not in (200, 201):
                live_sl_after_err = (
                    await self._has_live_sl_on_exchange(session, clean_sym, min_qty=actual_qty)
                    if (isinstance(status_sl, int) and (status_sl in (408, 429) or status_sl >= 500))
                    else None
                )
                if live_sl_after_err is not None:
                    logger.info(f"Fill Protection: SL already active on exchange for {clean_sym} after status {status_sl} (Skipped retry).")
                else:
                    logger.warning(f"Fill Protection SL initial attempt failed for {clean_sym} (Status {status_sl}): {res_sl}. Retrying SL away from market...")
                    safe_retry_sl = clean_sl * 0.997 if direction.upper() in ("BUY", "LONG") else clean_sl * 1.003
                    sl_payload["stopLossPrice"] = round_price(clean_sym, safe_retry_sl)
                    st_retry, res_retry, _, _ = await self._post_order_with_precision_heal(
                        session, clean_sym, sl_payload, raw_sl=safe_retry_sl, raw_qty=actual_qty, retry_on_exc=False
                    )
                    if st_retry in (200, 201):
                        clean_sl = sl_payload["stopLossPrice"]
                        logger.info(f"Fill Protection SL emergency retry SUCCESS for {clean_sym} at {clean_sl}")
                    else:
                        logger.error(f"🚨 CRITICAL: Fill Protection SL FAILED for {clean_sym} after retry: {res_retry}")
            else:
                clean_sl = sl_payload["stopLossPrice"]
                logger.info(f"Fill Protection SL for {clean_sym}: Status {status_sl} - {res_sl}")

            # 0. Clean up any existing TP bracket/limit orders on position to enforce single 100% TP1
            try:
                cur_orders = existing_tps if existing_tps is not None else _extract_tp_orders(
                    await self.get_open_orders(session, symbol=clean_sym), include_link=True
                )
                if (
                    tp1_valid
                    and tp1_qty > 0
                    and len(cur_orders) == 1
                    and abs(float(cur_orders[0].get("price") or cur_orders[0].get("limitPrice") or 0) - clean_tp1) / max(clean_tp1, 1e-8) <= 0.0015
                    and abs(self.extract_order_qty(cur_orders[0]) - tp1_qty) <= max(tp1_qty, 1e-8) * 0.02
                ):
                    tp1_order_placed = True
                    logger.info(
                        f"Fill Protection: Valid 100% TP1 already on exchange for {clean_sym} "
                        f"@ {clean_tp1} qty={tp1_qty} (Skipped duplicate TP POST)."
                    )
                else:
                    del_tasks = []
                    for o in cur_orders:
                        del_p = self._build_delete_params(o)
                        if del_p:
                            logger.info(f"Purging old TP order {del_p} for {clean_sym} to enforce clean 100% TP1")
                            del_tasks.append(self.shark_delete(session, "/v1/order/delete-order", del_p))
                    if del_tasks:
                        await asyncio.gather(*del_tasks, return_exceptions=True)
            except Exception as e_clean:
                logger.debug(f"TP bracket cleanup check error for {clean_sym}: {e_clean}")

            # 2. Place single 100% Take-Profit 1 Order as POSITION LIMIT Reduce-Only
            if not tp1_order_placed and tp1_qty > 0:
                if not tp1_valid:
                    logger.warning(f"TP1 price {clean_tp1} appears invalid for {clean_sym} {exit_side} — skipping")
                else:
                    st, res, _, _ = await self._post_order_with_precision_heal(
                        session, clean_sym, tp1_payload, raw_entry=tp1, raw_qty=actual_qty, retry_on_exc=False
                    )
                    if st in (200, 201):
                        tp1_order_placed = True
                        clean_tp1 = tp1_payload["price"]
                        logger.info(f"100% TP1 placed for {clean_sym} at {clean_tp1} qty={tp1_payload['quantity']} (LIMIT)")
                    else:
                        logger.warning(f"TP1 failed for {clean_sym}: {res}")

        if not tp1_order_placed and tp1_valid and tp1_qty > 0:
            already_has_tp = False
            try:
                rechk_ords = await self.get_open_orders(session, symbol=clean_sym)
                live_tps = _extract_tp_orders(rechk_ords or [], exit_side=exit_side, include_link=True)
                live_tp_qty = sum(self.extract_order_qty(o) for o in live_tps)
                if live_tps and live_tp_qty >= float(actual_qty or 0) * 0.90:
                    already_has_tp = True
                    tp1_order_placed = True
                    logger.info(
                        f"Fill Protection: Skipping duplicate emergency TP for {clean_sym} — "
                        f"live TP already present on exchange (qty={live_tp_qty})."
                    )
            except Exception as _rechk_err:
                logger.debug(f"Emergency TP pre-check skipped for {clean_sym}: {_rechk_err}")
            if not already_has_tp:
                logger.warning(f"🚨 EMERGENCY: TP1 not placed for {clean_sym}. Placing emergency 1-TP for full {actual_qty} at {clean_tp1}!")
                emergency_tp = {
                    "placeType": "POSITION",
                    "positionId": pos_id,
                    "reduceOnly": True,
                    "type": "LIMIT",
                    "side": exit_side,
                    "symbol": clean_sym,
                    "quantity": actual_qty,
                    "price": clean_tp1
                }
                st_em, _, _, _ = await self._post_order_with_precision_heal(
                    session, clean_sym, emergency_tp, raw_entry=tp1, raw_qty=actual_qty, retry_on_exc=False
                )
                if st_em in (200, 201):
                    tp1_order_placed = True

        # 4. Safe Telegram Fill Alert & Tenant DB State Sync (Fires only once per unique positionId on broker)
        if pos_id and pos_id not in self._notified_filled_positions:
            self._notified_filled_positions.add(pos_id)
            entry_px_val = float(fill_price or 0.0)
            tp2_val = round_price(clean_sym, tp2) if (tp2 is not None and float(tp2 or 0) > 0) else clean_tp1
            self._persist_account_trade_state(
                clean_sym,
                direction,
                "open",
                entry_price=entry_px_val,
                initial_sl=clean_sl,
                cur_sl=clean_sl,
                tp1=clean_tp1,
                tp2=tp2_val,
                quantity=actual_qty,
            )
            fill_disp_audit = entry_px_val if entry_px_val > 0 else "Limit Entry"
            self._audit("fill", "open", f"Filled @ {fill_disp_audit}, qty={actual_qty}, SL={clean_sl}, TP={clean_tp1}", symbol=clean_sym, signal=direction)
            async def _dispatch_fill_alert():
                try:
                    st_fill = self._load_account_symbol_state(clean_sym)
                    disp_r = _resolve_target_r(st_fill)
                    if (not st_fill or not st_fill.get("target_r")) and fill_price and clean_sl and fill_price != clean_sl:
                        disp_r = round(abs(clean_tp1 - fill_price) / abs(fill_price - clean_sl), 1)
                    is_trailed_tp = bool(st_fill and st_fill.get("continuation_trailed"))
                    tp_r_label = f"{disp_r:.1f}R Trailed - 100% Full Exit" if is_trailed_tp else f"{disp_r:.1f}R - 100% Full Booking"
                    has_tg = bool(self.telegram_chat_id or (self.user_id is None and os.getenv("TELEGRAM_CHAT_ID", "").strip()))
                    bal_summary = await self.get_wallet_balance_summary(session) if has_tg else ""
                    bal_block = f"\n\n{bal_summary}" if bal_summary else ""
                    px_disp = f"{fill_price:,.4f}" if fill_price else "Limit Entry"
                    pos_dir_disp = "BUY" if direction.upper() in ("BUY", "LONG") else "SELL"
                    fill_msg = (
                        f"🟢 <b>REAL LIVE TRADE: LIMIT ORDER FILLED (SHARK EXCHANGE)</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"<b>Asset:</b> {clean_sym} [{pos_dir_disp}] 10x Isolated\n"
                        f"🎯 <b>Fill Price:</b> {px_disp}\n"
                        f"📦 <b>Active Quantity:</b> {actual_qty} contracts\n"
                        f"🛡️ <b>Stop-Loss Armed:</b> {clean_sl}\n"
                        f"🎯 <b>100% Take-Profit Target:</b> {clean_tp1} ({tp_r_label})"
                        f"{bal_block}\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"<i>Status: Active position live on Shark Exchange. Real capital in play!</i>"
                    )
                    await self.send_alert(fill_msg)
                except Exception as e_alert:
                    logger.warning(f"Failed to send fill alert for {clean_sym}: {e_alert}")

            if os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes") and not hasattr(self.send_alert, "assert_called"):
                t_fa = asyncio.create_task(_dispatch_fill_alert())
                bg_set = getattr(self, "_bg_tasks", None)
                if isinstance(bg_set, set):
                    bg_set.add(t_fa)
                    t_fa.add_done_callback(bg_set.discard)
            else:
                await _dispatch_fill_alert()

        return True

    async def modify_stop_loss(
        self,
        session: aiohttp.ClientSession,
        symbol: str,
        direction: str,
        new_sl: float,
        qty: float,
        is_trailed: bool = False
    ) -> bool:
        """
        Trails/replaces the stop-loss order on Shark Exchange under per-symbol _sl_place_locks:
        1. Serializes per-symbol SL mutations and skips redundant replacement if matching SL is already live.
        2. Cancels old SL order(s), places new SL with retry_on_exc=False, and checks exchange before restoring.
        """
        clean_sym = clean_contract_symbol(symbol)
        if not self.is_configured() or not session:
            return False

        async with self._get_symbol_lock("_sl_place_locks", clean_sym):
            return await self._modify_stop_loss_locked(
                session, symbol, direction, new_sl, qty, is_trailed=is_trailed
            )

    async def _modify_stop_loss_locked(
        self,
        session: aiohttp.ClientSession,
        symbol: str,
        direction: str,
        new_sl: float,
        qty: float,
        is_trailed: bool = False
    ) -> bool:
        clean_sym = clean_contract_symbol(symbol)
        exit_side = "SELL" if direction.upper() in ("BUY", "LONG") else "BUY"
        clean_new_sl = round_price(clean_sym, new_sl)

        self._last_placed_sl.pop(clean_sym, None)
        try:
            # 1 & 2. Fetch open orders and open position concurrently in 1 RTT
            open_orders, pos = await asyncio.gather(
                self.get_open_orders(session, symbol=clean_sym),
                self.get_open_position(session, clean_sym),
            )
            sl_orders = _extract_sl_orders(open_orders)
            if not pos:
                logger.error(f"CRITICAL: Cannot modify SL for {clean_sym} — position not found. Aborting.")
                return False

            pos_id = pos.get("positionId")
            if not pos_id:
                logger.error(f"CRITICAL: positionId is None for {clean_sym}. Aborting SL update.")
                return False

            actual_qty = abs(float(pos.get("quantity") or pos.get("positionAmount") or qty))
            # Enforce Liquidation Shield on modified SL
            live_liq = float(pos.get("liquidationPrice") or pos.get("liqPrice") or pos.get("forceClosePrice") or 0)
            entry_p = float(pos.get("entryPrice") or pos.get("avgPrice") or clean_new_sl)
            clean_new_sl = enforce_sl_above_liquidation(clean_sym, entry_p, clean_new_sl, direction, self.leverage, live_liq, is_trailed=is_trailed)
            clean_qty = round_coin_qty(clean_sym, actual_qty, price=clean_new_sl)
            if actual_qty > 0 and clean_qty > actual_qty:
                clean_qty = actual_qty

            if len(sl_orders) == 1 and clean_new_sl > 0 and clean_qty > 0:
                ex_sl_px = _order_sl_price(sl_orders[0])
                ex_sl_qty = self.extract_order_qty(sl_orders[0])
                if (
                    ex_sl_px > 0
                    and abs(ex_sl_px - clean_new_sl) / max(clean_new_sl, 1e-8) <= 0.0005
                    and (ex_sl_qty <= 0 or abs(ex_sl_qty - clean_qty) <= max(clean_qty, 1e-8) * 0.02)
                ):
                    self._last_placed_sl[clean_sym] = float(ex_sl_px)
                    logger.info(f"modify_stop_loss: Valid matching SL already live for {clean_sym} @ {ex_sl_px} qty={ex_sl_qty} (Skipped redundant SL POST).")
                    return True

            prev_sl_price = (
                float(sl_orders[0].get("stopLossPrice") or sl_orders[0].get("stopPrice") or sl_orders[0].get("price") or 0)
                if sl_orders else 0.0
            )

            # ── KEY FIX: Cancel OLD SL FIRST concurrently by clientOrderId or orderId to avoid error 3023 ──
            if sl_orders:
                async def _del_old_sl(o):
                    oid = o.get("orderId") or o.get("id")
                    cid = o.get("clientOrderId")
                    del_p = self._build_delete_params(o)
                    if del_p:
                        del_status, _ = await self.shark_delete(session, "/v1/order/delete-order", del_p)
                        if del_status in (200, 201):
                            logger.info(f"Cancelled old SL {del_p} for {clean_sym} before placing new one.")
                            return True
                    logger.warning(f"Failed to cancel old SL order for {clean_sym} ({oid}/{cid}). Attempting placement anyway.")
                    return False

                await asyncio.gather(*[_del_old_sl(o) for o in sl_orders], return_exceptions=True)
                self._orders_cache = (0.0, None)

            sl_payload = {
                "placeType":    "POSITION",
                "positionId":   pos_id,
                "reduceOnly":   True,
                "type":         "STOP_MARKET",
                "side":         exit_side,
                "symbol":       clean_sym,
                "quantity":     clean_qty,
                "stopLossPrice": clean_new_sl,
            }
            status, res, _, _ = await self._post_order_with_precision_heal(
                session, clean_sym, sl_payload, raw_sl=clean_new_sl, raw_qty=actual_qty, retry_on_exc=False
            )

            # ── Error 3023 Auto-Recovery: force-purge any hidden old SL and retry ──
            if status == 400 and isinstance(res, dict) and res.get("error") == "3023":
                logger.warning(f"Error 3023 for {clean_sym}: Old SL still active. Force-purging open SL orders...")
                self._orders_cache = (0.0, None)
                all_ops = await self.get_open_orders(session, symbol=clean_sym)
                for o in all_ops:
                    if o.get("linkType") == "ORDER_SL" or o.get("subType") == "STOP_LOSS" or o.get("type", "").upper() in ("STOP_MARKET", "STOP_LIMIT", "STOP"):
                        del_p = self._build_delete_params(o)
                        if del_p:
                            await self.shark_delete(session, "/v1/order/delete-order", del_p)
                # Retry placing new SL
                status, res, _, _ = await self._post_order_with_precision_heal(
                    session, clean_sym, sl_payload, raw_sl=clean_new_sl, raw_qty=actual_qty, retry_on_exc=False
                )

            if status in (200, 201):
                self._orders_cache = (0.0, None)
                self._last_placed_sl[clean_sym] = float(sl_payload["stopLossPrice"])
                logger.info(f"Placed trailed SL for {clean_sym} at {sl_payload['stopLossPrice']}.")
                return True

            if isinstance(status, int) and (status in (408, 429) or status >= 500):
                live_sl = await self._has_live_sl_on_exchange(session, clean_sym, min_qty=actual_qty)
                if live_sl is not None:
                    self._orders_cache = (0.0, None)
                    self._last_placed_sl[clean_sym] = float(_order_sl_price(live_sl) or sl_payload["stopLossPrice"])
                    logger.info(f"SL confirmed live on exchange for {clean_sym} after status {status} (Skipped duplicate SL fallback/restore).")
                    return True

            # ── Handle error 3011: SL would activate instantly (price at/near trigger) ──
            err_str = str(res)
            fallback_sl = None
            if "3011" in err_str or "activated instantly" in err_str:
                logger.warning(f"SL at {clean_new_sl} would activate instantly for {clean_sym}. Retrying 0.3% away...")
                raw_fb_sl = (clean_new_sl * 0.997) if exit_side == "SELL" else (clean_new_sl * 1.003)
                fallback_sl = round_price(clean_sym, raw_fb_sl)
                sl_payload["stopLossPrice"] = fallback_sl
                status2, res2, _, _ = await self._post_order_with_precision_heal(
                    session, clean_sym, sl_payload, raw_sl=raw_fb_sl, raw_qty=actual_qty, retry_on_exc=False
                )
                if status2 in (200, 201):
                    self._orders_cache = (0.0, None)
                    self._last_placed_sl[clean_sym] = float(sl_payload["stopLossPrice"])
                    logger.info(f"Placed fallback SL for {clean_sym} at {sl_payload['stopLossPrice']} (0.3% buffer).")
                    return True
                elif isinstance(status2, int) and (status2 in (408, 429) or status2 >= 500):
                    live_sl2 = await self._has_live_sl_on_exchange(session, clean_sym, min_qty=actual_qty)
                    if live_sl2 is not None:
                        self._orders_cache = (0.0, None)
                        self._last_placed_sl[clean_sym] = float(_order_sl_price(live_sl2) or sl_payload["stopLossPrice"])
                        return True
                else:
                    logger.warning(f"Fallback SL also failed for {clean_sym}: {res2}")
            else:
                logger.warning(f"Could not place trailed SL for {clean_sym}: {res}")

            # Emergency restore of previous SL so the live position never sits unprotected
            clean_prev_sl = round_price(clean_sym, prev_sl_price) if prev_sl_price > 0 else 0.0
            if clean_prev_sl > 0 and clean_prev_sl not in (clean_new_sl, fallback_sl):
                restore_payload = dict(sl_payload, stopLossPrice=clean_prev_sl)
                st_rst, res_rst, _, _ = await self._post_order_with_precision_heal(
                    session, clean_sym, restore_payload, raw_sl=prev_sl_price, raw_qty=actual_qty, retry_on_exc=False
                )
                if st_rst in (200, 201):
                    self._orders_cache = (0.0, None)
                    logger.warning(f"🛡️ Restored previous SL for {clean_sym} at {clean_prev_sl} after trailed SL failure.")
                else:
                    logger.critical(f"🚨 CRITICAL: Failed to restore previous SL for {clean_sym} @ {clean_prev_sl}: {res_rst}")
                    await self._alert_critical_worker_error(
                        f"sl_restore_{clean_sym}", "modify_stop_loss", RuntimeError(f"Unprotected position {clean_sym}: {res_rst}")
                    )
            elif sl_orders:
                await self._alert_critical_worker_error(
                    f"sl_place_{clean_sym}", "modify_stop_loss", RuntimeError(f"Failed replacing SL for {clean_sym}: {res}")
                )

        except Exception as e:
            logger.error(f"Error modifying stop loss for {clean_sym}: {e}")

        return False

    async def modify_take_profit(
        self,
        session: aiohttp.ClientSession,
        symbol: str,
        direction: str,
        new_tp: float,
        qty: float = None
    ) -> bool:
        """
        Modifies/replaces the take-profit LIMIT order on Shark Exchange under per-symbol _tp_place_locks.
        """
        clean_sym = clean_contract_symbol(symbol)
        if not self.is_configured() or not session:
            return False

        async with self._get_symbol_lock("_tp_place_locks", clean_sym):
            return await self._modify_take_profit_locked(session, symbol, direction, new_tp, qty=qty)

    async def _modify_take_profit_locked(
        self,
        session: aiohttp.ClientSession,
        symbol: str,
        direction: str,
        new_tp: float,
        qty: float = None
    ) -> bool:
        clean_sym = clean_contract_symbol(symbol)
        exit_side = "SELL" if direction.upper() in ("BUY", "LONG") else "BUY"
        clean_new_tp = round_price(clean_sym, new_tp)

        self._last_placed_sl.pop(clean_sym, None)
        try:
            # 1. Fetch current open orders to locate existing TP order(s)
            open_orders = await self.get_open_orders(session, symbol=clean_sym)
            tp_orders = _extract_tp_orders(open_orders, exit_side=exit_side)

            # 2. Get active position for positionId and actual qty
            pos = await self.get_open_position(session, clean_sym)
            if not pos:
                logger.error(f"CRITICAL: Cannot modify TP for {clean_sym} — position not found. Aborting.")
                return False

            pos_id = pos.get("positionId")
            if not pos_id:
                logger.error(f"CRITICAL: positionId is None for {clean_sym}. Aborting TP update.")
                return False

            actual_qty = abs(float(pos.get("quantity") or pos.get("positionAmount") or (qty or 0)))
            clean_qty = round_coin_qty(clean_sym, actual_qty, price=clean_new_tp)
            if actual_qty > 0 and clean_qty > actual_qty:
                clean_qty = actual_qty

            if len(tp_orders) == 1 and clean_new_tp > 0 and clean_qty > 0:
                ex_tp_px = float(tp_orders[0].get("price") or tp_orders[0].get("limitPrice") or 0)
                ex_tp_qty = self.extract_order_qty(tp_orders[0])
                if (
                    ex_tp_px > 0
                    and abs(ex_tp_px - clean_new_tp) / max(clean_new_tp, 1e-8) <= 0.0005
                    and (ex_tp_qty <= 0 or abs(ex_tp_qty - clean_qty) <= max(clean_qty, 1e-8) * 0.02)
                ):
                    logger.info(f"modify_take_profit: Valid matching TP already live for {clean_sym} @ {ex_tp_px} qty={ex_tp_qty} (Skipped redundant TP POST).")
                    return True

            prev_tp_price = (
                float(tp_orders[0].get("price") or tp_orders[0].get("limitPrice") or 0)
                if tp_orders else 0.0
            )

            # 3. Cancel old TP orders
            for o in tp_orders:
                del_p = self._build_delete_params(o)
                if del_p:
                    del_status, del_res = await self.shark_delete(session, "/v1/order/delete-order", del_p)
                    if del_status in (200, 201):
                        logger.info(f"Cancelled old TP {del_p} for {clean_sym} before placing new one.")
                    else:
                        logger.warning(f"Failed to cancel old TP order {del_p} for {clean_sym}: {del_res}")

            # 4. Place new TP order
            tp_payload = {
                "placeType": "POSITION",
                "positionId": pos_id,
                "reduceOnly": True,
                "type": "LIMIT",
                "side": exit_side,
                "symbol": clean_sym,
                "quantity": clean_qty,
                "price": clean_new_tp
            }
            st, res, _, _ = await self._post_order_with_precision_heal(
                session, clean_sym, tp_payload, raw_entry=new_tp, raw_qty=actual_qty, retry_on_exc=False
            )
            if st in (200, 201):
                logger.info(f"Successfully placed updated TP for {clean_sym} at {tp_payload['price']} qty={tp_payload['quantity']}")
                return True
            else:
                if isinstance(st, int) and (st in (408, 429) or st >= 500):
                    try:
                        live_tps = _extract_tp_orders(
                            await self.get_open_orders(session, symbol=clean_sym) or [],
                            exit_side=exit_side, include_link=True,
                        )
                        if live_tps and sum(self.extract_order_qty(x) for x in live_tps) >= max(0.0, actual_qty * 0.90):
                            logger.info(f"Updated TP confirmed live on exchange for {clean_sym} after status {st} (Skipped duplicate restore).")
                            return True
                    except Exception:
                        pass
                logger.warning(f"Could not place updated TP for {clean_sym}: {res}")
                clean_prev_tp = round_price(clean_sym, prev_tp_price) if prev_tp_price > 0 else 0.0
                if clean_prev_tp > 0 and clean_prev_tp != tp_payload["price"]:
                    restore_tp = dict(tp_payload, price=clean_prev_tp)
                    st_r, _ = await self.shark_post(
                        session, "/v1/order/place-order", restore_tp, _retry_on_exc=False
                    )
                    if st_r in (200, 201):
                        logger.warning(f"🛡️ Restored previous TP for {clean_sym} at {clean_prev_tp} after new TP failure.")
                return False

        except Exception as e:
            logger.error(f"Error modifying take profit for {clean_sym}: {e}")
            return False

    async def cancel_all_open_orders(self, session: aiohttp.ClientSession, symbol: str) -> bool:
        """Cancels open ENTRY orders. Protects SL/TPs if a position is active."""
        clean_sym = clean_contract_symbol(symbol)
        try:
            # SAFETY CHECK: Is there a live position?
            pos = await self.get_open_position(session, clean_sym)
            has_position = False
            if pos and any(abs(float(pos.get(k) or 0)) > 0 for k in ("quantity", "holdQty", "positionAmount", "amount", "size", "volume", "openQty", "posQty")):
                has_position = True

            open_orders = await self.get_open_orders(session, symbol=clean_sym)
            if not open_orders:
                self._pending_entry_orders.pop(clean_sym, None)
                self._session_active_symbols.pop(clean_sym, None)
                return True
                
            success = True
            for o in open_orders:
                place_u = str(o.get("placeType") or "").upper()
                sub_u = str(o.get("subType") or "").upper()
                typ_u = str(o.get("type") or "").upper()
                is_bracket = (
                    place_u == "POSITION"
                    or bool(o.get("reduceOnly", False))
                    or sub_u in ("STOP_LOSS", "TAKE_PROFIT")
                    or typ_u in ("STOP_MARKET", "STOP_LIMIT", "STOP")
                )
                # SAFETY FILTER: If a position is open, DO NOT cancel its SL or TPs
                if has_position and is_bracket:
                    continue
                
                cid = o.get("clientOrderId")
                sym_c = clean_contract_symbol(self.clean_sym(o) or clean_sym)
                if not cid and sym_c in self._pending_entry_orders:
                    cid = self._pending_entry_orders[sym_c].get("clientOrderId")
                oid = o.get("orderId") or o.get("id")
                param = {"clientOrderId": str(cid)} if cid else ({"orderId": str(oid)} if oid else None)
                if param:
                    status, res = await self.shark_delete(session, "/v1/order/delete-order", param)
                    if status not in (200, 201):
                        logger.warning(f"Failed to cancel order {param} for {clean_sym}: {res}")
                        success = False
                    else:
                        logger.info(f"Successfully cancelled order {param} for {clean_sym}.")
                        self._pending_entry_orders.pop(sym_c, None)
                        self._session_active_symbols.pop(sym_c, None)
                        self._sweep_first_seen.pop(str(cid or oid or sym_c), None)
            return success
        except Exception as e:
            logger.error(f"Error cancelling open orders for {clean_sym}: {e}")
            return False

    cancel_open_orders_for_symbol = cancel_all_open_orders

    async def close_position_market(self, session: aiohttp.ClientSession, symbol: str, reason: str = "TIMEOUT") -> bool:
        """
        Closes an open position at market price on Shark Exchange and cancels all attached open orders.
        Used for 20-Hour Position Timeout and 12-Hour Stale Runner rule.
        """
        clean_sym = clean_contract_symbol(symbol)
        if not self.is_configured() or not session:
            return False
        try:
            pos = await self.get_open_position(session, clean_sym)
            if not pos:
                return False

            pos_id = pos.get("positionId")
            qty = abs(float(pos.get("quantity") or pos.get("positionAmount") or pos.get("amount") or 0))
            if qty <= 0:
                return False

            pos_dir_raw = str(pos.get("positionType") or pos.get("positionSide") or pos.get("side") or "").upper()
            if pos_dir_raw in ("LONG", "BUY"):
                exit_side = "SELL"
            elif pos_dir_raw in ("SHORT", "SELL"):
                exit_side = "BUY"
            else:
                # Fallback: use quantity sign (negative = SHORT, positive = LONG)
                raw_qty_signed = float(pos.get("quantity") or pos.get("positionAmount") or pos.get("amount") or 0)
                exit_side = "SELL" if raw_qty_signed > 0 else "BUY"

            exit_p_ref = float(pos.get("markPrice") or pos.get("lastPrice") or pos.get("entryPrice") or 0)
            clean_qty = round_coin_qty(clean_sym, qty, price=exit_p_ref)
            if qty > 0 and clean_qty > qty:
                clean_qty = qty

            # FIRST cancel resting open orders so Shark Exchange releases the reserved reduce-only quantity lock
            await self.cancel_all_open_orders(session, clean_sym)
            await asyncio.sleep(0.5)

            payload = {
                "placeType": "POSITION",
                "positionId": pos_id,
                "reduceOnly": True,
                "type": "MARKET",
                "side": exit_side,
                "symbol": clean_sym,
                "quantity": clean_qty
            }
            st, res = await self.shark_post(session, "/v1/order/place-order", payload, _retry_on_exc=False)
            if st not in (200, 201) and (
                "exceeds remaining position size" in str(res).lower()
                or "3025" in str(res)
                or "locked" in str(res).lower()
            ):
                still_pos = await self.get_open_position(session, clean_sym)
                if still_pos:
                    still_qty = abs(float(still_pos.get("quantity") or still_pos.get("positionAmount") or still_pos.get("amount") or 0))
                    if still_qty > 0:
                        # Cancel any reduce-only TP limit orders locking position qty while preserving SL, then retry
                        sym_ords = await self.get_open_orders(session, symbol=clean_sym)
                        for o_tp in sym_ords:
                            typ_tp = str(o_tp.get("type") or "").upper()
                            sub_tp = str(o_tp.get("subType") or "").upper()
                            del_tp = self._build_delete_params(o_tp)
                            if del_tp and typ_tp == "LIMIT" and sub_tp != "STOP_LOSS":
                                await self.shark_delete(session, "/v1/order/delete-order", del_tp)
                        await asyncio.sleep(0.3)
                        retry_qty = round_coin_qty(clean_sym, still_qty, price=exit_p_ref)
                        if retry_qty > still_qty:
                            retry_qty = still_qty
                        payload["quantity"] = retry_qty
                        st, res = await self.shark_post(session, "/v1/order/place-order", payload, _retry_on_exc=False)
            if st in (200, 201):
                logger.info(f"Position for {clean_sym} closed at MARKET on Shark Exchange ({reason}).")
                self.__dict__.setdefault("_bot_closed_symbols_ts", {})[clean_sym] = time.time()
                if pos_id:
                    bot_pids = self.__dict__.setdefault("_bot_closed_pos_ids", set())
                    if len(bot_pids) > 500:
                        bot_pids.clear()
                    bot_pids.add(str(pos_id))
                if isinstance(res, dict):
                    res_data = res.get("data") if isinstance(res.get("data"), dict) else res
                    bot_oids = self.__dict__.setdefault("_bot_closed_order_ids", set())
                    if len(bot_oids) > 1000:
                        bot_oids.clear()
                    for k_id in ("orderId", "id", "clientOrderId"):
                        v_id = str(res_data.get(k_id) or res.get(k_id) or "").strip()
                        if v_id:
                            bot_oids.add(v_id)
                
                exit_p = float(pos.get("markPrice") or pos.get("lastPrice") or pos.get("entryPrice") or 0)
                entry_p = float(pos.get("entryPrice") or pos.get("avgPrice") or 0)
                pos_qty_real = abs(float(pos.get("quantity") or pos.get("positionAmount") or pos.get("amount") or 0))
                if exit_side == "SELL":  # Was LONG position
                    pnl_usdt_close = (exit_p - entry_p) * pos_qty_real
                else:                     # Was SHORT position
                    pnl_usdt_close = (entry_p - exit_p) * pos_qty_real
                pnl_inr = pnl_usdt_close * self.usd_inr_rate
                pnl_str = f"+₹{pnl_inr:,.2f} INR" if pnl_inr >= 0 else f"-₹{abs(pnl_inr):,.2f} INR"
                
                from telegram_bot import send_text_alert
                if "MIRROR" in reason.upper() or "ANUJ" in reason.upper():
                    sign = "+" if pnl_inr >= 0 else ""
                    msg = (
                        f"🔄 <b>MIRRORED ANUJ MANUAL CLOSE (MAIN ACCOUNT CLOSED)</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"<b>Asset:</b> {clean_sym} [{pos_dir_raw}]\n"
                        f"<b>Trigger:</b> {reason}\n"
                        f"🎯 <b>Entry Price:</b> {format_price(entry_p, clean_sym)}  →  🏁 <b>Exit Price (Market):</b> {format_price(exit_p, clean_sym)}\n"
                        f"<b>Quantity:</b> {pos_qty_real}\n"
                        f"💰 <b>Estimated PnL:</b> <b>{sign}₹{pnl_inr:,.2f} INR</b> ({sign}${pnl_usdt_close:.2f} USDT)\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"<i>Main_Account automatically squared off at market to match Anuj's manual close.</i>"
                    )
                elif "OPPOSITE DIRECTION" in reason.upper():
                    msg = (
                        f"🛑 <b>FLIP GUARD: POSITION CLOSED ON SHARK EXCHANGE</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"<b>Asset:</b> {clean_sym} [{pos_dir_raw}]\n"
                        f"<b>Reason:</b> {reason}\n"
                        f"🎯 <b>Entry Price:</b> {format_price(entry_p, clean_sym)}  →  🏁 <b>Exit Price:</b> {format_price(exit_p, clean_sym)}\n"
                        f"💰 <b>Estimated PnL:</b> {pnl_str}\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━"
                    )
                elif "TP1" in reason.upper() or "TARGET" in reason.upper() or "TAKE PROFIT" in reason.upper():
                    sign = "+" if pnl_inr >= 0 else ""
                    msg = (
                        f"🎯 <b>REAL LIVE TRADE: TAKE PROFIT HIT ✅ (100% PROFIT SECURED)</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"<b>Asset:</b> {clean_sym} [{pos_dir_raw}]\n"
                        f"<b>Entry Price:</b> ${format_price(entry_p, clean_sym)}\n"
                        f"<b>Exit Price (Market Target):</b> ${format_price(exit_p, clean_sym)}\n"
                        f"<b>Quantity:</b> {pos_qty_real}\n"
                        f"<b>Total Position PnL:</b> <b>{sign}₹{pnl_inr:,.2f} INR</b> ({sign}${pnl_usdt_close:.2f} USDT) 💰\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"<i>100% Position Closed ({reason}) on Shark Exchange! Full Cash Profit Locked in Wallet.</i>"
                    )
                elif "12-HR" in reason.upper() or "STALE" in reason.upper():
                    msg = (
                        f"⏳ <b>SHARK POSITION CLOSED (12-HR STALE TRADE RULE)</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"<b>Asset:</b> {clean_sym}\n"
                        f"<b>Reason:</b> 12 hours elapsed without hitting Target or Breakeven SL.\n"
                        f"🎯 <b>Exit Price:</b> {format_price(exit_p, clean_sym)}\n"
                        f"💰 <b>Estimated PnL:</b> {pnl_str}\n"
                        f"💡 <i>Freed broker margin for fresh high-momentum setups!</i>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━"
                    )
                else:
                    msg = (
                        f"⏱️ <b>SHARK POSITION CLOSED (20-HOUR TIMEOUT RULE)</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"<b>Asset:</b> {clean_sym}\n"
                        f"<b>Reason:</b> Position active for 20 hours. Squared off at live market price!\n"
                        f"🎯 <b>Entry Price:</b> {format_price(entry_p, clean_sym)}\n"
                        f"🏁 <b>Exit Price (Market):</b> {format_price(exit_p, clean_sym)}\n"
                        f"💰 <b>Estimated PnL:</b> {pnl_str}\n"
                        f"💼 <i>Margin released safely on exchange!</i>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━"
                    )
                await self.send_alert(msg)
                return True
            else:
                logger.error(f"Failed to close position at market for {clean_sym}: {res}")
                if "exceeds remaining position size" in str(res).lower() or "3025" in str(res):
                    still_open = await self.get_open_position(session, clean_sym)
                    if not still_open:
                        logger.warning(f"Position already closed on exchange for {clean_sym}. Purging resting orders.")
                        await self.cancel_all_open_orders(session, clean_sym)
                return False
        except Exception as e:
            logger.error(f"Error in close_position_market for {clean_sym}: {e}")
            return False

    async def _check_1h_retest_candle_still_valid(
        self,
        session: aiohttp.ClientSession,
        clean_sym: str,
        direction: str,
        closed_hour_bucket: int,
    ) -> tuple[bool, str]:
        """
        Validates that the closed 1H candle kept valid EMA26 rejection for a resting 1H Retest LIMIT order.
        Returns (True, "") if still valid or data unavailable; returns (False, reason) when the
        closed 1H candle lost EMA26 or failed deep-pierce directional close confirmation.
        """
        try:
            from fetcher import fetch_ohlcv_async
            import pandas as pd

            df_1h = await fetch_ohlcv_async(session, clean_sym, "1h", 50, asyncio.Semaphore(2))
            if df_1h is None or len(df_1h) < 28:
                return True, ""

            ts_raw = df_1h["timestamp"] if "timestamp" in df_1h.columns else df_1h.index
            ts_series = pd.Series(ts_raw, index=df_1h.index)
            if pd.api.types.is_numeric_dtype(ts_series):
                ts_vals = ts_series.astype(float)
                if float(ts_vals.iloc[-1]) > 1e12:
                    ts_vals = ts_vals / 1000.0
            else:
                ts_dt = pd.to_datetime(ts_series, utc=True, errors="coerce")
                ts_vals = (ts_dt - pd.Timestamp("1970-01-01", tz="UTC")).dt.total_seconds()

            valid_ts_mask = ts_vals.notna() & ((ts_vals // 3600).astype("Int64") <= int(closed_hour_bucket))
            closed_df = df_1h.loc[valid_ts_mask]
            if closed_df is None or len(closed_df) < 26:
                return True, ""

            latest_bucket = int(float(ts_vals.loc[closed_df.index[-1]]) // 3600)
            if latest_bucket != int(closed_hour_bucket):
                return True, ""

            closes = closed_df["close"].astype(float)
            ema26 = float(closes.ewm(span=26, adjust=False).mean().iloc[-1])
            row = closed_df.iloc[-1]
            o = float(row["open"])
            h = float(row["high"])
            l = float(row["low"])
            c = float(row["close"])
            rng = h - l
            is_buy = str(direction).upper() in ("BUY", "LONG")

            if is_buy:
                if c < ema26 * 0.9985:
                    return False, f"1H closed {c:.6g} below EMA26 {ema26:.6g}"
                if l < ema26 * 0.9955 and (c <= o or c < ema26):
                    return False, f"deep pierce low={l:.6g} without green close above EMA26 ({c:.6g} vs {o:.6g})"
                if rng > 0:
                    lwr = (c - l) / rng
                    if lwr < 0.45 or (c <= o and lwr < 0.55):
                        return False, f"weak 1H rejection LWR={lwr:.2f} (close={c:.6g} vs open={o:.6g})"
            else:
                if c > ema26 * 1.0015:
                    return False, f"1H closed {c:.6g} above EMA26 {ema26:.6g}"
                if h > ema26 * 1.0045 and (c >= o or c > ema26):
                    return False, f"deep pierce high={h:.6g} without red close below EMA26 ({c:.6g} vs {o:.6g})"
                if rng > 0:
                    uwr = (h - c) / rng
                    if uwr < 0.45 or (c >= o and uwr < 0.55):
                        return False, f"weak 1H rejection UWR={uwr:.2f} (close={c:.6g} vs open={o:.6g})"
            return True, ""
        except Exception as e:
            logger.debug(f"1H retest closed-candle check skipped for {clean_sym}: {e}")
            return True, ""

    async def sweep_expired_entry_orders(
        self,
        session: aiohttp.ClientSession,
        max_minutes: float = 30.0,
        pre_fetched_orders: list = None,
    ) -> set:
        """
        EXCHANGE-NATIVE 30-MIN ORDER SWEEPER:
        Directly queries Shark Exchange for ALL open orders across the account (or reuses pre_fetched_orders).
        Identifies any non-position entry limit orders created > 30 minutes ago
        and cancels them directly via DELETE /v1/order/delete-order.
        """
        cancelled_cids: set = set()
        if not self.is_configured() or not session:
            return cancelled_cids

        try:
            all_orders = pre_fetched_orders if pre_fetched_orders is not None else await self.get_open_orders(session)
            if not all_orders:
                self._sweep_first_seen.clear()
                return cancelled_cids

            now_utc = datetime.now(timezone.utc)
            night_active = is_night_maintenance_window(now_utc)
            active_track_keys = set()

            for o in all_orders:
                try:
                    # Skip POSITION bracket orders (SL/TP) — we ONLY sweep un-filled ENTRY orders
                    place_type = str(o.get("placeType") or "").upper()
                    is_reduce_only = bool(o.get("reduceOnly", False))
                    sub_type = str(o.get("subType") or "").upper()
                    order_type = str(o.get("type") or "").upper()

                    # NOTE: Never check linkType in ('ORDER_SL', 'ORDER_TP') here! Primary ENTRY limit orders submitted
                    # with an attached SL carry linkType='ORDER_SL'. Checking linkType caused sweeper to skip all entry orders!
                    if place_type == "POSITION" or is_reduce_only or sub_type in ("STOP_LOSS", "TAKE_PROFIT") or order_type in ("STOP_MARKET", "STOP_LIMIT", "STOP"):
                        continue

                    sym = clean_contract_symbol(
                        self.clean_sym(o) or o.get("symbol") or o.get("contractPair") or o.get("contractName") or ""
                    )
                    cid = o.get("clientOrderId")
                    if not cid and sym and sym in self._pending_entry_orders:
                        cid = self._pending_entry_orders[sym].get("clientOrderId")
                    oid = o.get("orderId") or o.get("id")
                    track_key = str(cid or oid or sym or id(o))
                    active_track_keys.add(track_key)

                    # Parse order creation time (handles numeric us/ms/s timestamps, ISO strings, and fallbacks)
                    order_time = None
                    raw_time = (
                        o.get("time") or o.get("createdAt") or o.get("createTime") or o.get("createdTime")
                        or o.get("timestamp") or o.get("created_at") or o.get("updateTime") or o.get("updatedAt")
                        or o.get("transactTime")
                    )
                    if raw_time is not None:
                        try:
                            raw_s = str(raw_time).strip()
                            if raw_s.replace(".", "", 1).isdigit():
                                ts_num = float(raw_s)
                                if ts_num > 1e14:  # Microseconds
                                    ts_num /= 1e6
                                elif ts_num > 1e11:  # Milliseconds
                                    ts_num /= 1000.0
                                order_time = datetime.fromtimestamp(ts_num, tz=timezone.utc)
                            else:
                                clean_t_str = raw_s.replace("Z", "+00:00").replace(" ", "T")
                                order_time = datetime.fromisoformat(clean_t_str)
                                if order_time.tzinfo is None:
                                    order_time = order_time.replace(tzinfo=timezone.utc)
                        except Exception as parse_err:
                            logger.debug(f"Order time parse error for raw {raw_time}: {parse_err}")

                    # Fallback 1: in-memory _pending_entry_orders placed_at timestamp
                    if order_time is None and sym and sym in self._pending_entry_orders:
                        p_ts = self._pending_entry_orders[sym].get("placed_at")
                        if p_ts:
                            try:
                                order_time = datetime.fromtimestamp(float(p_ts), tz=timezone.utc)
                            except Exception:
                                pass

                    # Fallback 2: state limit_placed_at / sent_at ONLY for matching active PENDING entry
                    st_exp = self._load_account_symbol_state(sym) if sym else None
                    if order_time is None and st_exp and st_exp.get("outcome", "PENDING") == "PENDING":
                        placed_str = st_exp.get("limit_placed_at") or st_exp.get("sent_at")
                        if placed_str:
                            try:
                                order_time = datetime.fromisoformat(str(placed_str).replace("Z", "+00:00"))
                                if order_time.tzinfo is None:
                                    order_time = order_time.replace(tzinfo=timezone.utc)
                            except Exception:
                                pass

                    # Fallback 3: in-memory first-seen clock so order still expires after max_minutes
                    if order_time is None:
                        if track_key not in self._sweep_first_seen:
                            self._sweep_first_seen[track_key] = now_utc
                            if track_key not in self._missing_ts_logged:
                                self._missing_ts_logged.add(track_key)
                                logger.warning(f"EXCHANGE SWEEPER: No creation timestamp on open entry order for {sym} (keys={list(o.keys())}); tracking from now.")
                        order_time = self._sweep_first_seen[track_key]

                    should_cancel = False
                    cancel_reason = ""
                    elapsed_mins = max(0.0, (now_utc - order_time).total_seconds() / 60.0)
                    order_expire_mins = float(max_minutes)

                    if night_active:
                        should_cancel = True
                        cancel_reason = "Night Maintenance Window (12:30 AM - 05:30 AM IST) — purging unfilled entry limit to prevent sleep-time fills."
                    else:
                        if (
                            st_exp
                            and st_exp.get("outcome", "PENDING") == "PENDING"
                            and not st_exp.get("tp1_hit")
                            and st_exp.get("limit_expire_mins")
                        ):
                            order_expire_mins = min(60.0, float(st_exp["limit_expire_mins"]))
                        if elapsed_mins >= order_expire_mins:
                            should_cancel = True
                            cancel_reason = f"Entry limit not filled within {int(order_expire_mins)} minutes."
                        else:
                            raw_outcome_u = str((st_exp or {}).get("outcome") or "PENDING").upper()
                            if (
                                st_exp
                                and raw_outcome_u not in ("PENDING", "OPEN", "")
                                and sym not in (getattr(self, "_known_live_positions", {}) or {})
                            ):
                                ord_side_s = str(o.get("side") or "").upper()
                                st_dir_s = str(st_exp.get("direction") or st_exp.get("signal") or "").upper()
                                dir_ok = (not ord_side_s) or (not st_dir_s) or (
                                    (ord_side_s in ("BUY", "LONG")) == (st_dir_s in ("BUY", "LONG"))
                                )
                                closed_after_ord = False
                                placed_match = False
                                c_raw = st_exp.get("closed_at") or st_exp.get("tp1_hit_at")
                                if c_raw:
                                    try:
                                        c_dt = datetime.fromisoformat(str(c_raw).replace("Z", "+00:00"))
                                        if c_dt.tzinfo is None:
                                            c_dt = c_dt.replace(tzinfo=timezone.utc)
                                        closed_after_ord = c_dt > (order_time + timedelta(seconds=15))
                                    except Exception:
                                        pass
                                p_raw = st_exp.get("limit_placed_at") or st_exp.get("sent_at")
                                if p_raw and dir_ok:
                                    try:
                                        p_dt = datetime.fromisoformat(str(p_raw).replace("Z", "+00:00"))
                                        if p_dt.tzinfo is None:
                                            p_dt = p_dt.replace(tzinfo=timezone.utc)
                                        placed_match = abs((p_dt - order_time).total_seconds()) <= 180.0
                                    except Exception:
                                        pass
                                if closed_after_ord or placed_match:
                                    should_cancel = True
                                    cancel_reason = (
                                        f"Parent signal already closed ({raw_outcome_u}) — "
                                        f"cancelled orphan unfilled entry limit at ₹0 loss."
                                    )

                            if (not should_cancel) and st_exp and raw_outcome_u == "PENDING" and elapsed_mins >= 1.0:
                                cur_mkt_o = float(o.get("curMarketPrice") or 0.0)
                                entry_o = float(st_exp.get("entry") or 0.0)
                                tp1_o = float(st_exp.get("tp1") or 0.0)
                                side_o = str(o.get("side") or st_exp.get("direction") or st_exp.get("signal") or "").upper()
                                if cur_mkt_o > 0 and entry_o > 0 and tp1_o > 0:
                                    if side_o in ("BUY", "LONG") and tp1_o > entry_o and (cur_mkt_o - entry_o) >= 0.85 * (tp1_o - entry_o):
                                        should_cancel = True
                                        cancel_reason = (
                                            f"Market already ran >=85% to TP1 ({cur_mkt_o:.6g} vs {tp1_o:.6g}) "
                                            f"before BUY limit filled — cancelled stale chase trap."
                                        )
                                    elif side_o in ("SELL", "SHORT") and tp1_o < entry_o and (entry_o - cur_mkt_o) >= 0.85 * (entry_o - tp1_o):
                                        should_cancel = True
                                        cancel_reason = (
                                            f"Market already ran >=85% to TP1 ({cur_mkt_o:.6g} vs {tp1_o:.6g}) "
                                            f"before SELL limit filled — cancelled stale chase trap."
                                        )

                        if not should_cancel:
                            pending_st = st_exp if (st_exp and st_exp.get("outcome", "PENDING") == "PENDING") else {}
                            meta_exp = {} if (st_exp and st_exp.get("outcome", "PENDING") != "PENDING") else (getattr(self, "_expected_trade_meta", {}).get(sym) or {})
                            uk_exp = str(
                                pending_st.get("unique_key")
                                or meta_exp.get("unique_key")
                                or pending_st.get("signal")
                                or ""
                            ).upper()
                            tf_exp = str(
                                pending_st.get("tf_label")
                                or pending_st.get("tf")
                                or meta_exp.get("tf")
                                or ""
                            ).upper()
                            is_1h_retest = (
                                ("RETEST" in uk_exp or "RETEST" in tf_exp)
                                and "4H" not in uk_exp
                                and tf_exp != "4H"
                                and ("1H" in uk_exp or tf_exp in ("1H", "1H_RETEST") or "EMA26_SUPPORTRETEST" in uk_exp or "EMA26_RESISTANCERETEST" in uk_exp)
                            )
                            if is_1h_retest and elapsed_mins >= 0.5:
                                order_hour_bucket = int(order_time.timestamp() // 3600)
                                now_hour_bucket = int(now_utc.timestamp() // 3600)
                                if now_hour_bucket > order_hour_bucket:
                                    hour_chk_key = f"{sym}_1h_retest_ok_{order_hour_bucket}_{now_hour_bucket}"
                                    heal_lock_map = getattr(self, "_tp_sl_heal_lock", {})
                                    if not heal_lock_map.get(hour_chk_key):
                                        ord_dir = str(
                                            o.get("side")
                                            or pending_st.get("direction")
                                            or pending_st.get("signal")
                                            or meta_exp.get("direction")
                                            or "BUY"
                                        ).upper()
                                        still_ok, bad_reason = await self._check_1h_retest_candle_still_valid(
                                            session, sym, ord_dir, now_hour_bucket - 1
                                        )
                                        if still_ok:
                                            heal_lock_map[hour_chk_key] = True
                                        else:
                                            should_cancel = True
                                            cancel_reason = (
                                                f"Closed 1H candle failed EMA26 rejection ({bad_reason}) — "
                                                f"cancelled before late fill."
                                            )

                    if should_cancel:
                        del_param = {"clientOrderId": str(cid)} if cid else ({"orderId": str(oid)} if oid else None)
                        if del_param:
                            st_code, res = await self.shark_delete(session, "/v1/order/delete-order", del_param)
                            if st_code in (200, 201):
                                if cid:
                                    cancelled_cids.add(str(cid))
                                log_tag = "NIGHT PURGE" if night_active else f"Age: {elapsed_mins:.1f} mins >= {order_expire_mins:.0f} mins"
                                logger.info(f"EXCHANGE SWEEPER: Cancelled entry order {del_param} for {sym} ({log_tag})")
                                self._pending_entry_orders.pop(sym, None)
                                self._session_active_symbols.pop(sym, None)
                                self._sweep_first_seen.pop(track_key, None)
                                if self.account_id is not None and st_exp and not st_exp.get("tp1_hit"):
                                    cancel_dir = str(o.get("side") or st_exp.get("direction") or "BUY").upper()
                                    if cancel_dir in ("LONG", "BUY"):
                                        cancel_dir = "BUY"
                                    elif cancel_dir in ("SHORT", "SELL"):
                                        cancel_dir = "SELL"
                                    self._persist_account_trade_state(sym, cancel_dir, "cancelled")
                                    self._audit("cancel", "cancelled", cancel_reason, symbol=sym, signal=cancel_dir)
                                if self._can_mutate_global_state():
                                    try:
                                        from state import release_unfilled_cooldowns, update_latest_shark_state
                                        if st_exp and st_exp.get("outcome", "PENDING") == "PENDING" and not st_exp.get("tp1_hit"):
                                            update_latest_shark_state(sym, {"outcome": "CANCELLED_UNFILLED"})
                                        release_unfilled_cooldowns(sym)
                                    except Exception:
                                        pass
                                hdr = "NIGHT MAINTENANCE LIMIT PURGE" if night_active else f"{int(order_expire_mins)}-MIN LIMIT EXPIRATION"
                                msg = (
                                    f"⏳ <b>SHARK AUTO-ORDER EXPIRED & CANCELLED ({hdr})</b>\n\n"
                                    f"<b>Asset:</b> {sym}\n"
                                    f"<b>Status:</b> {cancel_reason}\n"
                                    f"<b>Action:</b> ✅ Order cancelled directly on exchange with ₹0 INR loss."
                                )
                                await self.send_alert(msg)
                            else:
                                logger.warning(f"EXCHANGE SWEEPER: Shark returned {st_code} when cancelling {del_param} for {sym}: {res}")
                        else:
                            logger.warning(f"EXCHANGE SWEEPER: Expired entry order for {sym} missing clientOrderId/orderId (keys={list(o.keys())})")
                except Exception as o_err:
                    logger.error(f"Error sweeping individual entry order {o.get('symbol') or o.get('clientOrderId')}: {o_err}")
                    await self._alert_critical_worker_error("sweep_order", "sweep_expired_entry_orders[order]", o_err)

            # Prune disappeared orders from first-seen tracker
            for k_old in list(self._sweep_first_seen.keys()):
                if k_old not in active_track_keys:
                    self._sweep_first_seen.pop(k_old, None)
        except Exception as e:
            logger.error(f"Error in sweep_expired_entry_orders: {e}")
            await self._alert_critical_worker_error("sweep_outer", "sweep_expired_entry_orders", e)
        return cancelled_cids

    @staticmethod
    def _is_sl_at_breakeven(direction: str, sl_price: float, entry_price: float) -> bool:
        """Returns True if this account's live exchange SL is already at or beyond Entry (0.05% tick tolerance)."""
        if sl_price <= 0 or entry_price <= 0:
            return False
        if direction == "BUY":
            return sl_price >= entry_price * 0.9995
        return sl_price <= entry_price * 1.0005

    def _has_trailed_or_be_sl(
        self,
        sym: str,
        direction: str,
        entry_price: float,
        live_sl_p: float,
        st_entry: dict | None,
    ) -> bool:
        """True once SL has moved to breakeven or continuation-trail profit so TP1 never shrinks to BE noise."""
        st_be_or_trailed = bool(
            st_entry and (
                st_entry.get("be_hit")
                or st_entry.get("be_hit_time_shield")
                or st_entry.get("night_be_locked")
                or st_entry.get("continuation_trailed")
                or st_entry.get("tp1_hit")
                or (st_entry.get("trail_stage") or 0) > 0
            )
        )
        return bool(
            st_be_or_trailed
            or self._is_sl_at_breakeven(direction, live_sl_p, entry_price)
            or self._tp_sl_heal_lock.get(sym + "_continuation_trail")
            or self._tp_sl_heal_lock.get(sym + "_shock_be")
            or self._tp_sl_heal_lock.get(sym + "_auto_be")
            or self._tp_sl_heal_lock.get(sym + "_night_be")
        )

    async def _apply_breakeven_shield(
        self,
        session: aiohttp.ClientSession,
        sym: str,
        direction: str,
        entry_price: float,
        live_sl_order_p: float,
        pos_qty_abs: float,
        state_entry: dict | None,
        lock_suffix: str,
        buf_pct: float,
        state_updates: dict,
        sl_orders: list,
        alert_msg: str | None = None,
    ) -> tuple[bool, float, list]:
        """Moves live SL to fee-buffered breakeven once per lock cooldown and refreshes this account's SL orders."""
        if self._is_sl_at_breakeven(direction, live_sl_order_p, entry_price):
            return False, live_sl_order_p, sl_orders
        if state_entry and (state_entry.get("tp1_hit") or (state_entry.get("trail_stage") or 0) > 0):
            return False, live_sl_order_p, sl_orders
        if time.time() - self._tp_sl_heal_lock.get(sym + lock_suffix, 0) <= 120:
            return False, live_sl_order_p, sl_orders

        be_mult = (1.0 + buf_pct) if direction == "BUY" else (1.0 - buf_pct)
        be_sl = round_price(sym, entry_price * be_mult)
        if not await self.modify_stop_loss(session, sym, direction, be_sl, pos_qty_abs, is_trailed=True):
            return False, live_sl_order_p, sl_orders

        self._tp_sl_heal_lock[sym + lock_suffix] = time.time()
        updates = dict(state_updates)
        updates["cur_sl"] = be_sl
        if self.account_id is not None:
            self._persist_account_trade_state(
                sym, direction, "open",
                cur_sl=be_sl,
                quantity=pos_qty_abs,
                be_hit=True,
                chop_be_locked=bool(updates.get("chop_be_locked")),
            )
        if self._can_mutate_global_state():
            from state import update_latest_shark_state
            update_latest_shark_state(sym, updates)
        if state_entry is not None:
            state_entry.update(updates)
        fresh_sl_orders = [{"placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": be_sl, "quantity": pos_qty_abs}]
        if alert_msg:
            await self.send_alert(alert_msg.format(be_sl=format_price(be_sl)))
        return True, be_sl, fresh_sl_orders

    async def sync_and_manage_live_orders(self, session: aiohttp.ClientSession) -> None:
        """
        UNIFIED LIVE EXCHANGE LIFECYCLE MONITOR:
        1. Fetches live positions & orders ONCE per cycle (zero redundant open-orders hits).
        2. Sweeps expired entry limit orders (> 30 min) using the fetched orders snapshot.
        3. Monitors live positions & TP order counts to trigger step-trailing SL on genuine TP hits.
        4. Auto-heals missing Stop-Loss or missing TP limit orders on Shark Exchange.
        """
        if not self.is_configured() or not session:
            return

        from state import get_latest_symbol_state

        try:
            # Always start monitor cycle with fresh exchange snapshot
            self._invalidate_order_caches()

            # 1. Fetch live positions and orders ONCE concurrently
            positions, all_orders = await asyncio.gather(
                self.get_open_positions(session),
                self.get_open_orders(session),
            )

            if not self._last_positions_fetch_ok or not self._last_orders_fetch_ok:
                fail_cnt = int(getattr(self, "_consec_api_fail_count", 0)) + 1
                self._consec_api_fail_count = fail_cnt
                logger.warning(
                    f"sync_and_manage_live_orders: API query failed (positions_ok={self._last_positions_fetch_ok}, "
                    f"orders_ok={self._last_orders_fetch_ok}, streak={fail_cnt}). Skipping iteration to protect state integrity."
                )
                if fail_cnt >= 12:
                    await self._alert_critical_worker_error(
                        f"api_blind_{self.name}",
                        "Shark API Blindness Watchdog",
                        RuntimeError(
                            f"{fail_cnt} consecutive sync cycles failed "
                            f"(positions_ok={self._last_positions_fetch_ok}, orders_ok={self._last_orders_fetch_ok})"
                        ),
                    )
                return
            self._consec_api_fail_count = 0

            self._last_sync_at = time.monotonic()

            # 2. Sweep expired entry orders using already-fetched orders (no duplicate GET)
            if all_orders:
                swept_cids = await self.sweep_expired_entry_orders(session, max_minutes=30.0, pre_fetched_orders=all_orders)
                if swept_cids:
                    all_orders = [o for o in all_orders if str(o.get("clientOrderId") or "") not in swept_cids]

            self._was_idle = (not positions and not all_orders and not self._known_live_positions)

            # Sync local in-memory active symbols with live exchange positions + open orders + recent local entries
            live_syms = {clean_contract_symbol(self.clean_sym(p)) for p in positions}
            entry_syms = {clean_contract_symbol(self.clean_sym(o)) for o in all_orders if not o.get("reduceOnly") and o.get("placeType") != "POSITION"}
            live_syms.discard("")
            entry_syms.discard("")

            now_ts = time.time()
            for s_live in (live_syms | entry_syms):
                if s_live not in self._session_active_symbols:
                    self._session_active_symbols[s_live] = now_ts
            for s_open_pos in live_syms:
                self._pending_entry_orders.pop(s_open_pos, None)
            # Prune symbols older than 120s that are no longer in positions or entry orders
            for s_local, ts_val in list(self._session_active_symbols.items()):
                if s_local not in live_syms and s_local not in entry_syms and (now_ts - ts_val >= 120.0):
                    self._session_active_symbols.pop(s_local, None)

            # Detect entry LIMIT orders silently cancelled/rejected by Shark Exchange matching engine
            for s_pend, p_meta in list(self._pending_entry_orders.items()):
                placed_at = float((p_meta or {}).get("placed_at") or 0.0)
                if (
                    placed_at > 0
                    and (now_ts - placed_at) >= 20.0
                    and s_pend not in live_syms
                    and s_pend not in entry_syms
                    and s_pend not in self._known_live_positions
                ):
                    ex_ord_status = ""
                    pend_cid = str((p_meta or {}).get("clientOrderId") or "").strip()
                    pend_oid = str((p_meta or {}).get("orderId") or "").strip()
                    ord_q = {"clientOrderId": pend_cid} if pend_cid else ({"orderId": pend_oid} if pend_oid else None)
                    if ord_q and (isinstance(session, aiohttp.ClientSession) or hasattr(self.shark_get, "assert_awaited")):
                        try:
                            st_v, d_v = await self.shark_get(session, "/v1/order", ord_q)
                            if st_v == 200 and isinstance(d_v, dict):
                                o_v = d_v.get("data") if isinstance(d_v.get("data"), dict) else d_v
                                ex_ord_status = str(o_v.get("status") or "").upper()
                        except Exception:
                            pass
                    if ex_ord_status in ("FILLED", "PARTIALLY_FILLED"):
                        self._pending_entry_orders.pop(s_pend, None)
                        logger.info(f"✅ Entry order for {s_pend} confirmed {ex_ord_status} on Shark; cleared pending tracker without false cancel.")
                        continue
                    if ex_ord_status in ("NEW", "OPEN", "PENDING", "UNTRIGGERED"):
                        logger.debug(f"Entry order for {s_pend} still {ex_ord_status} on Shark; keeping pending.")
                        continue
                    self._pending_entry_orders.pop(s_pend, None)
                    self._session_active_symbols.pop(s_pend, None)
                    self._expected_trade_meta.pop(s_pend, None)
                    status_tag = f" ({ex_ord_status})" if ex_ord_status else ""
                    if self.account_id is not None:
                        try:
                            self._persist_account_trade_state(s_pend, str(p_meta.get("side") or "BUY"), "cancelled")
                        except Exception:
                            pass
                    if self._can_mutate_global_state():
                        try:
                            from state import release_unfilled_cooldowns, update_latest_shark_state
                            st_pend = get_latest_symbol_state(s_pend)
                            if st_pend and str(st_pend.get("outcome") or "PENDING").upper() == "PENDING" and not st_pend.get("limit_filled") and not st_pend.get("tp1_hit"):
                                update_latest_shark_state(s_pend, {"outcome": "CANCELLED_EXCHANGE"})
                            release_unfilled_cooldowns(s_pend)
                        except Exception:
                            pass
                    logger.warning(f"⚠️ EXCHANGE AUTO-CANCEL DETECTED{status_tag}: {s_pend} entry order {p_meta.get('orderId')} disappeared unfilled from Shark.")
                    await self.send_alert(
                        f"⚠️ <b>SHARK ORDER CANCELLED BY EXCHANGE{status_tag}</b>\n\n"
                        f"<b>Asset:</b> {s_pend} [{p_meta.get('side', '?')}]\n"
                        f"<b>Order ID:</b> <code>{p_meta.get('orderId', '?')}</code> | <b>Price:</b> {p_meta.get('price', '?')}\n"
                        f"<i>Order was cancelled/rejected{status_tag.lower()} on Shark before filling; slot released.</i>"
                    )

            if not positions and not all_orders and not self._known_live_positions:
                if getattr(self, "_monitor_manual_close", False) and self.__dict__.get("_manual_close_probe_queue"):
                    await self._check_manual_close_probes(session)
                return

            orders_by_sym = {}
            for o in all_orders:
                s = clean_contract_symbol(self.clean_sym(o))
                if s not in orders_by_sym:
                    orders_by_sym[s] = []
                orders_by_sym[s].append(o)

            # REAL LIVE POSITION CLOSE MONITOR & NOTIFICATION
            prev_live_map = dict(self._known_live_positions)
            prev_orders_map = {
                k: list(v) for k, v in (self.__dict__.get("_known_open_orders_by_sym") or {}).items()
            }
            current_syms = {clean_contract_symbol(self.clean_sym(p)) for p in positions if clean_contract_symbol(self.clean_sym(p))}
            just_closed = set(prev_live_map.keys()) - current_syms
            closed_matches_by_sym = {}
            if just_closed:
                for c_sym_done in just_closed:
                    self._reset_symbol_locks(c_sym_done)
                    self._pending_entry_orders.pop(c_sym_done, None)
                    self._expected_trade_meta.pop(c_sym_done, None)
                    self._recent_closed_ts[c_sym_done] = time.time()
                st_cl, closed_raw = await self.shark_get(session, "/v1/positions/CLOSED")
                closed_list = (
                    closed_raw if isinstance(closed_raw, list)
                    else (closed_raw.get("data") or closed_raw.get("positions") or [] if isinstance(closed_raw, dict) else [])
                )
                if st_cl == 200 and isinstance(closed_list, list):
                    for c_sym in just_closed:
                        matched = next((cp for cp in closed_list if clean_contract_symbol(self.clean_sym(cp)) == c_sym), None)
                        if matched:
                            closed_matches_by_sym[c_sym] = matched
                        pos_id = str(matched.get("positionId") or matched.get("id") or "") if matched else ""
                        if not matched and self.account_id is not None:
                            st_fb = self._load_account_symbol_state(c_sym)
                            if st_fb:
                                fb_dir = str(st_fb.get("direction") or st_fb.get("signal") or "BUY").upper()
                                self._persist_account_trade_state(c_sym, fb_dir, "closed")
                        if matched and pos_id not in self._notified_closed_ids:
                            self._notified_closed_ids.add(pos_id)
                            pnl_inr = float(matched.get("realizedProfitInMarginAsset") or 0.0)
                            pnl_usd = float(matched.get("realizedProfit") or 0.0)
                            pos_dir = str(matched.get("positionType") or "SHORT").upper()
                            entry_p = float(matched.get("entryPrice") or 0.0)
                            qty = abs(float(matched.get("quantity") or matched.get("positionAmount") or 0.0))
                            st_sym = self._load_account_symbol_state(c_sym)
                            tp1_was_hit = bool(st_sym and st_sym.get("tp1_hit"))
                            tp2_was_hit = bool(st_sym and st_sym.get("tp2_hit"))
                            be_shield_hit = bool(st_sym and (st_sym.get("be_hit_time_shield") or st_sym.get("be_hit")))
                            self._persist_account_trade_state(
                                c_sym,
                                pos_dir,
                                "closed",
                                realized_pnl_inr=pnl_inr,
                                entry_price=entry_p,
                                quantity=qty,
                            )
                            self._audit(
                                "close",
                                "closed",
                                f"Closed {c_sym} [{pos_dir}] PnL=₹{pnl_inr:,.2f}",
                                symbol=c_sym,
                                signal=pos_dir,
                            )
                            is_trailed_tp = bool(st_sym and st_sym.get("continuation_trailed"))
                            is_any_trailed_close = bool(is_trailed_tp or (st_sym and st_sym.get("full_trail_armed")))
                            trail_suffix = " (TRAILED TARGET)" if is_trailed_tp else ""

                            pnl_note = ""
                            is_chop_cash_locked = bool(st_sym and st_sym.get("chop_be_locked"))
                            init_sl_chk = float((st_sym or {}).get("initial_sl") or 0.0)
                            risk_cls = classify_closed_position_risk(
                                pnl_inr=pnl_inr,
                                entry_price=entry_p,
                                qty=qty,
                                usd_inr_rate=self.usd_inr_rate,
                                initial_sl=init_sl_chk,
                                tp1_hit=tp1_was_hit,
                                tp2_hit=tp2_was_hit,
                                is_chop_cash_locked=is_chop_cash_locked,
                                is_continuation_trailed=is_any_trailed_close,
                            )
                            bucket = risk_cls["bucket"]
                            closed_outcome_tag = risk_cls["outcome_tag"]
                            is_sl_outcome = risk_cls["is_sl_outcome"]
                            is_pure_sl = risk_cls["is_pure_sl"]
                            cb_neutral = risk_cls["cb_neutral"]
                            if bucket == "WIN":
                                status_txt = f"🎯 <b>REAL LIVE TRADE: 100% TAKE PROFIT HIT{trail_suffix} ✅</b>"
                                if is_trailed_tp:
                                    pnl_note = f"\n🚀 <i>100% full position closed at trailed Target! Net Profit: +₹{pnl_inr:,.2f} INR.</i>"
                            elif bucket == "TRAIL_LOCK":
                                status_txt = "🛡️ <b>REAL LIVE TRADE: NEXT-TRAIL PROFIT LOCK CUT (+Profit Kept) 💰</b>"
                                pnl_note = "\n🛡️ <i>Trailed profit cut after BE: skipped from 3h SL cooldown and CB SL streak; same coin remains open for next valid setup.</i>"
                            elif bucket == "CHOP_LOCK":
                                status_txt = "🛡️ <b>REAL LIVE TRADE: CHOP CASH-LOCK EXIT (+0.22% LOCKED) 💰</b>"
                            elif bucket == "BE":
                                status_txt = "🛡️ <b>REAL LIVE TRADE: BREAKEVEN EXIT (CTC) 🤝</b>"
                            else:
                                status_txt = "🛑 <b>REAL LIVE TRADE: STOP-LOSS HIT ❌</b>"

                            # RISK CIRCUIT BREAKER & STATE CLOSE: strictly driven by Primary non-tenant account only
                            if self._can_mutate_global_state():
                                try:
                                    from state import update_latest_shark_state
                                    close_st_updates = {"outcome": closed_outcome_tag}
                                    if closed_outcome_tag == "SHARK_WIN":
                                        close_st_updates["tp1_hit"] = True
                                        close_st_updates["tp2_hit"] = True
                                    update_latest_shark_state(c_sym, close_st_updates)
                                except Exception:
                                    pass
                                from state import record_trade_result, set_post_sl_cooldown
                                if is_pure_sl:
                                    set_post_sl_cooldown(c_sym, pos_dir)
                                if not cb_neutral:
                                    cb_triggered, cb_state = record_trade_result(
                                        is_sl=is_sl_outcome, symbol=c_sym, pnl=pnl_inr,
                                        pause_minutes=120, max_consecutive_sl=5,
                                    )
                                    if cb_triggered:
                                        from telegram_bot import send_circuit_breaker_alert
                                        await send_circuit_breaker_alert(
                                            cb_state["paused_until"],
                                            cb_state["consecutive_sl_count"],
                                            c_sym,
                                            pause_minutes=120,
                                        )

                            sign = "+" if pnl_inr >= 0 else ""
                            alert_msg = (
                                f"{status_txt}\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                                f"<b>Asset:</b> {c_sym} [{pos_dir}]\n"
                                f"<b>Entry Price:</b> ${entry_p}\n"
                                f"<b>Quantity:</b> {qty}\n"
                                f"<b>Total Position PnL:</b> <b>{sign}₹{pnl_inr:,.2f} INR</b> ({sign}${pnl_usd:.2f} USDT)\n"
                                f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                                f"<i>Broker Position Closed on Shark Exchange</i>{pnl_note}"
                            )
                            try:
                                await self.send_alert(alert_msg)
                            except Exception as e_alert:
                                logger.error(f"Failed to send close alert for {c_sym}: {e_alert}")
                        self._known_live_positions.pop(c_sym, None)

            if getattr(self, "_monitor_manual_close", False):
                if just_closed:
                    probe_q = self.__dict__.setdefault("_manual_close_probe_queue", {})
                    for c_sym_m in just_closed:
                        prev_p_m = prev_live_map.get(c_sym_m)
                        matched_m = closed_matches_by_sym.get(c_sym_m)
                        pid_m = str((matched_m or prev_p_m or {}).get("positionId") or (matched_m or prev_p_m or {}).get("id") or "").strip()
                        if not self._is_bot_initiated_close(c_sym_m, pid_m):
                            probe_q[c_sym_m] = {
                                "prev_pos": prev_p_m,
                                "prev_orders": prev_orders_map.get(c_sym_m, []),
                                "closed_row": matched_m,
                                "attempts": 0,
                                "queued_ts": time.time(),
                            }
                if self.__dict__.get("_manual_close_probe_queue"):
                    await self._check_manual_close_probes(session)
            
            prev_known_snapshot = dict(self._known_live_positions)
            self._known_live_positions = {clean_contract_symbol(self.clean_sym(p)): p for p in positions if clean_contract_symbol(self.clean_sym(p))}
            self._known_open_orders_by_sym = {s: list(v) for s, v in orders_by_sym.items()}

            # SAFETY SHIELD: Clean up any orphan position-bound orders if position is already closed
            for s_ord, ord_list in orders_by_sym.items():
                if s_ord and s_ord not in live_syms:
                    for o_orph in ord_list:
                        if o_orph.get("placeType") == "POSITION" or o_orph.get("reduceOnly"):
                            cid = o_orph.get("clientOrderId")
                            if cid:
                                logger.info(f"Purging orphan position-bound order for closed symbol {s_ord}: {cid}")
                                await self.shark_delete(session, "/v1/order/delete-order", {"clientOrderId": str(cid)})

            for pos in positions:
                sym = clean_contract_symbol(self.clean_sym(pos))
                if not sym:
                    continue

                entry_price = float(pos.get("entryPrice") or pos.get("avgPrice") or 0)
                pos_qty     = float(pos.get("quantity")   or pos.get("positionAmount") or pos.get("amount") or 0)

                # Load state entry early for fallback entry price and metadata (per-tenant DB first)
                state_entry = self._load_account_symbol_state(sym)

                if entry_price <= 0:
                    pos_sz = abs(float(pos.get("positionSize") or pos.get("size") or 0))
                    pos_amt = abs(pos_qty)
                    if pos_sz > 0 and pos_amt > 0:
                        entry_price = round(pos_sz / pos_amt, 6)
                    elif state_entry:
                        entry_price = float(state_entry.get("entry_price") or state_entry.get("price") or 0)
                
                # Authoritative direction detection: Exchange position fields > Qty sign > State fallback
                pos_dir_raw = str(pos.get("positionType") or pos.get("positionSide") or pos.get("side") or pos.get("type") or "").upper()
                if pos_dir_raw in ("LONG", "BUY"):
                    direction = "BUY"
                elif pos_dir_raw in ("SHORT", "SELL"):
                    direction = "SELL"
                elif pos_qty < 0:
                    direction = "SELL"
                elif pos_qty > 0:
                    direction = "BUY"
                else:
                    st_heal = state_entry or get_latest_symbol_state(sym)
                    st_sig = str(st_heal.get("direction") or st_heal.get("signal") or "").upper()
                    direction = "SELL" if st_sig in ("SHORT", "SELL") else "BUY"

                if await self._report_direction_mismatch_if_needed(
                    session,
                    sym,
                    direction,
                    entry_price,
                    abs(pos_qty),
                    prev_known_snapshot.get(sym),
                    getattr(self, "_expected_trade_meta", {}).get(sym) or state_entry,
                ):
                    continue

                # Enforce strict direction isolation + pre-commit _expected_trade_meta + per-account risk cache
                state_entry = self._load_direction_matched_state(sym, direction)
                if state_entry is not None and entry_price > 0:
                    self._record_initial_risk_snapshot(sym, direction, entry_price, state_entry=state_entry)
                elif state_entry is None:
                    state_entry = self._get_cached_setup_state(sym, direction)

                if entry_price <= 0 or pos_qty == 0:
                    continue

                if (time.time() - float(self._tp_sl_heal_lock.get(sym + "_market_placing") or 0.0)) < 15.0:
                    continue

                sym_orders = orders_by_sym.get(sym, [])

                # Check 20-Hour Position Timeout and 12-Hour Stale Runner on Real Exchange
                now_utc = datetime.now(timezone.utc)
                pos_time = None
                raw_pos_t = pos.get("createdAt") or pos.get("time") or (state_entry.get("limit_filled_at") if state_entry else None) or (state_entry.get("created_at") if state_entry else None)
                if raw_pos_t:
                    try:
                        raw_s = str(raw_pos_t).strip().replace("Z", "+00:00").replace(" ", "T")
                        if raw_s.replace(".", "", 1).isdigit():
                            ts_n = float(raw_s)
                            if ts_n > 1e11: ts_n /= 1000.0
                            pos_time = datetime.fromtimestamp(ts_n, tz=timezone.utc)
                        else:
                            pos_time = datetime.fromisoformat(raw_s)
                            if pos_time.tzinfo is None: pos_time = pos_time.replace(tzinfo=timezone.utc)
                    except Exception:
                        pass
                if state_entry is None:
                    state_entry = self._recover_immutable_setup_for_secondary(sym, direction, pos_time, entry_price)

                # 1. 20-Hour Position Timeout
                if pos_time and (now_utc - pos_time).total_seconds() >= 20 * 3600:
                    logger.warning(f"⏱️ 20-Hour Timeout reached for {sym} on Shark Exchange. Squaring off position at market.")
                    await self.close_position_market(session, sym, reason="20-HOUR TIMEOUT")
                    continue

                # 2. 12-Hour Stale Runner Rule (if TP1 was hit > 12 hours ago)
                if state_entry and state_entry.get("tp1_hit") and state_entry.get("tp1_hit_at"):
                    try:
                        tp1_t = datetime.fromisoformat(str(state_entry.get("tp1_hit_at")).replace("Z", "+00:00"))
                        if tp1_t.tzinfo is None: tp1_t = tp1_t.replace(tzinfo=timezone.utc)
                        if (now_utc - tp1_t).total_seconds() >= 12 * 3600:
                            logger.warning(f"⏳ 12-Hour Stale Runner reached for {sym} on Shark Exchange. Squaring off runner at market.")
                            await self.close_position_market(session, sym, reason="12-HR STALE RUNNER")
                            continue
                    except Exception:
                        pass

                # Count TP & SL orders (Native position brackets & reduceOnly position limits)
                tp_orders = _extract_tp_orders(sym_orders)
                sl_orders = _extract_sl_orders(sym_orders)
                tp_qty_field = float(pos.get("takeProfitOrdersQty") or 0)
                current_tp_count = len(tp_orders)

                # Always define pos_qty_abs and live mark_p here to avoid UnboundLocalError in SL/TP guard sections
                pos_qty_abs = abs(pos_qty)

                mark_p = 0.0
                for o_m in sym_orders:
                    mp_cand = float(o_m.get("curMarketPrice") or 0)
                    if mp_cand > 0:
                        mark_p = mp_cand
                        break
                if mark_p <= 0:
                    try:
                        from web_dashboard import fetch_live_market_price
                        mark_p = await fetch_live_market_price(session, sym)
                    except Exception:
                        pass
                if mark_p <= 0:
                    mark_p = float(pos.get("markPrice") or pos.get("lastPrice") or entry_price)

                # 3. 2-Hour Time Shield: DISABLED per user directive
                # Previously, moving SL to Breakeven after 2 hours suffocated 1H/4H swing positions before they had time to reach TP1.
                # Now, structural SL (below swing low / EMA 26) is kept intact until TP1 (70%) is genuinely hit!

                # State entry already loaded & direction-validated after live position direction check

                # Seed cache on first run
                is_first_run = sym not in self._tp_order_count_cache
                if is_first_run:
                    self._tp_order_count_cache[sym] = current_tp_count
                    prev_tp_count = current_tp_count
                    logger.info(f"TP Monitor [INIT]: {sym} seeded cleanly at {current_tp_count} TPs live.")

                    # SL Protection on reboot/startup: ensure SL is moved ONLY if state explicitly recorded TP1 hit
                    if pos_qty_abs > 0 and state_entry and state_entry.get("tp1_hit"):
                        target_sl = float(state_entry.get("initial_sl") or entry_price)
                        if (direction == "BUY" and target_sl <= entry_price) or (direction == "SELL" and target_sl >= entry_price):
                            logger.info(f"TP Monitor [INIT]: {sym} TP1 hit in state. Ensuring SL is at CTC ({target_sl}) on exchange.")
                            await self.modify_stop_loss(session, sym, direction, target_sl, pos_qty_abs, is_trailed=True)
                else:
                    prev_tp_count = self._tp_order_count_cache[sym]

                tps_hit = max(0, prev_tp_count - current_tp_count)

                # Load TP prices from state (ignoring stale opposite-direction entries) or cached target
                tp1 = tp2 = tp3 = None
                is_cont_trailed = bool(state_entry and state_entry.get("continuation_trailed"))
                cached_tp1 = None if is_cont_trailed else self._tp_sl_heal_lock.get(sym + "_enforced_tp1")
                if cached_tp1:
                    tp1 = tp2 = tp3 = cached_tp1
                elif state_entry:
                    st_sig = str(state_entry.get("direction") or state_entry.get("signal") or "").upper()
                    st_dir_ok = (not st_sig) or ((st_sig in ("BUY", "LONG")) == (direction == "BUY"))
                    if st_dir_ok:
                        tp1 = state_entry.get("tp1")
                        tp2 = state_entry.get("tp2")
                        tp3 = state_entry.get("tp3")
                if not tp1 and tp_orders and entry_price > 0:
                    tp_cands = [float(o.get("price") or 0) for o in tp_orders if float(o.get("price") or 0) > 0]
                    if direction == "BUY":
                        tp_dir_cands = [p for p in tp_cands if p > entry_price]
                        if tp_dir_cands:
                            tp1 = tp2 = tp3 = min(tp_dir_cands)
                    else:
                        tp_dir_cands = [p for p in tp_cands if p < entry_price]
                        if tp_dir_cands:
                            tp1 = tp2 = tp3 = max(tp_dir_cands)

                live_sl_order_p = _order_sl_price(sl_orders[0]) if sl_orders else 0
                orig_sl_stored, risk_step, orig_risk_step, be_risk_step, sl_already_protected = self._resolve_position_risk_baseline(
                    sym, direction, entry_price, live_sl_order_p, state_entry, tp1=tp1
                )
                self._record_initial_risk_snapshot(
                    sym,
                    direction,
                    entry_price,
                    initial_sl=live_sl_order_p if not sl_already_protected else 0.0,
                    tp1=tp1 or 0.0,
                    state_entry=state_entry,
                )

                # Anti-Shock Breakeven Shield: protect opposing open altcoin winners >= +0.7R when BTC shocks
                if pos_qty_abs > 0 and sl_orders and mark_p > 0:
                    try:
                        from indicators import get_btc_shock_context
                        from market_cache import is_commodity_symbol, is_stock_symbol
                        shock_ctx = get_btc_shock_context()
                        if (
                            shock_ctx.get("active")
                            and shock_ctx.get("direction")
                            and shock_ctx.get("direction") != direction
                            and not is_commodity_symbol(sym)
                            and not is_stock_symbol(sym)
                        ):
                            reached_shock_be = (
                                (direction == "BUY" and mark_p >= entry_price + 0.70 * risk_step)
                                or (direction == "SELL" and mark_p <= entry_price - 0.70 * risk_step)
                            )
                            if reached_shock_be:
                                if not self._is_sl_at_breakeven(direction, live_sl_order_p, entry_price):
                                    logger.warning(f"🛡️ ANTI-SHOCK BE SHIELD: BTC shocked {shock_ctx.get('direction')} while {sym} [{direction}] >= +0.7R -> moving SL to BE")
                                _, live_sl_order_p, sl_orders = await self._apply_breakeven_shield(
                                    session, sym, direction, entry_price, live_sl_order_p, pos_qty_abs,
                                    state_entry, "_shock_be", 0.0005, {"be_hit_time_shield": True}, sl_orders,
                                )
                    except Exception as e_sbe:
                        logger.debug(f"Anti-shock BE check error for {sym}: {e_sbe}")

                # 1:1+ Full-Trail Engine (runs first so sharp +1.25R+ surges jump straight to >=1:1 in 1 SL update)
                full_trail_locked_this_tick = False
                uk_ft = str((state_entry or {}).get("unique_key") or "")
                implied_tp_r_ft = (
                    (abs(float(tp1) - entry_price) / be_risk_step)
                    if (tp1 and entry_price > 0 and be_risk_step > 0)
                    else 0.0
                )
                is_full_trail_pos = bool(
                    (state_entry or {}).get("full_trail_mode")
                    or "3M_BTC_SCALP" in uk_ft
                    or float((state_entry or {}).get("target_r") or 0.0) >= 1.35
                    or implied_tp_r_ft >= 1.35
                )
                if is_full_trail_pos and pos_qty_abs > 0 and sl_orders and mark_p > 0 and be_risk_step > 0:
                    try:
                        from indicators import (
                            FULL_TRAIL_DEFAULT_LOCK_R,
                            FULL_TRAIL_DEFAULT_TRIGGER_R,
                            compute_full_trail_step_sl,
                            is_choppy_adx_regime,
                            resolve_full_trail_gap_r,
                        )
                        from market_cache import (
                            get_btc_sweep_reversal_context,
                            get_symbol_1h_adx_snapshot,
                            is_commodity_symbol,
                            is_stock_symbol,
                        )
                        adx1_ft_cur, adx1_ft_prev = get_symbol_1h_adx_snapshot(sym)
                        chop_ft = (
                            bool(state_entry["is_choppy_entry"])
                            if (adx1_ft_cur is None and state_entry and state_entry.get("is_choppy_entry") is not None)
                            else is_choppy_adx_regime(
                                adx1=adx1_ft_cur,
                                adx1_prev=adx1_ft_prev,
                                entry_adx=(state_entry or {}).get("entry_adx"),
                            )
                        )
                        trig_r_ft = float((state_entry or {}).get("trail_trigger_r") or FULL_TRAIL_DEFAULT_TRIGGER_R)
                        lock_r_ft = float((state_entry or {}).get("trail_lock_r") or FULL_TRAIL_DEFAULT_LOCK_R)
                        gap_r_ft = resolve_full_trail_gap_r(
                            is_choppy=chop_ft,
                            is_btc_3m=("3M_BTC_SCALP" in uk_ft),
                            explicit_gap_r=float((state_entry or {}).get("trail_gap_r") or 0.0),
                        )
                        if not is_commodity_symbol(sym) and not is_stock_symbol(sym):
                            sw_ctx = get_btc_sweep_reversal_context()
                            if (direction == "BUY" and sw_ctx.get("sweep_down")) or (direction == "SELL" and sw_ctx.get("sweep_up")):
                                gap_r_ft = min(gap_r_ft, 0.25)
                        st_sig_ft = str((state_entry or {}).get("direction") or (state_entry or {}).get("signal") or "").upper()
                        st_dir_ft = (not st_sig_ft) or ((st_sig_ft in ("BUY", "LONG")) == (direction == "BUY"))
                        was_armed_ft = bool(st_dir_ft and state_entry and state_entry.get("full_trail_armed"))
                        prev_peak_ft = max(
                            float(self._full_trail_peak_cache.get(sym, 0.0)),
                            float((state_entry or {}).get("full_trail_peak_r") or 0.0) if st_dir_ft else 0.0,
                        )
                        prog_ft = ((mark_p - entry_price) if direction == "BUY" else (entry_price - mark_p)) / be_risk_step
                        if prog_ft >= (trig_r_ft * 0.90) or was_armed_ft:
                            try:
                                from web_dashboard import fetch_live_market_price
                                live_px_ft = float(await fetch_live_market_price(session, sym) or 0.0)
                                if live_px_ft > 0:
                                    mark_p = live_px_ft
                            except Exception:
                                pass
                        cand_ft_sl, new_peak_ft, armed_now_ft = compute_full_trail_step_sl(
                            direction=direction,
                            entry_price=entry_price,
                            risk_step=be_risk_step,
                            mark_price=mark_p,
                            current_sl=live_sl_order_p,
                            peak_r=prev_peak_ft,
                            trigger_r=trig_r_ft,
                            lock_r=lock_r_ft,
                            gap_r=gap_r_ft,
                            already_armed=was_armed_ft,
                        )
                        if new_peak_ft > self._full_trail_peak_cache.get(sym, 0.0):
                            self._full_trail_peak_cache[sym] = new_peak_ft
                        if (was_armed_ft or new_peak_ft >= 0.35) and new_peak_ft >= prev_peak_ft + 0.15:
                            if self.account_id is not None:
                                self._persist_account_trade_state(
                                    sym, direction, "open",
                                    full_trail_mode=True,
                                    full_trail_armed=bool(was_armed_ft),
                                    full_trail_peak_r=round(new_peak_ft, 3),
                                )
                            if self._can_mutate_global_state():
                                from state import update_latest_shark_state
                                update_latest_shark_state(sym, {
                                    "full_trail_armed": bool(was_armed_ft),
                                    "full_trail_peak_r": round(new_peak_ft, 3),
                                })
                            if state_entry is not None and st_dir_ft:
                                state_entry["full_trail_peak_r"] = round(new_peak_ft, 3)

                        if cand_ft_sl is not None and (time.time() - self._tp_sl_heal_lock.get(sym + "_full_trail", 0) >= 12):
                            clean_ft_sl = round_price(sym, cand_ft_sl)
                            if await self.modify_stop_loss(session, sym, direction, clean_ft_sl, pos_qty_abs, is_trailed=True):
                                actual_ft_sl = float(self._last_placed_sl.get(sym) or clean_ft_sl)
                                full_trail_locked_this_tick = True
                                self._tp_sl_heal_lock[sym + "_full_trail"] = time.time()
                                self._tp_sl_heal_lock[sym + "_continuation_trail"] = time.time()
                                live_sl_order_p = actual_ft_sl
                                if self.account_id is not None:
                                    self._persist_account_trade_state(
                                        sym, direction, "open",
                                        cur_sl=actual_ft_sl,
                                        quantity=pos_qty_abs,
                                        full_trail_mode=True,
                                        full_trail_armed=True,
                                        full_trail_peak_r=round(new_peak_ft, 3),
                                        be_hit=True,
                                    )
                                if self._can_mutate_global_state():
                                    from state import update_latest_shark_state
                                    update_latest_shark_state(sym, {
                                        "cur_sl": actual_ft_sl,
                                        "be_hit": True,
                                        "be_hit_time_shield": True,
                                        "full_trail_armed": True,
                                        "full_trail_peak_r": round(new_peak_ft, 3),
                                    })
                                if state_entry is not None and st_dir_ft:
                                    state_entry["cur_sl"] = actual_ft_sl
                                    state_entry["be_hit"] = True
                                    state_entry["full_trail_armed"] = True
                                    state_entry["full_trail_peak_r"] = round(new_peak_ft, 3)
                                sl_orders = [{"placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": actual_ft_sl, "quantity": pos_qty_abs}]
                                locked_r_now = ((actual_ft_sl - entry_price) if direction == "BUY" else (entry_price - actual_ft_sl)) / be_risk_step
                                ft_title = (
                                    f"🎯 <b>1:1+ TRAIL ARMED (+{locked_r_now:.2f}R BOOKED)</b>"
                                    if not was_armed_ft
                                    else f"📈 <b>1:1+ RUNNER SL TRAILED (+{locked_r_now:.2f}R LOCKED)</b>"
                                )
                                logger.info(f"📈 {sym} [{direction}] 1:1+ Trail SL -> {actual_ft_sl} (Peak=+{new_peak_ft:.2f}R, Locked=+{locked_r_now:.2f}R, Gap=-{gap_r_ft:g}R)")
                                if (not was_armed_ft) or (new_peak_ft >= prev_peak_ft + 0.25):
                                    await self.send_alert(
                                        f"{ft_title}\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                                        f"<b>Asset:</b> {sym} [{direction}]\n"
                                        f"<b>Mark Price:</b> {format_price(mark_p)} | <b>Peak:</b> +{new_peak_ft:.2f}R\n"
                                        f"<b>SL Locked At:</b> <code>{format_price(actual_ft_sl)}</code> (-{gap_r_ft:g}R Breathing Space)"
                                    )
                        elif was_armed_ft and self._is_sl_at_breakeven(direction, live_sl_order_p, entry_price):
                            full_trail_locked_this_tick = True
                    except Exception as e_ft:
                        logger.warning(f"Full-trail step SL error for {sym}: {e_ft}")

                # Step 2 Mid-Profit Lock (+1.05R -> +0.55R) & BTC 15M Liquidity-Sweep Reversal Profit Shield (>= +0.75R):
                # Locks +0.55R before +1.25R runner arming, and protects green crypto positions on BTC 15M sweep V-reversals.
                mid_or_sweep_locked_this_tick = False
                if pos_qty_abs > 0 and sl_orders and mark_p > 0 and be_risk_step > 0 and not full_trail_locked_this_tick:
                    try:
                        from indicators import compute_mid_profit_lock_sl, MID_PROFIT_LOCK_R, MID_PROFIT_LOCK_TRIGGER_R
                        from market_cache import get_btc_sweep_reversal_context, is_commodity_symbol, is_stock_symbol
                        prog_mid_r = ((mark_p - entry_price) if direction == "BUY" else (entry_price - mark_p)) / be_risk_step
                        st_sig_sw = str((state_entry or {}).get("direction") or (state_entry or {}).get("signal") or "").upper()
                        st_dir_sw = (not st_sig_sw) or ((st_sig_sw in ("BUY", "LONG")) == (direction == "BUY"))
                        peak_sw_r = max(
                            float(self._full_trail_peak_cache.get(sym, 0.0)),
                            float((state_entry or {}).get("full_trail_peak_r") or 0.0) if st_dir_sw else 0.0,
                        )
                        sw_ctx = {}
                        sw_opp = False
                        if not is_commodity_symbol(sym) and not is_stock_symbol(sym):
                            sw_ctx = get_btc_sweep_reversal_context()
                            sw_opp = bool((direction == "BUY" and sw_ctx.get("sweep_down")) or (direction == "SELL" and sw_ctx.get("sweep_up")))
                        if (prog_mid_r >= 0.70 or (sw_opp and (prog_mid_r >= 0.30 or peak_sw_r >= 0.40))) and not is_commodity_symbol(sym):
                            try:
                                from web_dashboard import fetch_live_market_price
                                live_px_mid = float(await fetch_live_market_price(session, sym) or 0.0)
                                if live_px_mid > 0:
                                    mark_p = live_px_mid
                                    prog_mid_r = ((mark_p - entry_price) if direction == "BUY" else (entry_price - mark_p)) / be_risk_step
                            except Exception:
                                pass
                        prog_pct = ((mark_p - entry_price) / entry_price) if direction == "BUY" else ((entry_price - mark_p) / entry_price)
                        if prog_mid_r > peak_sw_r:
                            peak_sw_r = prog_mid_r

                        cand_step_sl = None
                        step_lock_tag = ""
                        step_lock_desc = ""
                        step_is_be = True
                        is_mid_lock_eligible = bool(
                            is_full_trail_pos and (
                                (state_entry and state_entry.get("full_trail_mode"))
                                or "3M_BTC_SCALP" in uk_ft
                                or not (state_entry and float(state_entry.get("target_r") or 0.0) > 0.0)
                            )
                        )
                        if sw_opp and prog_mid_r >= 0.75:
                            if prog_mid_r >= 0.90:
                                sw_lock_r = MID_PROFIT_LOCK_R
                                sw_trig_r = 0.75
                            else:
                                sw_lock_r = 0.35
                                sw_trig_r = 0.75
                            step_is_be = True
                            cand_step_sl = compute_mid_profit_lock_sl(
                                direction=direction, entry_price=entry_price, risk_step=be_risk_step,
                                mark_price=mark_p, current_sl=live_sl_order_p,
                                trigger_r=sw_trig_r, lock_r=sw_lock_r,
                                allow_below_entry=False,
                            )
                            step_lock_tag = "_btc_sweep_lock"
                            step_lock_desc = f"BTC 15M LIQUIDITY-SWEEP SHIELD ({sw_lock_r:+.2f}R LOCKED)"
                        elif sw_opp and (prog_mid_r >= 0.40 or peak_sw_r >= 0.45) and prog_pct >= 0.0030:
                            sl_pct_sw = max(be_risk_step / max(entry_price, 1e-9), 1e-6)
                            sw_be_r = min(0.25, 0.0012 / sl_pct_sw)
                            step_is_be = True
                            cand_step_sl = compute_mid_profit_lock_sl(
                                direction=direction, entry_price=entry_price, risk_step=be_risk_step,
                                mark_price=mark_p, current_sl=live_sl_order_p,
                                trigger_r=0.20, lock_r=sw_be_r,
                                min_mark_gap_pct=0.0015, allow_below_entry=False,
                            )
                            step_lock_tag = "_btc_sweep_pre"
                            step_lock_desc = "BTC 15M SWEEP CTC BREAKEVEN LOCK (+0.12% PROTECTED)"
                        elif is_mid_lock_eligible and prog_mid_r >= MID_PROFIT_LOCK_TRIGGER_R:
                            cand_step_sl = compute_mid_profit_lock_sl(
                                direction=direction, entry_price=entry_price, risk_step=be_risk_step,
                                mark_price=mark_p, current_sl=live_sl_order_p,
                                trigger_r=MID_PROFIT_LOCK_TRIGGER_R, lock_r=MID_PROFIT_LOCK_R,
                            )
                            step_lock_tag = "_mid_lock"
                            step_lock_desc = f"MID-PROFIT LOCK ARMED (+{MID_PROFIT_LOCK_R:.2f}R @ +{MID_PROFIT_LOCK_TRIGGER_R:g}R)"

                        if cand_step_sl is not None and (time.time() - self._tp_sl_heal_lock.get(sym + step_lock_tag, 0) >= 20):
                            clean_mid_sl = round_price(sym, cand_step_sl)
                            if await self.modify_stop_loss(session, sym, direction, clean_mid_sl, pos_qty_abs, is_trailed=step_is_be):
                                actual_mid_sl = float(self._last_placed_sl.get(sym) or clean_mid_sl)
                                mid_or_sweep_locked_this_tick = True
                                self._tp_sl_heal_lock[sym + step_lock_tag] = time.time()
                                if step_is_be:
                                    self._tp_sl_heal_lock[sym + "_auto_be"] = time.time()
                                live_sl_order_p = actual_mid_sl
                                if self.account_id is not None:
                                    self._persist_account_trade_state(
                                        sym, direction, "open",
                                        cur_sl=actual_mid_sl,
                                        quantity=pos_qty_abs,
                                        be_hit=True if step_is_be else None,
                                        continuation_trailed=True,
                                        chop_be_locked=False,
                                    )
                                if self._can_mutate_global_state():
                                    from state import update_latest_shark_state
                                    st_ml_upd = {"cur_sl": actual_mid_sl, "continuation_trailed": True, "chop_be_locked": False}
                                    if step_is_be:
                                        st_ml_upd["be_hit"] = True
                                        st_ml_upd["be_hit_time_shield"] = True
                                    update_latest_shark_state(sym, st_ml_upd)
                                if state_entry is not None:
                                    state_entry["cur_sl"] = actual_mid_sl
                                    state_entry["continuation_trailed"] = True
                                    state_entry["chop_be_locked"] = False
                                    if step_is_be:
                                        state_entry["be_hit"] = True
                                        state_entry["be_hit_time_shield"] = True
                                sl_orders = [{"placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": actual_mid_sl, "quantity": pos_qty_abs}]
                                logger.info(f"🛡️ {step_lock_desc}: {sym} [{direction}] Mark={mark_p} -> SL locked at {actual_mid_sl}")
                                await self.send_alert(
                                    f"⚡ <b>{step_lock_desc}</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                                    f"<b>Asset:</b> {sym} [{direction}]\n"
                                    f"<b>Mark Price:</b> {format_price(mark_p)} (+{prog_mid_r:.2f}R)\n"
                                    f"<b>SL Locked At:</b> <code>{format_price(actual_mid_sl)}</code>"
                                )
                    except Exception as e_ml:
                        logger.warning(f"Mid-lock / BTC sweep shield error for {sym}: {e_ml}")

                # B10 Regime-Adaptive Auto-Breakeven:
                # - Choppy 1H ADX: +0.75R (+1.10R on 2.2R) locks +0.22% Cash-in-Hand.
                # - Trending 1H ADX: +0.85R (1.5R), +1.20R (BTC/ETH 1H Sq), +1.15R (>=2.0R) locks +0.12% CTC.
                reached_auto_be = False
                if pos_qty_abs > 0 and sl_orders and mark_p > 0 and not full_trail_locked_this_tick and not mid_or_sweep_locked_this_tick:
                    try:
                        from config import is_btc_or_eth_symbol
                        from indicators import (
                            FULL_TRAIL_BREAKOUT_CHOP_R,
                            FULL_TRAIL_BREAKOUT_TARGET_R,
                            FULL_TRAIL_CHOP_TARGET_R,
                            FULL_TRAIL_DEFAULT_TARGET_R,
                            MIN_LP_FRONTRUN_R,
                            is_choppy_adx_regime,
                            resolve_regime_auto_be_params,
                        )
                        from market_cache import get_symbol_1h_adx_snapshot, is_commodity_symbol
                        uk_be = str((state_entry or {}).get("unique_key") or "")
                        is_eth_tight_sq = ("15M_TightSqueeze" in uk_be) or bool((state_entry or {}).get("is_eth_tight_squeeze"))
                        st_target_raw = float((state_entry or {}).get("target_r") or 0.0) if state_entry else 0.0
                        is_full_trail_be = bool(
                            (state_entry or {}).get("full_trail_mode")
                            or "3M_BTC_SCALP" in uk_be
                            or (not state_entry and implied_tp_r_ft >= MIN_LP_FRONTRUN_R)
                            or st_target_raw in (
                                FULL_TRAIL_CHOP_TARGET_R,
                                FULL_TRAIL_DEFAULT_TARGET_R,
                                FULL_TRAIL_BREAKOUT_CHOP_R,
                                FULL_TRAIL_BREAKOUT_TARGET_R,
                            )
                        )
                        target_r_be = _resolve_target_r(state_entry)
                        adx1_cur, adx1_prev = get_symbol_1h_adx_snapshot(sym)
                        entry_adx_val = (state_entry or {}).get("entry_adx")
                        choppy_regime = (
                            bool(state_entry["is_choppy_entry"])
                            if (adx1_cur is None and state_entry and state_entry.get("is_choppy_entry") is not None)
                            else is_choppy_adx_regime(adx1=adx1_cur, adx1_prev=adx1_prev, entry_adx=entry_adx_val)
                        )
                        auto_be_r, be_buf_pct = resolve_regime_auto_be_params(
                            target_r=target_r_be,
                            is_choppy=choppy_regime,
                            is_btc_or_eth_squeeze=(is_btc_or_eth_symbol(sym) and ("1H_SqueezeBreakout" in uk_be or "1H_RangeBreak" in uk_be)),
                            explicit_auto_be_r=float((state_entry or {}).get("auto_be_r") or 0.0),
                            is_eth_tight_squeeze=is_eth_tight_sq,
                            is_full_trail=is_full_trail_be,
                        )
                        if auto_be_r > 0 and be_risk_step > 0 and not is_commodity_symbol(sym):
                            prog_r = ((mark_p - entry_price) if direction == "BUY" else (entry_price - mark_p)) / be_risk_step
                            if prog_r >= (auto_be_r * 0.70):
                                try:
                                    from web_dashboard import fetch_live_market_price
                                    live_px_be = float(await fetch_live_market_price(session, sym) or 0.0)
                                    if live_px_be > 0:
                                        mark_p = live_px_be
                                except Exception:
                                    pass
                        reached_auto_be = auto_be_r > 0 and (
                            (direction == "BUY" and mark_p >= entry_price + auto_be_r * be_risk_step)
                            or (direction == "SELL" and mark_p <= entry_price - auto_be_r * be_risk_step)
                        )
                        if reached_auto_be:
                            is_chop_lock = bool(choppy_regime and be_buf_pct >= 0.0020)
                            lock_hdr = "CHOP CASH-LOCK" if is_chop_lock else "AUTO-BREAKEVEN"
                            lock_note = "+0.22% Cash-in-Hand" if is_chop_lock else "+0.12% Fee-Buffered BE"
                            alert_tmpl = (
                                f"🛡️ <b>{lock_hdr} ARMED (+{auto_be_r:g}R PROFIT LOCK)</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                                f"<b>Asset:</b> {sym} [{direction}]\n"
                                f"<b>Mark Price:</b> {format_price(mark_p)} | <b>Entry:</b> {format_price(entry_price)}\n"
                                f"<b>SL Protected:</b> <code>{{be_sl}}</code> ({lock_note})"
                            )
                            moved_be, live_sl_order_p, sl_orders = await self._apply_breakeven_shield(
                                session, sym, direction, entry_price, live_sl_order_p, pos_qty_abs,
                                state_entry, "_auto_be", be_buf_pct,
                                {"be_hit": True, "be_hit_time_shield": True, "chop_be_locked": is_chop_lock},
                                sl_orders,
                                alert_msg=alert_tmpl,
                            )
                            if moved_be:
                                logger.info(f"🛡️ {lock_hdr} (+{auto_be_r:g}R): {sym} [{direction}] Mark={mark_p} -> SL locked at {live_sl_order_p} ({lock_note})")
                    except Exception as e_abe:
                        logger.warning(f"Auto-BE check error for {sym}: {e_abe}")

                # Night Maintenance Profit-Lock Shield (12:30 AM - 05:30 AM IST):
                # Protects already-open profitable positions reaching >= +0.50R overnight -> +0.12% Fee-Buffered CTC
                if pos_qty_abs > 0 and sl_orders and mark_p > 0 and be_risk_step > 0 and not reached_auto_be and not full_trail_locked_this_tick:
                    try:
                        if is_night_maintenance_window() and not self._is_sl_at_breakeven(direction, live_sl_order_p, entry_price):
                            prog_night_r = ((mark_p - entry_price) if direction == "BUY" else (entry_price - mark_p)) / be_risk_step
                            if prog_night_r >= 0.35:
                                try:
                                    from web_dashboard import fetch_live_market_price
                                    live_px_nbe = float(await fetch_live_market_price(session, sym) or 0.0)
                                    if live_px_nbe > 0:
                                        mark_p = live_px_nbe
                                except Exception:
                                    pass
                            reached_night_be = (
                                (direction == "BUY" and mark_p >= entry_price + 0.50 * be_risk_step)
                                or (direction == "SELL" and mark_p <= entry_price - 0.50 * be_risk_step)
                            )
                            if reached_night_be:
                                alert_tmpl_night = (
                                    f"🌙 <b>NIGHT PROFIT-LOCK ARMED (+0.50R OVERNIGHT BE)</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                                    f"<b>Asset:</b> {sym} [{direction}]\n"
                                    f"<b>Mark Price:</b> {format_price(mark_p)} | <b>Entry:</b> {format_price(entry_price)}\n"
                                    f"<b>SL Protected:</b> <code>{{be_sl}}</code> (+0.12% Fee-Buffered CTC)"
                                )
                                moved_nbe, live_sl_order_p, sl_orders = await self._apply_breakeven_shield(
                                    session, sym, direction, entry_price, live_sl_order_p, pos_qty_abs,
                                    state_entry, "_night_be", 0.0012,
                                    {"be_hit": True, "be_hit_time_shield": True, "night_be_locked": True},
                                    sl_orders,
                                    alert_msg=alert_tmpl_night,
                                )
                                if moved_nbe:
                                    logger.info(f"🌙 NIGHT BE SHIELD (+0.50R): {sym} [{direction}] Mark={mark_p} -> SL locked at BE {live_sl_order_p}")
                    except Exception as e_nbe:
                        logger.warning(f"Night BE shield check error for {sym}: {e_nbe}")

                # Pre-TP Dead-Trade Stagnation Tightener (12-24 bars without +0.35R & weak/fading 1H ADX; BTC 3M exempt):
                # Tightens SL from -1.0R up to -0.35R (or +0.05R scratch) before sudden reversals hit full SL.
                if pos_qty_abs > 0 and sl_orders and mark_p > 0 and be_risk_step > 0 and pos_time and ("3M_BTC_SCALP" not in uk_ft) and not full_trail_locked_this_tick and not mid_or_sweep_locked_this_tick and not reached_auto_be:
                    try:
                        prog_st_cur = ((mark_p - entry_price) if direction == "BUY" else (entry_price - mark_p)) / be_risk_step
                        if prog_st_cur > self._full_trail_peak_cache.get(sym, 0.0):
                            self._full_trail_peak_cache[sym] = prog_st_cur
                        peak_st = max(
                            float(self._full_trail_peak_cache.get(sym, 0.0)),
                            float((state_entry or {}).get("full_trail_peak_r") or 0.0),
                        )
                        is_tp1_st = bool(state_entry and state_entry.get("tp1_hit"))
                        if (
                            not is_tp1_st
                            and not self._is_sl_at_breakeven(direction, live_sl_order_p, entry_price)
                            and not self._tp_sl_heal_lock.get(sym + "_stagnation_done")
                        ):
                            from indicators import compute_pre_tp_stagnation_sl, infer_tf_label_from_state
                            from market_cache import get_symbol_1h_adx_snapshot
                            age_mins_st = max(0.0, (now_utc - pos_time).total_seconds() / 60.0)
                            adx1_st_cur, adx1_st_prev = get_symbol_1h_adx_snapshot(sym)
                            cand_stag_sl = compute_pre_tp_stagnation_sl(
                                direction=direction,
                                entry_price=entry_price,
                                risk_step=be_risk_step,
                                mark_price=mark_p,
                                current_sl=live_sl_order_p,
                                age_minutes=age_mins_st,
                                peak_r=peak_st,
                                tf_label=infer_tf_label_from_state(state_entry),
                                adx1=adx1_st_cur,
                                adx1_prev=adx1_st_prev,
                                entry_adx=(state_entry or {}).get("entry_adx"),
                                is_choppy_entry=(state_entry or {}).get("is_choppy_entry"),
                            )
                            if cand_stag_sl is not None:
                                clean_stag_sl = round_price(sym, cand_stag_sl)
                                is_stag_be = (
                                    (direction == "BUY" and clean_stag_sl >= entry_price)
                                    or (direction == "SELL" and clean_stag_sl <= entry_price)
                                )
                                if await self.modify_stop_loss(session, sym, direction, clean_stag_sl, pos_qty_abs, is_trailed=is_stag_be):
                                    actual_stag_sl = float(self._last_placed_sl.get(sym) or clean_stag_sl)
                                    self._tp_sl_heal_lock[sym + "_stagnation_done"] = time.time()
                                    live_sl_order_p = actual_stag_sl
                                    if self.account_id is not None:
                                        self._persist_account_trade_state(sym, direction, "open", cur_sl=actual_stag_sl, quantity=pos_qty_abs, early_cut_locked=True)
                                    if self._can_mutate_global_state():
                                        from state import update_latest_shark_state
                                        update_latest_shark_state(sym, {"cur_sl": actual_stag_sl, "early_cut_locked": True})
                                    if state_entry is not None:
                                        state_entry["cur_sl"] = actual_stag_sl
                                        state_entry["early_cut_locked"] = True
                                    sl_orders = [{"placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": actual_stag_sl, "quantity": pos_qty_abs}]
                                    logger.info(f"⏳ PRE-TP STAGNATION SHIELD: {sym} [{direction}] Age={age_mins_st:.0f}m Peak=+{peak_st:.2f}R -> SL tightened to {actual_stag_sl}")
                                    await self.send_alert(
                                        f"⏳ <b>PRE-TP STAGNATION SHIELD (DEAD-TRADE TIGHTEN)</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                                        f"<b>Asset:</b> {sym} [{direction}]\n"
                                        f"<b>Open Age:</b> {age_mins_st / 60.0:.1f}h | <b>Peak:</b> +{peak_st:.2f}R (&lt; +0.35R)\n"
                                        f"<b>SL Tightened:</b> <code>{format_price(actual_stag_sl)}</code> (-0.35R Capital Guard)"
                                    )
                    except Exception as e_stag:
                        logger.warning(f"Pre-TP stagnation check error for {sym}: {e_stag}")

                # Failed-Breakout Early Cut (2 consecutive closed candles reclaiming wrong side of EMA26; BTC 3M exempt):
                # Cuts losing fakeouts from -1.0R down to ~ -0.45R before hitting full SL.
                if pos_qty_abs > 0 and sl_orders and mark_p > 0 and be_risk_step > 0 and pos_time and ("3M_BTC_SCALP" not in uk_ft) and not full_trail_locked_this_tick and not mid_or_sweep_locked_this_tick and not reached_auto_be:
                    try:
                        is_tp1_fb = bool(state_entry and state_entry.get("tp1_hit"))
                        if (
                            not is_tp1_fb
                            and not self._is_sl_at_breakeven(direction, live_sl_order_p, entry_price)
                            and not self._tp_sl_heal_lock.get(sym + "_failed_reclaim_done")
                        ):
                            from indicators import compute_failed_breakout_early_cut_sl, infer_tf_label_from_state
                            from market_cache import get_symbol_tf_ema26_reclaim_snapshot
                            tf_fb = infer_tf_label_from_state(state_entry) or "1H"
                            reclaim_snap = get_symbol_tf_ema26_reclaim_snapshot(sym, tf_label=tf_fb)
                            if reclaim_snap:
                                age_mins_fb = max(0.0, (now_utc - pos_time).total_seconds() / 60.0)
                                cand_fb_sl = compute_failed_breakout_early_cut_sl(
                                    direction=direction,
                                    entry_price=entry_price,
                                    risk_step=be_risk_step,
                                    mark_price=mark_p,
                                    current_sl=live_sl_order_p,
                                    age_minutes=age_mins_fb,
                                    tf_label=tf_fb,
                                    two_bar_below_ema26=bool(reclaim_snap.get("two_bar_below_ema26")),
                                    two_bar_above_ema26=bool(reclaim_snap.get("two_bar_above_ema26")),
                                )
                                if cand_fb_sl is not None:
                                    clean_fb_sl = round_price(sym, cand_fb_sl)
                                    if await self.modify_stop_loss(session, sym, direction, clean_fb_sl, pos_qty_abs, is_trailed=False):
                                        actual_fb_sl = float(self._last_placed_sl.get(sym) or clean_fb_sl)
                                        self._tp_sl_heal_lock[sym + "_failed_reclaim_done"] = time.time()
                                        live_sl_order_p = actual_fb_sl
                                        if self.account_id is not None:
                                            self._persist_account_trade_state(sym, direction, "open", cur_sl=actual_fb_sl, quantity=pos_qty_abs, early_cut_locked=True)
                                        if self._can_mutate_global_state():
                                            from state import update_latest_shark_state
                                            update_latest_shark_state(sym, {"cur_sl": actual_fb_sl, "early_cut_locked": True})
                                        if state_entry is not None:
                                            state_entry["cur_sl"] = actual_fb_sl
                                            state_entry["early_cut_locked"] = True
                                        sl_orders = [{"placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": actual_fb_sl, "quantity": pos_qty_abs}]
                                        logger.info(f"🛡️ FAILED-BREAKOUT EARLY CUT: {sym} [{direction}] ({tf_fb} 2-bar EMA26 reclaim) -> SL tightened to {actual_fb_sl}")
                                        await self.send_alert(
                                            f"🛡️ <b>FAILED-BREAKOUT EARLY CUT (-0.45R CAP)</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                                            f"<b>Asset:</b> {sym} [{direction}] ({tf_fb})\n"
                                            f"<b>Reason:</b> 2 consecutive closed candles reclaimed wrong side of EMA 26\n"
                                            f"<b>SL Tightened:</b> <code>{format_price(actual_fb_sl)}</code>"
                                        )
                    except Exception as e_fb:
                        logger.warning(f"Failed-breakout early cut check error for {sym}: {e_fb}")

                # Continuation Entry-SL Ratchet (0.50% safety cushion): promotes live SL to new-signal entry once mark_p clears cushion
                if pos_qty_abs > 0 and sl_orders and mark_p > 0 and not full_trail_locked_this_tick:
                    try:
                        cont_entry_sl = float(
                            (state_entry or {}).get("continuation_entry_sl")
                            or self._tp_sl_heal_lock.get(sym + "_deferred_cont_entry_sl")
                            or 0.0
                        )
                        st_sig_ce = str((state_entry or {}).get("direction") or (state_entry or {}).get("signal") or "").upper()
                        st_dir_ce = (not st_sig_ce) or ((st_sig_ce in ("BUY", "LONG")) == (direction == "BUY"))
                        st_pending_ce = (not state_entry) or str(state_entry.get("outcome") or "PENDING").upper() == "PENDING"
                        if cont_entry_sl > 0 and st_dir_ce and st_pending_ce:
                            is_buy_ce = (direction == "BUY")
                            cushion_ok = (mark_p >= cont_entry_sl * 1.005) if is_buy_ce else (mark_p <= cont_entry_sl * 0.995)
                            tighter_ok = (
                                live_sl_order_p <= 0
                                or (is_buy_ce and cont_entry_sl > live_sl_order_p * 1.002)
                                or ((not is_buy_ce) and cont_entry_sl < live_sl_order_p * 0.998)
                            )
                            if cushion_ok and tighter_ok and (time.time() - self._tp_sl_heal_lock.get(sym + "_cont_entry_sl", 0) > 120):
                                clean_cont_sl = round_price(sym, cont_entry_sl)
                                cont_is_be = (entry_price > 0) and (
                                    (is_buy_ce and clean_cont_sl >= entry_price * 0.9995)
                                    or ((not is_buy_ce) and clean_cont_sl <= entry_price * 1.0005)
                                )
                                if await self.modify_stop_loss(session, sym, direction, clean_cont_sl, pos_qty_abs, is_trailed=cont_is_be):
                                    self._tp_sl_heal_lock[sym + "_cont_entry_sl"] = time.time()
                                    self._tp_sl_heal_lock[sym + "_continuation_trail"] = time.time()
                                    live_sl_order_p = clean_cont_sl
                                    if self.account_id is not None:
                                        self._persist_account_trade_state(
                                            sym, direction, "open",
                                            cur_sl=clean_cont_sl, quantity=pos_qty_abs,
                                            continuation_trailed=True,
                                        )
                                    if self._can_mutate_global_state():
                                        from state import update_latest_shark_state
                                        update_latest_shark_state(sym, {"cur_sl": clean_cont_sl, "continuation_trailed": True})
                                    if state_entry is not None:
                                        state_entry["cur_sl"] = clean_cont_sl
                                        state_entry["continuation_trailed"] = True
                                    sl_orders = [{"placeType": "POSITION", "type": "STOP_MARKET", "subType": "STOP_LOSS", "stopLossPrice": clean_cont_sl, "quantity": pos_qty_abs}]
                                    await self.send_alert(
                                        f"🔄 <b>CONTINUATION ENTRY-SL LOCKED (0.50% SAFE CUSHION)</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                                        f"<b>Asset:</b> {sym} [{direction}]\n"
                                        f"<b>Mark Price:</b> {format_price(mark_p)} | <b>Cost Entry:</b> {format_price(entry_price)}\n"
                                        f"<b>SL Locked At Signal Entry:</b> <code>{format_price(clean_cont_sl)}</code>"
                                    )
                    except Exception as e_cesl:
                        logger.debug(f"Continuation entry SL ratchet error for {sym}: {e_cesl}")

                # Active Trade TP1 Target Resolution (2.2R for Squeeze/Runaway/RangeBreak, 1.5R standard — 100% Unified Exit)
                target_r = _resolve_target_r(state_entry)
                if implied_tp_r_ft >= 1.35 and (not state_entry or not float(state_entry.get("target_r") or 0.0)):
                    target_r = round(implied_tp_r_ft, 2)
                if not tp1:
                    if direction == "BUY":
                        tp1 = round_price(sym, entry_price + target_r * risk_step)
                    else:
                        tp1 = round_price(sym, entry_price - target_r * risk_step)
                tp2 = tp1
                tp3 = tp1

                if not (state_entry and (state_entry.get("tp1_hit") or state_entry.get("continuation_trailed"))) and not self._has_trailed_or_be_sl(sym, direction, entry_price, live_sl_order_p, state_entry):
                    from state import update_latest_shark_state
                    updated_tp1 = None
                    if direction == "BUY":
                        if not tp1 or tp1 < (entry_price + (target_r - 0.02) * risk_step):
                            updated_tp1 = round_price(sym, entry_price + target_r * risk_step)
                            logger.info(f"🎯 MINIMUM {target_r}R ENFORCED [BUY]: {sym} TP1 {tp1} brought to minimum {target_r}R: {updated_tp1}")
                    else:
                        if not tp1 or tp1 > (entry_price - (target_r - 0.02) * risk_step):
                            updated_tp1 = round_price(sym, entry_price - target_r * risk_step)
                            logger.info(f"🎯 MINIMUM {target_r}R ENFORCED [SELL]: {sym} TP1 {tp1} brought to minimum {target_r}R: {updated_tp1}")
                    if updated_tp1 is not None:
                        tp1 = tp2 = tp3 = updated_tp1
                        self._tp_sl_heal_lock[sym + "_enforced_tp1"] = updated_tp1
                        if self.account_id is not None:
                            self._persist_account_trade_state(sym, direction, "open", tp1=tp1, quantity=pos_qty_abs)
                        if self._can_mutate_global_state():
                            update_latest_shark_state(sym, {"tp1": tp1, "tp2": tp1, "tp3": tp1})

                # ── Strict Fill Verification & False TP1 Auto-Correction Shield ───────────────
                orig_qty = float(pos.get("primaryOrdersQty") or (state_entry.get("total_qty") if state_entry else 0) or pos_qty_abs)
                realized_pnl_inr = float(pos.get("realizedProfitInMarginAsset") or 0.0)
                price_at_tp1 = False
                if tp1 and mark_p > 0:
                    price_at_tp1 = (direction == "BUY" and mark_p >= tp1 * 0.999) or (direction == "SELL" and mark_p <= tp1 * 1.001)

                # ── SMART MAKER-FIRST HYBRID TP EXECUTION (FEES MINIMIZATION) ────────
                # 1. Primary: Native LIMIT order sits on the exchange orderbook for lowest MAKER fees!
                # 2. Maker Grace Window (30s): When price reaches TP1, we give the exchange orderbook
                #    up to 30 seconds to fill natively as Maker, saving commissions.
                # 3. Reversal Protection: If price reaches TP1 and then starts reversing back towards entry,
                #    OR if 30s elapse without the LIMIT order filling, we trigger Market Fallback to lock profit.
                if tp1 and mark_p > 0 and pos_qty_abs > 0:
                    tp1_is_profitable = True if entry_price <= 0 else (
                        (direction == "BUY" and tp1 > entry_price * 1.001)
                        or (direction == "SELL" and tp1 < entry_price * 0.999)
                    )
                    armed_tp = self._tp_touch_target.get(sym)
                    if armed_tp is not None and abs(float(armed_tp) - float(tp1)) > 1e-8:
                        self._tp_touch_timer.pop(sym, None)
                        self._tp_touch_target.pop(sym, None)
                    if not tp1_is_profitable:
                        self._tp_touch_timer.pop(sym, None)
                        self._tp_touch_target.pop(sym, None)
                    else:
                        price_reached_tp = (direction == "BUY" and mark_p >= tp1 * 0.999) or (direction == "SELL" and mark_p <= tp1 * 1.001)
                        if price_reached_tp:
                            if sym not in self._tp_touch_timer:
                                self._tp_touch_timer[sym] = time.time()
                                self._tp_touch_target[sym] = float(tp1)
                                logger.info(f"🎯 MAKER TP WATCH: {sym} mark price {mark_p} reached TP1 {tp1}. Waiting for Maker LIMIT fill...")

                            elapsed = time.time() - self._tp_touch_timer[sym]
                            should_fallback_market = False

                            # Condition A: 30s Grace Period expired without LIMIT fill
                            if elapsed >= 30.0:
                                logger.warning(f"⚠️ {sym} LIMIT TP order did not fill after {elapsed:.1f}s on exchange. Activating Market Fallback to lock profit!")
                                should_fallback_market = True
                            
                            if should_fallback_market:
                                logger.info(
                                    f"🎯 TP GUARD FALLBACK: Executing 100% MARKET profit booking for {sym} [{direction}] (qty={pos_qty_abs})."
                                )
                                is_trailed_m = bool(state_entry and state_entry.get("continuation_trailed"))
                                mkt_reason = f"TP1 HIT ({target_r:.1f}R {'TRAILED ' if is_trailed_m else ''}100% TARGET)"
                                closed_ok = await self.close_position_market(session, sym, reason=mkt_reason)
                                if closed_ok:
                                    self._tp_touch_timer.pop(sym, None)
                                    self._tp_touch_target.pop(sym, None)
                                    if state_entry:
                                        state_entry["tp1_hit"] = True
                                        state_entry["tp2_hit"] = True
                                        state_entry["outcome"] = "TP1_HIT_100_PERCENT"
                                    if self._can_mutate_global_state():
                                        from state import _load, _save
                                        st_map = _load()
                                        for k_st in list(st_map.keys()):
                                            if to_shark_symbol(k_st.split("|")[0]) == sym and st_map[k_st].get("shark_order_placed"):
                                                st_map[k_st]["tp1_hit"] = True
                                                st_map[k_st]["tp2_hit"] = True
                                                st_map[k_st]["outcome"] = "TP1_HIT_100_PERCENT"
                                                _save(st_map)
                                                break
                                    self._tp_order_count_cache.pop(sym, None)
                                    self._known_live_positions.pop(sym, None)
                                    continue
                        else:
                            # Price is not at TP1 — if it previously touched and is now pulling back > 0.6%, close only if genuinely in profit
                            if sym in self._tp_touch_timer:
                                touch_age = time.time() - self._tp_touch_timer[sym]
                                is_reversing = (direction == "BUY" and mark_p < tp1 * 0.994) or (direction == "SELL" and mark_p > tp1 * 1.006)
                                pos_in_profit = True if entry_price <= 0 else (
                                    (direction == "BUY" and mark_p > entry_price * 1.002)
                                    or (direction == "SELL" and mark_p < entry_price * 0.998)
                                )
                                if is_reversing and touch_age > 10.0:
                                    if not pos_in_profit:
                                        logger.info(f"Clearing stale _tp_touch_timer for {sym} (mark {mark_p} not in profit vs entry {entry_price}).")
                                        self._tp_touch_timer.pop(sym, None)
                                        self._tp_touch_target.pop(sym, None)
                                    else:
                                        logger.warning(f"⚠️ {sym} touched TP1 earlier but is now reversing back! Protecting profit via Market Exit.")
                                        closed_ok = await self.close_position_market(session, sym, reason="TP1 REVERSAL PROTECTION")
                                        if closed_ok:
                                            self._tp_touch_timer.pop(sym, None)
                                            self._tp_touch_target.pop(sym, None)
                                            self._tp_order_count_cache.pop(sym, None)
                                            self._known_live_positions.pop(sym, None)
                                            continue
                                elif not is_reversing and touch_age > 120.0:
                                    self._tp_touch_timer.pop(sym, None)
                                    self._tp_touch_target.pop(sym, None)

                # Self-Healing False TP1 State Correction:
                # If state mistakenly claims tp1_hit=True, but position on exchange is still full size (pos_qty_abs >= orig_qty * 0.85)
                # and price has not reached TP1 and no profit realized, reset tp1_hit to False!
                if state_entry and state_entry.get("tp1_hit"):
                    if pos_qty_abs >= (orig_qty * 0.85) and realized_pnl_inr <= 0 and not price_at_tp1:
                        logger.warning(
                            f"🛡️ FALSE TP1 RECOVERY: {sym} had tp1_hit=True in state, but exchange position is still full size "
                            f"({pos_qty_abs}/{orig_qty}) and mark price ({mark_p}) has not reached TP1 ({tp1}). Resetting tp1_hit=False!"
                        )
                        state_entry["tp1_hit"] = False
                        state_entry.pop("tp1_hit_at", None)
                        if self._can_mutate_global_state():
                            from state import _load, _save
                            st_map = _load()
                            for k_st in list(st_map.keys()):
                                if to_shark_symbol(k_st.split("|")[0]) == sym and st_map[k_st].get("shark_order_placed"):
                                    st_map[k_st]["tp1_hit"] = False
                                    st_map[k_st].pop("tp1_hit_at", None)
                                    _save(st_map)
                                    break

                # Fire unified 100% TP1 exit handler when TP order fills on exchange
                if tps_hit > 0:
                    logger.info(f"🎯 TP MONITOR: {sym} [{direction}] TPs {prev_tp_count}→{current_tp_count}")

                    # STRICT TRIPLE-VERIFICATION FOR PARTIAL FILL (only if open position remains with extra TP order):
                    is_genuine_tp1_fill = (price_at_tp1 and (pos_qty_abs <= orig_qty * 0.60 or realized_pnl_inr > 0))

                    # 1. Partial TP reduction (legacy multi-TP safety)
                    if (not state_entry or not state_entry.get("tp1_hit")) and current_tp_count >= 1:
                        if is_genuine_tp1_fill:
                            logger.info(f"  → PARTIAL TP1 FILL CONFIRMED (Qty {orig_qty}→{pos_qty_abs}): trailing SL to CTC")
                            await self.update_trailing_sl_on_tp_hit(
                                session, sym, "TP1", entry_price, tp1, tp1, tp1)
                        else:
                            logger.info(
                                f"  → TP order count shifted for {sym} ({prev_tp_count}→{current_tp_count}) "
                                f"but NOT confirmed by exchange (Pos: {pos_qty_abs}/{orig_qty}, Mark: {mark_p}, TP1: {tp1}, RealizedPnL: {realized_pnl_inr}). "
                                f"Ignoring false trigger (orders refreshing/re-healing)."
                            )

                    # 2. Final 100% Exit: 0 TPs remaining
                    elif current_tp_count == 0:
                        if pos_qty_abs == 0:
                            logger.info(f"  → 100% FULL WIN: position closed on exchange at target TP1={tp1}")
                            await self.update_trailing_sl_on_tp_hit(
                                session, sym, "TP1", entry_price, tp1, tp1, tp1)
                        else:
                            logger.warning(f"⚠️ {sym}: 0 TPs while position is STILL OPEN (qty={pos_qty_abs}) — auto-healing 100% TP1 limit order now!")
                            st_heal = state_entry or self._load_direction_matched_state(sym, direction)
                            sl_val = float(st_heal.get("cur_sl") or st_heal.get("initial_sl") or entry_price) if st_heal else entry_price
                            await self.place_tp_limits(
                                session, sym, direction, entry_price, tp1, tp1, tp1, initial_sl=sl_val)

                # ── USER DIRECTIVE: Fixed 100% TP1 (1.5R / 2.2R) based on SL. Trailing ONLY occurs if a NEW continuation signal arrives for the same coin (handled in trail_position_on_new_signal).
                # No artificial automated price-ladder pushing TP away, ensuring clean 100% profit booking at target!

                # SL GUARD: Ensure SL exists and enforces safe liquidation floor & distance for live positions
                pos_qty_abs = abs(pos_qty)
                live_liq = float(pos.get("liquidationPrice") or pos.get("liqPrice") or pos.get("forceClosePrice") or 0)
                from indicators import get_min_sl_percent, infer_tf_label_from_state
                min_sl_pct = get_min_sl_percent(sym, tf_label=infer_tf_label_from_state(state_entry))

                # Default fallback threshold
                safe_sl_threshold = enforce_sl_above_liquidation(sym, entry_price, entry_price * (0.97 if direction == "BUY" else 1.03), direction, self.leverage, live_liq)

                # 1. Check if SL order is completely MISSING on exchange for an active position:
                if len(sl_orders) == 0 and pos_qty_abs > 0:
                    last_heal = self._tp_sl_heal_lock.get(sym + "_sl", 0)
                    if time.time() - last_heal > 15:  # immediate protection, max once per 15s (5s on failure)
                        logger.warning(f"🚨 SL MISSING on Shark for active position {sym} (Qty: {pos_qty_abs}) — placing emergency SL immediately!")
                        st_heal = state_entry or self._load_direction_matched_state(sym, direction)
                        raw_sl = float(st_heal.get("cur_sl") or st_heal.get("initial_sl") or safe_sl_threshold) if st_heal else safe_sl_threshold
                        safe_sl = enforce_sl_above_liquidation(sym, entry_price, raw_sl, direction, self.leverage, live_liq)
                        sl_ok = await self.modify_stop_loss(session, sym, direction, safe_sl, pos_qty_abs)
                        if sl_ok:
                            self._tp_sl_heal_lock[sym + "_sl"] = time.time()
                        else:
                            live_sl_chk = await self._has_live_sl_on_exchange(session, sym, min_qty=pos_qty_abs)
                            if live_sl_chk is not None:
                                self._tp_sl_heal_lock[sym + "_sl"] = time.time()
                            else:
                                sl_already_breached = mark_p > 0 and (
                                    (direction == "BUY" and mark_p <= safe_sl * 1.001)
                                    or (direction == "SELL" and mark_p >= safe_sl * 0.999)
                                )
                                if sl_already_breached:
                                    logger.critical(
                                        f"🚨 NAKED SL BREACHED EXIT [{sym}]: modify_stop_loss failed and Mark {mark_p} "
                                        f"already crossed SL {safe_sl}. Closing unprotected position at market!"
                                    )
                                    await self._alert_critical_worker_error(
                                        f"naked_sl_exit_{sym}",
                                        "Naked Position SL Breach Exit",
                                        RuntimeError(f"{sym} [{direction}] had 0 SL with Mark {mark_p} past SL {safe_sl} — emergency market exit"),
                                        cooldown_sec=300.0,
                                    )
                                    await self.close_position_market(session, sym, reason="UNPROTECTED_SL_BREACHED_EMERGENCY_EXIT")
                                    continue
                                self._tp_sl_heal_lock[sym + "_sl"] = time.time() - 10.0
                                await self._alert_critical_worker_error(
                                    f"naked_sl_{sym}",
                                    "Unprotected Position SL Heal Failure",
                                    RuntimeError(f"{sym} [{direction}] SL MISSING and placement failed @ {safe_sl} (Mark={mark_p})"),
                                    cooldown_sec=300.0,
                                )

                # 2. Check if existing SL order is duplicated, oversized/undersized, beyond liquidation, or too tight:
                elif sl_orders and pos_qty_abs > 0:
                    if len(sl_orders) > 1:
                        sl_orders = await self._purge_excess_protective_orders(
                            session, sym, sl_orders, pos_qty_abs,
                            kind="SL", direction=direction, live_liq=live_liq,
                        )
                    # Check if existing SL order quantity is misaligned with live position (scale-in or partial fills)
                    total_sl_qty = sum(self.extract_order_qty(o) for o in sl_orders)
                    if total_sl_qty > 0 and (len(sl_orders) > 1 or total_sl_qty < (pos_qty_abs * 0.90) or total_sl_qty > (pos_qty_abs * 1.10)):
                        last_heal = self._tp_sl_heal_lock.get(sym + "_sl_scalein", 0)
                        if len(sl_orders) > 1 or (time.time() - last_heal > 60):
                            logger.warning(f"🛡️ POSITION SL RESIZE: Live position {sym} is {pos_qty_abs} but SL order(s) cover {total_sl_qty} (count={len(sl_orders)}). Resizing SL to match exact remaining position size!")
                            st_heal = state_entry or self._load_direction_matched_state(sym, direction)
                            sl_p_cur = float(sl_orders[0].get("stopLossPrice") or sl_orders[0].get("price") or (st_heal.get("cur_sl") if st_heal else 0) or safe_sl_threshold)
                            safe_sl = enforce_sl_above_liquidation(sym, entry_price, sl_p_cur, direction, self.leverage, live_liq)
                            await self.modify_stop_loss(session, sym, direction, safe_sl, pos_qty_abs)
                            self._tp_sl_heal_lock[sym + "_sl_scalein"] = time.time()

                    for o_sl in sl_orders:
                        sl_p_raw = float(o_sl.get("stopLossPrice") or o_sl.get("stopPrice") or o_sl.get("price") or 0)
                        if sl_p_raw > 0:
                            # Strict Liquidation Check: Is SL on or beyond liquidation price?
                            is_beyond_liq = (direction == "BUY" and live_liq > 0 and sl_p_raw <= live_liq) or                                             (direction == "SELL" and live_liq > 0 and sl_p_raw >= live_liq)
                            # Noise check: Is SL too tight on an UNTRAILED / FRESH trade?
                            # Check per-account live BE/profit SL directly so shared state_entry never skips Account 2 healing!
                            st_sig_ah = str((state_entry or {}).get("direction") or (state_entry or {}).get("signal") or "").upper()
                            st_dir_ah = (not st_sig_ah) or ((st_sig_ah in ("BUY", "LONG")) == (direction == "BUY"))
                            cur_st_sl = float((state_entry or {}).get("cur_sl") or 0.0)
                            init_st_sl = float((state_entry or {}).get("initial_sl") or 0.0)
                            is_trailed_state_sl = bool(
                                st_dir_ah and cur_st_sl > 0 and init_st_sl > 0 and (
                                    (direction == "BUY" and cur_st_sl > init_st_sl * 1.0005)
                                    or (direction == "SELL" and cur_st_sl < init_st_sl * 0.9995)
                                )
                            )
                            is_cont_protected = bool(self._tp_sl_heal_lock.get(sym + "_continuation_trail")) or bool(
                                state_entry and st_dir_ah and (state_entry.get("continuation_trailed") or is_trailed_state_sl)
                            )
                            is_trailed = bool(state_entry and (state_entry.get("tp1_hit") or (state_entry.get("trail_stage") or 0) > 0)) or is_cont_protected
                            is_intentionally_tightened = bool(
                                state_entry and st_dir_ah and state_entry.get("early_cut_locked")
                            ) or any(
                                bool(self._tp_sl_heal_lock.get(sym + suf))
                                for suf in (
                                    "_failed_reclaim_done", "_stagnation_done", "_mid_lock",
                                    "_btc_sweep_pre", "_btc_sweep_lock", "_full_trail", "_auto_be",
                                    "_night_be", "_shock_be", "_cont_entry_sl",
                                )
                            )
                            is_at_or_in_profit_sl = self._is_sl_at_breakeven(direction, sl_p_raw, entry_price) or self._is_sl_at_breakeven(direction, live_sl_order_p, entry_price)
                            is_protected = is_trailed or is_at_or_in_profit_sl or is_intentionally_tightened
                            min_dist_threshold = round_price(sym, entry_price * (1.0 - min_sl_pct if direction == "BUY" else 1.0 + min_sl_pct))
                            is_too_tight = not is_protected and ((direction == "BUY" and sl_p_raw > min_dist_threshold) or (direction == "SELL" and sl_p_raw < min_dist_threshold))

                            if is_beyond_liq:
                                logger.critical(f"🚨 DANGER: SL {sl_p_raw} for {sym} [{direction}] is beyond liquidation {live_liq}! Upgrading SL above liquidation now!")
                                fixed_sl = enforce_sl_above_liquidation(sym, entry_price, sl_p_raw, direction, self.leverage, live_liq)
                                await self.modify_stop_loss(session, sym, direction, fixed_sl, pos_qty_abs)
                                break
                            elif is_too_tight:
                                last_heal = self._tp_sl_heal_lock.get(sym + "_sl_adjust", 0)
                                if time.time() - last_heal > 60:
                                    logger.info(f"🛡️ AUTO-HEAL: Upgrading SL for active position {sym} [{direction}] from {sl_p_raw} to safe floor {min_dist_threshold}")
                                    await self.modify_stop_loss(session, sym, direction, min_dist_threshold, pos_qty_abs)
                                    self._tp_sl_heal_lock[sym + "_sl_adjust"] = time.time()
                                    if min_dist_threshold > 0 and min_dist_threshold != entry_price:
                                        risk_step = abs(entry_price - min_dist_threshold)
                                        self._record_initial_risk_snapshot(sym, direction, entry_price, initial_sl=min_dist_threshold, overwrite_sl=True)
                                        self._tp_sl_heal_lock.pop(sym + "_enforced_tp1", None)
                                        self._tp_sl_heal_lock.pop(sym + "_tp1_realigned", None)
                                        self._tp_sl_heal_lock.pop(sym + "_tp", None)
                                        if self._can_mutate_global_state():
                                            try:
                                                from state import update_latest_shark_state
                                                update_latest_shark_state(sym, {"initial_sl": min_dist_threshold, "cur_sl": min_dist_threshold})
                                            except Exception:
                                                pass
                                    break

                # TP HEAL & SCALE-IN: Purge duplicate/oversized TPs, or re-place/resize 100% 1-TP if missing/mismatched
                tp1_already_hit = bool(state_entry and state_entry.get("tp1_hit"))
                tp_orders = await self._purge_excess_protective_orders(
                    session, sym, tp_orders, pos_qty_abs, kind="TP"
                )
                current_tp_count = len(tp_orders)
                total_tp_qty = sum(self.extract_order_qty(o) for o in tp_orders)

                is_tp_undersized = (not tp1_already_hit and pos_qty_abs > 0 and current_tp_count > 0 and total_tp_qty > 0 and total_tp_qty < (pos_qty_abs * 0.95))
                is_tp_oversized = (not tp1_already_hit and pos_qty_abs > 0 and current_tp_count == 1 and total_tp_qty > (pos_qty_abs * 1.15))

                # Realign distant TP strictly ONCE per position to avoid infinite cancellation/replacement loops
                # Target floor: 2.2R for Breakdown continuation, 1.5R for standard
                realigned_key = sym + "_tp1_realigned"
                has_distant_tp1 = False
                st_heal = state_entry or self._load_direction_matched_state(sym, direction)
                is_continuation_trailed = bool(
                    (st_heal and st_heal.get("continuation_trailed"))
                    or self._tp_sl_heal_lock.get(sym + "_continuation_trail")
                )
                is_sl_protected_or_be = self._has_trailed_or_be_sl(
                    sym, direction, entry_price, live_sl_order_p, st_heal or state_entry
                )
                target_r = 1.5
                if st_heal:
                    target_r = _resolve_target_r(st_heal)
                if implied_tp_r_ft >= 1.35 and (not st_heal or not float(st_heal.get("target_r") or 0.0)):
                    target_r = round(implied_tp_r_ft, 2)

                if not tp1_already_hit and pos_qty_abs > 0 and tp_orders and not is_sl_protected_or_be and not self._tp_sl_heal_lock.get(realigned_key):
                    valid_tp_prices = [float(o.get("price") or 0) for o in tp_orders if float(o.get("price") or 0) > 0]
                    if valid_tp_prices:
                        if direction == "BUY":
                            nearest_tp = min(valid_tp_prices)
                            if (
                                nearest_tp > (entry_price + (target_r + 0.15) * risk_step)
                                or nearest_tp < (entry_price + (target_r - 0.15) * risk_step)
                            ):
                                has_distant_tp1 = True
                        else:
                            nearest_tp = max(valid_tp_prices)
                            if (
                                nearest_tp < (entry_price - (target_r + 0.15) * risk_step)
                                or nearest_tp > (entry_price - (target_r - 0.15) * risk_step)
                            ):
                                has_distant_tp1 = True

                should_heal_tp = (current_tp_count == 0 or is_tp_undersized or is_tp_oversized or has_distant_tp1) and pos_qty_abs > 0 and tps_hit == 0 and not tp1_already_hit
                if should_heal_tp:
                    last_heal = self._tp_sl_heal_lock.get(sym + "_tp", 0)
                    never_healed = last_heal == 0  # Fresh fill — first time we see 0 TPs
                    if never_healed or (time.time() - last_heal > 60):
                        trailed_tp_val = float((st_heal.get("tp1") if st_heal else 0) or 0)
                        if is_tp_oversized and tp_orders:
                            live_tp_px = float(tp_orders[0].get("price") or tp_orders[0].get("limitPrice") or trailed_tp_val or 0)
                            calc_tp1 = round_price(sym, live_tp_px) if live_tp_px > 0 else round_price(sym, entry_price)
                        elif (is_continuation_trailed or is_sl_protected_or_be) and trailed_tp_val > 0:
                            calc_tp1 = round_price(sym, trailed_tp_val)
                        else:
                            tp_risk_step = orig_risk_step if (is_sl_protected_or_be and orig_risk_step > 0) else risk_step
                            calc_tp1 = round_price(sym, entry_price + target_r * tp_risk_step if direction == "BUY" else entry_price - target_r * tp_risk_step)
                        reason_lbl = f"{target_r}R realignment" if has_distant_tp1 else ("oversized TP resize" if is_tp_oversized else ("scale-in expansion" if is_tp_undersized else ("missing TP heal" if current_tp_count == 0 else "re-heal")))
                        logger.warning(f"⚠️ {sym}: {reason_lbl} for qty={pos_qty_abs} — enforcing TP limits now (TP1={calc_tp1})")
                        st_heal = state_entry or self._load_direction_matched_state(sym, direction)
                        orig_st_sl_heal = float((st_heal.get("initial_sl") if st_heal else 0) or 0)
                        sl_from_order = float(sl_orders[0].get("stopLossPrice") or sl_orders[0].get("stopPrice") or sl_orders[0].get("price") or 0) if sl_orders else 0
                        if is_sl_protected_or_be and orig_st_sl_heal > 0 and orig_st_sl_heal != entry_price:
                            sl_val = orig_st_sl_heal
                        else:
                            sl_val = sl_from_order or float((st_heal.get("cur_sl") or st_heal.get("initial_sl") or entry_price) if st_heal else entry_price)
                        tp_healed_ok = await self.place_tp_limits(
                            session, sym, direction, entry_price, calc_tp1, calc_tp1, calc_tp1, initial_sl=sl_val)
                        self._tp_sl_heal_lock[sym + "_tp"] = time.time()
                        if not tp_healed_ok and pos_qty_abs > 0:
                            await self._alert_critical_worker_error(
                                f"tp_heal_fail_{sym}",
                                "TP Heal Failure",
                                RuntimeError(f"{sym} [{direction}] open qty={pos_qty_abs} failed TP placement @ {calc_tp1}"),
                                cooldown_sec=600.0,
                            )
                        if has_distant_tp1:
                            self._tp_sl_heal_lock[realigned_key] = True
                            self._tp_sl_heal_lock[sym + "_enforced_tp1"] = calc_tp1
                            if self.account_id is not None:
                                self._persist_account_trade_state(sym, direction, "open", tp1=calc_tp1, quantity=pos_qty_abs)
                            if self._can_mutate_global_state():
                                try:
                                    from state import update_latest_shark_state
                                    update_latest_shark_state(sym, {"tp1": calc_tp1, "tp2": calc_tp1, "tp3": calc_tp1})
                                except Exception:
                                    pass
                        if is_tp_undersized and self._can_mutate_global_state():
                            from state import update_latest_shark_state
                            update_latest_shark_state(sym, {"tp1_hit": False, "total_qty": pos_qty_abs})

                self._tp_order_count_cache[sym] = current_tp_count

        except Exception as e:
            logger.error(f"Error in sync_and_manage_live_orders: {e}")
            await self._alert_critical_worker_error("sync_orders", "sync_and_manage_live_orders", e)

    async def update_trailing_sl_on_tp_hit(
        self,
        session: aiohttp.ClientSession,
        symbol: str,
        tp_stage: str,
        entry: float,
        tp1: float,
        tp2: float,
        tp3: float = None
    ) -> None:
        """
        Unified 100% Profit Booking Engine:
        - TP1 Hit (initial or continuation-trailed): 100% Profit Booked. Cancels remaining SL.
        - Uses REAL Shark Exchange position/state data for accurate PnL reporting.
        """
        clean_sym = clean_contract_symbol(symbol)

        # --- Fetch REAL position data from Shark Exchange ---
        pos             = None
        direction       = None
        real_qty        = 0.0
        real_entry      = entry
        real_unreal_pnl = 0.0
        live_liq        = 0.0
        try:
            pos = await self.get_open_position(session, clean_sym)
            if pos:
                real_qty        = abs(float(pos.get("quantity") or pos.get("positionAmount") or pos.get("amount") or 0))
                real_entry      = float(pos.get("entryPrice") or pos.get("avgPrice") or entry)
                real_unreal_pnl = float(pos.get("unrealizedPnl") or pos.get("unrealizedProfit") or 0)
                live_liq        = float(pos.get("liquidationPrice") or pos.get("liqPrice") or pos.get("forceClosePrice") or 0)
                # Authoritative direction from LIVE position (not from tp1/entry comparison which is fragile)
                pos_dir_raw = str(pos.get("positionType") or pos.get("positionSide") or pos.get("side") or pos.get("type") or "").upper()
                if pos_dir_raw in ("LONG", "BUY"):
                    direction = "BUY"
                elif pos_dir_raw in ("SHORT", "SELL"):
                    direction = "SELL"
                else:
                    raw_qty_signed = float(pos.get("quantity") or pos.get("positionAmount") or 0)
                    direction = "BUY" if raw_qty_signed > 0 else ("SELL" if raw_qty_signed < 0 else None)
        except Exception as e:
            logger.warning(f"Could not fetch live position for {clean_sym}: {e}")

        from state import _load, _save
        state_entry = self._load_account_symbol_state(clean_sym)
        if not direction:
            st_sig = str(state_entry.get("signal") or "").upper() if state_entry else ""
            if st_sig in ("LONG", "BUY"):
                direction = "BUY"
            elif st_sig in ("SHORT", "SELL"):
                direction = "SELL"
            else:
                direction = "BUY" if tp1 > entry else "SELL"
        initial_sl = float(state_entry.get("initial_sl") or 0) if state_entry else 0

        initial_qty, tp1_qty, _, tp3_qty, _, _ = self.calculate_position_size(clean_sym, real_entry, sl_price=initial_sl)
        state_qty = float((state_entry.get("total_qty") if state_entry else 0) or 0)
        if state_qty > 0:
            initial_qty = state_qty
        elif real_qty > 0:
            initial_qty = real_qty
        elif initial_qty <= 0:
            initial_qty = 1.0

        # USER DIRECTIVE: 100% Full Profit Booking at TP1 (No 70/30, No Runner Retracement)
        tp1_qty = initial_qty
        tp3_qty = 0.0

        def calc_pnl(qty, exit_px, entry_px, side):
            """Real PnL = qty × (exit - entry) for LONG, qty × (entry - exit) for SHORT"""
            if side == "BUY":
                return qty * (exit_px - entry_px)
            else:
                return qty * (entry_px - exit_px)

        effective_tp = tp1 if tp1 and tp1 > 0 else (tp2 if tp2 and tp2 > 0 else tp3)
        target_r = _resolve_target_r(state_entry)
        is_trailed_tp = bool(state_entry and state_entry.get("continuation_trailed"))
        actual_r = (
            round(abs(effective_tp - real_entry) / abs(real_entry - initial_sl), 1)
            if (initial_sl and initial_sl != real_entry and effective_tp)
            else target_r
        )
        target_r_str = f"TRAILED {actual_r:.1f}R" if is_trailed_tp else f"{target_r:.1f}R"

        if tp_stage == "TP1":
            # 100% Full Profit Booked at TP1 (or Trailed Continuation TP1)
            realized_inr = float(pos.get("realizedProfitInMarginAsset") or 0.0) if pos else 0.0
            realized_usd = float(pos.get("realizedProfit") or 0.0) if pos else 0.0
            if realized_inr > 0:
                pnl_inr = realized_inr
                pnl_usdt = realized_usd if realized_usd > 0 else (realized_inr / self.usd_inr_rate)
            else:
                pnl_usdt = calc_pnl(tp1_qty, effective_tp, real_entry, direction)
                pnl_inr  = pnl_usdt * self.usd_inr_rate
            runner_qty = real_qty if (real_qty > 0 and real_qty < initial_qty * 0.85) else 0.0

            # Compute safe profit-floor SL only if partial quantity somehow remains open
            risk = abs(real_entry - initial_sl) if (initial_sl and initial_sl != real_entry) else (real_entry * 0.012)
            profit_lock_dist = max(real_entry * 0.0040, 0.40 * risk)
            if direction == "BUY":
                target_sl = real_entry + profit_lock_dist
                trailed_sl = round_price(clean_sym, min(target_sl, effective_tp * 0.998))
            else:
                target_sl = real_entry - profit_lock_dist
                trailed_sl = round_price(clean_sym, max(target_sl, effective_tp * 1.002))

            safe_trailed_sl = enforce_sl_above_liquidation(clean_sym, real_entry, trailed_sl, direction, self.leverage, live_liq, is_trailed=True)

            if runner_qty > 0:
                logger.info(f"🎯 PARTIAL TP1 HIT: Modifying SL for {clean_sym} to CTC (+0.4% Profit Floor) {safe_trailed_sl} (Remaining qty={runner_qty})")
                await self.modify_stop_loss(session, clean_sym, direction, safe_trailed_sl, runner_qty, is_trailed=True)
            else:
                logger.info(f"🎯 100% TP HIT ({target_r_str}): Position fully closed for {clean_sym} at {effective_tp}. Cleaning up resting SL orders.")
                try:
                    open_orders = await self.get_open_orders(session, symbol=clean_sym)
                    for o in open_orders:
                        typ_u = str(o.get("type") or "").upper()
                        sub_u = str(o.get("subType") or "").upper()
                        cid_s = str(o.get("clientOrderId") or "").lower()
                        is_sl_ord = (
                            typ_u in ("STOP_MARKET", "STOP_LIMIT", "STOP")
                            or sub_u == "STOP_LOSS"
                            or ("sl" in cid_s or "stop" in cid_s)
                        )
                        del_p = self._build_delete_params(o) if is_sl_ord else None
                        if del_p:
                            await self.shark_delete(session, "/v1/order/delete-order", del_p)
                except Exception as e_c:
                    logger.warning(f"Error cleaning SL after 100% TP hit for {clean_sym}: {e_c}")

            if self.account_id is not None:
                self._persist_account_trade_state(
                    clean_sym,
                    direction,
                    "open" if runner_qty > 0 else "closed",
                    cur_sl=safe_trailed_sl,
                    tp1_hit=True,
                    tp1_hit_at=datetime.now(timezone.utc).isoformat(),
                    quantity=runner_qty if runner_qty > 0 else real_qty,
                )
            if self._can_mutate_global_state():
                now_iso = datetime.now(timezone.utc).isoformat()
                st_map = _load()
                for k_st in list(st_map.keys()):
                    if to_shark_symbol(k_st.split("|")[0]) == clean_sym and st_map[k_st].get("shark_order_placed"):
                        st_map[k_st]["tp1_hit"] = True
                        st_map[k_st]["cur_sl"] = safe_trailed_sl
                        st_map[k_st]["trail_stage"] = 0
                        st_map[k_st]["tp1_hit_at"] = now_iso
                        if runner_qty <= 0:
                            st_map[k_st]["tp2_hit"] = True
                            st_map[k_st]["tp2_hit_at"] = now_iso
                            st_map[k_st]["outcome"] = "TP1_HIT_100_PERCENT"
                        _save(st_map)
                        break

            bal_summary = await self.get_wallet_balance_summary(session)
            bal_block = f"\n\n{bal_summary}" if bal_summary else ""
            conf_tag = " [Exchange Verified]" if realized_inr > 0 else ""

            if runner_qty <= 0:
                msg = (
                    f"🎯 <b>REAL LIVE TRADE: 100% TARGET ({target_r_str}) HIT ✅ (FULL PROFIT BOOKED)</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"<b>Asset:</b> {clean_sym} [{direction}]\n"
                    f"<b>Entry:</b> {format_price(real_entry)}  →  <b>Target:</b> {format_price(effective_tp)}\n"
                    f"<b>Realized 100% Profit:</b> +${pnl_usdt:.2f} USDT (+₹{pnl_inr:,.0f} INR){conf_tag} 💰\n"
                    f"<b>Status:</b> 100% position closed. Lingering SL cancelled.{bal_block}"
                )
            else:
                msg = (
                    f"🎯 <b>REAL LIVE TRADE: PARTIAL TP1 HIT ✅ (PROFIT FLOOR ARMED)</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"<b>Asset:</b> {clean_sym} [{direction}]\n"
                    f"<b>Entry:</b> {format_price(real_entry)}  →  <b>Target:</b> {format_price(effective_tp)}\n"
                    f"<b>Booked Profit:</b> +${pnl_usdt:.2f} USDT (+₹{pnl_inr:,.0f} INR){conf_tag} 💰\n"
                    f"🛡️ <b>SL Trailed to Cost-to-Cost (+0.4% Profit Floor):</b> {format_price(safe_trailed_sl)}\n"
                    f"📦 <b>Remaining Qty ({runner_qty}):</b> Aiming for 100% close at {format_price(effective_tp)}.\n"
                    f"<i>Remaining position protected in guaranteed profit!</i>{bal_block}"
                )
            await self.send_alert(msg)

        elif tp_stage in ("TP2", "TP3", "FULL_WIN"):
            # Backward-compatibility alias: unified 100% full exit at effective_tp
            total_pnl_usdt = calc_pnl(initial_qty, effective_tp, real_entry, direction)
            total_pnl_inr = total_pnl_usdt * self.usd_inr_rate

            bal_summary = await self.get_wallet_balance_summary(session)
            bal_block = f"\n\n{bal_summary}" if bal_summary else ""
            msg = (
                f"🎯 <b>REAL LIVE TRADE: 100% TARGET ({target_r_str}) HIT ✅ (FULL PROFIT BOOKED)</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"<b>Asset:</b> {clean_sym} [{direction}]\n"
                f"<b>Entry:</b> {format_price(real_entry)}  →  <b>Target:</b> {format_price(effective_tp)}\n"
                f"<b>Realized 100% Profit:</b> +${total_pnl_usdt:.2f} USDT (+₹{total_pnl_inr:,.0f} INR) 💰\n"
                f"<b>Status:</b> 100% position closed. Lingering SL cancelled.{bal_block}"
            )
            logger.info(f"100% FULL WIN {clean_sym} ({target_r_str}) @ {effective_tp}. Total PnL +${total_pnl_usdt:.2f}")

            # Cancel remaining open orders (SL) — Shark DELETE only accepts clientOrderId, never orderId
            try:
                open_orders = await self.get_open_orders(session, symbol=clean_sym)
                for o in open_orders:
                    cid = o.get("clientOrderId")
                    if cid:
                        await self.shark_delete(session, "/v1/order/delete-order", {"clientOrderId": str(cid)})
                    else:
                        logger.warning(f"TP2 cleanup: skipping order with no clientOrderId for {clean_sym}: {o.get('orderId')}")
            except Exception as ce:
                logger.warning(f"Error cleaning up orders for {clean_sym} after TP3: {ce}")

            await self.send_alert(msg)


class MultiAccountExecutor:
    """
    Multi-Tenant Copy-Trading Coordinator for Shark Exchange.
    Seeds legacy env accounts into encrypted SaaS database and dynamically manages
    all subscribed & enabled customer accounts with bounded execution concurrency.
    """
    _loaded_accounts_revision: int | None = None
    _loaded_db_path: str | None = None
    _last_reload_monotonic: float = 0.0

    def __init__(self):
        self.accounts: list[SharkExchangeExecutor] = []
        is_saas_web = os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes")
        default_conc = "200" if is_saas_web else "10"
        self._max_concurrency: int = max(1, int(os.getenv("SAAS_MAX_EXEC_CONCURRENCY", default_conc)))
        self._parity_synced_pos_ids: set[tuple[str, str]] = set()
        self._parity_retry_ts: dict[str, float] = {}
        self._mirrored_manual_close_ids: set[str] = set()
        self._dispatch_sem: asyncio.Semaphore | None = None
        self._dispatch_sem_loop_id: int | None = None
        self._loaded_accounts_revision: int | None = None
        self._loaded_db_path: str | None = None
        self._last_reload_monotonic: float = 0.0
        self._init_accounts()

    def _get_dispatch_sem(self) -> asyncio.Semaphore:
        loop_id = id(asyncio.get_running_loop())
        cur_sem = getattr(self, "_dispatch_sem", None)
        cur_loop = getattr(self, "_dispatch_sem_loop_id", None)
        is_saas_web = os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes")
        default_sem = 200 if is_saas_web else 15
        if cur_sem is None or (cur_loop is not None and cur_loop != loop_id):
            self._dispatch_sem_loop_id = loop_id
            self._dispatch_sem = asyncio.Semaphore(max(15, int(getattr(self, "_max_concurrency", default_sem))))
        elif cur_loop is None:
            self._dispatch_sem_loop_id = loop_id
        return self._dispatch_sem

    async def _run_bounded(self, coro_fn, max_retries: int = 2):
        """Executes an account coroutine under concurrency cap with jittered retry for high-scale stability."""
        async with self._get_dispatch_sem():
            for attempt in range(max_retries + 1):
                try:
                    return await coro_fn()
                except Exception as e:
                    if attempt >= max_retries:
                        raise e
                    await asyncio.sleep(0.25 * (attempt + 1))

    def _init_accounts(self):
        from config import get_shark_accounts, TELEGRAM_CHAT_ID
        db = get_saas_db()
        admin_email = (os.getenv("ADMIN_EMAIL") or "admin@alphasniper.in").strip().lower()
        admin_pw = (os.getenv("ADMIN_PASSWORD") or "Admin@AlphaSniper2026!").strip()
        legacy_subs_file = "/data/user_subscriptions.json" if os.path.isdir("/data") else "user_subscriptions.json"
        try:
            db.seed_legacy_state(
                admin_email=admin_email,
                admin_password=admin_pw,
                admin_tg_id=str(TELEGRAM_CHAT_ID or "").strip() or None,
                legacy_accounts=get_shark_accounts(),
                legacy_subscribers_file=legacy_subs_file,
            )
        except Exception as e_seed:
            logger.warning(f"Legacy SaaS seed note: {e_seed}")
        self.reload_accounts()

    def reload_accounts(self, force: bool = False) -> None:
        """Reloads active exchange accounts from encrypted SaaS database.
        Skips redundant Fernet decryption sweeps when DB revision has not changed (up to 120s TTL).
        Accounts with expired/inactive subscriptions are unloaded automatically unless
        they still hold an open/resting position that needs SL/TP bracket protection.
        """
        db = get_saas_db()
        cur_rev = db.get_accounts_revision() if hasattr(db, "get_accounts_revision") else None
        now_m = time.monotonic()
        if (
            not force
            and cur_rev is not None
            and self._loaded_accounts_revision == cur_rev
            and self._loaded_db_path == db.db_path
            and (now_m - self._last_reload_monotonic) < 120.0
        ):
            return
        rows = db.get_all_configured_accounts(include_secrets=True, only_enabled=False)
        existing_by_id = {acc.account_id: acc for acc in self.accounts if acc.account_id is not None}
        loaded: list[SharkExchangeExecutor] = []
        for row in rows:
            acc_id = row["id"]
            if not row.get("bot_enabled"):
                continue
            if not row.get("autotrade_allowed") and not db.has_open_or_resting_trades(acc_id):
                continue
            prev = existing_by_id.get(acc_id)
            ex_obj = SharkExchangeExecutor(
                name=row.get("label") or row.get("full_name") or f"Account_{acc_id}",
                api_key=row.get("api_key", ""),
                api_secret=row.get("api_secret", ""),
                telegram_chat_id=row.get("telegram_chat_id"),
                user_id=row.get("user_id"),
                account_id=acc_id,
                exchange=row.get("exchange", "shark"),
                margin_mode=row.get("margin_mode", "pct"),
                risk_pct=row.get("risk_pct", AUTO_TRADE_MARGIN_PCT),
                fixed_margin_inr=row.get("fixed_margin_inr", AUTO_TRADE_MARGIN_INR),
                leverage=row.get("leverage", 10),
                max_concurrent_trades=row.get("max_concurrent_trades", 5),
                max_daily_loss_inr=row.get("max_daily_loss_inr", 0.0),
                proxy_url=row.get("proxy_url"),
                is_primary_risk_source=False,
                auto_close_opposite_flips=bool(row.get("auto_close_opposite_flips", True)),
            )
            if prev:
                ex_obj._tp_order_count_cache = prev._tp_order_count_cache
                ex_obj._tp_sl_heal_lock = prev._tp_sl_heal_lock
                ex_obj._known_live_positions = prev._known_live_positions
                ex_obj._known_open_orders_by_sym = getattr(prev, "_known_open_orders_by_sym", {})
                ex_obj._notified_closed_ids = prev._notified_closed_ids
                ex_obj._notified_filled_positions = prev._notified_filled_positions
                ex_obj._bot_closed_pos_ids = getattr(prev, "_bot_closed_pos_ids", set())
                ex_obj._bot_closed_order_ids = getattr(prev, "_bot_closed_order_ids", set())
                ex_obj._bot_closed_symbols_ts = getattr(prev, "_bot_closed_symbols_ts", {})
                ex_obj._pending_manual_close_events = getattr(prev, "_pending_manual_close_events", [])
                ex_obj._manual_close_probe_queue = getattr(prev, "_manual_close_probe_queue", {})
                ex_obj._consumed_manual_exit_order_ids = getattr(prev, "_consumed_manual_exit_order_ids", set())
                ex_obj._session_active_symbols = prev._session_active_symbols
                ex_obj._pending_entry_orders = prev._pending_entry_orders
                ex_obj._expected_trade_meta = getattr(prev, "_expected_trade_meta", {})
                ex_obj._recent_closed_ts = prev._recent_closed_ts
                ex_obj._leverage_confirmed = prev._leverage_confirmed
                ex_obj._last_sync_at = prev._last_sync_at
                ex_obj._was_idle = prev._was_idle
                ex_obj._last_order_placed_at = prev._last_order_placed_at
            loaded.append(ex_obj)

        if not rows:
            is_saas_web = os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes")
            has_live_worker = bool((os.getenv("LIVE_WORKER_URL") or "").strip())
            if is_saas_web and has_live_worker:
                loaded = []
            else:
                from config import get_shark_accounts
                loaded = [
                    SharkExchangeExecutor(
                        name=cfg.get("name", f"Account_{i+1}"),
                        api_key=cfg.get("api_key"),
                        api_secret=cfg.get("api_secret"),
                        telegram_chat_id=cfg.get("telegram_chat_id"),
                        proxy_url=cfg.get("proxy_url"),
                        is_primary_risk_source=(i == 0),
                    )
                    for i, cfg in enumerate(get_shark_accounts())
                ]
        self.accounts = loaded
        self._loaded_accounts_revision = cur_rev
        self._loaded_db_path = db.db_path
        self._last_reload_monotonic = time.monotonic()
        logger.info(f"🚀 MultiAccountExecutor loaded {len(self.accounts)} active account(s): {[a.name for a in self.accounts]}")
        self._configure_manual_close_monitors(self.accounts)

    def _resolve_manual_close_mirror_pairs(self, configured_accs: list[SharkExchangeExecutor]) -> tuple[SharkExchangeExecutor | None, list[SharkExchangeExecutor]]:
        """Resolves optional manual-close mirror pairs (disabled by default)."""
        if len(configured_accs) < 2:
            return None, []
        if os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes"):
            return None, []
        if os.getenv("MIRROR_ANUJ_MANUAL_CLOSE_TO_MAIN", "false").strip().lower() not in ("1", "true", "yes"):
            return None, []
        all_accs = [a for a in (self.__dict__.get("accounts") or configured_accs) if a.is_configured()]
        if len(all_accs) < 2:
            all_accs = configured_accs
        target_acc = next((a for a in all_accs if getattr(a, "is_primary_risk_source", False)), all_accs[0])
        if getattr(target_acc, "user_id", None) is not None:
            return None, []
        raw_src = os.getenv("SHARK_MANUAL_CLOSE_MIRROR_SOURCES", "2,anuj").strip()
        tokens = [t.strip().lower() for t in raw_src.split(",") if t.strip()]
        target_name = str(getattr(target_acc, "name", "") or "")
        sources: list[SharkExchangeExecutor] = []
        for idx, acc in enumerate(all_accs):
            acc_name = str(getattr(acc, "name", "") or "")
            if acc is target_acc or (acc_name and acc_name == target_name) or getattr(acc, "user_id", None) is not None:
                continue
            idx_str = str(idx + 1)
            acc_l = acc_name.strip().lower()
            if any((tok.isdigit() and tok == idx_str) or (not tok.isdigit() and tok in acc_l) for tok in tokens):
                sources.append(acc)
        return target_acc, sources

    def _configure_manual_close_monitors(self, configured_accs: list[SharkExchangeExecutor]) -> None:
        _, sources = self._resolve_manual_close_mirror_pairs(configured_accs)
        source_ids = {id(s) for s in sources}
        for acc in configured_accs:
            enabled = (id(acc) in source_ids)
            acc._monitor_manual_close = enabled
            if not enabled:
                q = acc.__dict__.get("_manual_close_probe_queue")
                if isinstance(q, dict):
                    q.clear()
                evs = acc.__dict__.get("_pending_manual_close_events")
                if isinstance(evs, list):
                    evs.clear()

    async def _process_mirrored_manual_closes(
        self,
        configured_accs: list[SharkExchangeExecutor],
        session: aiohttp.ClientSession,
    ) -> None:
        """Closes Main_Account positions when Anuj manually closes a matching position on Shark."""
        target_acc, sources = self._resolve_manual_close_mirror_pairs(configured_accs)
        if not target_acc or not sources or not session:
            return
        mirrored_ids = self.__dict__.setdefault("_mirrored_manual_close_ids", set())
        if len(mirrored_ids) > 1000:
            mirrored_ids.clear()
        can_query_pos = (isinstance(session, aiohttp.ClientSession) or hasattr(target_acc.get_open_position, "assert_awaited"))

        for src_acc in sources:
            src_name = str(getattr(src_acc, "name", "") or "Anuj")
            tgt_name = str(getattr(target_acc, "name", "") or "Main_Account")
            events = list(getattr(src_acc, "_pending_manual_close_events", []) or [])
            if events:
                src_acc._pending_manual_close_events.clear()
            for ev in events:
                c_sym = clean_contract_symbol(str(ev.get("symbol") or ""))
                ev_dir = str(ev.get("direction") or "").upper()
                dedup_id = str(ev.get("exit_order_id") or ev.get("pos_id") or f"{src_name}:{c_sym}:{ev_dir}")
                if not c_sym or dedup_id in mirrored_ids:
                    continue
                mirrored_ids.add(dedup_id)

                src_acc._recent_closed_ts[c_sym] = time.time()
                live_main_pos = await target_acc.get_open_position(session, c_sym) if can_query_pos else target_acc._known_live_positions.get(c_sym)
                if not live_main_pos:
                    live_main_pos = target_acc._known_live_positions.get(c_sym)
                if not live_main_pos:
                    logger.info(f"🔄 Manual-close mirror [{src_name} -> {tgt_name}] skipped for {c_sym}: target account already flat.")
                    continue

                main_dir, main_qty = SharkExchangeExecutor._resolve_pos_dir_and_qty(live_main_pos)
                if main_qty <= 0 or (ev_dir in ("BUY", "SELL") and main_dir != ev_dir):
                    logger.warning(
                        f"⚠️ Manual-close mirror skipped for {c_sym}: [{src_name}] closed {ev_dir}, "
                        f"but [{tgt_name}] holds {main_dir} (qty={main_qty})."
                    )
                    continue

                ord_tag = ev.get("exit_order_id") or "?"
                reason_str = f"MIRROR ANUJ MANUAL CLOSE ({src_name} #{ord_tag} {ev.get('exit_type', 'MARKET')})"
                logger.warning(f"🔄 MIRRORING {src_name} MANUAL CLOSE -> closing {tgt_name} {c_sym} [{main_dir}] qty={main_qty}")
                if await target_acc.close_position_market(session, c_sym, reason=reason_str):
                    main_pid = str(live_main_pos.get("positionId") or live_main_pos.get("id") or c_sym)
                    target_acc._known_live_positions.pop(c_sym, None)
                    target_acc._pending_entry_orders.pop(c_sym, None)
                    target_acc._expected_trade_meta.pop(c_sym, None)
                    target_acc._reset_symbol_locks(c_sym)
                    target_acc._recent_closed_ts[c_sym] = time.time()
                    parity_ids = self.__dict__.get("_parity_synced_pos_ids")
                    if parity_ids is not None:
                        parity_ids.add((tgt_name, main_pid))
                        if ev.get("pos_id"):
                            parity_ids.add((src_name, str(ev["pos_id"])))
                    if target_acc._can_mutate_global_state():
                        try:
                            from state import update_latest_shark_state
                            update_latest_shark_state(c_sym, {"outcome": "MANUAL_CLOSE", "manual_mirror_source": src_name})
                        except Exception:
                            pass

    def get_account_by_user_id(self, user_id: int) -> SharkExchangeExecutor:
        for acc in self.accounts:
            if acc.user_id == int(user_id):
                return acc
        # Load even if bot_enabled is paused so user can still view portfolio & wallet
        rows = get_saas_db().get_user_exchange_accounts(int(user_id), include_secrets=True)
        if rows:
            r = rows[0]
            return SharkExchangeExecutor(
                name=r.get("label") or r.get("full_name") or f"User_{user_id}",
                api_key=r.get("api_key", ""),
                api_secret=r.get("api_secret", ""),
                telegram_chat_id=r.get("telegram_chat_id"),
                user_id=r.get("user_id"),
                account_id=r.get("id"),
                exchange=r.get("exchange", "shark"),
                margin_mode=r.get("margin_mode", "pct"),
                risk_pct=r.get("risk_pct", AUTO_TRADE_MARGIN_PCT),
                fixed_margin_inr=r.get("fixed_margin_inr", AUTO_TRADE_MARGIN_INR),
                leverage=r.get("leverage", 10),
                max_concurrent_trades=r.get("max_concurrent_trades", 5),
                max_daily_loss_inr=r.get("max_daily_loss_inr", 0.0),
                proxy_url=r.get("proxy_url"),
                auto_close_opposite_flips=bool(r.get("auto_close_opposite_flips", True)),
            )
        return None

    def get_account_by_id(self, account_id: int) -> SharkExchangeExecutor:
        for acc in self.accounts:
            if acc.account_id == int(account_id):
                return acc
        r = get_saas_db().get_exchange_account(int(account_id), include_secrets=True)
        if r:
            return SharkExchangeExecutor(
                name=r.get("label") or r.get("full_name") or f"Account_{account_id}",
                api_key=r.get("api_key", ""),
                api_secret=r.get("api_secret", ""),
                telegram_chat_id=r.get("telegram_chat_id"),
                user_id=r.get("user_id"),
                account_id=r.get("id"),
                exchange=r.get("exchange", "shark"),
                margin_mode=r.get("margin_mode", "pct"),
                risk_pct=r.get("risk_pct", AUTO_TRADE_MARGIN_PCT),
                fixed_margin_inr=r.get("fixed_margin_inr", AUTO_TRADE_MARGIN_INR),
                leverage=r.get("leverage", 10),
                max_concurrent_trades=r.get("max_concurrent_trades", 5),
                max_daily_loss_inr=r.get("max_daily_loss_inr", 0.0),
                proxy_url=r.get("proxy_url"),
                auto_close_opposite_flips=bool(r.get("auto_close_opposite_flips", True)),
            )
        return None

    @property
    def primary(self) -> SharkExchangeExecutor:
        return self.accounts[0] if self.accounts else SharkExchangeExecutor()

    def __getattr__(self, name):
        """Transparently delegates any non-overridden attribute/method to the primary account."""
        if self.accounts:
            return getattr(self.primary, name)
        raise AttributeError(f"'MultiAccountExecutor' has no attribute '{name}'")

    def is_configured(self) -> bool:
        return any(acc.is_configured() for acc in self.accounts)

    def get_account(self, identifier: str = None) -> SharkExchangeExecutor:
        """Finds account by index (1-based), name, or returns primary if default."""
        if not self.accounts:
            return None
        if not identifier:
            return self.primary
        ident = str(identifier).strip().lower()
        if ident in ("1", "main", "himanshu", "primary", "mine"):
            return self.accounts[0]
        if ident in ("2", "anuj", "anuj sharma", "sharma"):
            return self.accounts[1] if len(self.accounts) > 1 else self.accounts[0]
        if ident.isdigit():
            idx = int(ident) - 1
            if 0 <= idx < len(self.accounts):
                return self.accounts[idx]
        for acc in self.accounts:
            if ident in acc.name.lower():
                return acc
        return self.primary

    def get_all_configured_accounts(self) -> list[SharkExchangeExecutor]:
        return [acc for acc in self.accounts if acc.is_configured()]

    async def prewarm_account_snapshots(
        self,
        session: aiohttp.ClientSession,
        accounts: list[SharkExchangeExecutor] | None = None,
    ) -> None:
        """Concurrently warms positions, open orders, margin, and DB batch context once across all active accounts."""
        target_accs = list(accounts) if accounts is not None else self.get_all_configured_accounts()
        if not target_accs or not session:
            return

        try:
            from saas_db import get_saas_db
            u_ids = [a.user_id for a in target_accs if a.user_id is not None]
            a_ids = [a.account_id for a in target_accs if a.account_id is not None]
            if u_ids or a_ids:
                get_saas_db().preload_batch_context(user_ids=u_ids, account_ids=a_ids)
        except Exception:
            pass

        async def _warm_one(acc_obj: SharkExchangeExecutor):
            acc_obj._invalidate_order_caches()
            await asyncio.gather(
                acc_obj.get_open_positions(session),
                acc_obj.get_open_orders(session),
                acc_obj.get_available_margin_inr(session),
                return_exceptions=True,
            )

        await asyncio.gather(
            *[self._run_bounded(lambda a=acc: _warm_one(a), max_retries=1) for acc in target_accs],
            return_exceptions=True,
        )

    def probe_batch_candidates_from_snapshot(
        self,
        candidates: list[dict],
        accounts: list[SharkExchangeExecutor] | None = None,
        is_shock_active: bool = False,
    ) -> list[dict]:
        """Evaluates continuation, directional slot budgets, and duplicates across all accounts in 1 in-memory pass."""
        from config import is_btc_symbol
        from market_cache import is_commodity_symbol, is_stock_symbol

        target_accs = list(accounts) if accounts is not None else self.get_all_configured_accounts()
        now_ts = time.time()

        # Index prewarmed per-account exchange state once in <1ms across 200+ accounts
        acc_pos_map: list[dict[str, tuple[str, float, float]]] = []
        acc_ord_syms: list[set[str]] = []
        acc_dir_at_risk: list[dict[tuple[str, str], int]] = []
        acc_slot_fail: list[bool] = []

        for acc in target_accs:
            _, p_list = acc._positions_cache
            _, o_list = acc._orders_cache
            fetch_fail = (not getattr(acc, "_last_positions_fetch_ok", True)) or (not getattr(acc, "_last_orders_fetch_ok", True))
            acc_slot_fail.append(fetch_fail)
            p_list = p_list if isinstance(p_list, list) else []
            o_list = o_list if isinstance(o_list, list) else []

            pos_by_sym: dict[str, tuple[str, float, float]] = {}
            orders_by_sym: dict[str, list[dict]] = {}
            for o in o_list:
                s_o = acc.clean_sym(o)
                if s_o:
                    orders_by_sym.setdefault(s_o, []).append(o)

            risk_counts: dict[tuple[str, str], int] = {
                ("crypto", "BUY"): 0,
                ("crypto", "SELL"): 0,
                ("comm", "BUY"): 0,
                ("comm", "SELL"): 0,
            }
            counted_syms: dict[tuple[str, str], set[str]] = {
                ("crypto", "BUY"): set(),
                ("crypto", "SELL"): set(),
                ("comm", "BUY"): set(),
                ("comm", "SELL"): set(),
            }

            for p in p_list:
                p_sym = acc.clean_sym(p)
                sh_sym = to_shark_symbol(p_sym)
                if not p_sym:
                    continue
                p_q = 0.0
                for qk in ("quantity", "holdQty", "openQty", "posQty", "size", "amount", "positionAmount"):
                    val = p.get(qk)
                    if val is not None:
                        try:
                            fv = abs(float(val))
                            if fv > 0:
                                p_q = fv
                                break
                        except Exception:
                            pass
                if p_q <= 0:
                    continue
                p_dr = str(p.get("positionType") or p.get("positionSide") or p.get("side") or "").upper()
                p_d = "BUY" if p_dr in ("LONG", "BUY") else "SELL"
                entry_p = float(p.get("entryPrice") or p.get("avgPrice") or 0)
                if entry_p <= 0:
                    pos_sz = abs(float(p.get("positionSize") or 0))
                    if pos_sz > 0 and p_q > 0:
                        entry_p = pos_sz / p_q
                pos_by_sym[sh_sym] = (p_d, entry_p, p_q)

                sl_prices = []
                for o_ord in orders_by_sym.get(p_sym, []):
                    typ_u = str(o_ord.get("type") or "").upper()
                    sub_u = str(o_ord.get("subType") or "").upper()
                    lnk_u = str(o_ord.get("linkType") or "").upper()
                    place_u = str(o_ord.get("placeType") or "").upper()
                    is_sl = (
                        typ_u in ("STOP_MARKET", "STOP_LIMIT", "STOP")
                        or sub_u == "STOP_LOSS"
                        or lnk_u == "ORDER_SL"
                        or (place_u == "POSITION" and (o_ord.get("stopLossPrice") or o_ord.get("stopPrice")))
                    ) and not (place_u == "ORDER_FORM" and typ_u == "LIMIT")
                    if is_sl:
                        px = float(o_ord.get("stopLossPrice") or o_ord.get("stopPrice") or o_ord.get("triggerPrice") or o_ord.get("price") or 0)
                        if px > 0:
                            sl_prices.append(px)

                is_be = False
                if entry_p > 0 and sl_prices:
                    if p_d == "BUY":
                        is_be = min(sl_prices) >= entry_p * 0.9995
                    else:
                        is_be = max(sl_prices) <= entry_p * 1.0005

                scope = "comm" if is_commodity_symbol(p_sym) else "crypto"
                counted_syms[(scope, p_d)].add(p_sym)
                if not is_be:
                    risk_counts[(scope, p_d)] += 1

            pending_syms = set()
            for o_ent in o_list:
                place_u = str(o_ent.get("placeType") or "").upper()
                sub_u = str(o_ent.get("subType") or "").upper()
                typ_u = str(o_ent.get("type") or "").upper()
                if (
                    place_u == "POSITION"
                    or o_ent.get("reduceOnly")
                    or sub_u in ("STOP_LOSS", "TAKE_PROFIT")
                    or typ_u in ("STOP_MARKET", "STOP_LIMIT", "STOP")
                ):
                    continue
                o_sym = acc.clean_sym(o_ent)
                if o_sym and typ_u == "LIMIT" and place_u in ("ORDER_FORM", ""):
                    pending_syms.add(to_shark_symbol(o_sym))
                if not o_sym:
                    continue
                o_side = str(o_ent.get("side") or "").upper()
                o_dir = "BUY" if o_side in ("BUY", "LONG") else ("SELL" if o_side in ("SELL", "SHORT") else "")
                if o_dir:
                    scope = "comm" if is_commodity_symbol(o_sym) else "crypto"
                    if o_sym not in counted_syms[(scope, o_dir)]:
                        counted_syms[(scope, o_dir)].add(o_sym)
                        risk_counts[(scope, o_dir)] += 1

            unexpired_local = set()
            for sym_k, ts_val in list(acc._session_active_symbols.items()):
                if sym_k in pos_by_sym or sym_k in pending_syms or (now_ts - ts_val < 120.0):
                    unexpired_local.add(sym_k)
                else:
                    acc._session_active_symbols.pop(sym_k, None)

            acc_pos_map.append(pos_by_sym)
            acc_ord_syms.append(set(pos_by_sym.keys()) | pending_syms | unexpired_local)
            acc_dir_at_risk.append(risk_counts)

        probes = []
        for cand in candidates:
            sym = cand["symbol"]
            sig = cand["signal"]
            cand_dir = "BUY" if str(sig).upper() in ("BUY", "LONG") else "SELL"
            sh_sym = to_shark_symbol(sym)
            is_comm_slot = is_commodity_symbol(sym)
            is_exempt_shock = is_comm_slot or is_stock_symbol(sym)
            slot_cap = 2 if (is_comm_slot or (is_shock_active and not is_exempt_shock) or cand.get("is_runaway_chase")) else 5
            scope = "comm" if is_comm_slot else "crypto"

            cont_acc_names = set()
            blocked_accounts = []
            acc_at_risk_counts: dict[str, int] = {}
            all_active = True

            for idx, acc in enumerate(target_accs):
                pos_info = acc_pos_map[idx].get(sh_sym)
                if pos_info and pos_info[0] == cand_dir:
                    cont_acc_names.add(acc.name)
                if acc_slot_fail[idx] or (sh_sym not in acc_ord_syms[idx]):
                    if not acc_slot_fail[idx]:
                        all_active = False
                cnt = acc_dir_at_risk[idx][(scope, cand_dir)]
                acc_at_risk_counts[acc.name] = cnt
                if not is_btc_symbol(sym) and cnt >= slot_cap:
                    blocked_accounts.append(acc.name)

            is_same_dir_cont = bool(cont_acc_names)
            is_saas_web = os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes")
            has_partner_opp_conflict = (not is_saas_web) and len(target_accs) >= 2 and any(
                acc_pos_map[idx].get(sh_sym) and acc_pos_map[idx][sh_sym][0] != cand_dir
                for idx in range(len(target_accs))
            )
            allowed_any = (not has_partner_opp_conflict) and (is_btc_symbol(sym) or (len(blocked_accounts) < len(target_accs)))
            reason_str = (
                f"Cross-account opposite-direction conflict on {sym} vs {cand_dir}" if has_partner_opp_conflict
                else ("OK (BTC Exempt)" if is_btc_symbol(sym) else ("OK" if allowed_any else f"Directional {cand_dir} slot limit ({slot_cap}) reached across all accounts"))
            )
            probes.append({
                "cand": cand,
                "sym": sym,
                "sig": sig,
                "cand_dir": cand_dir,
                "is_comm_slot": is_comm_slot,
                "is_exempt_shock": is_exempt_shock,
                "slot_cap": slot_cap,
                "is_same_dir_cont": is_same_dir_cont,
                "slot_info": {
                    "allowed": allowed_any,
                    "blocked_accounts": blocked_accounts,
                    "account_at_risk_counts": acc_at_risk_counts,
                    "reason": reason_str,
                },
                "has_active_all": bool(target_accs) and all_active and (not is_same_dir_cont),
                "cont_acc_names": cont_acc_names,
            })
        return probes

    def clean_sym(self, p) -> str:
        return self.primary.clean_sym(p) if self.primary else ""

    def extract_order_qty(self, obj: dict) -> float:
        return self.primary.extract_order_qty(obj) if self.primary else 0.0

    async def get_available_margin_inr(self, session: aiohttp.ClientSession) -> float:
        return await self.primary.get_available_margin_inr(session)

    async def get_open_positions(self, session: aiohttp.ClientSession) -> list:
        return await self.primary.get_open_positions(session)

    async def cancel_all_open_orders(self, session: aiohttp.ClientSession, symbol: str) -> bool:
        """Cancels open unfilled ENTRY orders across ALL configured accounts while protecting open positions."""
        configured_accs = [acc for acc in self.accounts if acc.is_configured()]
        if not configured_accs:
            return True
        results = await asyncio.gather(*[
            self._run_bounded(lambda a=acc: a.cancel_all_open_orders(session, symbol), max_retries=1)
            for acc in configured_accs
        ], return_exceptions=True)
        return all(r is True for r in results)

    cancel_open_orders_for_symbol = cancel_all_open_orders

    async def place_tp_limits(
        self,
        session: aiohttp.ClientSession,
        symbol: str,
        direction: str,
        entry: float,
        tp1: float,
        tp2: float,
        tp3: float = None,
        initial_sl: float = None,
        adx: float = None,
        target_r: float = None,
        tf_label: str = "",
    ) -> bool:
        """Places/refreshes TP limits across ALL configured accounts holding an open position for symbol."""
        configured_accs = [acc for acc in self.accounts if acc.is_configured()]
        if not configured_accs:
            return False

        async def _place_if_open(acc):
            pos = await acc.get_open_position(session, symbol)
            if not pos:
                return None
            return await acc.place_tp_limits(
                session, symbol, direction, entry, tp1, tp2,
                tp3=tp3, initial_sl=initial_sl, adx=adx, target_r=target_r, tf_label=tf_label,
            )

        from saas_db import get_saas_db
        with get_saas_db().batch_writes():
            results = await asyncio.gather(*[
                self._run_bounded(lambda a=acc: _place_if_open(a), max_retries=1)
                for acc in configured_accs
            ], return_exceptions=True)
        return any(r is True for r in results)

    async def modify_stop_loss(
        self,
        session: aiohttp.ClientSession,
        symbol: str,
        direction: str,
        new_sl: float,
        qty: float,
        is_trailed: bool = False,
    ) -> bool:
        """Modifies SL across ALL configured accounts holding an open position for symbol."""
        configured_accs = [acc for acc in self.accounts if acc.is_configured()]
        if not configured_accs:
            return False

        async def _mod_if_open(acc):
            pos = await acc.get_open_position(session, symbol)
            if not pos:
                return None
            return await acc.modify_stop_loss(session, symbol, direction, new_sl, qty, is_trailed=is_trailed)

        from saas_db import get_saas_db
        with get_saas_db().batch_writes():
            results = await asyncio.gather(*[
                self._run_bounded(lambda a=acc: _mod_if_open(a), max_retries=1)
                for acc in configured_accs
            ], return_exceptions=True)
        return any(r is True for r in results)

    async def close_position_market(self, session: aiohttp.ClientSession, symbol: str, reason: str = "TIMEOUT") -> bool:
        """Closes active position across ALL configured accounts holding symbol."""
        configured_accs = [acc for acc in self.accounts if acc.is_configured()]
        if not configured_accs:
            return False

        async def _close_if_open(acc):
            pos = await acc.get_open_position(session, symbol)
            if not pos:
                return None
            return await acc.close_position_market(session, symbol, reason=reason)

        from saas_db import get_saas_db
        with get_saas_db().batch_writes():
            results = await asyncio.gather(*[
                self._run_bounded(lambda a=acc: _close_if_open(a), max_retries=1)
                for acc in configured_accs
            ], return_exceptions=True)
        return any(r is True for r in results)

    async def get_open_position(self, session: aiohttp.ClientSession, symbol: str) -> dict:
        configured_accs = [acc for acc in self.accounts if acc.is_configured()]
        if not configured_accs:
            return None
        if len(configured_accs) == 1:
            return await configured_accs[0].get_open_position(session, symbol)
        results = await asyncio.gather(*[
            self._run_bounded(lambda a=acc: a.get_open_position(session, symbol), max_retries=1)
            for acc in configured_accs
        ], return_exceptions=True)
        for res in results:
            if isinstance(res, dict) and res:
                return res
        return None

    async def has_active_trade_on_exchange(self, session: aiohttp.ClientSession, symbol: str, signal: str = None) -> bool:
        """
        Multi-Account Single Order Shield:
        Only returns True if ALL configured accounts already hold an active position or resting order for this symbol.
        If ANY account lacks the trade, returns False so execute_signal_trade() can place the order on missing accounts
        while existing accounts automatically trail their SL/TP!
        """
        configured_accs = [acc for acc in self.accounts if acc.is_configured()]
        if not configured_accs:
            return False
        checks = await asyncio.gather(*[
            self._run_bounded(lambda a=acc: a.has_active_trade_on_exchange(session, symbol, signal=signal), max_retries=1)
            for acc in configured_accs
        ], return_exceptions=True)
        return all(isinstance(c, bool) and c for c in checks)

    async def has_active_same_dir_position(self, session: aiohttp.ClientSession, symbol: str, signal: str) -> bool:
        """Returns True if any configured account holds a live open position for symbol in signal's direction."""
        configured_accs = [acc for acc in self.accounts if acc.is_configured()]
        if not configured_accs:
            return False
        checks = await asyncio.gather(*[
            self._run_bounded(lambda a=acc: a.has_active_same_dir_position(session, symbol, signal), max_retries=1)
            for acc in configured_accs
        ], return_exceptions=True)
        return any(c is True for c in checks)

    async def get_directional_risk_slots(
        self,
        session: aiohttp.ClientSession,
        signal: str,
        max_at_risk: int = 5,
        batch_submitted_syms: list = None,
        symbol: str = "",
    ) -> dict:
        """Checks directional risk slots per account; tracks blocked_accounts so full accounts strictly keep their cap."""
        configured_accs = [acc for acc in self.accounts if acc.is_configured()]
        if not configured_accs:
            return {"allowed": True, "at_risk_count": 0, "at_risk_syms": [], "breakeven_syms": [], "blocked_accounts": [], "reason": "OK"}
        if len(configured_accs) == 1:
            res_single = await configured_accs[0].get_directional_risk_slots(
                session,
                signal=signal,
                max_at_risk=max_at_risk,
                batch_submitted_syms=batch_submitted_syms,
                symbol=symbol,
            )
            res_single = dict(res_single)
            res_single["blocked_accounts"] = [] if res_single.get("allowed", False) else [configured_accs[0].name]
            return res_single
        results = await asyncio.gather(*[
            self._run_bounded(
                lambda a=acc: a.get_directional_risk_slots(
                    session, signal=signal, max_at_risk=max_at_risk, batch_submitted_syms=batch_submitted_syms, symbol=symbol
                ),
                max_retries=1,
            )
            for acc in configured_accs
        ], return_exceptions=True)
        blocked_accounts = []
        valid_pairs = []
        for acc, r in zip(configured_accs, results):
            if isinstance(r, dict):
                valid_pairs.append((acc, r))
                if not r.get("allowed", False):
                    blocked_accounts.append(acc.name)
        allowed_any = any(r.get("allowed", False) for _, r in valid_pairs)
        primary_res = dict(valid_pairs[0][1]) if valid_pairs else {"allowed": True, "at_risk_count": 0, "at_risk_syms": [], "breakeven_syms": [], "reason": "OK"}
        primary_res["allowed"] = allowed_any
        primary_res["blocked_accounts"] = blocked_accounts
        primary_res["account_at_risk_counts"] = {acc.name: int(r.get("at_risk_count", 0) or 0) for acc, r in valid_pairs}
        return primary_res

    async def execute_signal_trade(
        self,
        session: aiohttp.ClientSession,
        symbol: str,
        signal: str,
        entry: float,
        sl: float,
        tp1: float,
        tp2: float = None,
        tp3: float = None,
        aligned_count: int = 3,
        adx: float = None,
        allow_during_maintenance: bool = False,
        force_market: bool = False,
        skip_accounts: list = None,
        is_choppy: bool = None,
        preserve_tp: bool = False,
        target_r: float = None,
        full_trail_mode: bool = None,
        trail_trigger_r: float = None,
        trail_lock_r: float = None,
        trail_gap_r: float = None,
        auto_be_r: float = None,
        tf_label: str = "",
        unique_key: str = "",
        is_runaway_chase: bool = False,
    ) -> dict:
        """
        Executes trade across ALL eligible configured accounts concurrently (Copy Trading)!
        Each account sizes independently based on its own free margin on Shark Exchange.
        Accounts listed in `skip_accounts` (e.g. already at Max 5 directional slots) are cleanly skipped.
        """
        clean_sym_chk = to_shark_symbol(symbol)
        await refresh_shark_supported_contracts(session)
        if is_unsupported_shark_contract(clean_sym_chk):
            reason_un = f"{clean_sym_chk} is not listed on Shark Exchange (Error 2303 — signal only)."
            return {"status": "skipped", "reason": reason_un, "unsupported_contract": True, "failed_accounts": [], "account_results": []}

        skip_set = {str(x) for x in (skip_accounts or [])}
        all_configured = [acc for acc in self.accounts if acc.is_configured()]
        configured_accs = [acc for acc in all_configured if acc.name not in skip_set]
        if not configured_accs:
            reason_msg = f"All accounts blocked or skipped ({', '.join(sorted(skip_set)) or 'None configured'})"
            logger.info(f"Skipping multi-account dispatch for {symbol} [{signal}]: {reason_msg}")
            return {"status": "skipped", "reason": reason_msg, "failed_accounts": [], "account_results": []}

        for acc_ws in configured_accs:
            await acc_ws._ensure_auth_stream(session)

        if not allow_during_maintenance:
            from config import is_night_maintenance_window, is_pre_night_purge_window
            if is_night_maintenance_window():
                msg = "Night Maintenance Mode active (12:30 AM - 05:30 AM IST) — Auto-execution paused."
                logger.info(f"🌙 MULTI-ACCOUNT MAINTENANCE SHIELD: Blocked {symbol} [{signal}] ({msg})")
                return {"status": "skipped", "reason": msg, "failed_accounts": [], "account_results": []}
            if (not force_market) and is_pre_night_purge_window():
                msg_p = "Pre-Night Purge Buffer active (12:15 AM - 12:30 AM IST) — Avoiding LIMIT entry right before 12:30 AM purge."
                logger.info(f"🌙 MULTI-ACCOUNT PRE-NIGHT PURGE SHIELD: Blocked {symbol} [{signal}] ({msg_p})")
                return {"status": "skipped", "reason": msg_p, "failed_accounts": [], "account_results": []}

        logger.info(f"⚡ MULTI-ACCOUNT DISPATCH: Executing {symbol} [{signal}] across {len(configured_accs)} account(s): {[a.name for a in configured_accs]}")

        is_saas_web_disp = os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes")
        sig_dir_guard = "BUY" if str(signal).upper() in ("BUY", "LONG") else "SELL"
        if (not is_saas_web_disp) and len(all_configured) >= 2:
            opp_holders = []
            for a_chk in all_configured:
                p_cached = getattr(a_chk, "_known_live_positions", {}).get(clean_sym_chk)
                d_c, q_c = SharkExchangeExecutor._resolve_pos_dir_and_qty(p_cached)
                if d_c and q_c > 0 and d_c != sig_dir_guard:
                    opp_holders.append(f"{a_chk.name} ({d_c})")
            if not opp_holders and (isinstance(session, aiohttp.ClientSession) or any(hasattr(a.get_open_position, "assert_awaited") for a in all_configured)):
                pos_chks = await asyncio.gather(*[a.get_open_position(session, clean_sym_chk) for a in all_configured], return_exceptions=True)
                for a_chk, p_live in zip(all_configured, pos_chks):
                    if isinstance(p_live, dict):
                        d_c, q_c = SharkExchangeExecutor._resolve_pos_dir_and_qty(p_live)
                        if d_c and q_c > 0 and d_c != sig_dir_guard:
                            opp_holders.append(f"{a_chk.name} ({d_c})")
            if opp_holders:
                opp_msg = f"Cross-account opposite-direction shield: {', '.join(opp_holders)} already holds opposite to {sig_dir_guard} on {clean_sym_chk}."
                logger.warning(f"🛡️ {opp_msg} Blocking dispatch cleanly.")
                return {"status": "skipped", "reason": opp_msg, "failed_accounts": [], "account_results": []}

        dispatch_entry = entry
        bbo_pre_anchored = False
        if is_runaway_chase and (not force_market) and configured_accs:
            mult_chk = get_symbol_price_multiplier(clean_sym_chk, entry)
            scaled_entry = entry * mult_chk
            scaled_sl = sl * mult_chk
            bid_bbo, ask_bbo = await configured_accs[0].get_shark_bbo(session, clean_sym_chk)
            if bid_bbo is not None or ask_bbo is not None:
                anchored_shark, bbo_skip = SharkExchangeExecutor._compute_chase_entry_from_bbo(
                    clean_sym_chk, signal, scaled_entry, scaled_sl, bid_bbo, ask_bbo
                )
                if bbo_skip:
                    logger.info(f"⏭️ MULTI-ACCOUNT CHASE BBO SKIP: {clean_sym_chk} [{signal}] — {bbo_skip}")
                    return {"status": "skipped", "reason": bbo_skip, "failed_accounts": [], "account_results": []}
                if anchored_shark > 0:
                    dispatch_entry = (anchored_shark / mult_chk) if mult_chk > 0 else anchored_shark
                    bbo_pre_anchored = True
                    if abs(anchored_shark - scaled_entry) / max(scaled_entry, 1e-12) > 1e-6:
                        logger.info(
                            f"🎯 MULTI-ACCOUNT CHASE BBO ANCHORED: {clean_sym_chk} [{signal}] "
                            f"{scaled_entry} -> {anchored_shark} (bid={bid_bbo}, ask={ask_bbo})"
                        )

        sem = asyncio.Semaphore(max(1, getattr(self, "_max_concurrency", 10)))

        async def _run_acc(acc_obj):
            async with sem:
                return await acc_obj.execute_signal_trade(
                    session, symbol, signal, dispatch_entry, sl, tp1, tp2,
                    tp3=tp3, aligned_count=aligned_count, adx=adx,
                    allow_during_maintenance=allow_during_maintenance,
                    force_market=force_market,
                    is_choppy=is_choppy,
                    preserve_tp=preserve_tp,
                    target_r=target_r,
                    full_trail_mode=full_trail_mode,
                    trail_trigger_r=trail_trigger_r,
                    trail_lock_r=trail_lock_r,
                    trail_gap_r=trail_gap_r,
                    auto_be_r=auto_be_r,
                    tf_label=tf_label,
                    unique_key=unique_key,
                    is_runaway_chase=is_runaway_chase,
                    _bbo_pre_anchored=bbo_pre_anchored,
                )

        tasks = [_run_acc(acc) for acc in configured_accs]
        from saas_db import get_saas_db
        with get_saas_db().batch_writes():
            results = await asyncio.gather(*tasks, return_exceptions=True)

        account_results = []
        succeeded = []
        trailed = []
        failed = []
        primary_result = None

        for i, res in enumerate(results):
            acc_name = configured_accs[i].name
            if isinstance(res, Exception):
                err_txt = str(res)
                logger.error(f"❌ Execution exception on [{acc_name}]: {err_txt}")
                rec = {"account": acc_name, "status": "error", "reason": err_txt}
                account_results.append(rec)
                failed.append(rec)
            elif isinstance(res, dict):
                st_val = res.get("status", "skipped")
                rsn_val = res.get("reason", "OK")
                logger.info(f"✅ Execution result for [{acc_name}]: status={st_val} reason={rsn_val}")
                rec = {"account": acc_name, "status": st_val, "reason": rsn_val, "total_qty": res.get("total_qty", 0)}
                account_results.append(rec)
                if st_val == "success":
                    succeeded.append(res)
                elif st_val == "trailed":
                    trailed.append(res)
                else:
                    failed.append(rec)
                if i == 0:
                    primary_result = res
            else:
                logger.info(f"Execution result for [{acc_name}]: {res}")
                rec = {"account": acc_name, "status": "error", "reason": str(res)}
                account_results.append(rec)
                failed.append(rec)

        if succeeded:
            base = dict(succeeded[0])
            base["status"] = "partial_success" if failed else "success"
            base["failed_accounts"] = failed
            base["account_results"] = account_results
            return base

        if trailed:
            base = dict(trailed[0])
            base["status"] = "partial_success" if failed else "trailed"
            base["failed_accounts"] = failed
            base["account_results"] = account_results
            return base

        combined_reasons = " | ".join([f"{f['account']}: {f['reason']}" for f in failed]) if failed else (primary_result.get("reason", "Execution failed") if isinstance(primary_result, dict) else "Execution failed")
        overall_status = "error" if any(f["status"] == "error" for f in failed) else "skipped"
        unsupported_flag = any(isinstance(r, dict) and r.get("unsupported_contract") for r in results)
        return {
            "status": overall_status,
            "reason": combined_reasons,
            "unsupported_contract": unsupported_flag,
            "failed_accounts": failed,
            "account_results": account_results,
        }

    async def sync_and_manage_live_orders(self, session: aiohttp.ClientSession, target_accounts: list = None) -> None:
        """Monitors, heals, and trails orders across ALL accounts concurrently in a single bounded wave."""
        is_saas_web = os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes")
        default_idle = "45" if is_saas_web else "20"
        idle_interval = max(5.0, float(os.getenv("SHARK_IDLE_SYNC_INTERVAL_SECONDS", default_idle)))
        now_m = time.monotonic()

        async def _sync_one(acc_obj):
            if (
                acc_obj._was_idle
                and (now_m - acc_obj._last_sync_at) < idle_interval
                and (acc_obj._last_order_placed_at <= 0.0 or (now_m - acc_obj._last_order_placed_at) > 60.0)
            ):
                return
            return await self._run_bounded(lambda a=acc_obj: a.sync_and_manage_live_orders(session), max_retries=1)

        acc_pool = self.accounts if target_accounts is None else target_accounts
        configured_accs = [acc for acc in acc_pool if acc.is_configured()]
        self._configure_manual_close_monitors(configured_accs)
        active_sync_accs = [
            acc for acc in configured_accs
            if not (
                acc._was_idle
                and not acc.__dict__.get("_manual_close_probe_queue")
                and (now_m - acc._last_sync_at) < idle_interval
                and (acc._last_order_placed_at <= 0.0 or (now_m - acc._last_order_placed_at) > 60.0)
            )
        ]
        if active_sync_accs:
            from saas_db import get_saas_db
            db = get_saas_db()
            try:
                db.preload_batch_context(
                    user_ids=[a.user_id for a in active_sync_accs if a.user_id is not None],
                    account_ids=[a.account_id for a in active_sync_accs if a.account_id is not None],
                )
            except Exception:
                pass
            with db.batch_writes():
                await asyncio.gather(
                    *[self._run_bounded(lambda a=acc_obj: a.sync_and_manage_live_orders(session), max_retries=1) for acc_obj in active_sync_accs],
                    return_exceptions=True,
                )
        if len(configured_accs) >= 2 and not is_saas_web:
            try:
                await self._process_mirrored_manual_closes(configured_accs, session=session)
            except Exception as e_mir:
                logger.debug(f"Manual-close mirror processing error: {e_mir}")
        # Cross-account fill parity is strictly for 2-account master+partner worker mode, never multi-tenant SaaS
        if len(configured_accs) >= 2 and not is_saas_web and not all(acc._was_idle for acc in configured_accs):
            try:
                await self._check_cross_account_direction_split(configured_accs, session=session)
            except Exception as e_spl:
                logger.debug(f"Cross-account direction split check error: {e_spl}")
            try:
                await self.sync_accounts_fill_parity(session)
            except Exception as e_par:
                logger.debug(f"Multi-account fill parity check error: {e_par}")

    async def _check_cross_account_direction_split(
        self,
        configured_accs: list[SharkExchangeExecutor],
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        """Detects when copy-trading accounts hold opposite directions on the same symbol, alerts, and auto-closes accidental partner flips."""
        if len(configured_accs) < 2:
            return
        dir_split_map = self.__dict__.get("_dir_split_alert_ts")
        if dir_split_map is None:
            dir_split_map = {}
            self._dir_split_alert_ts = dir_split_map
        by_sym: dict[str, list[tuple[SharkExchangeExecutor, str, float, float]]] = {}
        for acc in configured_accs:
            for sym, pos in list(getattr(acc, "_known_live_positions", {}).items()):
                d_str, qty_v = SharkExchangeExecutor._resolve_pos_dir_and_qty(pos)
                e_px = float((pos or {}).get("entryPrice") or (pos or {}).get("avgPrice") or 0.0)
                if sym and d_str in ("BUY", "SELL") and qty_v > 0:
                    by_sym.setdefault(sym, []).append((acc, d_str, qty_v, e_px))
        auto_close_split = os.getenv("AUTO_CLOSE_PARTNER_DIRECTION_SPLIT", "true").strip().lower() in ("1", "true", "yes")
        accs_dict_list = self.__dict__.get("accounts")
        primary_acc = accs_dict_list[0] if accs_dict_list else configured_accs[0]
        now_t = time.time()
        for sym, entries in by_sym.items():
            dirs = {d for _, d, _, _ in entries}
            if len(dirs) <= 1:
                continue
            prim_entry = next(((a, d, q, ep) for a, d, q, ep in entries if a is primary_acc or a.name == primary_acc.name), None)
            auto_closed_names: list[str] = []
            if (
                auto_close_split
                and session is not None
                and prim_entry is not None
                and (isinstance(session, aiohttp.ClientSession) or any(hasattr(a.close_position_market, "assert_awaited") for a, _, _, _ in entries))
            ):
                prim_dir = prim_entry[1]
                raw_st = None
                try:
                    raw_st = getattr(primary_acc, "_expected_trade_meta", {}).get(sym) or primary_acc._load_account_symbol_state(sym)
                except Exception:
                    raw_st = None
                prim_opposes_bot = False
                if raw_st and isinstance(raw_st, dict) and str(raw_st.get("outcome") or "").upper() in ("", "PENDING", "OPEN"):
                    prim_opposes_bot = not SharkExchangeExecutor._is_state_direction_match(raw_st, prim_dir)
                if not prim_opposes_bot:
                    for acc, d_str, qty_v, _ in entries:
                        if acc is primary_acc or acc.name == primary_acc.name or d_str == prim_dir:
                            continue
                        ac_key = ("autoclose", sym, acc.name, d_str)
                        if (now_t - float(dir_split_map.get(ac_key) or 0.0)) < 120.0:
                            continue
                        dir_split_map[ac_key] = now_t
                        logger.critical(
                            f"🛑 AUTO-CLOSING PARTNER OPPOSITE FLIP [{acc.name}] {sym} [{d_str}]: "
                            f"Primary [{primary_acc.name}] holds {prim_dir}."
                        )
                        if await acc.close_position_market(session, sym, reason=f"OPPOSITE DIRECTION GUARD (Primary holds {prim_dir})"):
                            acc._recent_closed_ts[sym] = time.time()
                            pid = str((acc._known_live_positions.get(sym) or {}).get("positionId") or sym)
                            acc._known_live_positions.pop(sym, None)
                            parity_ids = self.__dict__.get("_parity_synced_pos_ids")
                            if parity_ids is not None:
                                parity_ids.add((acc.name, pid))
                            auto_closed_names.append(f"{acc.name} ({d_str} Qty={qty_v})")

            sig_key = (sym, tuple(sorted((a.name, d) for a, d, _, _ in entries)))
            if (now_t - float(dir_split_map.get(sig_key) or 0.0)) < 1800.0 and not auto_closed_names:
                continue
            dir_split_map[sig_key] = now_t
            lines = "\n".join(
                f"• <b>{a.name}:</b> {d} (Qty={q} @ {format_price(ep) if ep > 0 else '?'})"
                for a, d, q, ep in entries
            )
            action_note = (
                f"\n\n🛑 <b>Auto-Closed Partner Flip:</b> {', '.join(auto_closed_names)} closed at market so opposing directions never stay open."
                if auto_closed_names
                else "\n\n<i>Accounts hold opposite directions (usually from Shark Android Reverse/2x order). Check Shark App immediately!</i>"
            )
            logger.critical(f"🚨 CROSS-ACCOUNT DIRECTION SPLIT on {sym}: {[(a.name, d, q) for a, d, q, _ in entries]} closed={auto_closed_names}")
            await configured_accs[0].send_alert(
                f"🚨 <b>CROSS-ACCOUNT DIRECTION SPLIT DETECTED</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"<b>Asset:</b> {sym}\n{lines}{action_note}"
            )

    async def sync_accounts_fill_parity(self, session: aiohttp.ClientSession) -> None:
        """
        Ensures every configured account holds the exact same active positions.
        If Account A filled a limit order and Account B still has an unfilled resting
        entry order (or missed the fill within 15 min of Account A opening), cancel
        Account B's resting entry and market-fill it immediately with matching SL/TP.
        """
        configured_accs = [acc for acc in self.accounts if acc.is_configured()]
        if len(configured_accs) < 2:
            return

        pos_results, ord_results = await asyncio.gather(
            asyncio.gather(*[self._run_bounded(lambda a=acc: a.get_open_positions(session), max_retries=1) for acc in configured_accs], return_exceptions=True),
            asyncio.gather(*[self._run_bounded(lambda a=acc: a.get_open_orders(session), max_retries=1) for acc in configured_accs], return_exceptions=True),
        )

        acc_pos: dict[str, dict[str, dict]] = {}
        acc_orders: dict[str, dict[str, list]] = {}
        for idx, acc in enumerate(configured_accs):
            p_map: dict[str, dict] = {}
            if isinstance(pos_results[idx], list):
                for p in pos_results[idx]:
                    s = clean_contract_symbol(acc.clean_sym(p))
                    if s and abs(float(p.get("quantity") or p.get("positionAmount") or 0)) > 0:
                        p_map[s] = p
            o_map: dict[str, list] = {}
            if isinstance(ord_results[idx], list):
                for o in ord_results[idx]:
                    s = clean_contract_symbol(acc.clean_sym(o))
                    if s:
                        o_map.setdefault(s, []).append(o)
            acc_pos[acc.name] = p_map
            acc_orders[acc.name] = o_map

        if len(self._parity_synced_pos_ids) > 1000:
            self._parity_synced_pos_ids.clear()

        # Record positions already open simultaneously across accounts so a slightly earlier TP/SL close
        # on Account B never misleads parity into re-opening a finished trade.
        for acc_i in configured_accs:
            for sym_i, pos_i in acc_pos[acc_i.name].items():
                pid_i = str(pos_i.get("positionId") or pos_i.get("id") or pos_i.get("createdAt") or sym_i)
                for acc_j in configured_accs:
                    if acc_j.name != acc_i.name and sym_i in acc_pos[acc_j.name]:
                        self._parity_synced_pos_ids.add((acc_j.name, pid_i))

        sync_tasks = []
        now_utc = datetime.now(timezone.utc)
        from indicators import FULL_TRAIL_DEFAULT_TARGET_R, clamp_sl_to_asset_bounds, get_min_sl_percent, get_sl_cap_percent, get_btc_shock_context
        from market_cache import is_commodity_symbol, is_stock_symbol
        shock_ctx_p = get_btc_shock_context()
        parity_submitted: dict[tuple[str, str], list[str]] = {}
        acc_pos_ok = {acc.name: getattr(acc, "_last_positions_fetch_ok", True) for acc in configured_accs}
        acc_ord_ok = {acc.name: getattr(acc, "_last_orders_fetch_ok", True) for acc in configured_accs}
        for acc_a in configured_accs:
            for sym, pos_a in acc_pos[acc_a.name].items():
                pos_id = str(pos_a.get("positionId") or pos_a.get("id") or pos_a.get("createdAt") or sym)
                created_raw = pos_a.get("createdAt") or pos_a.get("createdTime") or pos_a.get("time") or pos_a.get("updatedAt")
                age_sec = None
                if created_raw is not None:
                    try:
                        raw_s = str(created_raw).strip()
                        if raw_s.replace(".", "", 1).isdigit():
                            ts_n = float(raw_s)
                            if ts_n > 1e14:
                                ts_n /= 1e6
                            elif ts_n > 1e11:
                                ts_n /= 1000.0
                            c_dt = datetime.fromtimestamp(ts_n, tz=timezone.utc)
                        else:
                            c_dt = datetime.fromisoformat(raw_s.replace("Z", "+00:00").replace(" ", "T"))
                            if c_dt.tzinfo is None:
                                c_dt = c_dt.replace(tzinfo=timezone.utc)
                        age_sec = (now_utc - c_dt).total_seconds()
                    except Exception:
                        pass

                # Extract direction, mark/entry, SL, and TP from Account A
                p_dir_raw = str(pos_a.get("positionType") or pos_a.get("positionSide") or pos_a.get("side") or "").upper()
                direction = "BUY" if p_dir_raw in ("LONG", "BUY") else "SELL"
                pos_entry_a = float(pos_a.get("entryPrice") or pos_a.get("avgPrice") or 0)
                ord_mark_a = next((float(o.get("curMarketPrice") or 0) for o in acc_orders[acc_a.name].get(sym, []) if float(o.get("curMarketPrice") or 0) > 0), 0.0)
                entry_a = float(pos_a.get("markPrice") or pos_a.get("lastPrice") or ord_mark_a or pos_entry_a or 0)
                if entry_a <= 0:
                    continue

                sl_a, tp_a = 0.0, 0.0
                for o in acc_orders[acc_a.name].get(sym, []):
                    st_up = str(o.get("subType") or o.get("linkType") or "").upper()
                    px_o = float(o.get("stopLossPrice") or o.get("stopPrice") or o.get("price") or 0)
                    if px_o <= 0:
                        continue
                    if "STOP_LOSS" in st_up or "SL" in st_up or str(o.get("type", "")).upper() in ("STOP_MARKET", "STOP_LIMIT", "STOP"):
                        sl_a = px_o
                    elif o.get("placeType") == "POSITION" and str(o.get("type", "")).upper() == "LIMIT":
                        tp_a = px_o
                min_sl_p = get_min_sl_percent(sym)
                max_sl_p = get_sl_cap_percent(sym)
                if sl_a <= 0:
                    fb_sl_p = min(max(0.015, min_sl_p), max_sl_p)
                    sl_a = entry_a * (1.0 - fb_sl_p if direction == "BUY" else 1.0 + fb_sl_p)
                if tp_a <= 0:
                    risk_a = abs(entry_a - sl_a) or (entry_a * min_sl_p)
                    tp_a = entry_a + (FULL_TRAIL_DEFAULT_TARGET_R * risk_a if direction == "BUY" else -FULL_TRAIL_DEFAULT_TARGET_R * risk_a)

                for acc_b in configured_accs:
                    if acc_b.name == acc_a.name or sym in acc_pos[acc_b.name]:
                        continue
                    if not acc_pos_ok.get(acc_b.name, True) or not acc_ord_ok.get(acc_b.name, True):
                        continue
                    sync_key = (acc_b.name, pos_id)
                    if sync_key in self._parity_synced_pos_ids:
                        continue
                    # Do NOT re-open on Account B if Account B recently closed this symbol (already finished trade)
                    last_closed_b = getattr(acc_b, "_recent_closed_ts", {}).get(sym, 0.0)
                    if last_closed_b and (time.time() - last_closed_b < 1800.0):
                        self._parity_synced_pos_ids.add(sync_key)
                        continue
                    # Retry throttle (120s) on failed/skipped syncs so we don't spam every 6s
                    retry_attr = f"_parity_retry_{acc_b.name}_{pos_id}"
                    last_try = getattr(self, "_parity_retry_ts", {}).get(retry_attr, 0.0)
                    if time.time() - last_try < 120.0:
                        continue

                    b_entry_orders = [
                        o for o in acc_orders[acc_b.name].get(sym, [])
                        if o.get("placeType") != "POSITION" and not o.get("reduceOnly")
                    ]
                    if age_sec is None or age_sec < 60 or age_sec > 900:
                        continue

                    hybrid_limit_px = round_price(sym, entry_a * (1.0005 if direction == "BUY" else 0.9995))

                    # Guard against copying an already-BE/trailed trade or extended move with poor R:R (<0.80R)
                    is_be_or_crossed = (
                        (direction == "BUY" and (sl_a >= hybrid_limit_px * 0.999 or hybrid_limit_px >= tp_a))
                        or (direction == "SELL" and (sl_a <= hybrid_limit_px * 1.001 or hybrid_limit_px <= tp_a))
                    )
                    if is_be_or_crossed:
                        self._parity_synced_pos_ids.add(sync_key)
                        continue
                    sl_b = round_price(sym, clamp_sl_to_asset_bounds(sym, hybrid_limit_px, sl_a, direction))
                    rem_risk = abs(hybrid_limit_px - sl_b)
                    rem_reward = abs(tp_a - hybrid_limit_px)
                    if rem_risk <= 0 or (rem_reward / rem_risk) < 0.80:
                        self._parity_synced_pos_ids.add(sync_key)
                        continue

                    # Enforce Account B's directional slot cap (5 Crypto / 2 Commodities / 2 BTC shock) during parity catch-up
                    is_comm_p = is_commodity_symbol(sym)
                    is_exempt_p = is_comm_p or is_stock_symbol(sym)
                    slot_cap_b = 2 if (is_comm_p or (shock_ctx_p.get("active") and not is_exempt_p)) else 5
                    batch_syms_b = parity_submitted.get((acc_b.name, direction), [])
                    slot_chk_b = await acc_b.get_directional_risk_slots(
                        session, signal=direction, max_at_risk=slot_cap_b, batch_submitted_syms=batch_syms_b, symbol=sym
                    )
                    if not slot_chk_b.get("allowed", True):
                        if not hasattr(self, "_parity_retry_ts"):
                            self._parity_retry_ts = {}
                        self._parity_retry_ts[retry_attr] = time.time()
                        logger.info(f"🔄 HYBRID LIMIT PARITY SKIP [{acc_b.name}] {sym}: {slot_chk_b.get('reason')}")
                        continue
                    parity_submitted.setdefault((acc_b.name, direction), []).append(sym)

                    if not hasattr(self, "_parity_retry_ts"):
                        self._parity_retry_ts = {}
                    self._parity_retry_ts[retry_attr] = time.time()

                    async def _do_sync(a_b=acc_b, s_sym=sym, d_dir=direction, px=hybrid_limit_px, s_sl=sl_b, s_tp=tp_a, ents=b_entry_orders, a_name=acc_a.name, sk=sync_key):
                        for o_ent in ents:
                            cid = o_ent.get("clientOrderId")
                            oid = o_ent.get("orderId") or o_ent.get("id")
                            del_p = {"clientOrderId": str(cid)} if cid else ({"orderId": str(oid)} if oid else None)
                            if del_p:
                                await a_b.shark_delete(session, "/v1/order/delete-order", del_p)
                        a_b._pending_entry_orders.pop(s_sym, None)
                        a_b._session_active_symbols.pop(s_sym, None)
                        logger.info(
                            f"🔄 HYBRID LIMIT PARITY SYNC: {s_sym} [{d_dir}] open on [{a_name}] (>60s) "
                            f"but missing on [{a_b.name}] — placing LIMIT @ {px}"
                        )
                        res_sync = await a_b.execute_signal_trade(
                            session, s_sym, d_dir, px, s_sl, s_tp, tp2=s_tp,
                            allow_during_maintenance=True, force_market=False
                        )
                        logger.info(f"🔄 HYBRID LIMIT SYNC RESULT [{a_b.name}] {s_sym}: {res_sync}")
                        if isinstance(res_sync, dict) and res_sync.get("status") in ("success", "trailed"):
                            self._parity_synced_pos_ids.add(sk)

                    sync_tasks.append(self._run_bounded(_do_sync))

        if sync_tasks:
            await asyncio.gather(*sync_tasks, return_exceptions=True)

    async def get_wallet_balance_summary(self, session: aiohttp.ClientSession) -> str:
        summaries = []
        for acc in self.accounts:
            if acc.is_configured():
                s = await acc.get_wallet_balance_summary(session)
                if s:
                    summaries.append(f"<b>[{acc.name}]</b>\n{s}")
        return "\n\n".join(summaries)


# Global Multi-Account Singleton Instance
executor = MultiAccountExecutor()


async def check_and_apply_retest_trailing_sl(
    session: aiohttp.ClientSession,
    symbol: str,
    direction: str,
    new_sl: float,
    tf_label: str
) -> bool:
    # User Explicit Directive: "no trailing needed" — Fixed 1 TP 1 SL mode active
    logger.debug(f"Retest trailing SL is disabled for {symbol} (Fixed 1 TP 1 SL mode active).")
    return False
