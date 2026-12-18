import time
"""
state.py — Signal deduplication state manager.

Uses a JSON file to track which signals have already been sent.
On Railway, uses /data/signal_state.json (persistent volume).
Falls back to local file if /data not available.
"""

import json
import os
import logging
import threading
from datetime import datetime, timezone, timedelta
from config import clean_contract_symbol, to_shark_symbol

logger = logging.getLogger(__name__)

# Use /data directory on Railway (persistent volume), fallback to local
if os.path.isdir("/data"):
    STATE_FILE = "/data/signal_state_v3.json"
else:
    STATE_FILE = os.getenv("STATE_FILE", "signal_state_v3.json")

logger.info(f"State file: {STATE_FILE}")


_state_cache = None
_STATE_LOCK = threading.RLock()


def _normalize_utc_dt(ts_str: str) -> datetime:
    dt = datetime.fromisoformat(str(ts_str).strip().replace("Z", "+00:00"))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _load() -> dict:
    global _state_cache
    with _STATE_LOCK:
        if _state_cache is not None:
            return _state_cache

        data = {}
        file_exists = os.path.exists(STATE_FILE)
        try:
            if file_exists:
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    loaded_obj = json.load(f)
                    if isinstance(loaded_obj, dict):
                        data = loaded_obj
        except Exception as e:
            logger.warning(f"Could not load state file {STATE_FILE}: {e}")

        # Seed fallback only on initial bootstrap (missing/empty persistent state)
        if STATE_FILE != "signal_state_v3.json" and (not file_exists or not data) and os.path.exists("signal_state_v3.json"):
            try:
                with open("signal_state_v3.json", "r", encoding="utf-8") as f:
                    seed = json.load(f)
                if isinstance(seed, dict) and seed:
                    seed.update(data)
                    data = seed
                    _save(data)
            except Exception:
                pass

        _state_cache = data
        return _state_cache


