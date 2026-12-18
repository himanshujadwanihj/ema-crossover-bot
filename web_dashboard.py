# -*- coding: utf-8 -*-
"""
web_dashboard.py — Real-time HTTP dashboard & live performance API for AlphaSniper.
Serves index.html on GET / and live performance JSON on GET /api/live-stats.
Includes CORS headers so both Railway domain and GitHub Pages can query live data.
"""

import os
import json
import logging
from datetime import datetime, timezone
import zoneinfo
import aiohttp
from aiohttp import web

logger = logging.getLogger("web_dashboard")

def get_live_performance_payload() -> dict:
    """Extracts 100% genuine, unvarnished performance and trade lifecycle data."""
    try:
        from paper_trader import load_wallet, INITIAL_CAPITAL, NOTIONAL_INR, USD_INR_RATE
        wallet = load_wallet()
    except Exception as e:
        logger.error(f"Error loading wallet for live dashboard: {e}")
        wallet = {}
        INITIAL_CAPITAL = 100000.0
        USD_INR_RATE = 88.50

    balance = float(wallet.get("balance", 100000.0) or 100000.0)
    initial_cap = float(wallet.get("initial_capital", 100000.0) or 100000.0)
    total_roi = ((balance - initial_cap) / initial_cap) * 100.0
    fees_paid = float(wallet.get("total_fees_paid", 0.0) or 0.0)

    active = list(wallet.get("active_positions", []))
    resting = list(wallet.get("resting_orders", []))
    closed = list(wallet.get("closed_trades", []))

    CANCELLED_STATUSES = {
        "CANCELLED_30MIN_EXPIRED", "CANCELLED_20MIN_EXPIRED",
        "CANCELLED_SIGNAL_REVERSAL", "CANCELLED_UNFILLED", "PENDING_LIMIT"
    }

    # Only genuinely filled and executed trades count toward Win/Loss Scoreboard
    exec_trades = [
        t for t in closed
        if t.get("status", "") not in CANCELLED_STATUSES
        and "CANCEL" not in str(t.get("status", ""))
        and t.get("symbol") != "PROFIT_INJECTION"
        and float(t.get("cumulative_pnl", 0.0) or 0.0) != 0.0
    ]

    wins = sum(1 for t in exec_trades if float(t.get("cumulative_pnl", 0.0) or 0.0) > 0)
    losses = sum(1 for t in exec_trades if float(t.get("cumulative_pnl", 0.0) or 0.0) < 0)
    total_trades = len(exec_trades)
    win_rate = (wins / total_trades * 100.0) if total_trades > 0 else 0.0

    gross_wins = sum(float(t.get("cumulative_pnl", 0.0) or 0.0) for t in exec_trades if float(t.get("cumulative_pnl", 0.0) or 0.0) > 0)
    gross_losses = sum(abs(float(t.get("cumulative_pnl", 0.0) or 0.0)) for t in exec_trades if float(t.get("cumulative_pnl", 0.0) or 0.0) < 0)
    profit_factor = (gross_wins / gross_losses) if gross_losses > 0 else (99.0 if gross_wins > 0 else 0.0)

    # Real breakdown of cancelled / expired limit orders (30-min rule)
    cancelled_30m = [
        t for t in closed
        if "30MIN" in str(t.get("status", "")) or "20MIN" in str(t.get("status", "")) or t.get("status") == "CANCELLED_UNFILLED"
    ]
    cancelled_reversals = [
        t for t in closed
        if "REVERSAL" in str(t.get("status", ""))
    ]

    now_utc = datetime.now(timezone.utc)
    ist_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
    now_ist = now_utc.astimezone(ist_tz)

    # Format active positions cleanly
    formatted_active = []
    for p in active:
        sym = p.get("symbol", "")
        sig = p.get("signal", "BUY")
        entry = float(p.get("entry_limit", 0.0) or 0.0)
        sl = float(p.get("current_sl") or p.get("sl", 0.0) or 0.0)
        tp1 = float(p.get("tp1", 0.0) or 0.0)
        tp2 = float(p.get("tp2", 0.0) or p.get("tp3", 0.0) or 0.0)
        filled_at = p.get("filled_at", "")
        formatted_active.append({
            "symbol": sym,
            "signal": sig,
            "entry": entry,
            "current_sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "filled_at": filled_at
        })

    # Format resting limit orders cleanly
    formatted_resting = []
    for r in resting:
        sym = r.get("symbol", "")
        sig = r.get("signal", "BUY")
        entry = float(r.get("entry_limit", 0.0) or 0.0)
        created_at = r.get("created_at", "")
        rem_mins = 30
        if created_at:
            try:
                c_dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                if c_dt.tzinfo is None: c_dt = c_dt.replace(tzinfo=timezone.utc)
                elapsed_m = int((now_utc - c_dt).total_seconds() / 60)
                rem_mins = max(0, 30 - elapsed_m)
            except Exception:
                pass
        formatted_resting.append({
            "symbol": sym,
            "signal": sig,
            "entry": entry,
            "created_at": created_at,
            "minutes_remaining": rem_mins
        })

    # Format recent closed trades
    formatted_closed = []
    for t in exec_trades[-12:][::-1]:
        sym = t.get("symbol", "")
        sig = t.get("signal", "")
        entry = float(t.get("entry_limit", 0.0) or 0.0)
        status = t.get("status", "")
        pnl = float(t.get("cumulative_pnl", 0.0) or 0.0)
        fee = float(t.get("fee_paid", 0.0) or 0.0)
        closed_at = t.get("closed_at", "")
        formatted_closed.append({
            "symbol": sym,
            "signal": sig,
            "entry": entry,
            "status": status,
            "pnl_inr": round(pnl, 2),
            "fee_inr": round(fee, 2),
            "closed_at": closed_at
        })

    # Format recent cancelled 30m orders
    formatted_cancelled = []
    for c in cancelled_30m[-12:][::-1]:
        sym = c.get("symbol", "")
        sig = c.get("signal", "")
        entry = float(c.get("entry_limit", 0.0) or 0.0)
        closed_at = c.get("closed_at", "")
        formatted_cancelled.append({
            "symbol": sym,
            "signal": sig,
            "entry": entry,
            "reason": "Price did not retest limit entry within 30 minutes (0 Risk / Order Cancelled)",
            "cancelled_at": closed_at
        })

    from state import is_trading_paused, get_circuit_breaker_status
    is_cb_paused, cb_rem_secs, cb_reason = is_trading_paused()
    cb_status = get_circuit_breaker_status()

    return {
        "status": "online",
        "engine": "AlphaSniper Proprietary Institutional Quantitative Engine",
        "timestamp_utc": now_utc.isoformat(),
        "timestamp_ist": now_ist.strftime("%d %b %Y, %I:%M:%S %p IST"),
        "wallet": {
            "balance_inr": balance,
            "initial_capital_inr": initial_cap,
            "total_roi_pct": round(total_roi, 2),
            "net_trade_pnl_inr": round(gross_wins - gross_losses, 2),
            "net_trade_pnl_usd": round((gross_wins - gross_losses) / 102.0, 2),
            "total_roi_trade_pct": round(((gross_wins - gross_losses) / initial_cap) * 100.0, 2) if initial_cap > 0 else 0.0,
            "withdrawal_note": "Profits periodically withdrawn to bank account; active margin maintained at ~₹50,000 INR working capital.",
            "fees_paid_inr": round(fees_paid, 2)
        },
        "scorecard": {
            "wins": wins,
            "losses": losses,
            "breakevens": 0,
            "total_executed": total_trades,
            "win_rate_pct": round(win_rate, 1),
            "gross_wins_inr": round(gross_wins, 2),
            "gross_losses_inr": round(gross_losses, 2),
            "net_trade_pnl_inr": round(gross_wins - gross_losses, 2),
            "net_trade_pnl_usd": round((gross_wins - gross_losses) / 102.0, 2),
            "total_roi_trade_pct": round(((gross_wins - gross_losses) / initial_cap) * 100.0, 2) if initial_cap > 0 else 0.0,
            "profit_factor": round(profit_factor, 2)
        },
        "circuit_breaker": {
            "is_paused": is_cb_paused,
            "remaining_seconds": round(cb_rem_secs, 0),
            "remaining_minutes": round(cb_rem_secs / 60.0, 1),
            "reason": cb_reason,
            "consecutive_sl_count": cb_status.get("consecutive_sl_count", 0),
            "total_sl_today": cb_status.get("total_sl_today", 0),
            "total_tp_today": cb_status.get("total_tp_today", 0),
            "date": cb_status.get("date", "")
        },
        "lifecycle_funnel": {
            "active_in_trade_count": len(active),
            "resting_limits_waiting_count": len(resting),
            "cancelled_30m_unfilled_count": len(cancelled_30m),
            "cancelled_signal_reversals_count": len(cancelled_reversals),
            "truth_audit": "100% Genuine Metrics: Bot places limit orders at retest levels. When price runs away without pulling back, the 30-min rule auto-cancels the order. Only filled limit orders become Executed Trades."
        },
        "active_positions": formatted_active,
        "resting_orders": formatted_resting,
        "recent_executed_trades": formatted_closed,
        "recent_cancelled_orders": formatted_cancelled
    }


import asyncio
import threading
import time
import hmac

_last_real_stats_cache = {}
_last_real_stats_time = 0
_live_px_cache = {}
_closed_pagination_cache = {}
_tx_pagination_cache = {}
_tx_full_backfill_cache = {}
_ledger_file_lock = threading.RLock()
_account_sync_locks: dict = {}


def _get_account_sync_lock(ledger_acc_id: str) -> asyncio.Lock:
    lock = _account_sync_locks.get(str(ledger_acc_id))
    if lock is None:
        lock = asyncio.Lock()
        _account_sync_locks[str(ledger_acc_id)] = lock
    return lock


_EXPLICIT_CASHFLOW_TX_TYPES = ("DEPOSIT", "WITHDRAW", "WITHDRAWAL", "BANK_DEPOSIT", "BANK_WITHDRAWAL")
_MAX_SEEN_TX_IDS = 25000
_MAX_RECENT_TX_ROWS = 100

LEDGER_FILE = (
    "/data/shark_accounting_ledger.json"
    if os.path.isdir("/data")
    else os.path.join(os.path.dirname(os.path.abspath(__file__)), "shark_accounting_ledger.json")
)

# Verified historical records captured prior to persistent /data ledger rollout (isolated per account).
# Used ONLY when broker /v1/positions/CLOSED (100-item window) no longer returns those older dates.
_ACCOUNT_LEDGER_SEEDS = {
    "1": {
        "initial_capital_inr": 50000.0,
        "bank_withdrawn_inr": 5365.0,  # ₹3,328 (Nov 29 bank withdrawal) + ₹2,037 (Dec 6 bank withdrawal)
        "external_deposits_inr": 0.0,
        "deposit_events": [],
        "withdrawal_events": [
            {"date": "2026-11-29", "amount_inr": 3328.0, "note": "Verified Withdrawal - BANK (₹3,328.00)"},
            {"date": "2026-12-06", "amount_inr": 2037.0, "note": "Verified Withdrawal - BANK (₹2,037.00)"},
        ],
        "pre_archive_cutoff": "2026-11-22T00:00:00Z",
        "pre_archive_summary": {
            "wins": 39,
            "losses": 26,
            "breakevens": 35,
            "gross_wins_inr": 7383.30,
            "gross_losses_inr": 2938.20,
            "be_friction_inr": -56.83,
            "label": "Verified Nov 14-21 Batch (100 Trades)",
        },
        "gap_trades": [
            {"symbol": "XAUUSDT", "signal": "SELL", "status": "TAKE PROFIT (WIN)", "entry": 3664.55, "quantity": 0.024, "pnl_inr": 37.9, "pnl_usd": 0.36, "closed_at": "2026-11-24T12:44:32.565Z"},
            {"symbol": "PROMUSDT", "signal": "BUY", "status": "STOP LOSS HIT", "entry": 5.157, "quantity": 18.0, "pnl_inr": -223.24, "pnl_usd": -2.11, "closed_at": "2026-11-24T04:56:05.274Z"},
            {"symbol": "BNBUSDT", "signal": "SELL", "status": "TAKE PROFIT (WIN)", "entry": 558.05, "quantity": 0.16, "pnl_inr": 153.14, "pnl_usd": 1.44, "closed_at": "2026-11-24T03:05:16.071Z"},
            {"symbol": "TAOUSDT", "signal": "SELL", "status": "TAKE PROFIT (WIN)", "entry": 191.67, "quantity": 0.47, "pnl_inr": 157.92, "pnl_usd": 1.49, "closed_at": "2026-11-24T02:43:37.549Z"},
            {"symbol": "XRPUSDT", "signal": "SELL", "status": "BREAKEVEN (CTC)", "entry": 0.9223, "quantity": 97.0, "pnl_inr": -3.96, "pnl_usd": -0.04, "closed_at": "2026-11-23T03:11:13.242Z"},
            {"symbol": "SOLUSDT", "signal": "SELL", "status": "STOP LOSS HIT", "entry": 69.65, "quantity": 1.27, "pnl_inr": -181.36, "pnl_usd": -1.78, "closed_at": "2026-11-22T12:17:01.298Z"},
            {"symbol": "ARBUSDT", "signal": "SELL", "status": "STOP LOSS HIT", "entry": 0.1123, "quantity": 753.0, "pnl_inr": -192.02, "pnl_usd": -1.88, "closed_at": "2026-11-22T10:53:31.243Z"},
            {"symbol": "1000PEPEUSDT", "signal": "SELL", "status": "STOP LOSS HIT", "entry": 0.00336, "quantity": 26833.0, "pnl_inr": -104.83, "pnl_usd": -1.03, "closed_at": "2026-11-22T08:36:59.277Z"},
        ],
    },
    "2": {
        "initial_capital_inr": 50000.0,
        "bank_withdrawn_inr": 0.0,
        "external_deposits_inr": 0.0,
        "deposit_events": [],
        "withdrawal_events": [],
        "pre_archive_cutoff": "",
        "pre_archive_summary": None,
        "gap_trades": [
            {"symbol": "BNBUSDT", "signal": "SELL", "status": "TAKE PROFIT (WIN)", "entry": 551.38, "quantity": 0.17, "pnl_inr": 113.34, "pnl_usd": 1.07, "closed_at": "2026-11-24T15:18:56.614Z"},
            {"symbol": "ETHUSDT", "signal": "SELL", "status": "TAKE PROFIT (WIN)", "entry": 1696.67, "quantity": 0.054, "pnl_inr": 136.74, "pnl_usd": 1.29, "closed_at": "2026-11-24T15:16:58.077Z"},
            {"symbol": "CLUSDT", "signal": "SELL", "status": "STOP LOSS HIT", "entry": 80.1, "quantity": 1.2, "pnl_inr": -90.32, "pnl_usd": -0.85, "closed_at": "2026-11-24T13:25:46.593Z"},
            {"symbol": "NEARUSDT", "signal": "SELL", "status": "TAKE PROFIT (WIN)", "entry": 2.951, "quantity": 32.0, "pnl_inr": 342.59, "pnl_usd": 3.23, "closed_at": "2026-11-24T13:10:43.116Z"},
            {"symbol": "XAUUSDT", "signal": "SELL", "status": "STOP LOSS HIT", "entry": 3621.87, "quantity": 0.027, "pnl_inr": -79.51, "pnl_usd": -0.75, "closed_at": "2026-11-24T12:44:32.587Z"},
        ],
    },
}


