# -*- coding: utf-8 -*-
"""
web_dashboard.py — Real-time HTTP dashboard & live performance API for AlphaSniper.
Serves index.html on GET / and live performance JSON on GET /api/live-stats.
Includes CORS headers so both Railway domain and GitHub Pages can query live data.
"""

import asyncio
import csv
import hashlib
import hmac
import os
import json
import logging
import threading
import time
from datetime import datetime, timezone
import zoneinfo
import aiohttp
from aiohttp import web

logger = logging.getLogger("web_dashboard")

_worker_proxy_cache = {}
_last_real_stats_cache = {}
_closed_history_coverage = {}
_tx_pagination_cache = {}
_tx_full_backfill_cache = {}
_live_px_cache = {}
_live_px_inflight = {}
_ledger_file_lock = threading.RLock()
_account_sync_locks = {}
_EXPLICIT_CASHFLOW_TX_TYPES = ("DEPOSIT", "WITHDRAW", "WITHDRAWAL", "BANK_DEPOSIT", "BANK_WITHDRAWAL")
_MAX_SEEN_TX_IDS = 25000
_MAX_RECENT_TX_ROWS = 100


def _get_account_sync_lock(ledger_acc_id: str) -> asyncio.Lock:
    lock = _account_sync_locks.get(str(ledger_acc_id))
    if lock is None:
        lock = asyncio.Lock()
        _account_sync_locks[str(ledger_acc_id)] = lock
    return lock

# User-confirmed accounting baseline: include the full live-start calendar date.
BOT_LIVE_START_IST = datetime.fromisoformat("2026-11-14T00:00:00+05:30")
BOT_LIVE_START_UTC = BOT_LIVE_START_IST.astimezone(timezone.utc)
BOT_LIVE_START_MS = str(int(BOT_LIVE_START_UTC.timestamp() * 1000))


def _bot_live_start_for_account(target_acc):
    """Use the user-confirmed launch baseline only for the environment-owned main account."""
    if getattr(target_acc, "user_id", None) is None and getattr(target_acc, "account_id", None) is None:
        return BOT_LIVE_START_UTC
    return None

def get_live_performance_payload() -> dict:
    """Fail closed: paper-trader wallet values must never be served as live data."""
    now_utc = datetime.now(timezone.utc)
    return {
        "status": "unavailable",
        "mode": "NO VERIFIED LIVE EXCHANGE DATA",
        "timestamp_utc": now_utc.isoformat(),
        "error": "Live exchange data is unavailable; no paper or simulated values are shown.",
        "wallet": {
            "balance_inr": None, "funding_balance_inr": None, "equity_inr": None,
            "initial_capital_inr": None, "bank_withdrawn_inr": None,
            "external_deposits_inr": None, "total_roi_pct": None,
            "net_trade_pnl_inr": None, "cashflow_coverage_verified": False,
            "withdrawal_events": [],
        },
        "scorecard": {
            "wins": None, "losses": None, "breakevens": None,
            "total_executed": None, "win_rate_pct": None,
            "profit_factor": None, "history_complete": False,
            "history_status": "Live exchange data unavailable",
            "max_drawdown_inr": None, "max_drawdown_pct": None, "equity_curve": [],
        },
        "active_positions": [], "resting_orders": [],
        "recent_executed_trades": [], "recent_cancelled_orders": [],
    }

async def _fetch_worker_live_stats_async(
    account_param: str = None,
    isolated: bool = False,
    admin_mode: bool = False,
    include_all_accounts: bool = False,
) -> tuple:
    """Fetches live Shark Exchange dashboard payload from LIVE_WORKER_URL with 25s cache and stale fallback."""
    worker_base = (
        os.getenv("LIVE_WORKER_URL")
        or "https://worker-production-e82be7c6.up.railway.app"
    ).strip().rstrip("/")
    if not worker_base:
        return None, 503

    acc_str = str(account_param or "").strip()
    scope_tag = "all" if include_all_accounts else ("adm" if admin_mode else ("iso" if isolated else "pub"))
    cache_key = f"{acc_str or '1'}:{scope_tag}"
    now_t = time.time()
    cached_entry = _worker_proxy_cache.get(cache_key)
    if cached_entry and (now_t - cached_entry[0]) < 2.0:
        return cached_entry[1], 200

    params = {}
    if acc_str:
        params["account"] = acc_str
    if isolated:
        params["isolated"] = "1"
    if include_all_accounts:
        params["all_accounts"] = "1"

    req_headers = {"User-Agent": "AlphaSniper-Web-Audit-Proxy/1.0"}
    if admin_mode or include_all_accounts:
        admin_secret = (os.getenv("ADMIN_API_SECRET") or "").strip()
        if admin_secret:
            req_headers["Authorization"] = f"Bearer {admin_secret}"

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as s:
            async with s.get(
                f"{worker_base}/api/live-stats",
                params=params or None,
                headers=req_headers,
            ) as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    if isinstance(payload, dict) and payload.get("wallet") is not None:
                        if not include_all_accounts and isinstance(payload.get("account"), dict):
                            acc_d = dict(payload["account"])
                            acc_d["all_accounts"] = [{
                                "id": acc_d.get("id", 1),
                                "name": acc_d.get("name", "Main_Account"),
                            }]
                            payload = dict(payload, account=acc_d)
                        _worker_proxy_cache[cache_key] = (time.time(), payload)
                        return payload, 200
                logger.warning(f"Worker /api/live-stats returned status={resp.status}")
    except Exception as e:
        logger.warning(f"Worker /api/live-stats proxy error: {e}")

    if cached_entry and (now_t - cached_entry[0]) < 600.0:
        stale_payload = dict(cached_entry[1])
        stale_payload["stale_cache"] = True
        return stale_payload, 200

    return None, 502

LEDGER_FILE = (
    "/data/shark_accounting_ledger.json"
    if os.path.isdir("/data")
    else os.path.join(os.path.dirname(os.path.abspath(__file__)), "shark_accounting_ledger.json")
)
SUPPORTING_DOCS_DIR = (
    "/data/supporting_documents"
    if os.path.isdir("/data")
    else os.path.join(os.path.dirname(os.path.abspath(__file__)), "supporting_documents")
)
_evidence_register_lock = threading.Lock()