def _save(state: dict = None) -> None:
    global _state_cache
    with _STATE_LOCK:
        if state is not None:
            _state_cache = state
        if _state_cache is None:
            return
        parent_dir = os.path.dirname(STATE_FILE) if os.path.dirname(STATE_FILE) else "."
        tmp_path = f"{STATE_FILE}.tmp.{os.getpid()}"
        try:
            os.makedirs(parent_dir, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(_state_cache, f, indent=2)
            os.replace(tmp_path, STATE_FILE)
        except Exception as e:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
            logger.warning(f"Could not save state file: {e}")


def _make_key(symbol: str, tf: str, signal: str, candle_ts: str) -> str:
    return f"{symbol}|{tf}|{signal}|{candle_ts}"


def is_coin_on_cooldown(symbol: str, tf: str = None, max_hours: float = 0.25) -> bool:
    state = _load()
    from config import canon_tf_label
    tf_norm = canon_tf_label(tf) if tf else None
    clean_sym = clean_contract_symbol(symbol)
    shark_sym = to_shark_symbol(symbol)
    cand_keys = []
    if tf:
        cand_keys.extend([f"COOLDOWN|{symbol}|{tf}", f"COOLDOWN|{shark_sym}|{tf_norm}", f"COOLDOWN|{clean_sym}|{tf_norm}"])
    else:
        cand_keys.extend([f"COOLDOWN|{symbol}", f"COOLDOWN|{shark_sym}", f"COOLDOWN|{clean_sym}"])
    for key in dict.fromkeys(cand_keys):
        last_sent_str = state.get(key)
        if not last_sent_str:
            continue
        try:
            last_sent = _normalize_utc_dt(last_sent_str)
            if (datetime.now(timezone.utc) - last_sent) < timedelta(hours=max_hours):
                return True
        except Exception:
            pass
    return False

def set_coin_cooldown(symbol: str, tf: str = None) -> None:
    state = _load()
    from config import canon_tf_label
    tf_norm = canon_tf_label(tf) if tf else None
    key = f"COOLDOWN|{symbol}|{tf}" if tf else f"COOLDOWN|{symbol}"
    now_iso = datetime.now(timezone.utc).isoformat()
    state[key] = now_iso
    shark_sym = to_shark_symbol(symbol)
    if shark_sym and shark_sym != symbol:
        state[f"COOLDOWN|{shark_sym}|{tf_norm}" if tf_norm else f"COOLDOWN|{shark_sym}"] = now_iso
    _save(state)


def clear_coin_cooldown(symbol: str, tf: str = None) -> int:
    """Clears stored cooldown keys for `symbol` (all timeframes when `tf` is None)."""
    state = _load()
    clean_sym = clean_contract_symbol(symbol)
    shark_sym = to_shark_symbol(symbol)
    removed = 0
    for k in list(state.keys()):
        if not k.startswith("COOLDOWN|"):
            continue
        parts = k.split("|")
        k_sym = parts[1] if len(parts) >= 2 else ""
        if not (
            k_sym.upper() == str(symbol).upper()
            or clean_contract_symbol(k_sym) == clean_sym
            or to_shark_symbol(k_sym) == shark_sym
        ):
            continue
        if tf is not None:
            k_tf = parts[2] if len(parts) >= 3 else ""
            if str(k_tf).upper() != str(tf).upper():
                continue
        state.pop(k, None)
        removed += 1
    if removed > 0:
        _save(state)
    return removed


def release_unfilled_cooldowns(symbol: str) -> None:
    """Releases both persistent state cooldowns and in-memory Telegram cooldowns after CANCELLED_UNFILLED."""
    clear_coin_cooldown(symbol)
    try:
        from telegram_bot import clear_telegram_alert_cooldown
        clear_telegram_alert_cooldown(symbol)
    except Exception:
        pass


def record_shark_order_state(sym: str, sig: str, cand: dict, total_qty: float, filled_immediately: bool = False, executed_res: dict = None) -> str:
    """
    Ensures exact state entry exists (even for promoted silent-execution candidates or previously
    cancelled orders) and records fresh shark_order_placed=True timestamps so 30m limit expiry starts now.
    Always stores Shark-scaled contract prices (e.g. 1000PEPEUSDT), overwriting unscaled mark_sent placeholders.
    """
    from config import get_symbol_price_multiplier
    state_key = _make_key(sym, cand["unique_key"], sig, cand["candle_ts"])
    now_iso = datetime.now(timezone.utc).isoformat()
    entry_adx_val = cand.get("entry_adx_1h") if cand.get("entry_adx_1h") is not None else cand.get("adx")
    try:
        entry_adx_val = float(entry_adx_val) if entry_adx_val is not None and float(entry_adx_val) > 0 else None
    except (TypeError, ValueError):
        entry_adx_val = None
    is_chop_entry = bool(cand.get("is_choppy_entry"))
    from indicators import FULL_TRAIL_DEFAULT_TARGET_R
    raw_entry = float(cand.get("entry") or 0.0)
    raw_sl = float(cand.get("sl") or 0.0)
    raw_tp = float(cand.get("tp") or 0.0)
    raw_tp1 = float(cand.get("tp1") or 0.0)
    raw_tp2 = float(cand.get("tp2") or 0.0)
    raw_tp3 = float(cand.get("tp3") or 0.0)
    mult = get_symbol_price_multiplier(sym, raw_entry) if raw_entry > 0 else 1.0
    exec_d = executed_res if isinstance(executed_res, dict) else {}
    cand_entry = float(exec_d.get("entry") or (raw_entry * mult) or 0.0)
    cand_sl = float(exec_d.get("sl") or (raw_sl * mult) or 0.0)
    cand_tp1 = float(exec_d.get("tp1") or (raw_tp1 * mult) or 0.0)
    cand_tp2 = float(exec_d.get("tp2") or (raw_tp2 * mult) or cand_tp1)
    cand_tp3 = float(exec_d.get("tp3") or (raw_tp3 * mult) or cand_tp2)
    cand_tp = float(exec_d.get("tp1") or (raw_tp * mult) or cand_tp1)
    eff_cand_target_r = float(cand.get("target_r") or 0.0)
    if eff_cand_target_r <= 0 and cand_entry > 0 and cand_sl > 0 and cand_entry != cand_sl and cand_tp1 > 0:
        eff_cand_target_r = round(abs(cand_tp1 - cand_entry) / abs(cand_entry - cand_sl), 2)
    if eff_cand_target_r <= 0:
        eff_cand_target_r = FULL_TRAIL_DEFAULT_TARGET_R
    existing = _load().get(state_key)
    existing_is_live = (
        isinstance(existing, dict)
        and bool(existing.get("shark_order_placed"))
        and str(existing.get("outcome") or "PENDING").upper() == "PENDING"
    )
    if not existing_is_live:
        mark_sent(
            sym,
            cand["unique_key"],
            sig,
            cand["candle_ts"],
            entry=cand_entry,
            sl=cand_sl,
            tp=cand_tp,
            tp1=cand_tp1,
            tp2=cand_tp2,
            tp3=cand_tp3,
            target_r=eff_cand_target_r,
            auto_be_r=cand.get("auto_be_r", 0.0),
            limit_expire_mins=cand.get("limit_expire_mins"),
            entry_adx=entry_adx_val,
            is_choppy_entry=is_chop_entry,
            full_trail_mode=bool(cand.get("full_trail_mode", True)),
            trail_trigger_r=cand.get("trail_trigger_r", 1.25),
            trail_lock_r=cand.get("trail_lock_r", 1.02),
            trail_gap_r=cand.get("trail_gap_r", 0.0),
        )
    prog_extra = {"is_choppy_entry": is_chop_entry}
    old_entry = float((existing or {}).get("entry") or 0.0) if isinstance(existing, dict) else 0.0
    if not existing_is_live or (old_entry > 0 and cand_entry > 0 and abs(cand_entry / old_entry) >= 10.0):
        prog_extra.update({
            "entry": cand_entry,
            "sl": cand_sl,
            "initial_sl": cand_sl,
            "cur_sl": cand_sl,
            "tp": cand_tp,
            "tp1": cand_tp1,
            "tp2": cand_tp2,
            "tp3": cand_tp3,
        })
    if cand.get("tf_label"):
        prog_extra["tf_label"] = str(cand.get("tf_label")).upper()
    if entry_adx_val is not None:
        prog_extra["entry_adx"] = entry_adx_val
    if cand.get("full_trail_mode", True):
        prog_extra["full_trail_mode"] = True
        prog_extra["target_r"] = eff_cand_target_r
        prog_extra["trail_trigger_r"] = float(cand.get("trail_trigger_r") or 1.25)
        prog_extra["trail_lock_r"] = float(cand.get("trail_lock_r") or 1.02)
        prog_extra["trail_gap_r"] = float(cand.get("trail_gap_r") or 0.0)
    if filled_immediately:
        prog_extra["limit_filled"] = True
        prog_extra["limit_filled_at"] = now_iso
    update_trade_progress(
        state_key,
        shark_order_placed=True,
        total_qty=total_qty,
        sent_at=now_iso,
        limit_placed_at=now_iso,
        outcome="PENDING",
        **prog_extra,
    )
    if cand.get("tf_label"):
        set_coin_cooldown(sym, cand.get("tf_label"))
    if any(k in sym.upper() for k in ("XAU", "XAUT")) and str(cand.get("tf_label", "")).upper() not in ("5M", "15M"):
        set_coin_cooldown(sym)  # Arm 3h global HTF Gold cooldown ONLY after actual Shark order placement
    return state_key


def has_executed_recent_signal(symbol: str, tf: str = None, max_hours: float = 1.0, signal: str = None) -> bool:
    """Returns True ONLY if a non-cancelled Shark order was placed for symbol[/tf/signal] within max_hours."""
    state = _load()
    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(hours=max_hours)
    clean_sym = clean_contract_symbol(symbol)
    shark_sym = to_shark_symbol(symbol)
    clean_tf = str(tf).upper() if tf else None
    clean_sig = str(signal).upper() if signal else None

    for k, v in reversed(list(state.items())):
        if not isinstance(v, dict) or not v.get("shark_order_placed"):
            continue
        if str(v.get("outcome") or "").upper().startswith("CANCELLED_"):
            continue
        parts = k.split("|")
        if len(parts) < 3:
            continue
        k_sym, k_tf, k_sig = parts[0], parts[1], parts[2]
        if not (
            k_sym.upper() == str(symbol).upper()
            or clean_contract_symbol(k_sym) == clean_sym
            or to_shark_symbol(k_sym) == shark_sym
        ):
            continue
        if clean_tf and not k_tf.upper().startswith(clean_tf):
            continue
        if clean_sig and k_sig.upper() != clean_sig:
            continue
        ts_str = v.get("limit_placed_at") or v.get("sent_at")
        if not ts_str:
            continue
        try:
            dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt >= cutoff:
                return True
        except Exception:
            continue
    return False


def is_already_sent(symbol: str, tf: str, signal: str, candle_ts: str) -> bool:
    from config import canon_tf_label, normalize_trade_side
    state = _load()
    exact_key = _make_key(symbol, tf, signal, candle_ts)
    exact_val = state.get(exact_key)
    if exact_val is not None:
        if not (isinstance(exact_val, dict) and str(exact_val.get("outcome") or "").upper().startswith("CANCELLED_")):
            return True

    target_ts_clean = str(candle_ts).strip()
    clean_sym = clean_contract_symbol(symbol)
    shark_sym = to_shark_symbol(symbol)
    tf_norm = canon_tf_label(tf)
    sig_norm = normalize_trade_side(signal, default=str(signal or "").upper())
    for key, val in state.items():
        if isinstance(val, dict) and str(val.get("outcome") or "").upper().startswith("CANCELLED_"):
            continue
        parts = key.split("|")
        if len(parts) < 4:
            continue
        k_sym, k_tf, k_signal = parts[0], parts[1], parts[2]
        sym_match = (k_sym == symbol) or (shark_sym and to_shark_symbol(k_sym) == shark_sym) or (clean_sym and clean_contract_symbol(k_sym) == clean_sym)
        if not sym_match:
            continue
        if canon_tf_label(k_tf) != tf_norm:
            continue
        if normalize_trade_side(k_signal, default=str(k_signal or "").upper()) != sig_norm:
            continue
        k_ts = parts[3].strip()
        if k_ts == target_ts_clean or (
            target_ts_clean
            and k_ts
            and (target_ts_clean.startswith(k_ts[:16]) or k_ts.startswith(target_ts_clean[:16]))
        ):
            return True
    return False


def _symbol_matches_key(key: str, clean_sym: str, shark_sym: str) -> bool:
    raw_coin = key.split("|")[0]
    return to_shark_symbol(raw_coin) == shark_sym or clean_contract_symbol(raw_coin) == clean_sym


def get_latest_symbol_state(symbol: str) -> dict:
    """
    Finds the LATEST state entry for a given symbol.
    Searches in REVERSE order (newest to oldest) and prioritizes
    active Shark Exchange orders (shark_order_placed=True, outcome=PENDING).
    Uses to_shark_symbol to guarantee 1000x / 1Mx multiplier pairs (PEPE <-> 1000PEPE,
    SHIB <-> 1000SHIB, BONK <-> 1000BONK, FLOKI <-> 1000FLOKI) match seamlessly.
    """
    clean_sym = clean_contract_symbol(symbol)
    shark_sym = to_shark_symbol(symbol)
    state = _load()

    def _prepare(key, val):
        from config import get_symbol_price_multiplier
        res = dict(val)
        parts = key.split("|")
        if "unique_key" not in res and len(parts) >= 2:
            res["unique_key"] = parts[1]
        # If signal/direction already explicitly in state dict, preserve it
        if "signal" not in res and len(parts) >= 3:
            # Check if parts[2] is a recognized direction (BUY, SELL, LONG, SHORT)
            cand_sig = parts[2].upper()
            if cand_sig in ("BUY", "SELL", "LONG", "SHORT"):
                res["signal"] = cand_sig
                res["direction"] = cand_sig
            elif len(parts) >= 4 and parts[3].upper() in ("BUY", "SELL", "LONG", "SHORT"):
                res["signal"] = parts[3].upper()
                res["direction"] = parts[3].upper()
        # Self-heal legacy unscaled 1000x/1Mx Spot values if read against a scaled Shark symbol
        raw_e = float(res.get("entry") or 0.0)
        if raw_e > 0:
            mult = get_symbol_price_multiplier(shark_sym, raw_e)
            if mult > 1.0:
                scaled_e = raw_e * mult
                for p_field in ("entry", "sl", "initial_sl", "cur_sl", "tp", "tp1", "tp2", "tp3"):
                    pv = res.get(p_field)
                    if pv is not None and float(pv or 0.0) > 0:
                        if abs(scaled_e / float(pv)) >= 100.0:
                            res[p_field] = float(pv) * mult
        return res

    # Priority 1: Live Shark trade that is PENDING
    for k, v in reversed(list(state.items())):
        if not isinstance(v, dict) or k.startswith("cooldown|"):
            continue
        if _symbol_matches_key(k, clean_sym, shark_sym):
            if v.get("shark_order_placed") and v.get("outcome") == "PENDING":
                return _prepare(k, v)
                
    # Priority 2: Any Shark trade
    for k, v in reversed(list(state.items())):
        if not isinstance(v, dict) or k.startswith("cooldown|"):
            continue
        if _symbol_matches_key(k, clean_sym, shark_sym):
            if v.get("shark_order_placed"):
                return _prepare(k, v)
                
    # Priority 3: Most recent entry for symbol
    for k, v in reversed(list(state.items())):
        if not isinstance(v, dict) or k.startswith("cooldown|"):
            continue
        if _symbol_matches_key(k, clean_sym, shark_sym):
            return _prepare(k, v)
            
    return {}


def update_latest_shark_state(symbol: str, updates: dict) -> bool:
    """
    Updates fields on the active/latest Shark Exchange trade entry for `symbol`
    using the exact same reverse + PENDING-first priority as `get_latest_symbol_state`.
    """
    if not updates:
        return False
    clean_sym = clean_contract_symbol(symbol)
    shark_sym = to_shark_symbol(symbol)
    st_map = _load()

    target_key = None
    for pass_pending in (True, False):
        for k, v in reversed(list(st_map.items())):
            if not isinstance(v, dict) or k.startswith("cooldown|"):
                continue
            if _symbol_matches_key(k, clean_sym, shark_sym) and v.get("shark_order_placed"):
                if not pass_pending or v.get("outcome") == "PENDING":
                    target_key = k
                    break
        if target_key:
            break

    if not target_key:
        return False
    for uk, uv in updates.items():
        st_map[target_key][uk] = uv
    _save(st_map)
    return True



def mark_sent(symbol: str, tf: str, signal: str, candle_ts: str, entry: float = 0.0, sl: float = 0.0, tp: float = 0.0, tp1: float = 0.0, tp2: float = 0.0, tp3: float = 0.0, target_r: float = None, auto_be_r: float = 0.0, limit_expire_mins: float = None, entry_adx: float = None, is_choppy_entry: bool = False, full_trail_mode: bool = True, trail_trigger_r: float = 1.25, trail_lock_r: float = 1.02, trail_gap_r: float = 0.0) -> None:
    from indicators import FULL_TRAIL_DEFAULT_TARGET_R
    state = _load()
    key = _make_key(symbol, tf, signal, candle_ts)
    risk = abs(entry - sl) if (entry and sl) else (entry * 0.01 if entry else 1.0)
    eff_target_r = float(target_r) if (target_r is not None and float(target_r or 0.0) > 0) else 0.0
    if eff_target_r <= 0 and tp1 and entry and sl and entry != sl and tp1 != entry:
        eff_target_r = round(abs(float(tp1) - float(entry)) / abs(float(entry) - float(sl)), 2)
    if eff_target_r <= 0:
        eff_target_r = FULL_TRAIL_DEFAULT_TARGET_R

    from config import is_buy_dir
    is_buy = is_buy_dir(signal)
    eff_tp1 = tp1 if (tp1 and tp1 != entry) else (entry + eff_target_r * risk if is_buy else entry - eff_target_r * risk)
    if is_buy:
        eff_tp2 = tp2 if (tp2 and tp2 >= eff_tp1) else eff_tp1
        eff_tp3 = tp3 if (tp3 and tp3 >= eff_tp2) else eff_tp2
    else:
        eff_tp2 = tp2 if (tp2 and tp2 <= eff_tp1) else eff_tp1
        eff_tp3 = tp3 if (tp3 and tp3 <= eff_tp2) else eff_tp2

    try:
        clean_entry_adx = float(entry_adx) if entry_adx is not None and float(entry_adx) > 0 else None
    except (TypeError, ValueError):
        clean_entry_adx = None

    now_iso = datetime.now(timezone.utc).isoformat()
    state[key] = {
        "sent_at": now_iso,
        "limit_placed_at": now_iso,
        "limit_filled": False,
        "limit_filled_at": None,
        "entry": entry,
        "sl": sl,
        "initial_sl": sl,
        "cur_sl": sl,
        "target_r": eff_target_r,
        "auto_be_r": float(auto_be_r or 0.0),
        "entry_adx": clean_entry_adx,
        "is_choppy_entry": bool(is_choppy_entry),
        "full_trail_mode": bool(full_trail_mode),
        "trail_trigger_r": float(trail_trigger_r or 1.25),
        "trail_lock_r": float(trail_lock_r or 1.02),
        "trail_gap_r": float(trail_gap_r or 0.0),
        "full_trail_armed": False,
        "full_trail_peak_r": 0.0,
        "limit_expire_mins": float(limit_expire_mins) if limit_expire_mins else None,
        "tp": eff_tp1,
        "tp1": eff_tp1,
        "tp2": eff_tp2,
        "tp3": eff_tp3,
        "tp1_hit": False,
        "tp2_hit": False,
        "tp3_hit": False,
        "be_hit": False,
        "tp1_hit_at": None,
        "tp2_hit_at": None,
        "outcome": "PENDING",
        "shark_order_placed": False  # True only when a real Shark Exchange order was placed
    }
    _save(state)

def update_trade_outcome(key: str, outcome: str) -> None:
    state = _load()
    if key in state and isinstance(state[key], dict):
        state[key]["outcome"] = outcome
        _save(state)

def update_trade_sl(key: str, new_sl: float) -> None:
    state = _load()
    if key in state and isinstance(state[key], dict):
        # ONLY update cur_sl — never overwrite 'sl' or 'initial_sl'!
        # 'sl' and 'initial_sl' are the original risk reference — used for TP recalculation.
        # Overwriting them causes risk = 0 which breaks all downstream TP math.
        state[key]["cur_sl"] = new_sl
        state[key]["be_hit"] = True
        _save(state)

def update_trade_progress(key: str, tp1_hit: bool = None, tp2_hit: bool = None, tp3_hit: bool = None, be_hit: bool = None, new_sl: float = None, tp1_hit_at: str = None, tp2_hit_at: str = None, limit_filled: bool = None, limit_filled_at: str = None, be_hit_time_shield: bool = None, **kwargs) -> None:
    state = _load()
    target_key = key
    if target_key not in state or not isinstance(state[target_key], dict):
        # Fallback: prioritize TF+signal match before bare symbol match
        parts = key.split("|")
        sym_raw = parts[0]
        tf_raw = parts[1].upper() if len(parts) >= 2 else ""
        sig_raw = parts[2].upper() if len(parts) >= 3 else ""
        rev_keys = list(reversed(list(state.keys())))
        matched_exact_meta = None
        matched_sym_only = None
        for k in rev_keys:
            if not isinstance(state.get(k), dict):
                continue
            k_parts = k.split("|")
            if len(k_parts) >= 3 and (to_shark_symbol(k_parts[0]) == to_shark_symbol(sym_raw) or clean_contract_symbol(k_parts[0]) == clean_contract_symbol(sym_raw)):
                if tf_raw and sig_raw and k_parts[1].upper() == tf_raw and k_parts[2].upper() == sig_raw:
                    matched_exact_meta = k
                    break
                if matched_sym_only is None:
                    matched_sym_only = k
        target_key = matched_exact_meta or matched_sym_only or target_key

    if target_key in state and isinstance(state[target_key], dict):
        if tp1_hit is not None: state[target_key]["tp1_hit"] = tp1_hit
        if tp2_hit is not None: state[target_key]["tp2_hit"] = tp2_hit
        if tp3_hit is not None: state[target_key]["tp3_hit"] = tp3_hit
        if be_hit is not None: state[target_key]["be_hit"] = be_hit
        if be_hit_time_shield is not None: state[target_key]["be_hit_time_shield"] = be_hit_time_shield
        if new_sl is not None:
            state[target_key]["cur_sl"] = new_sl
        if tp1_hit_at is not None: state[target_key]["tp1_hit_at"] = tp1_hit_at
        if tp2_hit_at is not None: state[target_key]["tp2_hit_at"] = tp2_hit_at
        if limit_filled is not None: state[target_key]["limit_filled"] = limit_filled
        if limit_filled_at is not None: state[target_key]["limit_filled_at"] = limit_filled_at
        for k, v in kwargs.items():
            if v is not None:
                state[target_key][k] = v
        _save(state)
    elif kwargs.get("shark_order_placed"):
        # Auto-create entry if order placed on exchange to guarantee tracking is never lost
        now_iso = datetime.now(timezone.utc).isoformat()
        state[key] = {
            "sent_at": now_iso,
            "limit_placed_at": now_iso,
            "limit_filled": limit_filled if limit_filled is not None else False,
            "limit_filled_at": limit_filled_at,
            "outcome": "PENDING",
            "shark_order_placed": True
        }
        for k, v in kwargs.items():
            if v is not None:
                state[key][k] = v
        _save(state)

def get_pending_trades(max_hours: float = 24.0) -> dict:
    state = _load()
    pending = {}
    for k, v in list(state.items()):
        if isinstance(v, dict) and v.get("outcome") == "PENDING":
            pending[k] = v
    return pending

def clear_all_pending_backlogs() -> int:
    """
    Purges old historical PENDING backlogs (paper-tracked signals only).
    CRITICAL: Does NOT purge trades with shark_order_placed=True —
    these are REAL live Shark Exchange positions. Their state (initial_sl, tp1/tp2/tp3)
    must be preserved across restarts for TP placement and trailing SL to work.
    """
    state = _load()
    count = 0
    preserved = 0
    for k, v in list(state.items()):
        if isinstance(v, dict) and v.get("outcome") == "PENDING":
            if v.get("shark_order_placed"):
                preserved += 1
                continue  # NEVER purge live Shark trades
            v["outcome"] = "PURGED_BACKLOG"
            count += 1
    if count > 0:
        _save(state)
        logger.info(f"🧹 STATE CLEANUP: Purged {count} old paper backlogs. Preserved {preserved} live Shark trade(s).")
    return count


def _parse_iso_dt(dt_str: str):
    if not dt_str or not isinstance(dt_str, str): return None
    try:
        clean_str = dt_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None

def clear_all_cooldowns() -> int:
    state = _load()
    keys_to_del = [k for k in state.keys() if k.startswith("COOLDOWN|")]
    for k in keys_to_del:
        del state[k]
    if keys_to_del:
        _save(state)
        logger.info(f"Cleared {len(keys_to_del)} per-coin cooldown entries for a fresh scan.")
    return len(keys_to_del)


def get_all_signals() -> list:
    """Return a list of parsed signal objects sorted by time descending."""
    state = _load()
    signals = []
    for key, val in state.items():
        try:
            parts = key.split("|")
            if len(parts) == 4:
                symbol, tf, signal, candle_ts = parts
                sent_at = val["sent_at"] if isinstance(val, dict) else val
                signals.append({
                    "symbol": symbol,
                    "tf": tf,
                    "signal": signal,
                    "candle_ts": candle_ts,
                    "sent_at": sent_at,
                    "entry": val.get("entry") if isinstance(val, dict) else None,
                    "sl": val.get("sl") if isinstance(val, dict) else None,
                    "tp": val.get("tp") if isinstance(val, dict) else None,
                    "outcome": val.get("outcome") if isinstance(val, dict) else None
                })
        except Exception:
            pass
    signals.sort(key=lambda x: str(x.get("sent_at") or ""), reverse=True)
    return signals


# ── PRE-SQUEEZE RADAR STATE TRACKER ──

def is_global_radar_on_cooldown(cooldown_minutes: float = 10.0) -> bool:
    """Prevents spamming Telegram by enforcing minimum interval between ANY two radar alerts."""
    state = _load()
    last_sent_str = state.get("GLOBAL_RADAR_LAST_SENT")
    if not last_sent_str:
        return False
    try:
        last_sent = _normalize_utc_dt(last_sent_str)
        if (datetime.now(timezone.utc) - last_sent) < timedelta(minutes=cooldown_minutes):
            return True
    except Exception:
        pass
    return False

def record_global_radar_sent() -> None:
    """Records the global timestamp when any radar alert was broadcast."""
    state = _load()
    state["GLOBAL_RADAR_LAST_SENT"] = datetime.now(timezone.utc).isoformat()
    _save(state)

def is_radar_on_cooldown(symbol: str, cooldown_hours: float = 4.0) -> bool:
    """Prevents spamming Pre-Squeeze Radar alerts for the same symbol within cooldown_hours."""
    state = _load()
    key = f"RADAR_COOLDOWN|{symbol.upper()}"
    last_sent_str = state.get(key)
    if not last_sent_str:
        return False
    try:
        last_sent = _normalize_utc_dt(last_sent_str)
        if (datetime.now(timezone.utc) - last_sent) < timedelta(hours=cooldown_hours):
            return True
    except Exception:
        pass
    return False

def record_pre_squeeze_radar(symbol: str, radar_data: dict, is_broadcast: bool = False) -> None:
    """
    Records or refreshes a Pre-Squeeze Radar entry in state:
    - Enforces a 4h cooldown after terminal states (INVALIDATED/FAILED/EXPIRED/TRIGGERED) so symbols don't immediately resurrect.
    - Freezes trigger_entry, invalidation_sl, range_high/low, and first_detected_at while status == WATCHING.
    - Resets first_detected_at cleanly when starting a genuinely fresh WATCHING cycle.
    """
    state = _load()
    sym = symbol.upper()
    now_dt = datetime.now(timezone.utc)
    now_str = now_dt.isoformat()
    if "ACTIVE_RADARS" not in state or not isinstance(state["ACTIVE_RADARS"], dict):
        state["ACTIVE_RADARS"] = {}

    existing = state["ACTIVE_RADARS"].get(sym, {})
    prev_status = str(existing.get("status") or "").upper()

    if prev_status in ("INVALIDATED", "FAILED", "EXPIRED", "TRIGGERED"):
        end_str = (
            existing.get("invalidated_at")
            or existing.get("failed_at")
            or existing.get("expired_at")
            or existing.get("triggered_at")
            or existing.get("created_at")
        )
        if end_str:
            try:
                from config import parse_utc_dt
                end_dt = parse_utc_dt(end_str)
                if end_dt is not None and (now_dt - end_dt).total_seconds() < 14400:
                    return
            except Exception:
                pass

    if is_broadcast:
        state[f"RADAR_COOLDOWN|{sym}"] = now_str
        state["GLOBAL_RADAR_LAST_SENT"] = now_str

    if prev_status == "WATCHING":
        # Freeze box boundaries and first_detected_at while active!
        existing["created_at"] = now_str
        existing["compression_pct"] = radar_data.get("compression_pct", existing.get("compression_pct", 0.0))
        existing["coiling_score"] = radar_data.get("coiling_score", existing.get("coiling_score", 0.0))
        if is_broadcast:
            existing["is_broadcast"] = True
        state["ACTIVE_RADARS"][sym] = existing
    else:
        state["ACTIVE_RADARS"][sym] = {
            "symbol": sym,
            "direction": radar_data.get("direction", "BUY"),
            "squeeze_type": radar_data.get("squeeze_type", "SHORT SQUEEZE"),
            "trigger_entry": radar_data.get("trigger_entry", 0.0),
            "invalidation_sl": radar_data.get("invalidation_sl", 0.0),
            "range_high": radar_data.get("range_high", 0.0),
            "range_low": radar_data.get("range_low", 0.0),
            "compression_pct": radar_data.get("compression_pct", 0.0),
            "created_at": now_str,
            "first_detected_at": now_str,
            "status": "WATCHING",
            "is_broadcast": bool(is_broadcast),
            "tf_label": radar_data.get("tf_label", "1H"),
            "coiling_score": radar_data.get("coiling_score", 0.0),
        }
    _save(state)

def get_active_radar(symbol: str) -> dict:
    """Returns active radar data if symbol is currently on Radar Watchlist and in WATCHING state."""
    state = _load()
    radars = state.get("ACTIVE_RADARS", {})
    entry = radars.get(symbol.upper())
    if entry and entry.get("status") == "WATCHING":
        return entry
    return None

def mark_radar_triggered(symbol: str) -> None:
    """Marks an active radar as TRIGGERED when Stage 2 breakout entry fires successfully."""
    state = _load()
    radars = state.get("ACTIVE_RADARS", {})
    sym = symbol.upper()
    if sym in radars:
        radars[sym]["status"] = "TRIGGERED"
        radars[sym]["triggered_at"] = datetime.now(timezone.utc).isoformat()
        _save(state)

def mark_radar_invalidated(symbol: str, reason: str) -> None:
    """Marks an active radar as INVALIDATED when price breaches the structure invalidation SL."""
    state = _load()
    radars = state.get("ACTIVE_RADARS", {})
    sym = symbol.upper()
    if sym in radars:
        radars[sym]["status"] = "INVALIDATED"
        radars[sym]["invalidated_at"] = datetime.now(timezone.utc).isoformat()
        radars[sym]["invalidation_reason"] = reason
        _save(state)

def mark_radar_expired(symbol: str) -> None:
    """Marks an active radar as EXPIRED after 4 hours without a breakout."""
    state = _load()
    radars = state.get("ACTIVE_RADARS", {})
    sym = symbol.upper()
    if sym in radars:
        radars[sym]["status"] = "EXPIRED"
        radars[sym]["expired_at"] = datetime.now(timezone.utc).isoformat()
        _save(state)

def get_all_active_radars() -> dict:
    """Returns all radars currently active in WATCHING state."""
    state = _load()
    radars = state.get("ACTIVE_RADARS", {})
    return {k: v for k, v in radars.items() if isinstance(v, dict) and v.get("status") == "WATCHING"}


# ─────────────────────────────────────────────────────────────────────────────
# RISK CIRCUIT BREAKER: 5 CONSECUTIVE SL/BE -> 2 HOUR (120M) TRADING PAUSE
# ─────────────────────────────────────────────────────────────────────────────

def _normalize_post_sl_dir(direction: str) -> str:
    return "BUY" if str(direction or "").upper() in ("BUY", "LONG") else "SELL"


def set_post_sl_cooldown(symbol: str, direction: str) -> None:
    """Arms a 3-hour per-symbol, per-direction post-SL cooldown cleanly."""
    shark_sym = to_shark_symbol(symbol) or clean_contract_symbol(symbol)
    if not shark_sym:
        return
    norm_dir = _normalize_post_sl_dir(direction)
    state = _load()
    now_dt = datetime.now(timezone.utc)
    for k in list(state.keys()):
        if isinstance(k, str) and k.startswith("POST_SL_COOLDOWN|"):
            try:
                old_dt = datetime.fromisoformat(str(state[k]).replace("Z", "+00:00"))
                if old_dt.tzinfo is None:
                    old_dt = old_dt.replace(tzinfo=timezone.utc)
                if (now_dt - old_dt) > timedelta(hours=24):
                    state.pop(k, None)
            except Exception:
                state.pop(k, None)
    state[f"POST_SL_COOLDOWN|{shark_sym}|{norm_dir}"] = now_dt.isoformat()
    _save(state)


def is_post_sl_cooldown(symbol: str, direction: str, max_hours: float = 3.0) -> tuple:
    """Returns (active: bool, remaining_minutes: float) if `(symbol, direction)` hit SL within `max_hours`."""
    shark_sym = to_shark_symbol(symbol)
    clean_sym = clean_contract_symbol(symbol)
    if not (shark_sym or clean_sym):
        return False, 0.0
    norm_dir = _normalize_post_sl_dir(direction)
    state = _load()
    raw_ts = state.get(f"POST_SL_COOLDOWN|{shark_sym}|{norm_dir}") or state.get(f"POST_SL_COOLDOWN|{clean_sym}|{norm_dir}")
    if not raw_ts:
        return False, 0.0
    try:
        sl_dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
        if sl_dt.tzinfo is None:
            sl_dt = sl_dt.replace(tzinfo=timezone.utc)
        elapsed_secs = (datetime.now(timezone.utc) - sl_dt).total_seconds()
        limit_secs = float(max_hours) * 3600.0
        if 0.0 <= elapsed_secs < limit_secs:
            return True, max(0.1, (limit_secs - elapsed_secs) / 60.0)
    except Exception:
        pass
    return False, 0.0


def get_today_ist_str() -> str:
    """Returns today's date in YYYY-MM-DD format in Indian Standard Time (IST)."""
    try:
        import zoneinfo
        tz_ist = zoneinfo.ZoneInfo("Asia/Kolkata")
    except Exception:
        tz_ist = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(tz_ist).strftime("%Y-%m-%d")


def _next_ist_midnight_ts(now_ts: float = None) -> float:
    """Returns Unix timestamp for the next 00:00:00 IST (start of next calendar day)."""
    try:
        import zoneinfo
        tz_ist = zoneinfo.ZoneInfo("Asia/Kolkata")
    except Exception:
        tz_ist = timezone(timedelta(hours=5, minutes=30))
    cur_ts = float(now_ts if now_ts is not None else time.time())
    now_ist = datetime.fromtimestamp(cur_ts, tz=tz_ist)
    next_mid = (now_ist + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return next_mid.timestamp()


def get_circuit_breaker_status() -> dict:
    """
    Retrieves the current circuit breaker status.
    Resets daily SL/TP counters when a new IST calendar day begins while preserving
    any active 2-hour consecutive-SL pause until its timer completes.
    """
    state = _load()
    cb = state.get("_CIRCUIT_BREAKER_STATE")
    today_str = get_today_ist_str()
    now_ts = time.time()
    dirty = False
    if not isinstance(cb, dict) or cb.get("date") != today_str:
        prev_paused_until = float(cb.get("paused_until") or 0.0) if isinstance(cb, dict) else 0.0
        keep_active_pause = prev_paused_until > now_ts
        cb = {
            "date": today_str,
            "consecutive_sl_count": int(cb.get("consecutive_sl_count", 0) or 0) if (isinstance(cb, dict) and keep_active_pause) else 0,
            "total_sl_today": 0,
            "daily_sl_offset": 0,
            "total_tp_today": 0,
            "paused_until": prev_paused_until if keep_active_pause else 0.0,
            "pause_reason": (cb.get("pause_reason", "") if isinstance(cb, dict) else "") if keep_active_pause else "",
            "last_trigger_symbol": cb.get("last_trigger_symbol", "") if (isinstance(cb, dict) and keep_active_pause) else "",
            "recent_events": cb.get("recent_events", {}) if isinstance(cb, dict) else {},
            "trigger_history": cb.get("trigger_history", []) if isinstance(cb, dict) else []
        }
        dirty = True
    else:
        paused_until = float(cb.get("paused_until") or 0.0)
        if paused_until > 0.0 and now_ts >= paused_until:
            cb["paused_until"] = 0.0
            cb["pause_reason"] = ""
            cb["consecutive_sl_count"] = 0
            cb["daily_sl_offset"] = int(cb.get("total_sl_today", 0) or 0)
            dirty = True
    if dirty:
        state["_CIRCUIT_BREAKER_STATE"] = cb
        _save(state)
    return cb


def is_trading_paused() -> tuple:
    """
    Checks if trading is currently paused due to 5-consecutive-SL/BE 2-hour (120m) circuit breaker.
    Returns (is_paused: bool, remaining_seconds: float, reason: str).
    """
    cb = get_circuit_breaker_status()
    paused_until = float(cb.get("paused_until") or 0.0)
    now_ts = time.time()
    if now_ts < paused_until:
        rem = paused_until - now_ts
        reason = cb.get("pause_reason") or f"Circuit Breaker: {cb.get('consecutive_sl_count', 5)} Consecutive Stop Losses Hit (120m Pause)"
        return True, rem, reason
    return False, 0.0, ""


def record_trade_result(
    is_sl: bool,
    symbol: str = "",
    pnl: float = 0.0,
    pause_minutes: int = 120,
    max_consecutive_sl: int = 5,
    max_daily_sl: int = 5,
) -> tuple:
    """
    Records a trade outcome (SL/BE or genuine TP WIN) for the consecutive-SL circuit breaker.
    - Deduplicates simultaneous/interleaved multi-account closes of the same symbol within 180s
      so copy-trading accounts never double-count 1 SL/TP twice.
    - Breakeven (BE) exits pass is_sl=True so BE counts toward the consecutive SL streak and NEVER resets it.
    - Only genuine TP wins (is_sl=False) reset `consecutive_sl_count` to 0.
    - Reaching `max_consecutive_sl` (5) continuous SLs/BEs pauses trading for `pause_minutes` (default 120m = 2 hours).
    Returns (circuit_breaker_triggered: bool, cb_state: dict).
    """
    cb = get_circuit_breaker_status()
    state = _load()
    now_ts = time.time()
    triggered = False

    sym_norm = (to_shark_symbol(symbol) or clean_contract_symbol(symbol)) if symbol else ""
    last_event_key = f"{sym_norm}|{'SL' if is_sl else 'TP'}"
    recent_events = cb.get("recent_events")
    if not isinstance(recent_events, dict):
        recent_events = {}
    # Prune expired dedup keys (>180s)
    recent_events = {k: float(v) for k, v in recent_events.items() if (now_ts - float(v or 0.0)) < 180.0}

    if sym_norm and last_event_key in recent_events:
        logger.debug(f"Circuit breaker dedup: {last_event_key} already recorded within 180s across multi-account close.")
        return False, cb

    if sym_norm:
        recent_events[last_event_key] = now_ts
    cb["recent_events"] = recent_events
    cb["last_recorded_event"] = last_event_key
    cb["last_recorded_ts"] = now_ts

    already_paused = now_ts < float(cb.get("paused_until") or 0.0)
    if is_sl:
        cb["total_sl_today"] = int(cb.get("total_sl_today", 0)) + 1
        if not already_paused:
            cb["consecutive_sl_count"] = int(cb.get("consecutive_sl_count", 0)) + 1
            cb["last_trigger_symbol"] = symbol

            # Trigger strictly on 5 continuous (consecutive) SLs/BEs -> 2 hour (120m) pause
            if cb["consecutive_sl_count"] >= max_consecutive_sl:
                pause_secs = max(1, int(pause_minutes)) * 60
                cb["paused_until"] = now_ts + pause_secs
                cb["pause_reason"] = (
                    f"Circuit Breaker: {cb['consecutive_sl_count']} Consecutive Stop Losses Hit ({int(pause_minutes)}m Pause)"
                )
                cb.setdefault("trigger_history", []).append({
                    "time_iso": datetime.now(timezone.utc).isoformat(),
                    "consecutive_sl_count": cb["consecutive_sl_count"],
                    "total_sl_today": cb["total_sl_today"],
                    "trigger_symbol": symbol,
                    "paused_until_ts": cb["paused_until"],
                    "pause_minutes": int(pause_minutes)
                })
                triggered = True
                from config import format_ist_display
                logger.warning(
                    f"🚨 CIRCUIT BREAKER TRIGGERED: {cb['consecutive_sl_count']}/{max_consecutive_sl} consecutive SLs/BEs hit. "
                    f"Trading PAUSED for {int(pause_minutes)}m until {format_ist_display(cb['paused_until'])}!"
                )
    else:
        # Only genuine TP Wins reset consecutive SL streak back to 0 cleanly (BE never resets)
        cb["consecutive_sl_count"] = 0
        cb["total_tp_today"] = int(cb.get("total_tp_today", 0)) + 1

    state["_CIRCUIT_BREAKER_STATE"] = cb
    _save(state)
    return triggered, cb


def get_last_lookout_ts() -> float:
    """Returns persisted unix timestamp of last hourly live lookout dispatch."""
    state = _load()
    try:
        return float(state.get("_LAST_LIVE_LOOKOUT_TS") or 0.0)
    except Exception:
        return 0.0


def set_last_lookout_ts(ts: float = None) -> None:
    """Persists timestamp of last hourly live lookout dispatch across restarts."""
    state = _load()
    state["_LAST_LIVE_LOOKOUT_TS"] = float(ts if ts is not None else time.time())
    _save(state)


def get_last_trade_activity_ts() -> float:
    """
    Returns persisted unix timestamp of the most recent live trade execution/trail.
    Falls back to scanning existing shark_order_placed state entries if unset.
    """
    state = _load()
    try:
        saved = float(state.get("_LAST_TRADE_ACTIVITY_TS") or 0.0)
        if saved > 0.0:
            return saved
    except Exception:
        pass

    latest = 0.0
    for k, v in state.items():
        if not isinstance(v, dict) or not v.get("shark_order_placed"):
            continue
        for field in ("limit_filled_at", "limit_placed_at", "sent_at"):
            dt = _parse_iso_dt(v.get(field))
            if dt is not None:
                ts_val = dt.timestamp()
                if ts_val > latest:
                    latest = ts_val
    return latest


def record_trade_activity_ts(ts: float = None) -> None:
    """Persists timestamp of latest live trade activity (monotonic forward)."""
    state = _load()
    new_ts = float(ts if ts is not None else time.time())
    existing = get_last_trade_activity_ts()
    if new_ts > existing:
        state["_LAST_TRADE_ACTIVITY_TS"] = new_ts
        _save(state)
    elif "_LAST_TRADE_ACTIVITY_TS" not in state and existing > 0.0:
        state["_LAST_TRADE_ACTIVITY_TS"] = existing
        _save(state)


def get_last_inactivity_notice_ts() -> float:
    """Returns persisted unix timestamp of last market inactivity broadcast."""
    state = _load()
    try:
        return float(state.get("_LAST_INACTIVITY_NOTICE_TS") or 0.0)
    except Exception:
        return 0.0


def set_last_inactivity_notice_ts(ts: float = None) -> None:
    """Persists timestamp of last market inactivity broadcast across restarts."""
    state = _load()
    state["_LAST_INACTIVITY_NOTICE_TS"] = float(ts if ts is not None else time.time())
    _save(state)