def _load_accounting_ledger() -> dict:
    if os.path.exists(LEDGER_FILE):
        try:
            with open(LEDGER_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception as e:
            logger.warning(f"Error reading ledger {LEDGER_FILE}: {e}")
    return {"accounts": {}}


def _save_accounting_ledger(ledger: dict) -> None:
    try:
        parent = os.path.dirname(os.path.abspath(LEDGER_FILE))
        if parent and not os.path.exists(parent):
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{LEDGER_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(ledger, f, indent=2)
        os.replace(tmp_path, LEDGER_FILE)
    except Exception as e:
        logger.warning(f"Error saving ledger {LEDGER_FILE}: {e}")


def _closed_trade_dedup_key(t: dict) -> str:
    sym = str(t.get("symbol") or "").upper()
    sig = str(t.get("signal") or "").upper()
    ts = str(t.get("closed_at") or "")[:19]
    pnl = round(float(t.get("pnl_inr") or 0.0), 2)
    entry = round(float(t.get("entry") or 0.0), 6)
    return f"{sym}|{sig}|{ts}|{entry}|{pnl}"


def _parse_ledger_ts_utc(value):
    """Parses ISO timestamps or YYYY-MM-DD dates (defaulting naive values to IST) into UTC."""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=zoneinfo.ZoneInfo("Asia/Kolkata"))
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _compute_cashflow_adjusted_drawdown(
    initial_cap: float,
    deposit_events: list,
    withdrawal_events: list,
    all_trades: list,
    history_complete: bool,
) -> tuple:
    """Computes cashflow-adjusted HWM drawdown curve from verified cashflows and closed trades."""
    if not history_complete or not initial_cap or initial_cap <= 0:
        return False, None, None, []

    timeline = []
    for kind, events, sign in (
        ("cashflow", deposit_events or [], 1.0),
        ("cashflow", withdrawal_events or [], -1.0),
    ):
        for ev in events:
            ts = _parse_ledger_ts_utc((ev or {}).get("date"))
            if ts is None:
                return False, None, None, []
            amt = abs(float((ev or {}).get("amount_inr") or 0.0)) * sign
            timeline.append((ts, 0, kind, amt))

    for tr in all_trades or []:
        ts = _parse_ledger_ts_utc((tr or {}).get("closed_at"))
        if ts is None:
            return False, None, None, []
        timeline.append((ts, 1, "trade", float((tr or {}).get("pnl_inr") or 0.0)))

    equity = float(initial_cap)
    adjusted_peak = float(initial_cap)
    max_dd_inr = 0.0
    curve = []
    for ts, _, kind, amount in sorted(timeline, key=lambda r: (r[0], r[1])):
        equity += amount
        if kind == "cashflow":
            # Deposits/withdrawals shift capital and HWM equally without faking drawdown.
            adjusted_peak += amount
        else:
            adjusted_peak = max(adjusted_peak, equity)
        dd = max(0.0, adjusted_peak - equity)
        max_dd_inr = max(max_dd_inr, dd)
        dd_pct = round(dd / adjusted_peak * 100.0, 2) if adjusted_peak > 0 else 0.0
        curve.append({
            "time": ts.isoformat(),
            "equity_inr": round(equity, 2),
            "drawdown_inr": round(dd, 2),
            "drawdown_pct": dd_pct,
        })
    max_dd_pct = max((pt["drawdown_pct"] or 0.0) for pt in curve) if curve else 0.0
    return True, round(max_dd_inr, 2), max_dd_pct, curve


def _resolve_ledger_account_id(target_acc, executor) -> str:
    acc_id = getattr(target_acc, "account_id", None)
    user_id = getattr(target_acc, "user_id", None)
    if user_id is not None or acc_id is not None:
        return f"saas_{acc_id if acc_id is not None else user_id}"
    for i, acc_obj in enumerate(getattr(executor, "accounts", []) or []):
        if target_acc is acc_obj:
            return str(i + 1)
    if target_acc == executor.primary:
        return "1"
    if len(executor.accounts) > 1 and target_acc == executor.accounts[1]:
        return "2"
    return f"acc_{str(getattr(target_acc, 'name', 'primary')).lower().replace(' ', '_')}"


def _tx_dedup_id(tx: dict) -> str:
    raw_id = tx.get("id") if tx.get("id") is not None else tx.get("transactionId")
    if raw_id is not None and str(raw_id).strip() != "":
        return str(raw_id).strip()
    return (
        f"{tx.get('tradeId') or ''}|{tx.get('type') or tx.get('transactionType') or ''}|"
        f"{tx.get('time') or tx.get('createdAt') or ''}|{round(float(tx.get('amount') or 0.0), 4)}|{tx.get('symbol') or ''}"
    )


def _summarize_tx_rows(summary: dict, rows: list) -> bool:
    has_realized = False
    for tx in rows:
        tx_id = _tx_dedup_id(tx)
        tx_type = str(tx.get("type") or tx.get("transactionType") or "").strip().upper()
        try:
            amt = float(tx.get("amount") or 0.0)
        except (ValueError, TypeError):
            amt = 0.0
        tx_time = str(tx.get("time") or tx.get("createdAt") or "")
        summary["total_tx_count"] = int(summary.get("total_tx_count") or 0) + 1
        if tx_type == "REALIZED_PNL":
            summary["realized_pnl_inr"] = round(float(summary.get("realized_pnl_inr") or 0.0) + amt, 4)
            has_realized = True
        elif tx_type == "COMMISSION":
            summary["commission_inr"] = round(float(summary.get("commission_inr") or 0.0) + amt, 4)
        elif tx_type in ("GST_ON_COMMISSION", "GST_ON_FUNDING_FEE"):
            summary["gst_inr"] = round(float(summary.get("gst_inr") or 0.0) + amt, 4)
        elif tx_type == "FUNDING_FEE":
            summary["funding_fee_inr"] = round(float(summary.get("funding_fee_inr") or 0.0) + amt, 4)
        elif not any(k in tx_type for k in _EXPLICIT_CASHFLOW_TX_TYPES):
            summary["other_inr"] = round(float(summary.get("other_inr") or 0.0) + amt, 4)
        if tx_time and tx_time >= str(summary.get("latest_tx_time") or ""):
            summary["latest_tx_time"] = tx_time
            summary["latest_tx_id"] = tx_id
    return has_realized


def _ingest_live_transactions(rec: dict, live_transactions: list | None) -> tuple[bool, float | None, bool, bool]:
    """Archives unseen /v1/user-data/transaction-history rows beyond Shark's 100-item window."""
    if not isinstance(live_transactions, list):
        return False, None, False, False

    seen_list = [str(x) for x in (rec.get("seen_tx_ids") or []) if str(x).strip()]
    seen_set = set(seen_list)
    summary = rec.setdefault("archived_tx_summary", {
        "realized_pnl_inr": 0.0,
        "commission_inr": 0.0,
        "gst_inr": 0.0,
        "funding_fee_inr": 0.0,
        "other_inr": 0.0,
        "total_tx_count": 0,
        "latest_tx_time": "",
        "latest_tx_id": "",
    })
    recent_txs = list(rec.get("recent_transactions") or [])
    valid_rows = [tx for tx in live_transactions if isinstance(tx, dict)]
    valid_rows.sort(key=lambda tx: (str(tx.get("time") or tx.get("createdAt") or ""), _tx_dedup_id(tx)))

    unseen_rows = []
    for tx in valid_rows:
        tx_id = _tx_dedup_id(tx)
        if tx_id not in seen_set:
            seen_set.add(tx_id)
            seen_list.append(tx_id)
            unseen_rows.append(tx)

    was_initialized = bool(rec.get("tx_sync_initialized"))
    had_prior_snapshot = rec.get("last_futures_inr") is not None

    dirty = False
    if unseen_rows:
        has_realized = _summarize_tx_rows(summary, unseen_rows)
        for tx in unseen_rows:
            tx_t = str(tx.get("time") or tx.get("createdAt") or "")
            recent_txs.append({
                "id": _tx_dedup_id(tx),
                "trade_id": tx.get("tradeId"),
                "symbol": str(tx.get("symbol") or "").upper(),
                "type": str(tx.get("type") or tx.get("transactionType") or "").upper(),
                "amount": round(float(tx.get("amount") or 0.0), 4),
                "asset": str(tx.get("asset") or "INR"),
                "time": tx_t,
                "time_ist": _format_ts_ist(tx_t),
            })
        rec["seen_tx_ids"] = seen_list[-_MAX_SEEN_TX_IDS:]
        rec["recent_transactions"] = recent_txs[-_MAX_RECENT_TX_ROWS:]
        dirty = True
    else:
        has_realized = False

    if not was_initialized:
        rec["tx_sync_initialized"] = True
        rec.setdefault("seen_tx_ids", seen_list[-_MAX_SEEN_TX_IDS:])
        dirty = True
        # Transition guard: on existing pre-upgrade accounts, seed seen_tx_ids without
        # double-subtracting older settled history against pre-existing last_futures_inr.
        if had_prior_snapshot:
            return True, None, False, has_realized
        return True, 0.0, True, has_realized

    trading_delta = 0.0
    for tx in unseen_rows:
        tx_type = str(tx.get("type") or tx.get("transactionType") or "").strip().upper()
        if any(k in tx_type for k in _EXPLICIT_CASHFLOW_TX_TYPES):
            continue
        try:
            trading_delta += float(tx.get("amount") or 0.0)
        except (ValueError, TypeError):
            pass
    return dirty, round(trading_delta, 4), True, has_realized


def _update_withdrawal_tracking(
    rec: dict,
    initial_cap_cur: float,
    eff_futures: float,
    eff_funding: float,
    newly_closed_pnl: float,
    fees_paid_inr: float = None,
    trading_delta_override: float = None,
    exact_tx_active: bool = False,
    detected_cashflows_out: list = None,
) -> bool:
    """Auto-detects external deposits plus Funding->Bank & Futures->Bank withdrawals safely."""
    dirty = False
    prev_fund = rec.get("last_funding_inr")
    prev_fut = rec.get("last_futures_inr")
    prev_fees = rec.get("last_fees_inr")
    use_tx_override = trading_delta_override is not None
    fee_delta = (
        0.0
        if use_tx_override
        else (
            max(0.0, float(fees_paid_inr) - float(prev_fees))
            if (fees_paid_inr is not None and prev_fees is not None)
            else 0.0
        )
    )
    expected_trade_delta = float(trading_delta_override) if use_tx_override else (newly_closed_pnl - fee_delta)
    advance_snapshot = True

    if prev_fund is not None and prev_fut is not None:
        fund_drop = float(prev_fund) - eff_funding
        fast_thresh = (
            max(50.0, round(initial_cap_cur * 0.001, 2))
            if exact_tx_active
            else max(250.0, round(initial_cap_cur * 0.005, 2))
        )
        now_ts = time.time()
        prev_total = float(prev_fut) + float(prev_fund)
        curr_total = eff_futures + eff_funding
        cand_w = rec.get("pending_withdrawal_candidate")
        cand_d = rec.get("pending_deposit_candidate")

        if (not exact_tx_active) and fund_drop >= 1.0 and not isinstance(cand_d, dict) and not isinstance(cand_w, dict):
            fut_expected = float(trading_delta_override) if use_tx_override else newly_closed_pnl
            fut_gain_non_trade = (eff_futures - float(prev_fut)) - fut_expected
            bank_out = max(0.0, round(fund_drop - max(0.0, fut_gain_non_trade), 2))
            if bank_out >= 1.0:
                rec["bank_withdrawn_inr"] = round(float(rec.get("bank_withdrawn_inr", 0.0)) + bank_out, 2)
                ev_w = {
                    "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                    "amount_inr": bank_out,
                    "note": f"Auto-detected Funding Wallet withdrawal to Bank (₹{bank_out:,.2f})",
                }
                rec.setdefault("withdrawal_events", []).append(ev_w)
                if isinstance(detected_cashflows_out, list):
                    detected_cashflows_out.append({"kind": "BANK_WITHDRAWAL", **ev_w})
                dirty = True
        else:
            if isinstance(cand_w, dict):
                cand_w["closed_pnl_acc"] = float(cand_w.get("closed_pnl_acc", 0.0)) + expected_trade_delta
                cand_fee_delta = (
                    0.0
                    if use_tx_override
                    else (
                        max(0.0, float(fees_paid_inr) - float(cand_w["fee_base"]))
                        if (fees_paid_inr is not None and cand_w.get("fee_base") is not None)
                        else 0.0
                    )
                )
                verified_drop = (float(cand_w["prev_total"]) + float(cand_w["closed_pnl_acc"]) - cand_fee_delta) - curr_total
                elapsed = now_ts - float(cand_w.get("detected_at", now_ts))
                if verified_drop < fast_thresh:
                    rec.pop("pending_withdrawal_candidate", None)
                    dirty = True
                elif elapsed < 5.0:
                    advance_snapshot = False
                    dirty = True
                else:
                    if exact_tx_active or eff_funding <= float(cand_w.get("prev_fund", 0.0)) + 10.0:
                        bank_out = round(verified_drop, 2)
                        rec["bank_withdrawn_inr"] = round(float(rec.get("bank_withdrawn_inr", 0.0)) + bank_out, 2)
                        from_funding = (float(cand_w.get("prev_fund", 0.0)) - eff_funding) >= (bank_out * 0.5)
                        ev_w = {
                            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                            "amount_inr": bank_out,
                            "note": (
                                f"Auto-detected Funding Wallet withdrawal to Bank (₹{bank_out:,.2f})"
                                if from_funding
                                else f"Auto-detected Futures→Bank withdrawal (₹{bank_out:,.2f})"
                            ),
                        }
                        rec.setdefault("withdrawal_events", []).append(ev_w)
                        if isinstance(detected_cashflows_out, list):
                            detected_cashflows_out.append({"kind": "BANK_WITHDRAWAL", **ev_w})
                    rec.pop("pending_withdrawal_candidate", None)
                    dirty = True
            elif isinstance(cand_d, dict):
                cand_d["closed_pnl_acc"] = float(cand_d.get("closed_pnl_acc", 0.0)) + expected_trade_delta
                cand_fee_delta = (
                    0.0
                    if use_tx_override
                    else (
                        max(0.0, float(fees_paid_inr) - float(cand_d["fee_base"]))
                        if (fees_paid_inr is not None and cand_d.get("fee_base") is not None)
                        else 0.0
                    )
                )
                verified_gain = curr_total - (float(cand_d["prev_total"]) + float(cand_d["closed_pnl_acc"]) - cand_fee_delta)
                elapsed = now_ts - float(cand_d.get("detected_at", now_ts))
                if verified_gain < fast_thresh:
                    rec.pop("pending_deposit_candidate", None)
                    dirty = True
                elif elapsed < 5.0:
                    advance_snapshot = False
                    dirty = True
                else:
                    ext_in = round(verified_gain, 2)
                    rec["external_deposits_inr"] = round(float(rec.get("external_deposits_inr", 0.0)) + ext_in, 2)
                    ev_d = {
                        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                        "amount_inr": ext_in,
                        "note": f"Auto-detected External Deposit (₹{ext_in:,.2f})",
                    }
                    rec.setdefault("deposit_events", []).append(ev_d)
                    if isinstance(detected_cashflows_out, list):
                        detected_cashflows_out.append({"kind": "EXTERNAL_DEPOSIT", **ev_d})
                    rec.pop("pending_deposit_candidate", None)
                    dirty = True
            else:
                unexplained_drop = (prev_total + expected_trade_delta) - curr_total
                unexplained_gain = curr_total - (prev_total + expected_trade_delta)
                if (
                    unexplained_drop >= fast_thresh
                    and (
                        exact_tx_active
                        or ((float(prev_fut) - eff_futures) >= fast_thresh and eff_funding <= float(prev_fund) + 10.0)
                    )
                ):
                    rec["pending_withdrawal_candidate"] = {
                        "prev_total": round(prev_total, 2),
                        "prev_fund": round(float(prev_fund), 2),
                        "fee_base": float(prev_fees) if (not use_tx_override and prev_fees is not None) else None,
                        "closed_pnl_acc": float(trading_delta_override) if use_tx_override else float(newly_closed_pnl),
                        "detected_at": now_ts,
                    }
                    advance_snapshot = False
                    dirty = True
                elif unexplained_gain >= fast_thresh:
                    rec["pending_deposit_candidate"] = {
                        "prev_total": round(prev_total, 2),
                        "prev_fund": round(float(prev_fund), 2),
                        "fee_base": float(prev_fees) if (not use_tx_override and prev_fees is not None) else None,
                        "closed_pnl_acc": float(trading_delta_override) if use_tx_override else float(newly_closed_pnl),
                        "detected_at": now_ts,
                    }
                    advance_snapshot = False
                    dirty = True

    if advance_snapshot:
        if rec.get("last_funding_inr") is None or abs(float(rec["last_funding_inr"]) - eff_funding) >= 0.01:
            rec["last_funding_inr"] = round(eff_funding, 2)
            dirty = True
        if rec.get("last_futures_inr") is None or abs(float(rec["last_futures_inr"]) - eff_futures) >= 0.01:
            rec["last_futures_inr"] = round(eff_futures, 2)
            dirty = True
        if fees_paid_inr is not None and (
            rec.get("last_fees_inr") is None or abs(float(rec["last_fees_inr"]) - float(fees_paid_inr)) >= 0.01
        ):
            rec["last_fees_inr"] = round(float(fees_paid_inr), 2)
            dirty = True
        rec["last_snapshot_at"] = datetime.now(timezone.utc).isoformat()
    return dirty


def calibrate_account_ledger(
    ledger_acc_id: str,
    initial_capital_inr: float = None,
    bank_withdrawn_inr: float = None,
    add_withdrawal_inr: float = None,
    withdrawal_note: str = "",
    withdrawal_date: str = "",
    external_deposits_inr: float = None,
    add_deposit_inr: float = None,
    event_kind: str = "",
    replace_withdrawal_events: list = None,
    replace_deposit_events: list = None,
) -> dict:
    """Calibrates initial base capital, external deposits, or bank withdrawals cleanly in LEDGER_FILE."""
    with _ledger_file_lock:
        ledger = _load_accounting_ledger()
        accounts_map = ledger.setdefault("accounts", {})
        seed = _ACCOUNT_LEDGER_SEEDS.get(ledger_acc_id, {})
        rec = accounts_map.get(ledger_acc_id)
        if not isinstance(rec, dict):
            rec = {
                "initial_capital_inr": float(seed.get("initial_capital_inr", 50000.0)),
                "bank_withdrawn_inr": float(seed.get("bank_withdrawn_inr", 0.0)),
                "external_deposits_inr": float(seed.get("external_deposits_inr", 0.0)),
                "withdrawal_events": list(seed.get("withdrawal_events", [])),
                "deposit_events": list(seed.get("deposit_events", [])),
                "closed_trades": {},
                "last_futures_inr": None,
                "last_funding_inr": None,
            }
            accounts_map[ledger_acc_id] = rec

        if initial_capital_inr is not None and str(initial_capital_inr).strip() != "":
            init_val = float(initial_capital_inr)
            if init_val <= 0:
                raise ValueError("Initial base capital must be greater than 0.")
            rec["initial_capital_inr"] = round(init_val, 2)

        kind_u = str(event_kind or "").strip().upper()
        if kind_u == "EXTERNAL_DEPOSIT" and add_deposit_inr is None and add_withdrawal_inr is not None and str(add_withdrawal_inr).strip() != "":
            add_deposit_inr = add_withdrawal_inr
            add_withdrawal_inr = None

        today_str = (withdrawal_date or "").strip() or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if add_withdrawal_inr is not None and str(add_withdrawal_inr).strip() != "":
            add_val = round(float(add_withdrawal_inr), 2)
            if add_val <= 0:
                raise ValueError("Bank withdrawal amount must be greater than 0.")
            rec["bank_withdrawn_inr"] = round(float(rec.get("bank_withdrawn_inr", 0.0)) + add_val, 2)
            rec.setdefault("withdrawal_events", []).append({
                "date": today_str,
                "amount_inr": add_val,
                "note": (withdrawal_note or "").strip() or f"Manual Bank Withdrawal (₹{add_val:,.2f})",
            })
        elif bank_withdrawn_inr is not None and str(bank_withdrawn_inr).strip() != "":
            set_val = round(float(bank_withdrawn_inr), 2)
            if set_val < 0:
                raise ValueError("Bank withdrawn total cannot be negative.")
            prev_val = round(float(rec.get("bank_withdrawn_inr", 0.0)), 2)
            rec["bank_withdrawn_inr"] = set_val
            if abs(set_val - prev_val) >= 0.01:
                rec.setdefault("withdrawal_events", []).append({
                    "date": today_str,
                    "amount_inr": round(set_val - prev_val, 2),
                    "note": (withdrawal_note or "").strip() or f"Ledger Adjusted (₹{prev_val:,.2f} → ₹{set_val:,.2f})",
                })

        if add_deposit_inr is not None and str(add_deposit_inr).strip() != "":
            dep_val = round(float(add_deposit_inr), 2)
            if dep_val <= 0:
                raise ValueError("Deposit amount must be greater than 0.")
            rec["external_deposits_inr"] = round(float(rec.get("external_deposits_inr", 0.0)) + dep_val, 2)
            rec.setdefault("deposit_events", []).append({
                "date": today_str,
                "amount_inr": dep_val,
                "note": (withdrawal_note or "").strip() or f"Added Capital Deposit (₹{dep_val:,.2f})",
            })
        elif external_deposits_inr is not None and str(external_deposits_inr).strip() != "":
            set_dep = round(float(external_deposits_inr), 2)
            if set_dep < 0:
                raise ValueError("External deposits total cannot be negative.")
            prev_dep = round(float(rec.get("external_deposits_inr", 0.0)), 2)
            rec["external_deposits_inr"] = set_dep
            if abs(set_dep - prev_dep) >= 0.01:
                rec.setdefault("deposit_events", []).append({
                    "date": today_str,
                    "amount_inr": round(set_dep - prev_dep, 2),
                    "note": (withdrawal_note or "").strip() or f"Deposits Adjusted (₹{prev_dep:,.2f} → ₹{set_dep:,.2f})",
                })

        if isinstance(replace_withdrawal_events, list):
            clean_wd_evs = [
                {
                    "date": str(ev.get("date") or today_str),
                    "amount_inr": round(float(ev.get("amount_inr") or 0.0), 2),
                    "note": str(ev.get("note") or "Verified Bank Withdrawal"),
                }
                for ev in replace_withdrawal_events if isinstance(ev, dict) and float(ev.get("amount_inr") or 0.0) > 0
            ]
            rec["withdrawal_events"] = clean_wd_evs
            rec["bank_withdrawn_inr"] = round(sum(ev["amount_inr"] for ev in clean_wd_evs), 2)

        if isinstance(replace_deposit_events, list):
            clean_dep_evs = [
                {
                    "date": str(ev.get("date") or today_str),
                    "amount_inr": round(float(ev.get("amount_inr") or 0.0), 2),
                    "note": str(ev.get("note") or "Verified External Deposit"),
                }
                for ev in replace_deposit_events if isinstance(ev, dict) and float(ev.get("amount_inr") or 0.0) > 0
            ]
            rec["deposit_events"] = clean_dep_evs
            rec["external_deposits_inr"] = round(sum(ev["amount_inr"] for ev in clean_dep_evs), 2)

        rec.pop("pending_withdrawal_candidate", None)
        rec.pop("pending_deposit_candidate", None)
        _save_accounting_ledger(ledger)
        _last_real_stats_cache.clear()
        return {
            "ledger_acc_id": ledger_acc_id,
            "initial_capital_inr": round(float(rec.get("initial_capital_inr", 50000.0)), 2),
            "external_deposits_inr": round(float(rec.get("external_deposits_inr", 0.0)), 2),
            "bank_withdrawn_inr": round(float(rec.get("bank_withdrawn_inr", 0.0)), 2),
            "last_futures_inr": rec.get("last_futures_inr"),
            "last_funding_inr": rec.get("last_funding_inr"),
            "withdrawal_events": list(rec.get("withdrawal_events", []))[-10:][::-1],
            "deposit_events": list(rec.get("deposit_events", []))[-10:][::-1],
        }


def get_all_ledger_summaries() -> dict:
    """Returns compact per-account ledger, deposit, and bank withdrawal summaries from LEDGER_FILE."""
    with _ledger_file_lock:
        ledger = _load_accounting_ledger()
        out = {}
        for acc_k, rec in (ledger.get("accounts") or {}).items():
            if not isinstance(rec, dict):
                continue
            out[str(acc_k)] = {
                "initial_capital_inr": round(float(rec.get("initial_capital_inr", 50000.0)), 2),
                "external_deposits_inr": round(float(rec.get("external_deposits_inr", 0.0)), 2),
                "bank_withdrawn_inr": round(float(rec.get("bank_withdrawn_inr", 0.0)), 2),
                "last_futures_inr": rec.get("last_futures_inr"),
                "last_funding_inr": rec.get("last_funding_inr"),
                "withdrawal_events": list(rec.get("withdrawal_events", []))[-10:][::-1],
                "deposit_events": list(rec.get("deposit_events", []))[-10:][::-1],
                "archived_tx_summary": dict(rec.get("archived_tx_summary") or {}),
                "last_snapshot_at": rec.get("last_snapshot_at"),
            }
        return out


def _reconcile_shark_account_state(
    ledger_acc_id: str,
    live_closed_trades: list,
    futures_balance_inr: float,
    funding_balance_inr: float,
    unrealized_pnl_inr: float,
    usd_inr_rate: float,
    wallet_api_ok: bool = True,
    funding_api_ok: bool = True,
    fees_paid_inr: float = None,
    live_transactions: list = None,
) -> dict:
    """
    Merges live Shark closed trades & transaction history into the persistent /data ledger,
    tracks external deposits & bank withdrawals without double-counting, and computes true Net Profit.
    """
    with _ledger_file_lock:
        ledger = _load_accounting_ledger()
        accounts_map = ledger.setdefault("accounts", {})
        seed = _ACCOUNT_LEDGER_SEEDS.get(ledger_acc_id, {})

        rec = accounts_map.get(ledger_acc_id)
        is_new_rec = rec is None
        if not isinstance(rec, dict):
            rec = {
                "initial_capital_inr": float(seed.get("initial_capital_inr", 50000.0 if futures_balance_inr >= 1000.0 else max(1000.0, futures_balance_inr))),
                "bank_withdrawn_inr": float(seed.get("bank_withdrawn_inr", 0.0)),
                "external_deposits_inr": float(seed.get("external_deposits_inr", 0.0)),
                "withdrawal_events": list(seed.get("withdrawal_events", [])),
                "deposit_events": list(seed.get("deposit_events", [])),
                "closed_trades": {},
                "last_futures_inr": None,
                "last_funding_inr": None,
            }
            accounts_map[ledger_acc_id] = rec
        else:
            if "external_deposits_inr" not in rec:
                rec["external_deposits_inr"] = float(seed.get("external_deposits_inr", 0.0))
            if "deposit_events" not in rec:
                rec["deposit_events"] = list(seed.get("deposit_events", []))

        dirty = is_new_rec

        # Allow explicit runtime overrides cleanly via env vars if user tops up / changes capital
        env_init = os.getenv(f"SHARK_ACC{ledger_acc_id}_INITIAL_CAP_INR")
        if env_init:
            try:
                init_val = float(env_init)
                if init_val > 0 and rec.get("initial_capital_inr") != init_val:
                    rec["initial_capital_inr"] = init_val
                    dirty = True
            except ValueError:
                pass

        env_withdrawn = os.getenv(f"SHARK_ACC{ledger_acc_id}_WITHDRAWN_INR")
        if env_withdrawn:
            try:
                w_val = float(env_withdrawn)
                if w_val >= 0 and rec.get("bank_withdrawn_inr") != w_val:
                    rec["bank_withdrawn_inr"] = w_val
                    dirty = True
            except ValueError:
                pass

        env_deposits = os.getenv(f"SHARK_ACC{ledger_acc_id}_DEPOSITS_INR")
        if env_deposits:
            try:
                d_val = float(env_deposits)
                if d_val >= 0 and rec.get("external_deposits_inr") != d_val:
                    rec["external_deposits_inr"] = d_val
                    dirty = True
            except ValueError:
                pass

        tx_dirty, tx_trading_delta, exact_tx_active, _ = _ingest_live_transactions(rec, live_transactions)
        if tx_dirty:
            dirty = True

        stored_trades = rec.setdefault("closed_trades", {})
        newly_closed_pnl = 0.0

        # Merge gap_trades seed (strictly deduplicated) for trades rolled off prior to archive start
        for gt in seed.get("gap_trades", []):
            k = _closed_trade_dedup_key(gt)
            if k not in stored_trades:
                stored_trades[k] = dict(gt)
                dirty = True

        # Merge fresh API closed positions permanently and backfill missing exchange position_id
        for ct in live_closed_trades:
            k = _closed_trade_dedup_key(ct)
            if k not in stored_trades:
                stored_trades[k] = dict(ct)
                newly_closed_pnl += float(ct.get("pnl_inr") or 0.0)
                dirty = True
            else:
                existing = stored_trades[k]
                if ct.get("position_id") and not existing.get("position_id"):
                    existing["position_id"] = str(ct["position_id"])
                    dirty = True
                if ct.get("time_ist") and not existing.get("time_ist"):
                    existing["time_ist"] = str(ct["time_ist"])
                    dirty = True

        # Safe fallback if funding API transiently failed: reuse last verified funding balance
        eff_funding = float(funding_balance_inr)
        if not funding_api_ok and rec.get("last_funding_inr") is not None:
            eff_funding = float(rec["last_funding_inr"])

        eff_futures = float(futures_balance_inr)
        if not wallet_api_ok and rec.get("last_futures_inr") is not None:
            eff_futures = float(rec["last_futures_inr"])

        # Fail-closed guard: once tx-history sync is active, never advance baseline/cashflows
        # during a transient /v1/user-data/transaction-history failure (`live_transactions is None`).
        tx_fail_closed = bool(rec.get("tx_sync_initialized") and not exact_tx_active)
        newly_detected_cashflows = []

        # Detect external deposits + Funding->Bank & Futures->Bank withdrawals when live APIs succeed
        initial_cap_cur = float(rec.get("initial_capital_inr") or 50000.0)
        if wallet_api_ok and funding_api_ok and not env_withdrawn and not tx_fail_closed:
            if _update_withdrawal_tracking(
                rec=rec,
                initial_cap_cur=initial_cap_cur,
                eff_futures=eff_futures,
                eff_funding=eff_funding,
                newly_closed_pnl=newly_closed_pnl,
                fees_paid_inr=fees_paid_inr,
                trading_delta_override=tx_trading_delta if exact_tx_active else None,
                exact_tx_active=exact_tx_active,
                detected_cashflows_out=newly_detected_cashflows,
            ):
                dirty = True

        if dirty:
            _save_accounting_ledger(ledger)

        # Aggregate ALL archived closed trades + optional pre-archive Nov 14-21 batch
        all_trades = sorted(stored_trades.values(), key=lambda x: str(x.get("closed_at") or ""), reverse=True)
        wins = sum(1 for t in all_trades if "WIN" in str(t.get("status", "")))
        losses = sum(1 for t in all_trades if "LOSS" in str(t.get("status", "")))
        bes = len(all_trades) - wins - losses
        g_wins = sum(float(t.get("pnl_inr") or 0.0) for t in all_trades if "WIN" in str(t.get("status", "")))
        g_losses = sum(abs(float(t.get("pnl_inr") or 0.0)) for t in all_trades if "LOSS" in str(t.get("status", "")))
        be_fric = sum(float(t.get("pnl_inr") or 0.0) for t in all_trades if "WIN" not in str(t.get("status", "")) and "LOSS" not in str(t.get("status", "")))

        cutoff = str(seed.get("pre_archive_cutoff") or "")
        pre_sum = seed.get("pre_archive_summary")
        earliest_ts = min((str(t.get("closed_at") or "") for t in all_trades), default="")
        pre_included = False
        if pre_sum and cutoff and (not earliest_ts or earliest_ts >= cutoff):
            wins += int(pre_sum.get("wins", 0))
            losses += int(pre_sum.get("losses", 0))
            bes += int(pre_sum.get("breakevens", 0))
            g_wins += float(pre_sum.get("gross_wins_inr", 0.0))
            g_losses += float(pre_sum.get("gross_losses_inr", 0.0))
            be_fric += float(pre_sum.get("be_friction_inr", 0.0))
            pre_included = True

        total_exec = wins + losses + bes
        decisive = wins + losses
        win_rate = (wins / decisive * 100.0) if decisive > 0 else 0.0
        profit_factor = round(g_wins / g_losses, 2) if g_losses > 0 else (99.0 if g_wins > 0 else 0.0)
        all_time_closed_pnl = round(g_wins - g_losses + be_fric, 2)

        initial_cap = float(rec.get("initial_capital_inr") or 50000.0)
        external_deposits = round(float(rec.get("external_deposits_inr") or 0.0), 2)
        contributed_cap = round(initial_cap + external_deposits, 2)
        bank_withdrawn = round(float(rec.get("bank_withdrawn_inr") or 0.0), 2)
        capital_variance = round(eff_futures - contributed_cap, 2)
        total_booked_swept = round(eff_funding + bank_withdrawn, 2)
        live_equity = round(eff_futures + eff_funding + float(unrealized_pnl_inr), 2)
        total_account_value = round(live_equity + bank_withdrawn, 2)
        net_profit_above_cap = round(total_account_value - contributed_cap, 2)
        roi_pct = round((net_profit_above_cap / contributed_cap) * 100.0, 2) if contributed_cap > 0 else 0.0
        tx_summary = dict(rec.get("archived_tx_summary") or {})
        archived_fees_inr = round(
            abs(float(tx_summary.get("commission_inr") or 0.0)) + abs(float(tx_summary.get("gst_inr") or 0.0)),
            2,
        )

        archived_tx_count = int(tx_summary.get("total_tx_count") or 0)
        history_complete = bool(
            archived_tx_count > 0
            and not pre_included
            and all(_parse_ledger_ts_utc(t.get("closed_at")) is not None for t in all_trades)
        )
        dd_complete, max_dd_inr, max_dd_pct, eq_curve = _compute_cashflow_adjusted_drawdown(
            initial_cap=initial_cap,
            deposit_events=rec.get("deposit_events", []),
            withdrawal_events=rec.get("withdrawal_events", []),
            all_trades=all_trades,
            history_complete=history_complete,
        )

        return {
            "initial_capital_inr": round(initial_cap, 2),
            "external_deposits_inr": external_deposits,
            "contributed_capital_inr": contributed_cap,
            "futures_balance_inr": round(eff_futures, 2),
            "capital_variance_inr": capital_variance,
            "funding_balance_inr": round(eff_funding, 2),
            "bank_withdrawn_inr": bank_withdrawn,
            "total_booked_profit_inr": total_booked_swept,
            "equity_inr": live_equity,
            "total_account_value_inr": total_account_value,
            "net_profit_above_capital_inr": net_profit_above_cap,
            "net_profit_above_capital_usd": round(net_profit_above_cap / usd_inr_rate, 2),
            "roi_pct": roi_pct,
            "withdrawal_events": list(rec.get("withdrawal_events", []))[-10:][::-1],
            "deposit_events": list(rec.get("deposit_events", []))[-10:][::-1],
            "newly_detected_cashflows": newly_detected_cashflows,
            "archived_tx_summary": tx_summary,
            "archived_tx_count": archived_tx_count,
            "archived_fees_inr": archived_fees_inr,
            "recent_transactions": list(rec.get("recent_transactions") or [])[-25:][::-1],
            "last_snapshot_at": rec.get("last_snapshot_at"),
            "wins": wins,
            "losses": losses,
            "breakevens": bes,
            "total_executed": total_exec,
            "win_rate_pct": round(win_rate, 1),
            "gross_wins_inr": round(g_wins, 2),
            "gross_losses_inr": round(g_losses, 2),
            "all_time_closed_pnl_inr": all_time_closed_pnl,
            "profit_factor": profit_factor,
            "pre_archive_included": pre_included,
            "history_complete": history_complete,
            "drawdown_complete": dd_complete,
            "max_drawdown_inr": max_dd_inr,
            "max_drawdown_pct": max_dd_pct,
            "equity_curve": eq_curve,
            "all_trades": all_trades,
        }


def _extract_tx_time_ms(tx: dict) -> int:
    raw = tx.get("time") or tx.get("createdAt")
    if raw is None:
        return 0
    if isinstance(raw, (int, float)):
        v = float(raw)
        return int(v * 1000) if v < 1e11 else int(v)
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


def _session_archive_start_ms(ledger_acc_id: str, rec: dict = None) -> int:
    """Returns canonical epoch ms from which an account's session history should be archived."""
    if isinstance(rec, dict) and rec.get("tx_archive_start_ms"):
        try:
            return int(rec["tx_archive_start_ms"])
        except (ValueError, TypeError):
            pass
    env_iso = os.getenv(f"SHARK_ACC{ledger_acc_id}_START_ISO") or os.getenv("BOT_SESSION_START_ISO") or ""
    if env_iso.strip():
        try:
            dt = datetime.fromisoformat(env_iso.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except Exception:
            pass
    return int(datetime(2026, 11, 14, 0, 0, tzinfo=zoneinfo.ZoneInfo("Asia/Kolkata")).timestamp() * 1000)


async def _fetch_transaction_history_with_catchup_async(target_acc, session, seen_tx_ids: set = None) -> tuple:
    """Fetches /v1/user-data/transaction-history and safely steps back via endTimestamp (+1ms overlap) if >100 unseen rows occurred."""
    st_tx, raw_resp = await target_acc.shark_get(session, "/v1/user-data/transaction-history")
    raw_tx = raw_resp.get("data") if isinstance(raw_resp, dict) else raw_resp
    if st_tx != 200 or not isinstance(raw_tx, list):
        return st_tx, []

    combined = list(raw_tx)
    seen_local = {_tx_dedup_id(tx) for tx in combined if isinstance(tx, dict)}
    prior_seen = seen_tx_ids or set()
    acc_cache_k = str(getattr(target_acc, "account_id", None) or getattr(target_acc, "name", "primary"))
    retry_until = _tx_pagination_cache.get(acc_cache_k, 0.0)
    catchup_ready = (time.monotonic() >= float(retry_until)) if isinstance(retry_until, (int, float)) else bool(retry_until)
    if (
        prior_seen
        and len(raw_tx) >= 95
        and catchup_ready
        and not any(_tx_dedup_id(tx) in prior_seen for tx in raw_tx if isinstance(tx, dict))
    ):
        cursor_rows = raw_tx
        got_older = False
        for _ in range(10):
            oldest_ms = min((_extract_tx_time_ms(tx) for tx in cursor_rows if isinstance(tx, dict)), default=0)
            if oldest_ms <= 0:
                break
            st_p, resp_p = await target_acc.shark_get(
                session,
                "/v1/user-data/transaction-history",
                {"endTimestamp": str(oldest_ms + 1), "pageSize": "100"},
            )
            p_rows = resp_p.get("data") if isinstance(resp_p, dict) else resp_p
            if st_p != 200 or not isinstance(p_rows, list) or not p_rows:
                break
            added = 0
            hit_known = False
            for tx in p_rows:
                if not isinstance(tx, dict):
                    continue
                tk = _tx_dedup_id(tx)
                if tk in prior_seen:
                    hit_known = True
                if tk not in seen_local:
                    seen_local.add(tk)
                    combined.append(tx)
                    added += 1
            if added == 0:
                break
            got_older = True
            if hit_known or len(p_rows) < 90:
                break
            cursor_rows = p_rows
        if not got_older:
            _tx_pagination_cache[acc_cache_k] = time.monotonic() + 300.0
    return st_tx, combined


async def _ensure_full_tx_archive_async(target_acc, session, ledger_acc_id: str, live_txs: list | None) -> bool:
    """One-time complete historical transaction backfill per account so archived_tx_summary covers 100% of session history."""
    if not isinstance(live_txs, list) or len(live_txs) < 95:
        return False
    cache_k = str(ledger_acc_id)
    if _tx_full_backfill_cache.get(cache_k):
        return False
    with _ledger_file_lock:
        ledger_chk = _load_accounting_ledger()
        rec_chk = (ledger_chk.get("accounts") or {}).get(cache_k) or {}
        if int(rec_chk.get("full_tx_archive_version") or 0) >= 2:
            _tx_full_backfill_cache[cache_k] = True
            return False
        start_ms = _session_archive_start_ms(cache_k, rec_chk)

    now_ms = int(time.time() * 1000)
    st_all, all_rows = await _fetch_paginated_shark_history_async(
        target_acc, session, "/v1/user-data/transaction-history", start_ms, now_ms, extra_params={"pageSize": "100"}, max_pages=100
    )
    if st_all != 200 or not all_rows:
        return False

    merged = {}
    for row in list(all_rows) + list(live_txs):
        if not isinstance(row, dict):
            continue
        tid = _tx_dedup_id(row)
        if tid not in merged:
            merged[tid] = row
    ordered = sorted(merged.values(), key=lambda tx: (str(tx.get("time") or tx.get("createdAt") or ""), _tx_dedup_id(tx)))

    rebuilt_summary = {
        "realized_pnl_inr": 0.0,
        "commission_inr": 0.0,
        "gst_inr": 0.0,
        "funding_fee_inr": 0.0,
        "other_inr": 0.0,
        "total_tx_count": 0,
        "latest_tx_time": "",
        "latest_tx_id": "",
    }
    _summarize_tx_rows(rebuilt_summary, ordered)
    for k_f in ("realized_pnl_inr", "commission_inr", "gst_inr", "funding_fee_inr", "other_inr"):
        rebuilt_summary[k_f] = round(float(rebuilt_summary[k_f]), 2)

    recent_fmt = []
    for tx in ordered[-_MAX_RECENT_TX_ROWS:]:
        tx_t = str(tx.get("time") or tx.get("createdAt") or "")
        recent_fmt.append({
            "id": _tx_dedup_id(tx),
            "trade_id": tx.get("tradeId"),
            "symbol": str(tx.get("symbol") or "").upper(),
            "type": str(tx.get("type") or tx.get("transactionType") or "").upper(),
            "amount": round(float(tx.get("amount") or 0.0), 4),
            "asset": str(tx.get("asset") or "INR"),
            "time": tx_t,
            "time_ist": _format_ts_ist(tx_t),
        })

    with _ledger_file_lock:
        ledger = _load_accounting_ledger()
        accounts = ledger.setdefault("accounts", {})
        rec = accounts.get(cache_k)
        if isinstance(rec, dict):
            rec["archived_tx_summary"] = rebuilt_summary
            rec["seen_tx_ids"] = [_tx_dedup_id(tx) for tx in ordered][-_MAX_SEEN_TX_IDS:]
            rec["recent_transactions"] = recent_fmt
            rec["tx_sync_initialized"] = True
            rec["full_tx_archive_version"] = 2
            _save_accounting_ledger(ledger)
            _tx_full_backfill_cache[cache_k] = True
            _last_real_stats_cache.clear()
            logger.info(f"📒 Full tx archive backfilled for {target_acc.name} ({cache_k}): {rebuilt_summary['total_tx_count']} transactions")
            return True
    return False


async def sync_account_ledger_once_async(target_acc, session, executor_ref, poll_closed: bool = True) -> dict | None:
    """Continuously reconciles one account's wallets, transaction-history, and closed positions under lock."""
    if not target_acc or not target_acc.is_configured():
        return None
    ledger_acc_id = _resolve_ledger_account_id(target_acc, executor_ref)
    async with _get_account_sync_lock(ledger_acc_id):
        with _ledger_file_lock:
            ledger_pre = _load_accounting_ledger()
            rec_pre = (ledger_pre.get("accounts") or {}).get(ledger_acc_id) or {}
            prior_seen = set(str(x) for x in (rec_pre.get("seen_tx_ids") or []))

        wallet_info, (st_tx, tx_rows) = await asyncio.gather(
            _fetch_wallet_and_funding_async(target_acc, session),
            _fetch_transaction_history_with_catchup_async(target_acc, session, prior_seen),
        )
        live_txs = tx_rows if (st_tx == 200 and isinstance(tx_rows, list)) else None
        if await _ensure_full_tx_archive_async(target_acc, session, ledger_acc_id, live_txs):
            with _ledger_file_lock:
                ledger_pre2 = _load_accounting_ledger()
                rec_pre2 = (ledger_pre2.get("accounts") or {}).get(ledger_acc_id) or {}
                prior_seen = set(str(x) for x in (rec_pre2.get("seen_tx_ids") or []))
            live_txs = [tx for tx in (live_txs or []) if _tx_dedup_id(tx) not in prior_seen]
        has_unseen_realized = bool(
            live_txs
            and prior_seen
            and any(
                isinstance(tx, dict)
                and _tx_dedup_id(tx) not in prior_seen
                and str(tx.get("type") or tx.get("transactionType") or "").strip().upper() == "REALIZED_PNL"
                for tx in live_txs
            )
        )
        formatted_closed = []
        if poll_closed or has_unseen_realized or not rec_pre.get("closed_trades"):
            st_cl, closed_raw = await _fetch_closed_positions_with_pagination_async(target_acc, session)
            formatted_closed, _ = _format_closed_trades_from_raw(
                target_acc, st_cl, closed_raw, executor_ref.usd_inr_rate
            )

        summary = _reconcile_shark_account_state(
            ledger_acc_id=ledger_acc_id,
            live_closed_trades=formatted_closed,
            futures_balance_inr=wallet_info["raw_total"],
            funding_balance_inr=wallet_info["funding_balance"],
            unrealized_pnl_inr=0.0,
            usd_inr_rate=executor_ref.usd_inr_rate,
            wallet_api_ok=wallet_info["wallet_api_ok"],
            funding_api_ok=wallet_info["funding_api_ok"],
            live_transactions=live_txs,
        )
        new_cfs = (summary or {}).get("newly_detected_cashflows") or []
        if new_cfs:
            import inspect
            send_fn = getattr(target_acc, "send_alert", None)
            if callable(send_fn):
                for cf in new_cfs:
                    kind_cf = cf.get("kind")
                    amt_cf = float(cf.get("amount_inr") or 0.0)
                    if kind_cf == "EXTERNAL_DEPOSIT":
                        msg_cf = (
                            f"💰 <b>EXTERNAL DEPOSIT AUTO-DETECTED ({target_acc.name})</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"<b>Added Deposit:</b> +₹{amt_cf:,.2f} (Excluded from Profit)\n"
                            f"<b>New Base + Deposits Capital:</b> ₹{summary['contributed_capital_inr']:,.2f}\n"
                            f"<b>Real Net Profit:</b> {'+' if summary['net_profit_above_capital_inr'] >= 0 else ''}₹{summary['net_profit_above_capital_inr']:,.2f} ({summary['roi_pct']:.2f}% ROI)"
                        )
                    else:
                        msg_cf = (
                            f"🏦 <b>BANK WITHDRAWAL AUTO-DETECTED ({target_acc.name})</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"<b>Withdrawn:</b> ₹{amt_cf:,.2f}\n"
                            f"<b>Total Bank Withdrawn:</b> ₹{summary['bank_withdrawn_inr']:,.2f}\n"
                            f"<b>Real Net Profit:</b> {'+' if summary['net_profit_above_capital_inr'] >= 0 else ''}₹{summary['net_profit_above_capital_inr']:,.2f}"
                        )
                    try:
                        res_send = send_fn(msg_cf)
                        if inspect.isawaitable(res_send):
                            await res_send
                    except Exception as e_alert:
                        logger.debug(f"Cashflow alert send skipped for {target_acc.name}: {e_alert}")
        return summary


async def sync_all_ledgers_background_once(session, poll_closed: bool = True) -> list:
    """Runs one background reconciliation pass across every configured Shark account."""
    from executor import executor
    if not executor.is_configured():
        return []
    accs = executor.get_all_configured_accounts()
    if not accs:
        return []
    return list(await asyncio.gather(
        *[sync_account_ledger_once_async(acc, session, executor, poll_closed=poll_closed) for acc in accs],
        return_exceptions=True,
    ))


async def ledger_sync_worker_loop(session) -> None:
    """Continuous background ledger & transaction poller (prevents >100 tx loss & detects deposits in ~3-8s 24/7)."""
    interval = max(1.0, float(os.getenv("SHARK_LEDGER_SYNC_INTERVAL_SECONDS", "3.0")))
    logger.info(f"📒 Continuous Shark Ledger & Deposit Sync Worker STARTED (polling every {interval:.1f}s)")
    tick = 0
    while True:
        try:
            poll_closed = (tick % 5 == 0)
            await sync_all_ledgers_background_once(session, poll_closed=poll_closed)
            tick += 1
        except asyncio.CancelledError:
            break
        except Exception as e_ls:
            logger.warning(f"Background ledger sync error: {e_ls}")
        await asyncio.sleep(interval)


def _extract_history_row_ms(row: dict, prefer_created: bool = False) -> int:
    """Extracts epoch milliseconds from a Shark transaction or closed-position row."""
    if not isinstance(row, dict):
        return 0
    order = ("createdAt", "updatedAt", "time", "timestamp") if prefer_created else ("time", "updatedAt", "createdAt", "timestamp")
    for k in order:
        v = row.get(k)
        if v is None or v == "":
            continue
        if isinstance(v, (int, float)):
            num = float(v)
            return int(num * 1000) if num < 1e12 else int(num)
        s = str(v).strip()
        if s.replace(".", "", 1).isdigit():
            num = float(s)
            return int(num * 1000) if num < 1e12 else int(num)
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except Exception:
            pass
    return 0


async def _fetch_paginated_shark_history_async(
    target_acc,
    session,
    endpoint: str,
    start_ms: int,
    end_ms: int,
    extra_params: dict = None,
    max_pages: int = 80,
) -> tuple:
    """Paginates Shark/Pi42 FAPI history via startTimestamp/endTimestamp/sortOrder=asc with 1ms boundary overlap."""
    combined = []
    seen_ids = set()
    cur_start = int(start_ms)
    last_status = 200
    prefer_created = ("/CLOSED" in str(endpoint).upper())
    base_extra = dict(extra_params or {})
    if "pageSize" not in base_extra:
        base_extra["pageSize"] = "100"

    for _ in range(max_pages):
        params = dict(base_extra)
        params["startTimestamp"] = str(cur_start)
        params["endTimestamp"] = str(int(end_ms))
        params["sortOrder"] = "asc"
        st_p, resp_p = await target_acc.shark_get(session, endpoint, params)
        last_status = st_p
        if st_p != 200:
            break
        if isinstance(resp_p, dict):
            rows = resp_p.get("data") or []
            next_ts = resp_p.get("nextTimestamp")
        elif isinstance(resp_p, list):
            rows = resp_p
            next_ts = None
        else:
            break
        if not isinstance(rows, list) or not rows:
            break

        added = 0
        page_max_ms = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            r_ms = _extract_history_row_ms(row, prefer_created=prefer_created)
            if r_ms > page_max_ms:
                page_max_ms = r_ms
            rk = str(
                row.get("id")
                or row.get("positionId")
                or f"{row.get('symbol') or row.get('contractPair') or ''}|{row.get('time') or row.get('updatedAt') or ''}|{row.get('amount') or row.get('realizedProfitInMarginAsset') or ''}|{row.get('type') or ''}"
            )
            if rk not in seen_ids:
                seen_ids.add(rk)
                combined.append(row)
                added += 1

        if next_ts is None:
            break
        try:
            next_ms = int(next_ts)
        except (ValueError, TypeError):
            break
        if next_ms > int(end_ms) and (page_max_ms == 0 or page_max_ms > int(end_ms)):
            break
        # Shark's nextTimestamp frequently jumps past sibling rows at the exact boundary millisecond.
        # Overlap by 1ms before page_max_ms whenever possible so same-ms fills/fees are never skipped.
        if page_max_ms > cur_start + 1:
            cur_start = page_max_ms - 1
        elif next_ms > cur_start:
            cur_start = min(next_ms, int(end_ms)) if page_max_ms <= cur_start else next_ms
        elif added > 0:
            cur_start = cur_start + 1
        else:
            break

    return last_status, combined


def _row_ts_iso(val) -> str:
    """Normalizes an ISO string or numeric epoch (ms/s) timestamp into a UTC ISO string."""
    if val is None or val == "":
        return ""
    if isinstance(val, (int, float)) or (isinstance(val, str) and val.strip().replace(".", "", 1).isdigit()):
        try:
            num = float(val)
            if num > 1e12:
                num /= 1000.0
            if num > 1e8:
                return datetime.fromtimestamp(num, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(round((num % 1) * 1000)):03d}Z"
        except Exception:
            pass
    return str(val).strip()


def _closed_raw_identity_keys(p: dict) -> list[str]:
    """Returns canonical deduplication keys (exchange ID(s) when present, else normalized signature)."""
    keys = []
    if p.get("positionId") is not None and str(p.get("positionId")).strip():
        keys.append(f"exid:{p.get('positionId')}")
    if p.get("id") is not None and str(p.get("id")).strip():
        keys.append(f"exid:{p.get('id')}")
    if keys:
        return keys
    sym = str(p.get("symbol") or p.get("contractPair") or p.get("contractName") or "").upper()
    ts = _row_ts_iso(p.get("updatedAt") or p.get("createdAt") or "")[:19]
    try:
        pnl = round(float(p.get("realizedProfitInMarginAsset") or 0.0), 2)
    except Exception:
        pnl = 0.0
    try:
        entry = round(float(p.get("entryPrice") or 0.0), 6)
    except Exception:
        entry = 0.0
    pos_t = str(p.get("positionType") or "").upper()
    return [f"sig:{sym}|{pos_t}|{ts}|{entry}|{pnl}"]


async def _fetch_closed_positions_with_pagination_async(target_acc, session) -> tuple:
    """Fetches /v1/positions/CLOSED and backfills full session history via nextTimestamp once per worker."""
    st_cl, closed_raw = await target_acc.shark_get(session, "/v1/positions/CLOSED")
    if st_cl != 200 or not isinstance(closed_raw, list):
        return st_cl, []

    combined = []
    seen_ids = set()
    for p in closed_raw:
        if not isinstance(p, dict):
            continue
        ks = _closed_raw_identity_keys(p)
        if not any(k in seen_ids for k in ks):
            seen_ids.update(ks)
            combined.append(p)

    acc_cache_k = str(getattr(target_acc, "account_id", None) or getattr(target_acc, "name", "primary"))
    if len(closed_raw) >= 95 and not _closed_pagination_cache.get(f"{acc_cache_k}:synced", False):
        nov14_ms = int(datetime(2026, 11, 14, 0, 0, tzinfo=zoneinfo.ZoneInfo("Asia/Kolkata")).timestamp() * 1000)
        now_ms = int(time.time() * 1000)
        st_hist, hist_rows = await _fetch_paginated_shark_history_async(
            target_acc, session, "/v1/positions/CLOSED", nov14_ms, now_ms, extra_params={"pageSize": "100"}, max_pages=30
        )
        if st_hist == 200 and hist_rows:
            for item in hist_rows:
                if not isinstance(item, dict):
                    continue
                ks = _closed_raw_identity_keys(item)
                if not any(k in seen_ids for k in ks):
                    seen_ids.update(ks)
                    combined.append(item)
            _closed_pagination_cache[f"{acc_cache_k}:synced"] = True
        else:
            _closed_pagination_cache[f"{acc_cache_k}:synced"] = True
    return st_cl, combined


def _format_ts_ist(ts_raw: str) -> str:
    """Formats an ISO timestamp string to compact IST display time."""
    if not ts_raw:
        return ""
    try:
        dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(zoneinfo.ZoneInfo("Asia/Kolkata")).strftime("%d %b %H:%M IST")
    except Exception:
        return str(ts_raw)[:16].replace("T", " ")


async def _fetch_wallet_and_funding_async(target_acc, session) -> dict:
    """Fetches futures & funding wallet balances from Shark Exchange with strict API-OK tracking."""
    st, wallet_resp = await target_acc.shark_get(session, "/v1/wallet/futures-wallet/details")
    w_data = wallet_resp.get("data") if isinstance(wallet_resp, dict) and isinstance(wallet_resp.get("data"), dict) else (wallet_resp if isinstance(wallet_resp, dict) else {})
    raw_total = target_acc._extract_numeric_field(w_data, ("walletBalance", "inrBalance", "totalBalance"), default=0.0)
    raw_avail = target_acc._extract_numeric_field(w_data, ("marginBalance", "withdrawableBalance", "availableBalance"), default=raw_total)
    raw_locked = target_acc._extract_numeric_field(w_data, ("lockedBalance", "lockedBalanceIsolated"), default=max(0.0, raw_total - raw_avail))
    wallet_api_ok = bool(st == 200 and isinstance(w_data, dict) and any(k in w_data for k in ("walletBalance", "inrBalance", "totalBalance")))

    st_fund, fund_resp = await target_acc.shark_get(session, "/v1/wallet/funding-wallet/details")
    f_data = fund_resp.get("data") if isinstance(fund_resp, dict) and isinstance(fund_resp.get("data"), dict) else (fund_resp if isinstance(fund_resp, dict) else {})
    val_fund = f_data.get("inrBalance") if "inrBalance" in f_data else f_data.get("walletBalance")
    funding_api_ok = bool(st_fund == 200 and val_fund is not None)
    try:
        funding_balance = float(val_fund) if val_fund is not None else 0.0
    except Exception:
        funding_balance = 0.0
        funding_api_ok = False

    return {
        "st": st,
        "raw_total": raw_total,
        "raw_avail": raw_avail,
        "raw_locked": raw_locked,
        "wallet_api_ok": wallet_api_ok,
        "funding_balance": funding_balance,
        "funding_api_ok": funding_api_ok,
    }


def _format_closed_trades_from_raw(target_acc, st_cl: int, closed_raw, usd_inr_rate: float) -> tuple:
    """Formats Shark /v1/positions/CLOSED rows into normalized closed-trade dicts and returns recent sum."""
    formatted_closed = []
    recent_wins_inr = 0.0
    recent_losses_inr = 0.0
    recent_be_inr = 0.0
    if st_cl == 200 and isinstance(closed_raw, list):
        from executor import classify_realized_pnl_outcome
        session_closed = []
        for p in closed_raw:
            if not isinstance(p, dict):
                continue
            up_norm = _row_ts_iso(p.get("updatedAt") or p.get("createdAt") or "")
            if up_norm >= "2026-11-14":
                session_closed.append((p, up_norm))
        for cp, up_at in session_closed:
            sym_c = target_acc.clean_sym(cp)
            pos_t = str(cp.get("positionType") or "SHORT").upper()
            sig_c = "BUY" if pos_t in ("LONG", "BUY") else "SELL"
            pnl_inr = float(cp.get("realizedProfitInMarginAsset") or 0.0)
            pnl_usd = float(cp.get("realizedProfit") or 0.0)
            entry_c = float(cp.get("entryPrice") or 0.0)
            qty_c = abs(float(cp.get("quantity") or cp.get("positionAmount") or 0.0))

            outcome_cls = classify_realized_pnl_outcome(pnl_inr, entry_c, qty_c, usd_inr_rate)
            if outcome_cls == "BE":
                recent_be_inr += pnl_inr
                status_c = "BREAKEVEN (CTC)"
            elif outcome_cls == "WIN":
                recent_wins_inr += pnl_inr
                status_c = "TAKE PROFIT (WIN)"
            else:
                recent_losses_inr += abs(pnl_inr)
                status_c = "STOP LOSS HIT"

            formatted_closed.append({
                "position_id": str(cp.get("positionId") or cp.get("id") or ""),
                "symbol": sym_c,
                "signal": sig_c,
                "status": status_c,
                "entry": entry_c,
                "quantity": qty_c,
                "pnl_inr": round(pnl_inr, 2),
                "pnl_usd": round(pnl_usd, 2),
                "closed_at": up_at,
                "time_ist": _format_ts_ist(up_at),
            })
    return formatted_closed, round(recent_wins_inr - recent_losses_inr + recent_be_inr, 2)

async def fetch_live_market_price(session, symbol: str) -> float:
    """Fetches real-time market price across multiple exchanges (Bybit, Binance Vision, Gate, MEXC) with 3s cache."""
    from config import to_shark_symbol, get_symbol_price_multiplier
    clean = to_shark_symbol(symbol)
    now_mono = time.monotonic()
    cached = _live_px_cache.get(clean)
    if cached and (now_mono - cached[0]) < 3.0 and cached[1] > 0:
        return cached[1]
    scale_factor = 1.0
    bybit_symbol = clean
    binance_symbol = clean
    binance_is_futures = False

    if "XAU" in clean:
        bybit_symbol = "XAUUSDT"
        binance_is_futures = (clean == "XAUUSDT")
        binance_symbol = "XAUUSDT" if binance_is_futures else "XAUTUSDT"
    elif clean in ("XAGUSDT", "CLUSDT", "NATGASUSDT", "BZUSDT"):
        bybit_symbol = clean
        binance_is_futures = True
        binance_symbol = clean
    elif clean == "RAYSOLUSDT":
        bybit_symbol = "RAYUSDT"
        binance_symbol = "RAYUSDT"
    elif clean == "MUBARAKUSDT":
        bybit_symbol = "MUBARAKUSDT"
        binance_symbol = "MUBARAKUSDT"
    elif clean == "1000SHIBUSDT":
        bybit_symbol = "SHIB1000USDT"
        binance_symbol = "SHIBUSDT"
        scale_factor = 1000.0
    elif clean == "1000PEPEUSDT":
        bybit_symbol = "1000PEPEUSDT"
        binance_symbol = "PEPEUSDT"
        scale_factor = 1000.0
    elif clean == "1000BONKUSDT":
        bybit_symbol = "1000BONKUSDT"
        binance_symbol = "BONKUSDT"
        scale_factor = 1000.0
    elif clean == "1000FLOKIUSDT":
        bybit_symbol = "1000FLOKIUSDT"
        binance_symbol = "FLOKIUSDT"
        scale_factor = 1000.0
    elif clean == "1000CATUSDT":
        bybit_symbol = "1000CATUSDT"
        binance_symbol = "CATUSDT"
        scale_factor = 1000.0
    elif clean == "1000RATSUSDT":
        bybit_symbol = "1000RATSUSDT"
        binance_symbol = "RATSUSDT"
        scale_factor = 1000.0
    elif clean == "1000SATSUSDT":
        bybit_symbol = "1000SATSUSDT"
        binance_symbol = "1000SATSUSDT"
        scale_factor = 1.0
    elif clean == "1MBABYDOGEUSDT":
        bybit_symbol = "1000000BABYDOGEUSDT"
        binance_symbol = "BABYDOGEUSDT"
        scale_factor = 1000000.0

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    timeout = aiohttp.ClientTimeout(total=2.5)

    def _cache_scaled_px(raw_px: float, force_mult: float = 1.0, allow_auto_mult: bool = True) -> float:
        auto_m = get_symbol_price_multiplier(clean, raw_px) if (allow_auto_mult and clean != "1000SATSUSDT") else 1.0
        eff = raw_px * (force_mult if force_mult > 1.0 else auto_m)
        _live_px_cache[clean] = (now_mono, eff)
        return eff

    # 1. Bybit Linear (Fastest, zero cloud datacenter IP blocks)
    if bybit_symbol != "NATGASUSDT":
        try:
            url = f"https://api.bybit.com/v5/market/tickers?category=linear&symbol={bybit_symbol}"
            async with session.get(url, headers=headers, timeout=timeout) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    items = data.get("result", {}).get("list", [])
                    if items:
                        px = float(items[0].get("lastPrice") or items[0].get("markPrice") or 0)
                        if px > 0:
                            return _cache_scaled_px(px)
        except Exception:
            pass

    # 2. Binance Futures (for XAU/XAG/CL/NATGAS/BZ USDT perps) or Binance Vision Spot
    try:
        if binance_is_futures:
            url = f"https://fapi.binance.com/fapi/v1/ticker/price?symbol={binance_symbol}"
        else:
            url = f"https://data-api.binance.vision/api/v3/ticker/price?symbol={binance_symbol}"
        async with session.get(url, headers=headers, timeout=timeout) as resp:
            if resp.status == 200:
                data = await resp.json()
                px = float(data.get("price") or 0)
                if px > 0:
                    return _cache_scaled_px(px, 1.0 if binance_is_futures else scale_factor)
    except Exception:
        pass

    # 2B. Bitget USDT-Futures API (covers ALL USDT commodities incl. NATGASUSDT)
    try:
        url = f"https://api.bitget.com/api/v2/mix/market/ticker?symbol={clean}&productType=USDT-FUTURES"
        async with session.get(url, headers=headers, timeout=timeout) as resp:
            if resp.status == 200:
                data = await resp.json()
                items = (data or {}).get("data") or []
                if isinstance(items, list) and len(items) > 0:
                    px = float(items[0].get("lastPr") or items[0].get("markPrice") or 0)
                    if px > 0:
                        return _cache_scaled_px(px)
    except Exception:
        pass

    # 3. MEXC Futures API
    try:
        base_clean = clean[:-4] + "_USDT" if clean.endswith("USDT") else clean
        url = f"https://contract.mexc.com/api/v1/contract/ticker?symbol={base_clean}"
        async with session.get(url, headers=headers, timeout=timeout) as resp:
            if resp.status == 200:
                data = await resp.json()
                px = float(data.get("data", {}).get("lastPrice") or 0)
                if px > 0:
                    return _cache_scaled_px(px)
    except Exception:
        pass

    # 4. Gate.io Futures API
    try:
        base_clean = clean[:-4] + "_USDT" if clean.endswith("USDT") else clean
        url = f"https://api.gateio.ws/api/v4/futures/usdt/tickers?contract={base_clean}"
        async with session.get(url, headers=headers, timeout=timeout) as resp:
            if resp.status == 200:
                data = await resp.json()
                if isinstance(data, list) and len(data) > 0:
                    px = float(data[0].get("last") or data[0].get("mark_price") or 0)
                    if px > 0:
                        return _cache_scaled_px(px)
    except Exception:
        pass

    return 0.0

async def get_real_live_dashboard_payload_async(
    session,
    account_identifier: str = None,
    isolated: bool = False,
    include_all_accounts: bool = False,
) -> dict:
    """Extracts 100% genuine real-time data from Shark Exchange Native API for specified account."""
    global _last_real_stats_cache
    now_t = time.time()

    from executor import executor
    if isolated:
        ident_clean = str(account_identifier or "").strip().lower()
        if not ident_clean or ident_clean in ("1", "main", "himanshu", "primary", "mine"):
            account_identifier = "2"
    target_acc = executor.get_account(account_identifier) or executor.primary
    acc_pos_idx = next((i + 1 for i, a in enumerate(executor.accounts) if a is target_acc), 1)
    mode_tag = "iso" if isolated else ("adm" if include_all_accounts else "pub")
    acc_key = f"{target_acc.name}_{mode_tag}"

    if isinstance(_last_real_stats_cache, dict) and acc_key in _last_real_stats_cache:
        cached_t, cached_payload = _last_real_stats_cache[acc_key]
        if now_t - cached_t < 1.5:
            return cached_payload

    try:
        now_utc = datetime.now(timezone.utc)
        ist_tz = zoneinfo.ZoneInfo("Asia/Kolkata")
        now_ist = now_utc.astimezone(ist_tz)
        ledger_acc_id = _resolve_ledger_account_id(target_acc, executor)

        async with _get_account_sync_lock(ledger_acc_id):
            with _ledger_file_lock:
                ledger_pre = _load_accounting_ledger()
                rec_pre = (ledger_pre.get("accounts") or {}).get(ledger_acc_id) or {}
                prior_seen = set(str(x) for x in (rec_pre.get("seen_tx_ids") or []))

            wallet_info, (st_th, trade_hist), positions, all_orders, (st_tx, tx_rows), (st_cl, closed_raw) = await asyncio.gather(
                _fetch_wallet_and_funding_async(target_acc, session),
                target_acc.shark_get(session, "/v1/user-data/trade-history"),
                target_acc.get_open_positions(session),
                target_acc.get_open_orders(session),
                _fetch_transaction_history_with_catchup_async(target_acc, session, prior_seen),
                _fetch_closed_positions_with_pagination_async(target_acc, session),
            )
            st = wallet_info["st"]
            raw_total = wallet_info["raw_total"]
            raw_avail = wallet_info["raw_avail"]
            raw_locked = wallet_info["raw_locked"]
            wallet_api_ok = wallet_info["wallet_api_ok"]
            funding_balance = wallet_info["funding_balance"]
            funding_api_ok = wallet_info["funding_api_ok"]
            total_fees_inr = round(sum(float(t.get("feeInMarginAsset") or 0.0) for t in trade_hist), 2) if (st_th == 200 and isinstance(trade_hist, list)) else 0.0
            live_txs = tx_rows if (st_tx == 200 and isinstance(tx_rows, list)) else None
            orders_by_sym = {}
            for o in all_orders:
                s_clean = target_acc.clean_sym(o)
                orders_by_sym.setdefault(s_clean, []).append(o)

            formatted_active = []
            total_live_unrealized_inr = 0.0

            for p in positions:
                sym = target_acc.clean_sym(p)
                pos_dir_raw = str(p.get("positionType") or p.get("positionSide") or p.get("side") or "").upper()
                sig = "SELL" if pos_dir_raw in ("SHORT", "SELL") else "BUY"
                # NOTE: On Shark Exchange, 'quantity' is the genuine coin/contract quantity (e.g. 0.5 TAO, 98 XRP).
                # 'positionAmount' and 'positionSize' represent the notional USDT value (~$94 USDT).
                # Always prioritize 'quantity' first to avoid multiplying price diff by notional USDT!
                qty = abs(float(p.get("quantity") or p.get("positionAmount") or p.get("size") or 0))
                pos_size = float(p.get("positionSize") or 0)

                # Determine Entry Price accurately (fallback to positionSize / qty or state)
                entry_p = float(p.get("entryPrice") or p.get("avgPrice") or 0)
                if entry_p <= 0 and pos_size > 0 and qty > 0:
                    entry_p = round(pos_size / qty, 6)

                st_sym = target_acc._load_direction_matched_state(sym, sig) if hasattr(target_acc, "_load_direction_matched_state") else None
                if not st_sym:
                    from state import get_latest_symbol_state
                    raw_st = get_latest_symbol_state(sym) or {}
                    st_sig = str(raw_st.get("direction") or raw_st.get("signal") or "").upper()
                    if (
                        str(raw_st.get("outcome") or "PENDING").upper() == "PENDING"
                        and (not st_sig or (st_sig in ("BUY", "LONG")) == (sig == "BUY"))
                    ):
                        st_sym = raw_st
                st_sym = st_sym or {}
                if entry_p <= 0 and st_sym:
                    entry_p = float(st_sym.get("entry") or 0)

                sl_p = float(st_sym.get("cur_sl") or st_sym.get("initial_sl") or 0)
                tp1_p = float(st_sym.get("tp1") or 0)
                tp2_p = float(st_sym.get("tp2") or st_sym.get("tp3") or 0)

                # Extract live SL and TPs directly from Exchange Orders
                sym_orders = orders_by_sym.get(sym, [])
                found_tps = []
                for o_ord in sym_orders:
                    typ_up = str(o_ord.get("type") or "").upper()
                    if typ_up in ("STOP_MARKET", "STOP_LIMIT", "STOP") or o_ord.get("linkType") == "ORDER_SL" or o_ord.get("subType") == "STOP_LOSS":
                        sl_ord_p = float(o_ord.get("stopLossPrice") or o_ord.get("stopPrice") or o_ord.get("price") or o_ord.get("triggerPrice") or 0)
                        if sl_ord_p > 0:
                            sl_p = sl_ord_p
                    elif typ_up == "LIMIT" and (o_ord.get("placeType") == "POSITION" or o_ord.get("linkType") == "ORDER_TP" or o_ord.get("reduceOnly")):
                        tp_px = float(o_ord.get("price") or 0)
                        if tp_px > 0:
                            found_tps.append(tp_px)

                if found_tps:
                    found_tps = sorted(found_tps)
                    if sig == "SELL":
                        # For SHORT, target price is below entry
                        tp1_p = found_tps[0] if len(found_tps) == 1 else found_tps[-1]
                        tp2_p = tp1_p if len(found_tps) == 1 else found_tps[0]
                    else:
                        # For LONG, target price is above entry
                        tp1_p = found_tps[-1] if len(found_tps) == 1 else found_tps[0]
                        tp2_p = tp1_p if len(found_tps) == 1 else found_tps[-1]

                # Sub-second Real-Time Mark Price with Multi-Exchange Fallback
                mark_p = await fetch_live_market_price(session, sym)
                if mark_p <= 0:
                    mark_p = float(p.get("markPrice") or p.get("lastPrice") or entry_p)

                # Calculate Exact Real-Time Unrealized PnL (USD & INR)
                pos_lev = float(p.get("leverage") or getattr(target_acc, "leverage", 10) or 10)
                if sig == "SELL":
                    # SHORT: Profit when price drops below entry
                    pnl_usd = (entry_p - mark_p) * qty if entry_p > 0 else 0.0
                    pnl_pct = (((entry_p - mark_p) / entry_p) * 100.0 * pos_lev) if entry_p > 0 else 0.0
                else:
                    # BUY: Profit when price rises above entry
                    pnl_usd = (mark_p - entry_p) * qty if entry_p > 0 else 0.0
                    pnl_pct = (((mark_p - entry_p) / entry_p) * 100.0 * pos_lev) if entry_p > 0 else 0.0

                upnl_inr = round(pnl_usd * executor.usd_inr_rate, 2)
                total_live_unrealized_inr += upnl_inr

                formatted_active.append({
                    "symbol": sym,
                    "signal": sig,
                    "quantity": qty,
                    "entry": entry_p,
                    "mark_price": mark_p,
                    "current_sl": sl_p,
                    "tp1": tp1_p,
                    "tp2": tp2_p,
                    "leverage": int(pos_lev) if pos_lev.is_integer() else round(pos_lev, 1),
                    "unrealized_pnl_usd": round(pnl_usd, 4),
                    "unrealized_pnl_inr": upnl_inr,
                    "pnl_pct": round(pnl_pct, 2),
                    "in_profit": upnl_inr > 0,
                    "filled_at": str(p.get("createdAt") or p.get("time") or now_utc.strftime("%H:%M:%S"))
                })

            formatted_resting = []
            for o in all_orders:
                if not o.get("reduceOnly") and o.get("placeType") != "POSITION":
                    sym = target_acc.clean_sym(o)
                    sig = str(o.get("side") or "BUY").upper()
                    px = float(o.get("price") or 0)
                    qty = float(o.get("orderAmount") or o.get("quantity") or o.get("origQty") or 0)
                    c_time = str(o.get("createdAt") or o.get("time") or "")
                    rem_m = 30
                    if c_time:
                        try:
                            c_dt = datetime.fromisoformat(c_time.replace("Z", "+00:00"))
                            if c_dt.tzinfo is None: c_dt = c_dt.replace(tzinfo=timezone.utc)
                            elapsed = int((now_utc - c_dt).total_seconds() / 60)
                            rem_m = max(0, 30 - elapsed)
                        except Exception:
                            pass
                    formatted_resting.append({
                        "symbol": sym,
                        "signal": sig,
                        "entry": px,
                        "quantity": qty,
                        "created_at": c_time,
                        "minutes_remaining": rem_m
                    })

            formatted_closed, recent_window_closed_pnl = _format_closed_trades_from_raw(
                target_acc, st_cl, closed_raw, executor.usd_inr_rate
            )
            acc_summary = _reconcile_shark_account_state(
                ledger_acc_id=ledger_acc_id,
                live_closed_trades=formatted_closed,
                futures_balance_inr=raw_total,
                funding_balance_inr=funding_balance,
                unrealized_pnl_inr=total_live_unrealized_inr,
                usd_inr_rate=executor.usd_inr_rate,
                wallet_api_ok=wallet_api_ok,
                funding_api_ok=funding_api_ok,
                fees_paid_inr=total_fees_inr,
                live_transactions=live_txs,
            )

        initial_cap = acc_summary["initial_capital_inr"]
        external_deposits = acc_summary["external_deposits_inr"]
        contributed_cap = acc_summary["contributed_capital_inr"]
        eff_futures = acc_summary["futures_balance_inr"]
        eff_funding = acc_summary["funding_balance_inr"]
        bank_withdrawn = acc_summary["bank_withdrawn_inr"]
        cap_var = acc_summary["capital_variance_inr"]
        live_equity_inr = acc_summary["equity_inr"]
        total_acc_val = acc_summary["total_account_value_inr"]
        net_trade_pnl_inr = acc_summary["net_profit_above_capital_inr"]
        net_trade_pnl_usd = acc_summary["net_profit_above_capital_usd"]
        roi_pct = acc_summary["roi_pct"]
        persisted_closed_list = acc_summary["all_trades"][:100] if acc_summary["all_trades"] else formatted_closed

        from state import is_trading_paused, get_circuit_breaker_status
        is_cb_paused, cb_rem_secs, cb_reason = is_trading_paused()
        cb_status = get_circuit_breaker_status()

        var_desc = (
            f"+₹{cap_var:,.2f} above ₹{contributed_cap:,.0f}"
            if cap_var >= 0
            else f"-₹{abs(cap_var):,.2f} below ₹{contributed_cap:,.0f}"
        )
        dep_seg = f" | Deposits: ₹{external_deposits:,.2f} (Base+Added: ₹{contributed_cap:,.0f})" if external_deposits > 0 else ""

        payload = {
            "status": "online",
            "mode": "REAL LIVE TRADING (SHARK EXCHANGE)",
            "engine": "AlphaSniper Proprietary Institutional Quantitative Engine (Shark Exchange Native)",
            "timestamp_utc": now_utc.isoformat(),
            "timestamp_ist": now_ist.strftime("%d %b %Y, %I:%M:%S %p IST"),
            "circuit_breaker": {
                "is_paused": is_cb_paused,
                "remaining_seconds": round(cb_rem_secs, 0),
                "remaining_minutes": round(cb_rem_secs / 60.0, 1),
                "reason": cb_reason,
                "consecutive_sl_count": cb_status.get("consecutive_sl_count", 0),
                "total_sl_today": cb_status.get("total_sl_today", 0),
                "total_tp_today": cb_status.get("total_tp_today", 0),
                "date": cb_status.get("date", "")
            },
            "wallet": {
                "balance_inr": eff_futures,
                "funding_balance_inr": eff_funding,
                "bank_withdrawn_inr": bank_withdrawn,
                "external_deposits_inr": external_deposits,
                "contributed_capital_inr": contributed_cap,
                "total_booked_profit_inr": acc_summary["total_booked_profit_inr"],
                "capital_variance_inr": cap_var,
                "equity_inr": live_equity_inr,
                "total_account_value_inr": total_acc_val,
                "unrealized_pnl_inr": round(total_live_unrealized_inr, 2),
                "available_margin_inr": round(raw_avail, 2),
                "locked_margin_inr": round(raw_locked, 2),
                "initial_capital_inr": initial_cap,
                "bot_start_date_ist": "2026-11-14T00:00:00+05:30" if str(ledger_acc_id) == "1" else "2026-11-24T00:00:00+05:30",
                "cashflow_coverage_verified": bool(acc_summary.get("archived_tx_count", 0) > 0),
                "total_roi_pct": roi_pct,
                "net_trade_pnl_inr": net_trade_pnl_inr,
                "net_trade_pnl_usd": net_trade_pnl_usd,
                "net_swept_to_bank_inr": bank_withdrawn,
                "total_roi_trade_pct": roi_pct,
                "fees_paid_inr": max(total_fees_inr, float(acc_summary.get("archived_fees_inr") or 0.0)),
                "archived_tx_count": acc_summary.get("archived_tx_count", 0),
                "archived_tx_summary": acc_summary.get("archived_tx_summary") or {},
                "recent_transactions": acc_summary.get("recent_transactions") or [],
                "last_snapshot_at": acc_summary.get("last_snapshot_at"),
                "withdrawal_events": acc_summary["withdrawal_events"],
                "deposit_events": acc_summary["deposit_events"],
                "withdrawal_note": (
                    f"Initial: ₹{initial_cap:,.0f}{dep_seg} | Futures: ₹{eff_futures:,.2f} ({var_desc}) | "
                    f"Funding: ₹{eff_funding:,.2f} | Bank Withdrawn: ₹{bank_withdrawn:,.2f} | "
                    f"Total Net Profit Above ₹{contributed_cap:,.0f}: {'+' if net_trade_pnl_inr >= 0 else ''}₹{net_trade_pnl_inr:,.2f}"
                ),
            },
            "scorecard": {
                "wins": acc_summary["wins"],
                "losses": acc_summary["losses"],
                "breakevens": acc_summary["breakevens"],
                "total_executed": acc_summary["total_executed"],
                "win_rate_pct": acc_summary["win_rate_pct"],
                "gross_wins_inr": acc_summary["gross_wins_inr"],
                "gross_losses_inr": acc_summary["gross_losses_inr"],
                "gross_closed_pnl_inr": acc_summary["all_time_closed_pnl_inr"],
                "recent_window_executed": len(formatted_closed),
                "recent_window_closed_pnl_inr": recent_window_closed_pnl,
                "net_trade_pnl_inr": net_trade_pnl_inr,
                "net_trade_pnl_usd": net_trade_pnl_usd,
                "funding_balance_inr": eff_funding,
                "bank_withdrawn_inr": bank_withdrawn,
                "net_swept_to_bank_inr": bank_withdrawn,
                "capital_variance_inr": cap_var,
                "total_roi_trade_pct": roi_pct,
                "profit_factor": acc_summary["profit_factor"],
                "active_unrealized_pnl_inr": round(total_live_unrealized_inr, 2),
                "pre_archive_included": acc_summary["pre_archive_included"],
                "history_complete": bool(acc_summary.get("history_complete", False)),
                "drawdown_complete": bool(acc_summary.get("drawdown_complete", False)),
                "max_drawdown_inr": acc_summary.get("max_drawdown_inr"),
                "max_drawdown_pct": acc_summary.get("max_drawdown_pct"),
                "equity_curve": acc_summary.get("equity_curve", []),
            },
            "lifecycle_funnel": {
                "active_in_trade_count": len(formatted_active),
                "resting_limits_waiting_count": len(formatted_resting),
                "cancelled_30m_unfilled_count": 0,
                "cancelled_signal_reversals_count": 0,
                "truth_audit": "100% Transparent Ledger: Futures Margin + Funding Wallet + Verified Bank Withdrawals + Floating PnL minus (Initial Capital + External Deposits), backed by persistent closed-trades archive on /data."
            },
            "active_positions": formatted_active,
            "resting_orders": formatted_resting,
            "recent_executed_trades": persisted_closed_list,
            "recent_cancelled_orders": [],
            "account": {
                "name": target_acc.name,
                "id": acc_pos_idx,
                "api_status": st,
                "api_raw_balance": raw_total,
                "all_accounts": (
                    [{"id": i + 1, "name": a.name} for i, a in enumerate(executor.accounts) if a.is_configured()]
                    if (include_all_accounts and not isolated)
                    else [{"id": acc_pos_idx, "name": target_acc.name}]
                ),
            }
        }
        if not isinstance(_last_real_stats_cache, dict):
            _last_real_stats_cache = {}
        _last_real_stats_cache[acc_key] = (now_t, payload)
        return payload
    except Exception as e:
        logger.error(f"Error building real live dashboard payload for {target_acc.name if 'target_acc' in locals() else 'primary'}: {e}")
        return get_live_performance_payload()


async def api_live_stats_handler(request: web.Request) -> web.Response:
    """Returns real-time performance JSON with CORS enabled; public Audit strictly exposes Main_Account (Acc 1)."""
    is_admin_bearer = _has_valid_admin_bearer(request)
    account_param = request.query.get("account") or request.query.get("acc")
    isolated_q = str(request.query.get("isolated") or "").lower() in ("1", "true", "yes")
    referer = str(request.headers.get("Referer") or "").lower()
    isolated = isolated_q or any(k in referer for k in ("/anuj", "/client", "/portfolio", "client_dashboard"))
    include_all = is_admin_bearer and str(request.query.get("all_accounts") or "").lower() in ("1", "true", "yes")
    if not isolated and not is_admin_bearer:
        account_param = "1"
    from config import PAPER_TRADING_ENABLED
    from executor import executor
    if not PAPER_TRADING_ENABLED and executor.is_configured():
        import aiohttp
        async with aiohttp.ClientSession() as s:
            data = await get_real_live_dashboard_payload_async(
                s,
                account_identifier=account_param,
                isolated=isolated,
                include_all_accounts=include_all,
            )
    else:
        data = get_live_performance_payload()

    headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Cache-Control": "no-cache, no-store, must-revalidate"
    }
    return web.json_response(data, headers=headers)


_NO_CACHE_HTML_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


async def index_handler(request: web.Request) -> web.Response:
    """Serves index.html directly from local directory."""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    html_path = os.path.join(base_dir, "index.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            html_content = f.read()
        return web.Response(text=html_content, content_type="text/html", headers=_NO_CACHE_HTML_HEADERS)
    return web.Response(text="<h1>AlphaSniper Live Engine Online</h1><p>index.html not found</p>", content_type="text/html")


async def client_dashboard_handler(request: web.Request) -> web.Response:
    """Serves client_dashboard.html (Standalone Personal Live Portfolio for Anuj Sharma / Client View)."""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    html_path = os.path.join(base_dir, "client_dashboard.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            html_content = f.read()
        return web.Response(text=html_content, content_type="text/html", headers=_NO_CACHE_HTML_HEADERS)
    return web.Response(text="<h1>Personal Client Dashboard</h1><p>client_dashboard.html not found</p>", content_type="text/html")


async def health_handler(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "time": datetime.now(timezone.utc).isoformat()})



async def ip_handler(request: web.Request) -> web.Response:
    """Queries public IP of the Railway container and verifies optional constant proxy exit IP."""
    try:
        import aiohttp
        new_proxy = (os.getenv("SHARK_NEW_ACCS_PROXY_URL") or "").strip()
        proxy_ip = None
        async with aiohttp.ClientSession() as s:
            async with s.get("https://api.ipify.org?format=json", timeout=aiohttp.ClientTimeout(total=5)) as resp:
                data = await resp.json()
            if new_proxy:
                try:
                    async with s.get("https://api.ipify.org?format=json", proxy=new_proxy, timeout=aiohttp.ClientTimeout(total=6)) as pr:
                        if pr.status == 200:
                            proxy_ip = (await pr.json()).get("ip")
                except Exception:
                    pass
            return web.json_response({
                "ip": data.get("ip"),
                "new_accounts_static_ip": proxy_ip or (new_proxy.split("@")[-1].split(":")[0] if new_proxy else None),
                "provider": "Railway Cloud Outbound",
                "note": "Acc 1-2 use direct Railway IP; Acc 3+ use constant static proxy when SHARK_NEW_ACCS_PROXY_URL is set."
            })
    except Exception as e:
        return web.json_response({"error": str(e)})


async def api_paper_history_handler(request: web.Request) -> web.Response:
    """Returns persistent disk paper wallet history for audit verification."""
    from paper_trader import WALLET_FILE
    if os.path.exists(WALLET_FILE):
        try:
            with open(WALLET_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return web.json_response(data)
        except Exception as e:
            return web.json_response({"error": str(e)}, status=500)
    return web.json_response({"error": "No wallet file found"}, status=404)


async def api_test_account_handler(request: web.Request) -> web.Response:
    """Tests Shark Exchange API authentication and permissions for specified account."""
    auth_err = _check_admin_bearer_secret(request)
    if auth_err is not None:
        return auth_err
    acc_id = request.query.get("account") or "2"
    from executor import executor
    acc = executor.get_account(acc_id)
    if not acc:
        return web.json_response({"error": "Account not found"}, status=404)
    import aiohttp
    async with aiohttp.ClientSession() as s:
        st_w, resp_w = await acc.shark_get(s, "/v1/wallet/futures-wallet/details")
        st_p, resp_p = await acc.shark_get(s, "/v1/positions/OPEN")
        st_f, resp_f = await acc.shark_get(s, "/v1/wallet/funding-wallet/details")
        prx = getattr(acc, "proxy_url", None)
        exit_mode = ("proxy (" + prx.split("@")[-1] + ")") if prx else "direct_railway"
        return web.json_response({
            "account_name": acc.name,
            "api_key_prefix": acc.api_key[:6] + "..." if acc.api_key else None,
            "exit_ip_mode": exit_mode,
            "futures_wallet": {"status": st_w, "response": resp_w},
            "funding_wallet": {"status": st_f, "response": resp_f},
            "open_positions": {"status": st_p, "response": resp_p}
        })


async def api_demo_order_handler(request: web.Request) -> web.Response:
    """Places a 100% safe, deep limit order on Shark Exchange to verify real order placement, then cancels it."""
    auth_err = _check_admin_bearer_secret(request)
    if auth_err is not None:
        return auth_err
    acc_id = request.query.get("account") or "2"
    from executor import executor
    acc = executor.get_account(acc_id)
    if not acc:
        return web.json_response({"error": "Account not found"}, status=404)
        
    import aiohttp
    import asyncio
    async with aiohttp.ClientSession() as s:
        # Step 1: Fetch current live price and place safe limit order 4.0% below market (safe from execution, within Shark price collar)
        curr_p = await fetch_live_market_price(s, "BTCUSDT")
        if curr_p <= 0:
            curr_p = 87000.0
        safe_entry = round(curr_p * 0.96, 1)
        safe_sl = round(safe_entry * 0.98, 1)

        payload = {
            "placeType": "ORDER_FORM",
            "symbol": "BTCUSDT",
            "side": "BUY",
            "type": "LIMIT",
            "price": safe_entry,
            "quantity": 0.002,
            "reduceOnly": False,
            "stopLossPrice": safe_sl
        }
        st_place, res_place = await acc.shark_post(s, "/v1/order/place-order", payload)
        
        # Step 2: Check open orders to verify presence on orderbook
        await asyncio.sleep(1.0)
        st_orders, res_orders = await acc.shark_get(s, "/v1/order/open-orders")
        
        # Step 3: Cancel the test order immediately so no resting order remains
        cancel_res = None
        st_del = None
        cid = res_place.get("clientOrderId") if isinstance(res_place, dict) else None
        oid = res_place.get("orderId") or res_place.get("id") if isinstance(res_place, dict) else None
        
        if cid:
            st_del, cancel_res = await acc.shark_delete(s, "/v1/order/delete-order", {"clientOrderId": str(cid)})
        elif oid:
            st_del, cancel_res = await acc.shark_delete(s, "/v1/order/delete-order", {"orderId": str(oid)})
        elif isinstance(res_orders, list) and len(res_orders) > 0:
            for o in res_orders:
                c_id = o.get("clientOrderId")
                if c_id:
                    st_del, cancel_res = await acc.shark_delete(s, "/v1/order/delete-order", {"clientOrderId": str(c_id)})
                    break
                    
        # Step 4: Verify book is 100% clean
        await asyncio.sleep(1.0)
        st_clean, res_clean = await acc.shark_get(s, "/v1/order/open-orders")
        
        return web.json_response({
            "account": acc.name,
            "step_1_placement": {
                "status": st_place,
                "order_details": res_place,
                "verified": st_place in (200, 201)
            },
            "step_2_orderbook_check": {
                "status": st_orders,
                "resting_on_exchange": len(res_orders) if isinstance(res_orders, list) else 0
            },
            "step_3_cancellation": {
                "status": st_del,
                "cancel_response": cancel_res
            },
            "step_4_final_cleanup": {
                "orderbook_clean": len(res_clean) == 0 if isinstance(res_clean, list) else True
            }
        })


async def api_sync_positions_handler(request: web.Request) -> web.Response:
    """Synchronizes missing active trades from Primary (Himanshu) to Target Account (e.g. Anuj)."""
    auth_err = _check_admin_bearer_secret(request)
    if auth_err is not None:
        return auth_err
    import traceback
    try:
        from executor import executor
        target_id = request.query.get("account", "2")
        target_acc = executor.get_account(target_id)
        if not target_acc or not target_acc.is_configured():
            return web.json_response({"status": "error", "reason": f"Account {target_id} not configured"}, status=400)
        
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
            skipped = []
            sync_submitted_by_dir = {"BUY": [], "SELL": []}
            from indicators import clamp_sl_to_asset_bounds, get_min_sl_percent, get_sl_cap_percent
            for p in primary_pos:
                sym = executor.primary.clean_sym(p)
                if sym in target_syms:
                    skipped.append({"symbol": sym, "reason": "Already active or resting on target account"})
                    continue
                    
                qty = abs(float(p.get("quantity") or p.get("holdQty") or p.get("positionAmount") or p.get("amount") or p.get("size") or 0))
                if qty <= 0:
                    continue
                    
                pos_dir_raw = str(p.get("positionType") or p.get("positionSide") or p.get("side") or "").upper()
                sig = "SELL" if pos_dir_raw in ("SHORT", "SELL") else "BUY"
                slot_chk = await target_acc.get_directional_risk_slots(
                    s, signal=sig, max_at_risk=5, batch_submitted_syms=sync_submitted_by_dir[sig], symbol=sym
                )
                if not slot_chk.get("allowed", True):
                    skipped.append({"symbol": sym, "reason": slot_chk.get("reason", "Directional 5-slot cap reached")})
                    continue
                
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
                min_sl_p = get_min_sl_percent(sym)
                max_sl_p = get_sl_cap_percent(sym)
                fb_sl_p = min(max(0.015, min_sl_p), max_sl_p)
                if sl == 0 or (sig == "BUY" and sl >= use_entry) or (sig == "SELL" and sl <= use_entry):
                    sl = use_entry * (1.0 + fb_sl_p if sig == "SELL" else 1.0 - fb_sl_p)
                else:
                    sl = clamp_sl_to_asset_bounds(sym, use_entry, sl, sig)
                if tp1 == 0 or (sig == "BUY" and tp1 <= use_entry) or (sig == "SELL" and tp1 >= use_entry):
                    risk_u = abs(use_entry - sl) or (use_entry * fb_sl_p)
                    tp1 = use_entry - 1.5 * risk_u if sig == "SELL" else use_entry + 1.5 * risk_u
                if tp2 == 0:
                    tp2 = tp1
                    
                logger.info(f"🔄 SYNC POSITIONS: Executing {sym} [{sig}] on {target_acc.name} at entry {use_entry}")
                res = await target_acc.execute_signal_trade(
                    s, sym, sig, use_entry, sl, tp1, tp2, aligned_count=4, allow_during_maintenance=True
                )
                if isinstance(res, dict) and res.get("status") in ("success", "trailed"):
                    sync_submitted_by_dir[sig].append(sym)
                synced.append({
                    "symbol": sym,
                    "signal": sig,
                    "entry": use_entry,
                    "sl": sl,
                    "tp1": tp1,
                    "tp2": tp2,
                    "result": str(res)
                })
                
            return web.json_response({
                "status": "success",
                "target_account": target_acc.name,
                "synced_trades": synced,
                "skipped_trades": skipped
            })
    except Exception as e:
        logger.error(f"Error in api_sync_positions_handler: {e}\n{traceback.format_exc()}")
        return web.json_response({
            "status": "error",
            "error": str(e),
            "traceback": traceback.format_exc()
        }, status=500)


def _has_valid_admin_bearer(request: web.Request) -> bool:
    """Returns True when request carries a valid Bearer ADMIN_API_SECRET header."""
    admin_secret = (os.getenv("ADMIN_API_SECRET") or "").strip()
    if not admin_secret:
        return False
    auth_hdr = (request.headers.get("Authorization") or "").strip()
    return bool(auth_hdr.startswith("Bearer ") and hmac.compare_digest(auth_hdr[7:].strip(), admin_secret))


def _check_admin_bearer_secret(request: web.Request) -> web.Response:
    """Validates strict Bearer ADMIN_API_SECRET on internal admin endpoints."""
    admin_secret = (os.getenv("ADMIN_API_SECRET") or "").strip()
    if not admin_secret:
        return web.json_response({"error": "ADMIN_API_SECRET not configured"}, status=503)
    if not _has_valid_admin_bearer(request):
        return web.json_response({"error": "Unauthorized"}, status=401)
    return None


async def api_admin_ledger_handler(request: web.Request) -> web.Response:
    """Updates an account's base capital or bank withdrawal ledger (strictly ADMIN_API_SECRET Bearer auth)."""
    err_resp = _check_admin_bearer_secret(request)
    if err_resp is not None:
        return err_resp
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    acc_id = str(body.get("ledger_acc_id") or body.get("account_id") or "").strip()
    if not acc_id:
        return web.json_response({"error": "ledger_acc_id is required"}, status=400)
    try:
        summary = calibrate_account_ledger(
            ledger_acc_id=acc_id,
            initial_capital_inr=body.get("initial_capital_inr"),
            bank_withdrawn_inr=body.get("bank_withdrawn_inr"),
            add_withdrawal_inr=body.get("add_withdrawal_inr"),
            withdrawal_note=str(body.get("note") or ""),
            withdrawal_date=str(body.get("date") or ""),
            external_deposits_inr=body.get("external_deposits_inr"),
            add_deposit_inr=body.get("add_deposit_inr"),
            event_kind=str(body.get("event_kind") or ""),
            replace_withdrawal_events=body.get("replace_withdrawal_events"),
            replace_deposit_events=body.get("replace_deposit_events"),
        )
    except (ValueError, TypeError) as e:
        return web.json_response({"error": str(e)}, status=400)
    return web.json_response({"ok": True, "ledger": summary})


async def api_admin_shark_transactions_handler(request: web.Request) -> web.Response:
    """Queries official Shark wallet & /v1/user-data/transaction-history for an account (ADMIN_API_SECRET auth)."""
    err_resp = _check_admin_bearer_secret(request)
    if err_resp is not None:
        return err_resp
    from executor import executor
    acc_param = request.query.get("account") or request.query.get("acc") or "2"
    target_acc = executor.get_account(acc_param) or executor.primary
    if not target_acc or not target_acc.is_configured():
        return web.json_response({"error": "Target account not configured"}, status=404)

    probe_mode = str(request.query.get("probe") or "").lower() in ("1", "true", "yes")
    full_audit_mode = str(request.query.get("full_audit") or "").lower() in ("1", "true", "yes")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as s:
        st_f, r_fut = await target_acc.shark_get(s, "/v1/wallet/futures-wallet/details")
        st_fn, r_fund = await target_acc.shark_get(s, "/v1/wallet/funding-wallet/details")
        st_tx, r_tx = await target_acc.shark_get(s, "/v1/user-data/transaction-history")
        st_tx_inr, r_tx_inr = await target_acc.shark_get(s, "/v1/user-data/transaction-history", {"marginAsset": "INR"})
        st_th, r_th = await target_acc.shark_get(s, "/v1/user-data/trade-history")

        full_audit = None
        if full_audit_mode:
            nov14_ist_ms = int(datetime(2026, 11, 14, 0, 0, tzinfo=zoneinfo.ZoneInfo("Asia/Kolkata")).timestamp() * 1000)
            now_ms = int(time.time() * 1000)
            st_all_tx, all_txs = await _fetch_paginated_shark_history_async(
                target_acc, s, "/v1/user-data/transaction-history", nov14_ist_ms, now_ms, extra_params={"pageSize": "100"}, max_pages=80
            )
            st_pre_tx, pre_txs = await _fetch_paginated_shark_history_async(
                target_acc, s, "/v1/user-data/transaction-history", 0, nov14_ist_ms - 1, extra_params={"pageSize": "100"}, max_pages=40
            )
            # Also verify backward endTimestamp pagination for post-Nov-14 to detect any forward cursor skips
            bwd_txs = []
            bwd_seen = set()
            cur_end = now_ms
            for _ in range(80):
                st_b, resp_b = await target_acc.shark_get(
                    s, "/v1/user-data/transaction-history", {"endTimestamp": str(cur_end), "pageSize": "100"}
                )
                if st_b != 200:
                    break
                rows_b = resp_b.get("data") if isinstance(resp_b, dict) else (resp_b if isinstance(resp_b, list) else [])
                if not isinstance(rows_b, list) or not rows_b:
                    break
                added_b = 0
                min_ms = cur_end
                for rb in rows_b:
                    if not isinstance(rb, dict):
                        continue
                    t_ms = _extract_tx_time_ms(rb)
                    if 0 < t_ms < min_ms:
                        min_ms = t_ms
                    if t_ms < nov14_ist_ms:
                        continue
                    rk = str(rb.get("id") or f"{rb.get('time')}|{rb.get('amount')}|{rb.get('type')}")
                    if rk not in bwd_seen:
                        bwd_seen.add(rk)
                        bwd_txs.append(rb)
                        added_b += 1
                if min_ms < nov14_ist_ms or len(rows_b) < 20 or (min_ms >= cur_end and added_b == 0):
                    break
                cur_end = (min_ms + 1) if (0 < min_ms < cur_end - 1) else (cur_end - 1)
                if cur_end < nov14_ist_ms:
                    break

            # Compare unpaginated raw transaction-history response keys & totalCount
            st_probe_tx, resp_probe_tx = await target_acc.shark_get(
                s, "/v1/user-data/transaction-history", {"startTimestamp": str(nov14_ist_ms), "endTimestamp": str(now_ms), "sortOrder": "asc", "pageSize": "100"}
            )
            st_all_cl, all_cl = await _fetch_paginated_shark_history_async(
                target_acc, s, "/v1/positions/CLOSED", nov14_ist_ms, now_ms, extra_params={"pageSize": "100"}, max_pages=30
            )
            st_pre_cl, pre_cl = await _fetch_paginated_shark_history_async(
                target_acc, s, "/v1/positions/CLOSED", 0, nov14_ist_ms - 1, extra_params={"pageSize": "100"}, max_pages=30
            )
            st_all_th, all_th = await _fetch_paginated_shark_history_async(
                target_acc, s, "/v1/user-data/trade-history", nov14_ist_ms, now_ms, extra_params={"pageSize": "100"}, max_pages=60
            )
            st_mh, r_mh = await target_acc.shark_get(s, "/v1/order/fetch-margin-history")
            st_op, r_op = await target_acc.shark_get(s, "/v1/positions/OPEN")
            st_recent_cl, recent_cl = await target_acc.shark_get(s, "/v1/positions/CLOSED")
            bwd_ids = {str(rb.get("id")) for rb in bwd_txs if rb.get("id") is not None}
            fwd_ids = {str(rf.get("id")) for rf in all_txs if rf.get("id") is not None}
            only_in_bwd = [rb for rb in bwd_txs if str(rb.get("id")) not in fwd_ids]
            pre_tx_by_type_cnt = {}
            pre_tx_by_type_sum = {}
            for ptx in pre_txs:
                tu = str(ptx.get("type") or ptx.get("transactionType") or "OTHER").strip().upper()
                amt = float(ptx.get("amount") or 0.0)
                pre_tx_by_type_cnt[tu] = pre_tx_by_type_cnt.get(tu, 0) + 1
                pre_tx_by_type_sum[tu] = round(pre_tx_by_type_sum.get(tu, 0.0) + amt, 2)
            tx_by_type_cnt = {}
            tx_by_type_sum = {}
            tx_by_day_sum = {}
            exact_trading_delta = 0.0
            for tx in all_txs:
                t_u = str(tx.get("type") or tx.get("transactionType") or "OTHER").strip().upper()
                amt = float(tx.get("amount") or 0.0)
                tx_by_type_cnt[t_u] = tx_by_type_cnt.get(t_u, 0) + 1
                tx_by_type_sum[t_u] = round(tx_by_type_sum.get(t_u, 0.0) + amt, 2)
                exact_trading_delta += amt
                day_k = str(tx.get("time") or "")[:10]
                if day_k:
                    tx_by_day_sum[day_k] = round(tx_by_day_sum.get(day_k, 0.0) + amt, 2)
            cl_sum = round(sum(float(p.get("realizedProfitInMarginAsset") or 0.0) for p in all_cl), 2)
            fut_d = r_fut.get("data") if isinstance(r_fut, dict) and isinstance(r_fut.get("data"), dict) else (r_fut if isinstance(r_fut, dict) else {})
            fund_d = r_fund.get("data") if isinstance(r_fund, dict) and isinstance(r_fund.get("data"), dict) else (r_fund if isinstance(r_fund, dict) else {})
            fut_bal = target_acc._extract_numeric_field(fut_d, ("walletBalance", "inrBalance", "totalBalance"), default=0.0)
            fund_bal = target_acc._extract_numeric_field(fund_d, ("inrBalance", "walletBalance"), default=0.0)
            exact_trading_delta = round(exact_trading_delta, 2)
            implied_net_cash_in = round((fut_bal + fund_bal) - exact_trading_delta, 2)
            full_audit = {
                "since_ist": "2026-11-14T00:00:00+05:30",
                "tx_status": st_all_tx,
                "tx_total_fetched": len(all_txs),
                "tx_probe_raw_total_count": resp_probe_tx.get("totalCount") if isinstance(resp_probe_tx, dict) else len(resp_probe_tx) if isinstance(resp_probe_tx, list) else st_probe_tx,
                "tx_bwd_fetched": len(bwd_txs),
                "tx_bwd_sum_inr": round(sum(float(x.get("amount") or 0.0) for x in bwd_txs), 2),
                "tx_only_in_bwd_count": len(only_in_bwd),
                "tx_only_in_bwd_sample": only_in_bwd[:5],
                "pre_nov14_tx_count": len(pre_txs),
                "pre_nov14_tx_by_type_count": pre_tx_by_type_cnt,
                "pre_nov14_tx_by_type_sum_inr": pre_tx_by_type_sum,
                "pre_nov14_closed_count": len(pre_cl),
                "pre_nov14_closed_pnl_sum_inr": round(sum(float(p.get("realizedProfitInMarginAsset") or 0.0) for p in pre_cl), 2),
                "tx_earliest": all_txs[0].get("time") if all_txs else None,
                "tx_latest": all_txs[-1].get("time") if all_txs else None,
                "tx_by_type_count": tx_by_type_cnt,
                "tx_by_type_sum_inr": tx_by_type_sum,
                "exact_trading_delta_inr": exact_trading_delta,
                "closed_positions_status": st_all_cl,
                "closed_positions_fetched": len(all_cl),
                "closed_positions_pnl_sum_inr": cl_sum,
                "closed_earliest": _row_ts_iso(all_cl[0].get("updatedAt") or all_cl[0].get("createdAt")) if all_cl else None,
                "closed_latest": _row_ts_iso(all_cl[-1].get("updatedAt") or all_cl[-1].get("createdAt")) if all_cl else None,
                "trade_history_fetched": len(all_th),
                "trade_history_fee_sum_inr": round(sum(float(t.get("feeInMarginAsset") or 0.0) for t in all_th), 2),
                "trade_history_pnl_sum_inr": round(sum(float(t.get("realizedProfitInMarginAsset") or 0.0) for t in all_th), 2),
                "open_positions_count": len(r_op) if isinstance(r_op, list) else r_op,
                "margin_history_count": len(r_mh) if isinstance(r_mh, list) else r_mh,
                "closed_paginated_sample": all_cl[:2],
                "closed_recent_sample": recent_cl[:2] if isinstance(recent_cl, list) else recent_cl,
                "live_futures_inr": round(fut_bal, 2),
                "live_funding_inr": round(fund_bal, 2),
                "implied_net_cash_in_inr": implied_net_cash_in,
                "tx_daily_net_inr": tx_by_day_sum,
            }

        probe_results = None
        if probe_mode:
            nov14_ms = str(int(datetime(2026, 11, 14, 0, 0, tzinfo=timezone.utc).timestamp() * 1000))
            now_ms = str(int(time.time() * 1000))
            oldest_tx_ms = min((_extract_tx_time_ms(x) for x in (r_tx or []) if isinstance(x, dict)), default=0) if isinstance(r_tx, list) else 0
            probe_calls = [
                ("tx_start_asc", "/v1/user-data/transaction-history", {"startTimestamp": nov14_ms, "endTimestamp": now_ms, "sortOrder": "asc"}),
                ("tx_end_oldest", "/v1/user-data/transaction-history", {"endTimestamp": str(max(1, oldest_tx_ms - 1))} if oldest_tx_ms else None),
                ("tx_pagesize_sort", "/v1/user-data/transaction-history", {"pageSize": "100", "sortOrder": "asc"}),
                ("tx_page2", "/v1/user-data/transaction-history", {"page": "2", "limit": "100"}),
                ("closed_start_asc", "/v1/positions/CLOSED", {"startTimestamp": nov14_ms, "endTimestamp": now_ms, "sortOrder": "asc", "pageSize": "100"}),
                ("closed_page2", "/v1/positions/CLOSED", {"page": "2", "limit": "100"}),
                ("trade_start_asc", "/v1/user-data/trade-history", {"startTimestamp": nov14_ms, "endTimestamp": now_ms, "sortOrder": "asc"}),
                ("margin_hist", "/v1/order/fetch-margin-history", None),
                ("dep_wd_hist", "/v1/integration/deposit-withdraw-history", None),
                ("fiat_order", "/v1/integration/fiat-order-details", None),
                ("wallet_fiat", "/v1/wallet/fiat/history", None),
                ("fiat_tx", "/v1/fiat/transactions", None),
                ("fiat_dw", "/v1/fiat/deposit-withdraw-history", None),
                ("ud_fiat", "/v1/user-data/fiat-history", None),
                ("ud_dep", "/v1/user-data/deposit-history", None),
                ("ud_wd", "/v1/user-data/withdraw-history", None),
                ("wallet_inr_tx", "/v1/wallet/inr/transactions", None),
                ("referral_hist", "/v1/user-data/referral-history", None),
            ]
            probe_results = {}
            for label, ep, params in probe_calls:
                if params is None and label == "tx_end_oldest":
                    continue
                st_p, r_p = await target_acc.shark_get(s, ep, params)
                if isinstance(r_p, list):
                    first_t = r_p[0].get("time") or r_p[0].get("updatedAt") or r_p[0].get("createdAt") if r_p and isinstance(r_p[0], dict) else None
                    last_t = r_p[-1].get("time") or r_p[-1].get("updatedAt") or r_p[-1].get("createdAt") if r_p and isinstance(r_p[-1], dict) else None
                    types_p = {}
                    for row in r_p:
                        if isinstance(row, dict):
                            tk = str(row.get("type") or row.get("transactionType") or "ROW")
                            types_p[tk] = types_p.get(tk, 0) + 1
                    probe_results[label] = {"status": st_p, "count": len(r_p), "range": [first_t, last_t], "types": types_p}
                else:
                    probe_results[label] = {"status": st_p, "body": str(r_p)[:300]}
            with _ledger_file_lock:
                _l_raw = _load_accounting_ledger()
                _rec_raw = (_l_raw.get("accounts") or {}).get(_resolve_ledger_account_id(target_acc, executor)) or {}
                _st_trades = list((_rec_raw.get("closed_trades") or {}).values())
                probe_results["local_ledger_breakdown"] = {
                    "stored_closed_trades_count": len(_st_trades),
                    "stored_closed_trades_pnl_sum": round(sum(float(x.get("pnl_inr") or 0.0) for x in _st_trades), 2),
                    "earliest_closed_at": min((str(x.get("closed_at") or "") for x in _st_trades), default=""),
                    "latest_closed_at": max((str(x.get("closed_at") or "") for x in _st_trades), default=""),
                    "withdrawal_events_all": list(_rec_raw.get("withdrawal_events") or []),
                    "deposit_events_all": list(_rec_raw.get("deposit_events") or []),
                    "external_deposits_inr": _rec_raw.get("external_deposits_inr"),
                    "bank_withdrawn_inr": _rec_raw.get("bank_withdrawn_inr"),
                    "initial_capital_inr": _rec_raw.get("initial_capital_inr"),
                }

    return web.json_response({
        "account": target_acc.name,
        "ledger_acc_id": _resolve_ledger_account_id(target_acc, executor),
        "futures_wallet": {"status": st_f, "data": r_fut},
        "funding_wallet": {"status": st_fn, "data": r_fund},
        "transaction_history": {"status": st_tx, "count": len(r_tx) if isinstance(r_tx, list) else None, "data": r_tx},
        "transaction_history_inr": {"status": st_tx_inr, "count": len(r_tx_inr) if isinstance(r_tx_inr, list) else None, "data": r_tx_inr},
        "trade_history_count": len(r_th) if isinstance(r_th, list) else None,
        "trade_history_sample": r_th[:5] if isinstance(r_th, list) else r_th,
        "ledger_summary": get_all_ledger_summaries().get(_resolve_ledger_account_id(target_acc, executor)),
        "probe_results": probe_results,
        "full_audit": full_audit,
    })


def setup_web_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", index_handler)
    app.router.add_get("/audit", index_handler)
    app.router.add_get("/algo-vs-manual", index_handler)
    app.router.add_get("/backtest", index_handler)
    app.router.add_get("/presentation", index_handler)
    app.router.add_get("/index.html", index_handler)
    app.router.add_get("/client", client_dashboard_handler)
    app.router.add_get("/anuj", client_dashboard_handler)
    app.router.add_get("/portfolio", client_dashboard_handler)
    app.router.add_get("/client_dashboard.html", client_dashboard_handler)
    app.router.add_get("/client_presentation_dashboard.html", index_handler)
    app.router.add_get("/api/live-stats", api_live_stats_handler)
    app.router.add_get("/api/test-account", api_test_account_handler)
    app.router.add_get("/api/demo-order", api_demo_order_handler)
    app.router.add_get("/api/sync-positions", api_sync_positions_handler)
    app.router.add_get("/api/paper-history", api_paper_history_handler)
    app.router.add_post("/api/admin/ledger", api_admin_ledger_handler)
    app.router.add_get("/api/admin/shark-transactions", api_admin_shark_transactions_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_get("/ip", ip_handler)
    app.router.add_get("/api/ip", ip_handler)
    return app