def _archive_dashboard_snapshot(payload: dict) -> dict:
    """Persist each dated dashboard response privately and register its hash."""
    from pathlib import Path
    captured = datetime.now(timezone.utc)
    acct = str(((payload.get("account") or {}).get("id")) or "unknown")
    acct_tag = hashlib.sha256(acct.encode("utf-8")).hexdigest()[:12]
    source_folder = "exchange" if "LIVE" in str(payload.get("mode") or "").upper() and "SHARK" in str(payload.get("mode") or "").upper() else "simulated"
    rel = Path(source_folder) / f"dashboard_{captured:%Y%m%d}_{acct_tag}.jsonl"
    root = Path(SUPPORTING_DOCS_DIR).resolve()
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    response_blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    response_digest = hashlib.sha256(response_blob.encode("utf-8")).hexdigest()
    snapshot = {
        "captured_at_utc": captured.isoformat(),
        "mode": payload.get("mode"),
        "account_id_sha256_prefix": acct_tag,
        "source": f"dashboard API response ({payload.get('mode') or 'mode unlabelled'})",
        "response_sha256": response_digest,
        "data": payload,
    }
    register = root / "evidence_register.csv"
    with _evidence_register_lock:
        with target.open("a", encoding="utf-8") as f:
            f.write(json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        rows = []
        if register.exists():
            with register.open("r", newline="", encoding="utf-8-sig") as f:
                rows = list(csv.reader(f))
        header = ["evidence_id", "type", "captured_or_reviewed_utc", "relative_path_or_source", "sha256", "supports", "limitations"]
        if not rows:
            rows = [header]
        else:
            header = rows[0]
        entry = [f"API-{captured:%Y%m%d}-{acct_tag}", "dated dashboard API response archive", captured.isoformat(), rel.as_posix(), digest, "Every response line in this account's daily dashboard log", "API response only; paper mode is simulated; bank receipt and full-history completeness require separate evidence"]
        rows = [rows[0]] + [r for r in rows[1:] if len(r) < 4 or r[3] != rel.as_posix()] + [entry]
        temp = register.with_suffix(".csv.tmp")
        with temp.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(rows)
        os.replace(temp, register)
    payload["evidence"] = {"status": "archived", "captured_at_utc": captured.isoformat(), "reference": rel.as_posix(), "response_sha256": response_digest, "file_sha256": digest}
    return payload

# Historical summary constants have been intentionally removed. Past balances,
# withdrawals, and trade outcomes must come from a dated evidence file or the
# authenticated exchange API before they can be included in user-facing totals.
_ACCOUNT_LEDGER_SEEDS = {}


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


def _save_accounting_ledger(ledger: dict) -> bool:
    try:
        parent = os.path.dirname(os.path.abspath(LEDGER_FILE))
        if parent and not os.path.exists(parent):
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{LEDGER_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(ledger, f, indent=2)
        os.replace(tmp_path, LEDGER_FILE)
        return True
    except Exception as e:
        logger.warning(f"Error saving ledger {LEDGER_FILE}: {e}")
        return False


def _closed_trade_dedup_key(t: dict) -> str:
    if t.get("position_id"):
        return f"position:{t['position_id']}"
    sym = str(t.get("symbol") or "").upper()
    sig = str(t.get("signal") or "").upper()
    ts = str(t.get("closed_at") or "")[:19]
    pnl = round(float(t.get("pnl_inr") or 0.0), 2)
    entry = round(float(t.get("entry") or 0.0), 6)
    return f"{sym}|{sig}|{ts}|{entry}|{pnl}"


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


def _validated_evidence_reference(evidence_ref: str) -> tuple:
    """Resolve a private supporting document without allowing paths outside its folder."""
    from pathlib import Path
    root = Path(SUPPORTING_DOCS_DIR).resolve()
    raw = str(evidence_ref or "").strip()
    if not raw:
        raise ValueError("A supporting document is required for dated cash or capital figures.")
    path = (root / raw).resolve()
    if root not in path.parents or not path.is_file():
        raise ValueError("The evidence reference must point to an existing file inside supporting_documents/.")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return path.relative_to(root).as_posix(), digest


def _evidence_still_matches(rec: dict, ref_key: str, hash_key: str) -> bool:
    """Require persisted private evidence to exist and retain its recorded hash."""
    try:
        ref, digest = _validated_evidence_reference(rec.get(ref_key) or "")
        return digest == str(rec.get(hash_key) or "")
    except (OSError, ValueError):
        return False


def _register_private_evidence(ref: str, digest: str, evidence_type: str, supports: str) -> None:
    """Add a private support file to the shared register after validating its hash."""
    captured = datetime.now(timezone.utc)
    register = os.path.join(SUPPORTING_DOCS_DIR, "evidence_register.csv")
    entry = [f"DOC-{captured:%Y%m%dT%H%M%SZ}", evidence_type, captured.isoformat(), ref, digest, supports, "Private source file; redact account identifiers before sharing"]
    with _evidence_register_lock:
        exists = os.path.exists(register)
        with open(register, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if not exists:
                writer.writerow(["evidence_id", "type", "captured_or_reviewed_utc", "relative_path_or_source", "sha256", "supports", "limitations"])
            writer.writerow(entry)


def calibrate_account_ledger(
    ledger_acc_id: str,
    initial_capital_inr: float = None,
    bank_withdrawn_inr: float = None,
    add_withdrawal_inr: float = None,
    withdrawal_note: str = "",
    withdrawal_date: str = "",
    initial_capital_date: str = "",
    evidence_ref: str = "",
    event_kind: str = "BANK_WITHDRAWAL",
    event_id: str = "",
    cashflow_coverage_verified: bool = False,
    cashflow_coverage_evidence_ref: str = "",
) -> dict:
    """Record only dated capital/cash-flow facts backed by a stored supporting file."""
    with _ledger_file_lock:
        ledger = _load_accounting_ledger()
        accounts_map = ledger.setdefault("accounts", {})
        rec = accounts_map.get(ledger_acc_id)
        if not isinstance(rec, dict):
            rec = {
                "initial_capital_inr": None,
                "cashflow_events": [],
                "closed_trades": {},
            }
            accounts_map[ledger_acc_id] = rec

        if initial_capital_inr is not None and str(initial_capital_inr).strip() != "":
            init_val = float(initial_capital_inr)
            if init_val <= 0:
                raise ValueError("Initial base capital must be greater than 0.")
            ref, digest = _validated_evidence_reference(evidence_ref)
            capital_date = str(initial_capital_date or "").strip()
            try:
                datetime.fromisoformat(capital_date)
            except ValueError as e:
                raise ValueError("Documented initial capital date is required (YYYY-MM-DD).") from e
            rec["initial_capital_inr"] = round(init_val, 2)
            if str(ledger_acc_id) == "1" and capital_date[:10] != BOT_LIVE_START_IST.date().isoformat():
                raise ValueError("Main account initial capital date must match the user-confirmed live/funding baseline of 2026-11-14.")
            rec["initial_capital_date"] = capital_date[:10]
            rec["initial_capital_evidence_ref"] = ref
            rec["initial_capital_evidence_sha256"] = digest
            _register_private_evidence(ref, digest, "initial capital evidence", f"Starting capital of INR {init_val:.2f} as of {capital_date[:10]}")

        today_str = (withdrawal_date or "").strip()
        if bank_withdrawn_inr is not None and str(bank_withdrawn_inr).strip() != "":
            raise ValueError("Do not set an unsupported withdrawal total. Add each evidence-backed cash-flow event separately.")
        event_amount = add_withdrawal_inr
        if event_amount is not None and str(event_amount).strip() != "":
            amount = round(float(event_amount), 2)
            kind = str(event_kind or "").strip().upper()
            if amount <= 0:
                raise ValueError("Cash-flow amount must be greater than 0.")
            if kind not in ("BANK_WITHDRAWAL", "EXTERNAL_DEPOSIT"):
                raise ValueError("Event type must be BANK_WITHDRAWAL or EXTERNAL_DEPOSIT.")
            try:
                event_dt = datetime.fromisoformat(today_str)
            except ValueError as e:
                raise ValueError("Actual cash-flow transaction date/time is required.") from e
            timestamp_precision_verified = "T" in today_str
            if event_dt.tzinfo is None:
                event_dt = event_dt.replace(tzinfo=zoneinfo.ZoneInfo("Asia/Kolkata"))
            event_time_utc = event_dt.astimezone(timezone.utc).isoformat()
            ref, digest = _validated_evidence_reference(evidence_ref)
            event_id = str(event_id or "").strip()
            if not event_id:
                raise ValueError("A bank/exchange transaction ID is required for each dated cash-flow event.")
            events = rec.setdefault("cashflow_events", [])
            if any(str(e.get("event_id")) == event_id for e in events if isinstance(e, dict)):
                raise ValueError("This transaction ID is already in the ledger.")
            events.append({
                "event_id": event_id,
                "kind": kind,
                "date": event_time_utc,
                "timestamp_precision_verified": timestamp_precision_verified,
                "amount_inr": amount,
                "note": (withdrawal_note or "").strip(),
                "evidence_ref": ref,
                "evidence_sha256": digest,
                "evidence_verified": True,
            })
            _register_private_evidence(ref, digest, f"{kind.lower()} evidence", f"{kind} event {event_id} dated {today_str[:10]} for INR {amount:.2f}")

        if cashflow_coverage_verified:
            ref, digest = _validated_evidence_reference(cashflow_coverage_evidence_ref)
            rec["cashflow_coverage_verified"] = True
            rec["cashflow_coverage_evidence_ref"] = ref
            rec["cashflow_coverage_evidence_sha256"] = digest
            _register_private_evidence(ref, digest, "cash-flow coverage evidence", f"Complete cash-flow coverage assertion for account {ledger_acc_id}")

        rec.pop("pending_cashflow_candidate", None)
        rec.pop("unrecorded_cashflow_notice", None)
        if not _save_accounting_ledger(ledger):
            raise OSError("Could not save the evidence-backed ledger; no update was confirmed.")
        _last_real_stats_cache.clear()
        _worker_proxy_cache.clear()
        return {
            "ledger_acc_id": ledger_acc_id,
            "initial_capital_inr": rec.get("initial_capital_inr"),
            "cashflow_events": list(rec.get("cashflow_events", []))[-30:][::-1],
            "cashflow_coverage_verified": bool(rec.get("cashflow_coverage_verified")),
        }


def get_all_ledger_summaries() -> dict:
    """Returns compact per-account ledger and bank withdrawal summaries from LEDGER_FILE."""
    with _ledger_file_lock:
        ledger = _load_accounting_ledger()
        out = {}
        for acc_k, rec in (ledger.get("accounts") or {}).items():
            if not isinstance(rec, dict):
                continue
            raw_events = [e for e in (rec.get("cashflow_events") or []) if isinstance(e, dict)]
            events = [e for e in raw_events if e.get("evidence_verified") is True and _event_evidence_matches(e)]
            coverage = bool(
                rec.get("cashflow_coverage_verified")
                and _evidence_still_matches(rec, "initial_capital_evidence_ref", "initial_capital_evidence_sha256")
                and _evidence_still_matches(rec, "cashflow_coverage_evidence_ref", "cashflow_coverage_evidence_sha256")
                and len(events) == len(raw_events)
            )
            out[str(acc_k)] = {
                "initial_capital_inr": rec.get("initial_capital_inr") if _evidence_still_matches(rec, "initial_capital_evidence_ref", "initial_capital_evidence_sha256") else None,
                "bank_withdrawn_inr": round(sum(float(e.get("amount_inr") or 0.0) for e in events if e.get("kind") == "BANK_WITHDRAWAL"), 2) if coverage else None,
                "external_deposits_inr": round(sum(float(e.get("amount_inr") or 0.0) for e in events if e.get("kind") == "EXTERNAL_DEPOSIT"), 2) if coverage else None,
                "cashflow_coverage_verified": coverage,
                "cashflow_events": events[-30:][::-1] if coverage else [],
                "archived_tx_summary": dict(rec.get("archived_tx_summary") or {}),
                "unrecorded_cashflow_notice": rec.get("unrecorded_cashflow_notice"),
            }
        return out


def _parse_exchange_timestamp(value: object):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _parse_verified_cashflow_timestamp(event: dict):
    if not isinstance(event, dict) or event.get("timestamp_precision_verified") is not True:
        return None
    return _parse_cashflow_event_timestamp(event)


def _parse_cashflow_event_timestamp(event: dict):
    try:
        parsed = datetime.fromisoformat(str((event or {}).get("date") or "").replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=zoneinfo.ZoneInfo("Asia/Kolkata"))
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _tx_dedup_id(tx: dict) -> str:
    raw_id = tx.get("id") if tx.get("id") is not None else tx.get("transactionId")
    if raw_id is not None and str(raw_id).strip() != "":
        return str(raw_id).strip()
    return (
        f"{tx.get('tradeId') or ''}|{tx.get('type') or tx.get('transactionType') or ''}|"
        f"{tx.get('time') or tx.get('createdAt') or ''}|{round(float(tx.get('amount') or 0.0), 4)}|{tx.get('symbol') or ''}"
    )


def _ingest_live_transactions_saas(rec: dict, live_transactions: list | None) -> tuple[bool, float | None, bool, bool]:
    """Continuously archives Shark transaction-history rows past the 100-item API cap without mutating evidence-backed cashflows."""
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
    has_realized = False
    if unseen_rows:
        for tx in unseen_rows:
            tx_id = _tx_dedup_id(tx)
            tx_type = str(tx.get("type") or tx.get("transactionType") or "").strip().upper()
            try:
                amt = float(tx.get("amount") or 0.0)
            except (ValueError, TypeError):
                amt = 0.0
            tx_t = str(tx.get("time") or tx.get("createdAt") or "")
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
            if tx_t and tx_t >= str(summary.get("latest_tx_time") or ""):
                summary["latest_tx_time"] = tx_t
                summary["latest_tx_id"] = tx_id
            recent_txs.append({
                "id": tx_id,
                "trade_id": tx.get("tradeId"),
                "symbol": str(tx.get("symbol") or "").upper(),
                "type": tx_type,
                "amount": round(amt, 4),
                "asset": str(tx.get("asset") or "INR"),
                "time": tx_t,
                "time_ist": _format_ts_ist(tx_t),
            })
        rec["seen_tx_ids"] = seen_list[-_MAX_SEEN_TX_IDS:]
        rec["recent_transactions"] = recent_txs[-_MAX_RECENT_TX_ROWS:]
        dirty = True

    if not was_initialized:
        rec["tx_sync_initialized"] = True
        rec.setdefault("seen_tx_ids", seen_list[-_MAX_SEEN_TX_IDS:])
        dirty = True
        if had_prior_snapshot:
            return True, None, False, has_realized
        return True, 0.0, True, has_realized

    trading_delta = sum(
        float(tx.get("amount") or 0.0)
        for tx in unseen_rows
        if not any(k in str(tx.get("type") or tx.get("transactionType") or "").strip().upper() for k in _EXPLICIT_CASHFLOW_TX_TYPES)
    )
    return dirty, round(trading_delta, 4), True, has_realized


def _track_unrecorded_cashflow_notice(
    rec: dict,
    eff_futures: float | None,
    eff_funding: float | None,
    tx_trading_delta: float | None,
    exact_tx_active: bool,
) -> bool:
    """Detects unexplained external deposits or withdrawals to prompt evidence logging without fabricating ROI."""
    if eff_futures is None or eff_funding is None:
        return False
    # Fail closed if transaction-history failed temporarily after initialization
    if rec.get("tx_sync_initialized") and not exact_tx_active:
        return False
    dirty = False
    curr_total = round(float(eff_futures) + float(eff_funding), 2)
    prev_fut = rec.get("last_futures_inr")
    prev_fund = rec.get("last_funding_inr")
    advance = True

    if exact_tx_active and tx_trading_delta is not None and prev_fut is not None and prev_fund is not None:
        prev_total = float(prev_fut) + float(prev_fund)
        now_ts = time.time()
        init_cap = float(rec.get("initial_capital_inr") or 50000.0)
        thresh = max(50.0, round(init_cap * 0.001, 2))
        cand = rec.get("pending_cashflow_candidate")
        if isinstance(cand, dict):
            cand["tx_acc"] = float(cand.get("tx_acc", 0.0)) + float(tx_trading_delta)
            net_diff = round(curr_total - (float(cand["prev_total"]) + float(cand["tx_acc"])), 2)
            elapsed = now_ts - float(cand.get("detected_at", now_ts))
            if abs(net_diff) < thresh:
                rec.pop("pending_cashflow_candidate", None)
                dirty = True
            elif elapsed < 5.0:
                advance = False
                dirty = True
            else:
                kind = "EXTERNAL_DEPOSIT" if net_diff > 0 else "BANK_WITHDRAWAL"
                rec["unrecorded_cashflow_notice"] = {
                    "kind": kind,
                    "amount_inr": round(abs(net_diff), 2),
                    "detected_at": datetime.now(timezone.utc).isoformat(),
                    "message": (
                        f"Detected +₹{abs(net_diff):,.2f} wallet deposit on Shark not yet logged in Cash-Flow Ledger. "
                        f"Log it via '+ Log Cash Flow' so it is not confused with trading profit."
                        if net_diff > 0
                        else f"Detected -₹{abs(net_diff):,.2f} wallet withdrawal on Shark not yet logged in Cash-Flow Ledger."
                    ),
                }
                rec.pop("pending_cashflow_candidate", None)
                dirty = True
        else:
            net_diff = round(curr_total - (prev_total + float(tx_trading_delta)), 2)
            if abs(net_diff) >= thresh:
                rec["pending_cashflow_candidate"] = {
                    "prev_total": round(prev_total, 2),
                    "tx_acc": round(float(tx_trading_delta), 4),
                    "detected_at": now_ts,
                }
                advance = False
                dirty = True

    if advance:
        if rec.get("last_futures_inr") is None or abs(float(rec["last_futures_inr"]) - float(eff_futures)) >= 0.01:
            rec["last_futures_inr"] = round(float(eff_futures), 2)
            dirty = True
        if rec.get("last_funding_inr") is None or abs(float(rec["last_funding_inr"]) - float(eff_funding)) >= 0.01:
            rec["last_funding_inr"] = round(float(eff_funding), 2)
            dirty = True
        rec["last_snapshot_at"] = datetime.now(timezone.utc).isoformat()
    return dirty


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
    bot_start_utc: datetime = None,
    live_transactions: list = None,
) -> dict:
    """Merge exchange position records & transaction history; never infer bank cash flows from wallet deltas."""
    with _ledger_file_lock:
        ledger = _load_accounting_ledger()
        accounts_map = ledger.setdefault("accounts", {})
        rec = accounts_map.get(ledger_acc_id)
        if not isinstance(rec, dict):
            rec = {
                "initial_capital_inr": None,
                "initial_capital_evidence_ref": None,
                "cashflow_coverage_verified": False,
                "cashflow_coverage_evidence_ref": None,
                "cashflow_events": [],
                "closed_trades": {},
            }
            accounts_map[ledger_acc_id] = rec

        dirty = False
        tx_dirty, tx_trading_delta, exact_tx_active, _ = _ingest_live_transactions_saas(rec, live_transactions)
        if tx_dirty:
            dirty = True

        stored_trades = rec.setdefault("closed_trades", {})
        for trade in live_closed_trades:
            position_id = str(trade.get("position_id") or "").strip()
            if not position_id:
                continue
            trade = dict(trade)
            trade["source"] = "Shark Exchange GET /v1/positions/CLOSED"
            trade["evidence_id"] = f"shark-position:{position_id}"
            key = f"position:{position_id}"
            old = stored_trades.get(key)
            if old != trade:
                stored_trades[key] = trade
                dirty = True

        eff_futures = float(futures_balance_inr)
        if not wallet_api_ok:
            eff_futures = None
        eff_funding = float(funding_balance_inr)
        if not funding_api_ok:
            eff_funding = None

        if _track_unrecorded_cashflow_notice(rec, eff_futures, eff_funding, tx_trading_delta, exact_tx_active):
            dirty = True

        # Older seed-based rows have no exchange position id and are excluded below.
        # Keep them in the JSON for traceability, but do not include them in any metric.
        if dirty:
            _save_accounting_ledger(ledger)

    all_trades = sorted(
        [
            t for t in stored_trades.values()
            if isinstance(t, dict) and t.get("position_id") and t.get("evidence_id")
            and (bot_start_utc is None or (_parse_exchange_timestamp(t.get("closed_at")) or datetime.min.replace(tzinfo=timezone.utc)) >= bot_start_utc)
        ],
        key=lambda t: str(t.get("closed_at") or ""),
        reverse=True,
    )
    wins = sum(1 for t in all_trades if "WIN" in str(t.get("status", "")))
    losses = sum(1 for t in all_trades if "LOSS" in str(t.get("status", "")))
    bes = len(all_trades) - wins - losses
    g_wins = sum(float(t.get("pnl_inr") or 0.0) for t in all_trades if "WIN" in str(t.get("status", "")))
    g_losses = sum(abs(float(t.get("pnl_inr") or 0.0)) for t in all_trades if "LOSS" in str(t.get("status", "")))
    be_fric = sum(float(t.get("pnl_inr") or 0.0) for t in all_trades if "WIN" not in str(t.get("status", "")) and "LOSS" not in str(t.get("status", "")))
    decisive = wins + losses
    win_rate = (wins / decisive * 100.0) if decisive else 0.0
    profit_factor = round(g_wins / g_losses, 2) if g_losses else None
    realized_trade_pnl = round(g_wins - g_losses + be_fric, 2)

    live_equity = (
        round(eff_futures + eff_funding + float(unrealized_pnl_inr), 2)
        if eff_futures is not None and eff_funding is not None else None
    )

    # A capital/return number is publishable only after an audited inception value
    # and complete bank/exchange cash-flow coverage are explicitly documented.
    capital_ref = str(rec.get("initial_capital_evidence_ref") or "").strip()
    coverage_ref = str(rec.get("cashflow_coverage_evidence_ref") or "").strip()
    raw_cashflow_events = [e for e in (rec.get("cashflow_events") or []) if isinstance(e, dict)]
    valid_cashflow_events = [e for e in raw_cashflow_events if e.get("evidence_ref") and e.get("event_id") and e.get("evidence_verified") is True and _event_evidence_matches(e)]
    cashflow_verified = bool(
        rec.get("cashflow_coverage_verified")
        and _evidence_still_matches(rec, "initial_capital_evidence_ref", "initial_capital_evidence_sha256")
        and _evidence_still_matches(rec, "cashflow_coverage_evidence_ref", "cashflow_coverage_evidence_sha256")
        and len(valid_cashflow_events) == len(raw_cashflow_events)
    )
    capital_date_matches_baseline = bot_start_utc is None or rec.get("initial_capital_date") == BOT_LIVE_START_IST.date().isoformat()
    initial_cap = float(rec["initial_capital_inr"]) if rec.get("initial_capital_inr") is not None and capital_date_matches_baseline and _evidence_still_matches(rec, "initial_capital_evidence_ref", "initial_capital_evidence_sha256") else None
    cashflow_events = valid_cashflow_events
    if bot_start_utc is not None:
        dated_events = [(event, _parse_cashflow_event_timestamp(event)) for event in cashflow_events]
        if any(timestamp is None for _, timestamp in dated_events):
            cashflow_verified = False
        cashflow_events = [event for event, timestamp in dated_events if timestamp is not None and timestamp >= bot_start_utc]
    bank_withdrawn = round(sum(float(e.get("amount_inr") or 0.0) for e in cashflow_events if e.get("kind") == "BANK_WITHDRAWAL"), 2) if cashflow_verified else None
    external_deposits = round(sum(float(e.get("amount_inr") or 0.0) for e in cashflow_events if e.get("kind") == "EXTERNAL_DEPOSIT"), 2) if cashflow_verified else None
    net_profit = (
        round(float(live_equity) + float(bank_withdrawn) - float(external_deposits) - float(initial_cap), 2)
        if cashflow_verified and live_equity is not None and initial_cap is not None else None
    )
    contributed_capital = (initial_cap + external_deposits) if initial_cap is not None and external_deposits is not None else None
    roi_pct = round(net_profit / contributed_capital * 100.0, 2) if net_profit is not None and contributed_capital and contributed_capital > 0 else None

    history_complete = bool(
        _closed_history_coverage.get(str(ledger_acc_id), False)
        and all(_parse_exchange_timestamp(t.get("closed_at")) is not None for t in all_trades)
    )
    flow_timing_complete = all(_parse_verified_cashflow_timestamp(event) is not None for event in cashflow_events)
    if flow_timing_complete:
        trade_times = [_parse_exchange_timestamp(trade.get("closed_at")) for trade in all_trades]
        flow_times = [_parse_verified_cashflow_timestamp(event) for event in cashflow_events]
        flow_timing_complete = not any(
            trade_time is not None and trade_time.replace(second=0, microsecond=0) == flow_time.replace(second=0, microsecond=0)
            for flow_time in flow_times for trade_time in trade_times
        )
    drawdown_complete = bool(history_complete and cashflow_verified and flow_timing_complete and initial_cap and initial_cap > 0)
    max_drawdown_inr = None
    max_drawdown_pct = None
    equity_curve = []
    if drawdown_complete:
        equity = float(initial_cap)
        adjusted_peak = float(initial_cap)
        max_drawdown_inr = 0.0
        timeline = []
        for event in cashflow_events:
            timestamp = _parse_verified_cashflow_timestamp(event)
            signed_flow = float(event.get("amount_inr") or 0.0) * (1 if event.get("kind") == "EXTERNAL_DEPOSIT" else -1)
            timeline.append((timestamp, 0, "cashflow", signed_flow))
        for trade in all_trades:
            timeline.append((_parse_exchange_timestamp(trade.get("closed_at")), 1, "trade", float(trade.get("pnl_inr") or 0.0)))
        for timestamp, _, row_kind, amount in sorted(timeline, key=lambda row: (row[0], row[1])):
            equity += amount
            if row_kind == "cashflow":
                # A contribution/withdrawal changes capital and the adjusted HWM equally;
                # it must not itself look like trading profit or drawdown.
                adjusted_peak += amount
            else:
                adjusted_peak = max(adjusted_peak, equity)
            drawdown = max(0.0, adjusted_peak - equity)
            max_drawdown_inr = max(max_drawdown_inr, drawdown)
            drawdown_pct = round(drawdown / adjusted_peak * 100.0, 2) if adjusted_peak > 0 else None
            equity_curve.append({"time": timestamp.isoformat(), "equity_inr": round(equity, 2), "drawdown_inr": round(drawdown, 2), "drawdown_pct": drawdown_pct})
        if initial_cap > 0:
            max_drawdown_pct = max((point["drawdown_pct"] or 0.0) for point in equity_curve) if equity_curve else 0.0
    else:
        max_drawdown_inr = None

    tx_summary = dict(rec.get("archived_tx_summary") or {})
    return {
        "initial_capital_inr": initial_cap,
        "capital_evidence_ref": capital_ref or None,
        "cashflow_coverage_verified": cashflow_verified,
        "cashflow_coverage_evidence_ref": coverage_ref or None,
        "external_deposits_inr": external_deposits,
        "futures_balance_inr": round(eff_futures, 2) if eff_futures is not None else None,
        "capital_variance_inr": net_profit,
        "funding_balance_inr": round(eff_funding, 2) if eff_funding is not None else None,
        "bank_withdrawn_inr": bank_withdrawn,
        "total_booked_profit_inr": realized_trade_pnl if history_complete else None,
        "equity_inr": live_equity,
        "total_account_value_inr": round(live_equity + bank_withdrawn, 2) if cashflow_verified and live_equity is not None and bank_withdrawn is not None else None,
        "net_profit_above_capital_inr": net_profit,
        "net_profit_above_capital_usd": round(net_profit / usd_inr_rate, 2) if net_profit is not None and usd_inr_rate else None,
        "roi_pct": roi_pct,
        "withdrawal_events": cashflow_events[-10:][::-1] if cashflow_verified else [],
        "unrecorded_cashflow_notice": rec.get("unrecorded_cashflow_notice"),
        "archived_tx_count": int(tx_summary.get("total_tx_count") or 0),
        "archived_tx_summary": tx_summary,
        "recent_transactions": list(rec.get("recent_transactions") or [])[-25:][::-1],
        "wins": wins,
        "losses": losses,
        "breakevens": bes,
        "total_executed": len(all_trades),
        "history_complete": history_complete,
        "drawdown_complete": drawdown_complete,
        "history_status": (
            f"Complete exchange history since {BOT_LIVE_START_IST:%d %b %Y} live/funding baseline"
            if history_complete and bot_start_utc is not None else "Complete exchange history"
        ) if history_complete else (
            f"Partial exchange history since {BOT_LIVE_START_IST:%d %b %Y} baseline; totals and drawdown withheld"
            if bot_start_utc is not None else "Partial exchange history; total and drawdown withheld"
        ),
        "win_rate_pct": round(win_rate, 1) if history_complete else None,
        "gross_wins_inr": round(g_wins, 2),
        "gross_losses_inr": round(g_losses, 2),
        "all_time_closed_pnl_inr": realized_trade_pnl if history_complete else None,
        "profit_factor": profit_factor if history_complete else None,
        "max_drawdown_inr": round(max_drawdown_inr, 2) if max_drawdown_inr is not None else None,
        "max_drawdown_pct": max_drawdown_pct if drawdown_complete else None,
        "equity_curve": equity_curve if drawdown_complete else [],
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
    first_total_count = None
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
            if first_total_count is None and resp_p.get("totalCount") is not None:
                try:
                    first_total_count = int(resp_p.get("totalCount"))
                except (ValueError, TypeError):
                    pass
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
        if page_max_ms > cur_start + 1:
            cur_start = page_max_ms - 1
        elif next_ms > cur_start:
            cur_start = min(next_ms, int(end_ms)) if page_max_ms <= cur_start else next_ms
        elif added > 0:
            cur_start = cur_start + 1
        else:
            break

    return last_status, combined, first_total_count


async def _fetch_transaction_history_with_catchup_async(target_acc, session, seen_tx_ids: set = None) -> tuple:
    """Fetches /v1/user-data/transaction-history and steps backward via endTimestamp (+1ms overlap) if >100 unseen rows occurred."""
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
    bot_start_utc = _bot_live_start_for_account(target_acc)
    with _ledger_file_lock:
        ledger_chk = _load_accounting_ledger()
        rec_chk = (ledger_chk.get("accounts") or {}).get(cache_k) or {}
        if int(rec_chk.get("full_tx_archive_version") or 0) >= 2:
            _tx_full_backfill_cache[cache_k] = True
            return False
        if bot_start_utc is not None:
            start_ms = int(BOT_LIVE_START_MS)
        else:
            start_ms = int(rec_chk.get("tx_archive_start_ms") or 0)

    now_ms = int(time.time() * 1000)
    st_all, all_rows, _ = await _fetch_paginated_shark_history_async(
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
    recent_fmt = []
    for tx in ordered:
        tx_id = _tx_dedup_id(tx)
        tx_type = str(tx.get("type") or tx.get("transactionType") or "").strip().upper()
        try:
            amt = float(tx.get("amount") or 0.0)
        except (ValueError, TypeError):
            amt = 0.0
        tx_t = str(tx.get("time") or tx.get("createdAt") or "")
        rebuilt_summary["total_tx_count"] += 1
        if tx_type == "REALIZED_PNL":
            rebuilt_summary["realized_pnl_inr"] += amt
        elif tx_type == "COMMISSION":
            rebuilt_summary["commission_inr"] += amt
        elif tx_type in ("GST_ON_COMMISSION", "GST_ON_FUNDING_FEE"):
            rebuilt_summary["gst_inr"] += amt
        elif tx_type == "FUNDING_FEE":
            rebuilt_summary["funding_fee_inr"] += amt
        elif not any(k in tx_type for k in _EXPLICIT_CASHFLOW_TX_TYPES):
            rebuilt_summary["other_inr"] += amt
        if tx_t and tx_t >= str(rebuilt_summary["latest_tx_time"] or ""):
            rebuilt_summary["latest_tx_time"] = tx_t
            rebuilt_summary["latest_tx_id"] = tx_id
        recent_fmt.append({
            "id": tx_id,
            "trade_id": tx.get("tradeId"),
            "symbol": str(tx.get("symbol") or "").upper(),
            "type": tx_type,
            "amount": round(amt, 4),
            "asset": str(tx.get("asset") or "INR"),
            "time": tx_t,
            "time_ist": _format_ts_ist(tx_t),
        })

    for k_f in ("realized_pnl_inr", "commission_inr", "gst_inr", "funding_fee_inr", "other_inr"):
        rebuilt_summary[k_f] = round(float(rebuilt_summary[k_f]), 2)

    with _ledger_file_lock:
        ledger = _load_accounting_ledger()
        accounts = ledger.setdefault("accounts", {})
        rec = accounts.get(cache_k)
        if isinstance(rec, dict):
            rec["archived_tx_summary"] = rebuilt_summary
            rec["seen_tx_ids"] = [_tx_dedup_id(tx) for tx in ordered][-_MAX_SEEN_TX_IDS:]
            rec["recent_transactions"] = recent_fmt[-_MAX_RECENT_TX_ROWS:]
            rec["tx_sync_initialized"] = True
            rec["full_tx_archive_version"] = 2
            _save_accounting_ledger(ledger)
            _tx_full_backfill_cache[cache_k] = True
            _last_real_stats_cache.clear()
            logger.info(f"📒 Full tx archive backfilled for {target_acc.name} ({cache_k}): {rebuilt_summary['total_tx_count']} transactions")
            return True
    return False


async def sync_account_ledger_once_async(target_acc, session, executor_ref, poll_closed: bool = True):
    """Archives one account's wallets, transaction-history, and closed positions continuously under lock."""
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
            formatted_closed, _, skipped_missing = _format_closed_trades_from_raw(
                target_acc, st_cl, closed_raw, executor_ref.usd_inr_rate
            )
            cache_acc_key = f"{getattr(target_acc, 'user_id', 'env')}_{getattr(target_acc, 'account_id', '0')}_{getattr(target_acc, 'name', 'primary')}"
            _closed_history_coverage[ledger_acc_id] = bool(
                _closed_history_coverage.get(cache_acc_key, False)
                and skipped_missing == 0
                and len(formatted_closed) == len(closed_raw)
                and all(_parse_exchange_timestamp(t.get("closed_at")) is not None for t in formatted_closed)
            )

        return _reconcile_shark_account_state(
            ledger_acc_id=ledger_acc_id,
            live_closed_trades=formatted_closed,
            futures_balance_inr=wallet_info["raw_total"],
            funding_balance_inr=wallet_info["funding_balance"],
            unrealized_pnl_inr=0.0,
            usd_inr_rate=executor_ref.usd_inr_rate,
            wallet_api_ok=wallet_info["wallet_api_ok"],
            funding_api_ok=wallet_info["funding_api_ok"],
            bot_start_utc=_bot_live_start_for_account(target_acc),
            live_transactions=live_txs,
        )


async def sync_all_ledgers_background_once(session, poll_closed: bool = True) -> list:
    """Runs one background reconciliation pass across configured Shark accounts."""
    from executor import executor
    if not executor.is_configured():
        return []
    is_saas_web = os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes")
    now_m_ls = time.monotonic()
    accs = [
        a for a in executor.accounts
        if a.is_configured()
        and float(getattr(a, "_ip_whitelist_blocked_until", 0.0) or 0.0) <= now_m_ls
        and (not is_saas_web or getattr(a, "user_id", None) is not None or getattr(a, "account_id", None) is not None)
    ]
    if not accs:
        return []
    return list(await asyncio.gather(
        *[sync_account_ledger_once_async(acc, session, executor, poll_closed=poll_closed) for acc in accs],
        return_exceptions=True,
    ))


def _event_evidence_matches(event: dict) -> bool:
    try:
        ref, digest = _validated_evidence_reference(event.get("evidence_ref") or "")
        return digest == str(event.get("evidence_sha256") or "")
    except (OSError, ValueError):
        return False


async def _fetch_closed_positions_with_pagination_async(target_acc, session) -> tuple:
    """Fetch closed positions via 1ms-overlap pagination and mark coverage complete only when totalCount is covered."""
    params = {"pageSize": "100", "sortOrder": "asc"}
    bot_start_utc = _bot_live_start_for_account(target_acc)
    start_ms = int(BOT_LIVE_START_MS) if bot_start_utc is not None else 0
    if bot_start_utc is not None:
        params["startTimestamp"] = BOT_LIVE_START_MS
    st_cl, closed_raw = await target_acc.shark_get(session, "/v1/positions/CLOSED", params)
    acc_cache_k = f"{getattr(target_acc, 'user_id', 'env')}_{getattr(target_acc, 'account_id', '0')}_{getattr(target_acc, 'name', 'primary')}"
    if st_cl != 200:
        _closed_history_coverage[acc_cache_k] = False
        return st_cl, []
    if isinstance(closed_raw, dict) and isinstance(closed_raw.get("data"), list):
        combined = []
        seen_ids = set()
        for row in closed_raw["data"]:
            if not isinstance(row, dict):
                continue
            ks = _closed_raw_identity_keys(row)
            if not any(k in seen_ids for k in ks):
                seen_ids.update(ks)
                combined.append(row)
        total_count = closed_raw.get("totalCount")
        next_ts = closed_raw.get("nextTimestamp")
        if next_ts is not None or (total_count is not None and len(combined) < int(total_count)):
            now_ms = int(time.time() * 1000)
            st_pg, hist_rows, hist_total = await _fetch_paginated_shark_history_async(
                target_acc, session, "/v1/positions/CLOSED", start_ms, now_ms, extra_params={"pageSize": "100"}, max_pages=40
            )
            if st_pg == 200 and hist_rows:
                for row in hist_rows:
                    if not isinstance(row, dict):
                        continue
                    ks = _closed_raw_identity_keys(row)
                    if not any(k in seen_ids for k in ks):
                        seen_ids.update(ks)
                        combined.append(row)
            if total_count is None and hist_total is not None:
                total_count = hist_total
        # Full history is proven only when the exchange response supplies a total
        # and the returned rows cover that total; a short page is not proof.
        complete = total_count is not None and len(combined) >= int(total_count)
    elif isinstance(closed_raw, list):
        combined = []
        seen_ids = set()
        for row in closed_raw:
            if not isinstance(row, dict):
                continue
            ks = _closed_raw_identity_keys(row)
            if not any(k in seen_ids for k in ks):
                seen_ids.update(ks)
                combined.append(row)
        if len(closed_raw) >= 95:
            now_ms = int(time.time() * 1000)
            st_pg, hist_rows, hist_total = await _fetch_paginated_shark_history_async(
                target_acc, session, "/v1/positions/CLOSED", start_ms, now_ms, extra_params={"pageSize": "100"}, max_pages=40
            )
            if st_pg == 200 and hist_rows:
                for row in hist_rows:
                    if not isinstance(row, dict):
                        continue
                    ks = _closed_raw_identity_keys(row)
                    if not any(k in seen_ids for k in ks):
                        seen_ids.update(ks)
                        combined.append(row)
            complete = hist_total is not None and len(combined) >= int(hist_total)
        else:
            complete = False
    else:
        combined = []
        complete = False
    _closed_history_coverage[acc_cache_k] = complete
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
    skipped_missing_pnl = 0
    if st_cl == 200 and isinstance(closed_raw, list):
        from executor import classify_realized_pnl_outcome
        for cp in closed_raw:
            pnl_raw = cp.get("realizedProfitInMarginAsset")
            if pnl_raw is None or not str(pnl_raw).strip():
                skipped_missing_pnl += 1
                continue
            sym_c = target_acc.clean_sym(cp)
            pos_t = str(cp.get("positionType") or "SHORT").upper()
            sig_c = "BUY" if pos_t in ("LONG", "BUY") else "SELL"
            pnl_inr = float(pnl_raw)
            pnl_usd = float(cp.get("realizedProfit") or 0.0)
            entry_c = float(cp.get("entryPrice") or 0.0)
            qty_c = abs(float(cp.get("quantity") or cp.get("positionAmount") or 0.0))
            up_at = _row_ts_iso(cp.get("updatedAt") or cp.get("createdAt") or "")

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
    return formatted_closed, round(recent_wins_inr - recent_losses_inr + recent_be_inr, 2), skipped_missing_pnl

async def fetch_live_market_price(session, symbol: str) -> float:
    """Fetches real-time market price across exchanges with 3s cache and single-flight dedup across 200+ accounts."""
    from config import to_shark_symbol
    clean = to_shark_symbol(symbol)
    now_mono = time.monotonic()
    cached = _live_px_cache.get(clean)
    if cached and (now_mono - cached[0]) < 3.0 and cached[1] > 0:
        return cached[1]

    inflight = _live_px_inflight.get(clean)
    if inflight is not None and not inflight.done():
        try:
            return float(await inflight)
        except Exception:
            pass

    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    _live_px_inflight[clean] = fut
    try:
        px = await _fetch_live_market_price_uncached(session, clean)
        if not fut.done():
            fut.set_result(px)
        return px
    finally:
        if not fut.done():
            fut.set_result(0.0)
        if _live_px_inflight.get(clean) is fut:
            _live_px_inflight.pop(clean, None)


async def _fetch_live_market_price_uncached(session, clean: str) -> float:
    now_mono = time.monotonic()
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

    from config import get_symbol_price_multiplier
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
    target_acc_override=None,
    include_all_accounts: bool = False,
) -> dict:
    """Extracts 100% genuine real-time data from Shark Exchange Native API for specified account."""
    global _last_real_stats_cache
    now_t = time.time()

    from executor import executor
    if target_acc_override is not None:
        target_acc = target_acc_override
    else:
        if isolated:
            ident_clean = str(account_identifier or "").strip().lower()
            if not ident_clean or ident_clean in ("1", "main", "himanshu", "primary", "mine"):
                account_identifier = "2"
        target_acc = executor.get_account(account_identifier) or executor.primary
    acc_pos_idx = next((i + 1 for i, a in enumerate(executor.accounts) if a is target_acc), 1)
    mode_tag = "iso" if isolated else ("adm" if include_all_accounts else "pub")
    acc_key = f"{target_acc.account_id or target_acc.name}_{mode_tag}"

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
            total_fees_inr = round(sum(float(t.get("feeInMarginAsset") or 0.0) for t in trade_hist), 2) if (st_th == 200 and isinstance(trade_hist, list)) else None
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

                st_sym = target_acc._load_direction_matched_state(sym, sig) if hasattr(target_acc, "_load_direction_matched_state") else {}
                if not st_sym and target_acc == executor.primary and not target_acc_override:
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

            formatted_closed, recent_window_closed_pnl, skipped_missing_pnl = _format_closed_trades_from_raw(
                target_acc, st_cl, closed_raw, executor.usd_inr_rate
            )
            cache_acc_key = f"{getattr(target_acc, 'user_id', 'env')}_{getattr(target_acc, 'account_id', '0')}_{getattr(target_acc, 'name', 'primary')}"
            _closed_history_coverage[ledger_acc_id] = bool(
                _closed_history_coverage.get(cache_acc_key, False)
                and skipped_missing_pnl == 0
                and len(formatted_closed) == len(closed_raw)
                and all(_parse_exchange_timestamp(trade.get("closed_at")) is not None for trade in formatted_closed)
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
                bot_start_utc=_bot_live_start_for_account(target_acc),
                live_transactions=live_txs,
            )

        initial_cap = acc_summary["initial_capital_inr"]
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
            f"+₹{cap_var:,.2f} above ₹{initial_cap:,.0f}"
            if cap_var is not None and initial_cap is not None and cap_var >= 0
            else f"-₹{abs(cap_var):,.2f} below ₹{initial_cap:,.0f}" if cap_var is not None and initial_cap is not None
            else "Unverified: cash-flow evidence incomplete"
        )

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
                "bot_start_date_ist": BOT_LIVE_START_IST.isoformat() if _bot_live_start_for_account(target_acc) else None,
                "balance_inr": eff_futures,
                "funding_balance_inr": eff_funding,
                "bank_withdrawn_inr": bank_withdrawn,
                "external_deposits_inr": acc_summary["external_deposits_inr"],
                "cashflow_coverage_verified": acc_summary["cashflow_coverage_verified"],
                "total_booked_profit_inr": acc_summary["total_booked_profit_inr"],
                "capital_variance_inr": cap_var,
                "equity_inr": live_equity_inr,
                "total_account_value_inr": total_acc_val,
                "unrealized_pnl_inr": round(total_live_unrealized_inr, 2),
                "available_margin_inr": round(raw_avail, 2) if wallet_api_ok else None,
                "locked_margin_inr": round(raw_locked, 2) if wallet_api_ok else None,
                "initial_capital_inr": initial_cap,
                "total_roi_pct": roi_pct,
                "net_trade_pnl_inr": net_trade_pnl_inr,
                "net_trade_pnl_usd": net_trade_pnl_usd,
                "net_swept_to_bank_inr": bank_withdrawn,
                "total_roi_trade_pct": roi_pct,
                "fees_paid_inr": round(max(
                    float(total_fees_inr or 0.0),
                    float(acc_summary.get("archived_fees_inr") or 0.0),
                    abs(float((acc_summary.get("archived_tx_summary") or {}).get("commission_inr") or 0.0))
                    + abs(float((acc_summary.get("archived_tx_summary") or {}).get("gst_inr") or 0.0)),
                ), 2),
                "archived_tx_count": acc_summary.get("archived_tx_count", 0),
                "unrecorded_cashflow_notice": acc_summary.get("unrecorded_cashflow_notice"),
                "withdrawal_events": acc_summary["withdrawal_events"],
                "withdrawal_note": "Only evidence-backed, dated cash-flow events are included.",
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
                "records_skipped_missing_pnl": skipped_missing_pnl,
                "net_trade_pnl_inr": net_trade_pnl_inr,
                "net_trade_pnl_usd": net_trade_pnl_usd,
                "funding_balance_inr": eff_funding,
                "bank_withdrawn_inr": bank_withdrawn,
                "net_swept_to_bank_inr": bank_withdrawn,
                "capital_variance_inr": cap_var,
                "total_roi_trade_pct": roi_pct,
                "profit_factor": acc_summary["profit_factor"],
                "active_unrealized_pnl_inr": round(total_live_unrealized_inr, 2),
                "history_complete": acc_summary["history_complete"],
                "drawdown_complete": acc_summary["drawdown_complete"],
                "history_status": acc_summary["history_status"],
                "max_drawdown_inr": acc_summary["max_drawdown_inr"],
                "max_drawdown_pct": acc_summary["max_drawdown_pct"],
                "equity_curve": acc_summary["equity_curve"],
            },
            "lifecycle_funnel": {
                "active_in_trade_count": len(formatted_active),
                "resting_limits_waiting_count": len(formatted_resting),
                "cancelled_30m_unfilled_count": 0,
                "cancelled_signal_reversals_count": 0,
                "truth_audit": acc_summary["history_status"]
            },
            "active_positions": formatted_active,
            "resting_orders": formatted_resting,
            "recent_executed_trades": persisted_closed_list,
            "recent_cancelled_orders": [],
            "account": {
                "name": target_acc.name,
                "id": target_acc.account_id or acc_pos_idx,
                "api_status": st,
                "api_raw_balance": raw_total,
                "all_accounts": (
                    [{"id": i + 1, "name": a.name} for i, a in enumerate(executor.accounts) if a.is_configured()]
                    if (include_all_accounts and not isolated and target_acc_override is None)
                    else [{"id": target_acc.account_id or acc_pos_idx, "name": target_acc.name}]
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
    """Returns real-time performance JSON with CORS enabled; public Audit strictly serves Main_Account (Acc 1)."""
    from saas_routes import get_auth_user, require_admin, json_err
    account_param = request.query.get("account") or request.query.get("acc")
    isolated_q = str(request.query.get("isolated") or "").lower() in ("1", "true", "yes")
    referer = str(request.headers.get("Referer") or "").lower()
    isolated = isolated_q or any(k in referer for k in ("/anuj", "/client", "/portfolio", "client_dashboard"))

    # Require admin (or matching isolated account owner) authentication whenever requesting any specific ?account= or ?isolated= view
    is_admin_or_bearer = False
    if account_param or isolated:
        admin_secret = (os.getenv("ADMIN_API_SECRET") or "").strip()
        auth_hdr = (request.headers.get("Authorization") or "").strip()
        if admin_secret and auth_hdr.startswith("Bearer ") and hmac.compare_digest(auth_hdr[7:].strip(), admin_secret):
            is_admin_or_bearer = True
        else:
            auth_u = get_auth_user(request)
            if not auth_u:
                adm_u, err_resp = require_admin(request)
                if err_resp is not None:
                    return err_resp
                auth_u = adm_u
            acc_num = str(account_param or ("2" if isolated else "")).strip()
            allowed_legacy = (os.getenv(f"SHARK_ACC{acc_num}_CHAT_ID") or "").strip() if acc_num.isdigit() and int(acc_num) >= 2 else ""
            is_acc_owner = bool(
                allowed_legacy
                and str(auth_u.get("telegram_chat_id") or "") == allowed_legacy
            )
            if auth_u.get("role") != "admin" and not is_acc_owner:
                return json_err("Admin privileges required.", status=403, request=request)
            is_admin_or_bearer = (auth_u.get("role") == "admin")

    # Public /audit (no explicit ?account= and not isolated) is strictly pinned to Account 1 (Main_Account).
    effective_acc = account_param if (account_param or isolated) else "1"
    include_all = bool(is_admin_or_bearer and str(request.query.get("all_accounts") or "").lower() in ("1", "true", "yes"))

    from config import PAPER_TRADING_ENABLED
    from executor import executor
    is_web_only = str(os.getenv("SAAS_WEB_ONLY") or "").strip().lower() in ("1", "true", "yes")
    worker_url_set = bool((os.getenv("LIVE_WORKER_URL") or "").strip())
    use_worker_proxy = bool(worker_url_set and (is_web_only or not executor.is_configured()))
    status_code = 200
    if not PAPER_TRADING_ENABLED and not use_worker_proxy and executor.is_configured():
        async with aiohttp.ClientSession() as s:
            data = await get_real_live_dashboard_payload_async(
                s,
                account_identifier=effective_acc,
                isolated=isolated,
                include_all_accounts=include_all,
            )
    elif not PAPER_TRADING_ENABLED:
        data, status_code = await _fetch_worker_live_stats_async(
            account_param=effective_acc,
            isolated=isolated,
            admin_mode=bool(is_admin_or_bearer),
            include_all_accounts=include_all,
        )
        if data is None:
            data = {"status": "offline", "error": "Live worker stats temporarily unreachable"}
    else:
        data = get_live_performance_payload()

    if isinstance(data, dict) and data.get("status") == "online":
        try:
            data = _archive_dashboard_snapshot(data)
        except Exception as archive_error:
            logger.exception("Dashboard evidence snapshot failed; suppressing financial response")
            data = {
                "status": "unavailable",
                "mode": data.get("mode"),
                "error": "Supporting evidence could not be saved, so this dashboard response is withheld.",
            }

    headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, Authorization",
        "Cache-Control": "no-cache, no-store, must-revalidate"
    }
    return web.json_response(data, status=status_code, headers=headers)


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
    """Serves client_dashboard.html only to authenticated Admin or authorized legacy client."""
    from saas_routes import get_auth_user
    user = get_auth_user(request)
    if not user:
        next_path = request.path if request.path in ("/anuj", "/client", "/portfolio") else "/client"
        raise web.HTTPFound(f"/login?next={next_path}")
    allowed_legacy = (os.getenv("SHARK_ACC2_CHAT_ID") or "").strip()
    is_acc2_owner = bool(allowed_legacy and str(user.get("telegram_chat_id") or "") == allowed_legacy)
    if user.get("role") != "admin" and not is_acc2_owner:
        raise web.HTTPFound("/portal")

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
    """Reports container outbound IP, configured Static Egress IP, and active static-proxy egress IP."""
    from exchange_adapter import get_configured_proxy_url
    static_cfg = (os.getenv("STATIC_EGRESS_IP") or "").strip()
    proxy_url = get_configured_proxy_url()
    direct_ip = None
    proxy_ip = None
    proxy_err = None
    try:
        import aiohttp
        async with aiohttp.ClientSession() as s:
            try:
                async with s.get("https://api.ipify.org?format=json", timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status == 200:
                        direct_ip = (await resp.json()).get("ip")
            except Exception as e_dir:
                proxy_err = str(e_dir)
            if proxy_url:
                try:
                    async with s.get("https://api.ipify.org?format=json", proxy=proxy_url, timeout=aiohttp.ClientTimeout(total=6)) as resp_p:
                        if resp_p.status == 200:
                            proxy_ip = (await resp_p.json()).get("ip")
                        else:
                            proxy_err = f"Proxy HTTP {resp_p.status}"
                except Exception as e_prx:
                    proxy_err = str(e_prx)
        effective_ip = proxy_ip or static_cfg or direct_ip
        is_static = bool(static_cfg or proxy_url)
        note = (
            "Static proxy active: Shark Exchange sees shark_egress_ip across restarts/redeploys."
            if proxy_ip
            else (
                "STATIC_EGRESS_IP configured (ensure Railway Pro Static Outbound IPs or VPS matches)."
                if static_cfg
                else "Dynamic Railway IP: changes on container restart/redeploy unless Railway Pro Static IPs or SHARK_PROXY_URL is configured."
            )
        )
        out = {
            "ip": effective_ip,
            "shark_egress_ip": proxy_ip or direct_ip,
            "container_direct_ip": direct_ip,
            "configured_static_egress_ip": static_cfg,
            "proxy_enabled": bool(proxy_url),
            "is_static_configured": is_static,
            "note": note,
        }
        if proxy_err:
            out["diagnostic"] = proxy_err
        return web.json_response(out)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


async def api_test_account_handler(request: web.Request) -> web.Response:
    """Tests Shark Exchange API authentication and permissions for specified account (Admin only)."""
    from saas_routes import require_admin
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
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
        prx = getattr(acc, "proxy_url", None) or getattr(getattr(acc, "adapter", None), "proxy_url", None)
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
    """Places a 100% safe, deep limit order on Shark Exchange to verify real order placement, then cancels it (Admin only)."""
    from saas_routes import require_admin
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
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
    """Synchronizes missing active trades from Primary (Himanshu) to Target Account (Admin only)."""
    from saas_routes import require_admin
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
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


async def api_admin_ledger_handler(request: web.Request) -> web.Response:
    """Updates an account's base capital or bank withdrawal ledger (strictly ADMIN_API_SECRET or admin auth)."""
    admin_secret = (os.getenv("ADMIN_API_SECRET") or "").strip()
    auth_hdr = (request.headers.get("Authorization") or "").strip()
    authorized = bool(
        admin_secret
        and auth_hdr.startswith("Bearer ")
        and hmac.compare_digest(auth_hdr[7:].strip(), admin_secret)
    )
    if not authorized:
        from saas_routes import require_admin
        _, err_resp = require_admin(request)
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
            initial_capital_date=str(body.get("initial_capital_date") or ""),
            evidence_ref=str(body.get("evidence_ref") or ""),
            event_kind=str(body.get("event_kind") or "BANK_WITHDRAWAL"),
            event_id=str(body.get("event_id") or ""),
            cashflow_coverage_verified=body.get("cashflow_coverage_verified") is True,
            cashflow_coverage_evidence_ref=str(body.get("cashflow_coverage_evidence_ref") or ""),
        )
    except (ValueError, TypeError) as e:
        return web.json_response({"error": str(e)}, status=400)
    except OSError as e:
        return web.json_response({"error": str(e)}, status=500)
    return web.json_response({"ok": True, "ledger": summary})


def setup_web_app() -> web.Application:
    app = web.Application()
    from saas_routes import portal_handler, register_saas_routes
    app.router.add_get("/", portal_handler)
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
    app.router.add_post("/api/admin/ledger", api_admin_ledger_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_get("/ip", ip_handler)
    app.router.add_get("/api/ip", ip_handler)
    register_saas_routes(app)
    return app
