"""
saas_worker.py — Decoupled Multi-Tenant Signal Fan-Out Queue & Background Execution Worker.

Prevents hundreds of customer broker calls from blocking the 1-minute market scanner loop.
Enforces bounded concurrency, per-user error isolation, and audit logging.
"""

import os
import asyncio
import logging
from typing import Any, Dict, List, Optional

import aiohttp

logger = logging.getLogger("saas_worker")

MAX_EXECUTION_CONCURRENCY = int(os.getenv("SAAS_MAX_EXEC_CONCURRENCY", "10"))


class SignalFanoutWorker:
    """Async background queue that processes ranked trade candidate batches across active tenants."""

    def __init__(self, max_queue_size: int = 200):
        self._queue: Optional[asyncio.Queue] = None
        self._task: Optional[asyncio.Task] = None
        self._expiry_task: Optional[asyncio.Task] = None
        self._payment_task: Optional[asyncio.Task] = None
        self._shield_task: Optional[asyncio.Task] = None
        self._max_queue_size = max_queue_size
        self._running = False
        self._processed_batches = 0
        self._shield_cycles = 0
        self._last_batch_at: Optional[float] = None
        self._last_error = ""

    def ensure_started(self, session: aiohttp.ClientSession, enable_shield: bool = False) -> None:
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._max_queue_size)
        if not self._running or self._task is None or self._task.done():
            self._running = True
            self._task = asyncio.create_task(self._worker_loop(session))
            logger.info("🚀 SaaS Signal Fan-Out Worker started.")
        if self._expiry_task is None or self._expiry_task.done():
            self._expiry_task = asyncio.create_task(self._expiry_watcher_loop())
            logger.info("⏱️ SaaS Subscription Expiry Watcher started.")
        if self._payment_task is None or self._payment_task.done():
            self._payment_task = asyncio.create_task(self._payment_watcher_loop(session))
            logger.info("💳 SaaS Background Payment Verifier started.")
        if enable_shield and (self._shield_task is None or self._shield_task.done()):
            self._shield_task = asyncio.create_task(self._saas_shield_loop(session))
            logger.info("🛡️ SaaS Live Position & Entry Order Shield started.")

    async def stop(self) -> None:
        self._running = False
        for t in (self._task, self._expiry_task, self._payment_task, self._shield_task):
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass

    async def _saas_shield_loop(self, session: aiohttp.ClientSession) -> None:
        """Runs SL/TP trailing, Auto-BE, bracket heal, and 30m sweeper for DB SaaS customer bots in SAAS_WEB_ONLY mode."""
        interval = max(10, int(os.getenv("SAAS_SHIELD_INTERVAL_SECONDS", "20")))
        while self._running:
            try:
                from executor import executor
                executor.reload_accounts()
                if any(acc.is_configured() for acc in executor.accounts):
                    await executor.sync_and_manage_live_orders(session)
                    self._shield_cycles += 1
            except asyncio.CancelledError:
                break
            except Exception as e_sh:
                logger.warning(f"SaaS shield loop error: {e_sh}")
            await asyncio.sleep(interval)

    async def _payment_watcher_loop(self, session: aiohttp.ClientSession) -> None:
        interval = max(10, int(os.getenv("SAAS_PAYMENT_POLL_INTERVAL_SECONDS", "15")))
        while self._running:
            try:
                await process_pending_payments(session)
            except asyncio.CancelledError:
                break
            except Exception as e_pay:
                logger.warning(f"Background payment verifier error: {e_pay}")
            await asyncio.sleep(interval)

    async def _expiry_watcher_loop(self) -> None:
        interval = max(15, int(os.getenv("SAAS_EXPIRY_CHECK_INTERVAL_SECONDS", "60")))
        while self._running:
            try:
                await process_subscription_expiries()
            except asyncio.CancelledError:
                break
            except Exception as e_exp:
                logger.warning(f"Subscription expiry watcher error: {e_exp}")
            await asyncio.sleep(interval)

    async def enqueue_batch(
        self,
        candidates: List[Dict[str, Any]],
        notify_rejection_cb=None,
        shock_ctx: Optional[Dict[str, Any]] = None,
    ) -> bool:
        if not candidates:
            return False
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._max_queue_size)
        if self._queue.full():
            logger.warning("SaaS signal queue full; dropping oldest item to prioritize fresh signals.")
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except Exception:
                pass
        await self._queue.put({
            "candidates": list(candidates),
            "notify_rejection_cb": notify_rejection_cb,
            "shock_ctx": shock_ctx,
        })
        return True

    def get_metrics(self) -> Dict[str, Any]:
        return {
            "running": self._running,
            "queue_depth": self._queue.qsize() if self._queue else 0,
            "processed_batches": self._processed_batches,
            "shield_cycles": self._shield_cycles,
            "last_batch_at": self._last_batch_at,
            "last_error": self._last_error,
        }

    async def _worker_loop(self, session: aiohttp.ClientSession) -> None:
        import time as _t
        while self._running:
            try:
                job = await self._queue.get()
                try:
                    await dispatch_candidate_batch(
                        session=session,
                        top_candidates=job["candidates"],
                        notify_rejection_cb=job.get("notify_rejection_cb"),
                        shock_ctx=job.get("shock_ctx"),
                    )
                    self._processed_batches += 1
                    self._last_batch_at = _t.time()
                except Exception as e_job:
                    self._last_error = str(e_job)
                    logger.error(f"SaaS worker batch error: {e_job}", exc_info=True)
                finally:
                    self._queue.task_done()
            except asyncio.CancelledError:
                break
            except Exception as e_loop:
                self._last_error = str(e_loop)
                logger.error(f"SaaS worker loop error: {e_loop}")
                await asyncio.sleep(2.0)


async def process_pending_payments(session: Optional[aiohttp.ClientSession] = None) -> List[Dict[str, Any]]:
    """
    Background payment verifier: checks pending Razorpay checkouts,
    grants the paid plan automatically on verification, reloads executor accounts,
    and sends a Telegram activation confirmation with setup link.
    """
    from saas_db import get_saas_db
    from billing import verify_checkout_session_status, notify_plan_activated_telegram
    from executor import executor

    db = get_saas_db()
    pending = db.get_pending_checkout_sessions()
    if not pending:
        return []

    activated: List[Dict[str, Any]] = []
    own_session = False
    if session is None:
        session = aiohttp.ClientSession()
        own_session = True

    try:
        for row in pending:
            try:
                res = await verify_checkout_session_status(session, row)
                if res.get("status") == "activated":
                    activated.append(res)
            except Exception as e_chk:
                logger.warning(f"Pending checkout verify error ({row.get('reference_id')}): {e_chk}")
    finally:
        if own_session:
            await session.close()

    if activated:
        executor.reload_accounts()
        for act in activated:
            await notify_plan_activated_telegram(act["user_id"], act["plan_code"])
        logger.info(f"Background verifier activated {len(activated)} paid subscription(s).")
    return activated


async def process_subscription_expiries() -> List[Dict[str, Any]]:
    """
    Checks for lapsed subscriptions, stops auto-trading automatically by reloading
    MultiAccountExecutor, and notifies affected users on Telegram once.
    """
    from saas_db import get_saas_db
    from executor import executor

    db = get_saas_db()
    expired_users = db.expire_lapsed_subscriptions()
    if not expired_users:
        return []

    executor.reload_accounts()
    base_url = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    portal_url = f"{base_url}/portal" if base_url else "/portal"

    for u in expired_users:
        tg_cid = (u.get("telegram_chat_id") or "").strip()
        if not tg_cid:
            continue
        msg = (
            f"⏸️ <b>SUBSCRIPTION EXPIRED — AUTO-TRADING STOPPED</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"Your <b>{u.get('plan_code')}</b> plan has ended.\n\n"
            f"• <b>New Auto-Trades:</b> Stopped automatically\n"
            f"• <b>Open Positions (if any):</b> SL/TP protection stays active until closed\n"
            f"• <b>Renew anytime:</b> {portal_url}"
        )
        try:
            from billing import send_saas_telegram_dm
            await send_saas_telegram_dm(tg_cid, msg)
        except Exception as e_tg:
            logger.debug(f"Could not send expiry notice to Telegram {tg_cid}: {e_tg}")

    logger.info(f"Processed {len(expired_users)} lapsed subscription(s); auto-trading halted for expired accounts.")
    return expired_users


async def dispatch_candidate_batch(
    session: aiohttp.ClientSession,
    top_candidates: List[Dict[str, Any]],
    notify_rejection_cb=None,
    shock_ctx: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Executes a ranked batch of signal candidates through MultiAccountExecutor
    with per-account concurrency bounds and audit recording.
    """
    from executor import executor, to_shark_symbol
    from state import record_shark_order_state, record_trade_activity_ts
    from indicators import get_btc_shock_context
    from market_cache import is_commodity_symbol, is_stock_symbol

    executor.reload_accounts()
    results_summary: List[Dict[str, Any]] = []
    batch_submitted_by_dir: Dict[str, List[str]] = {"BUY": [], "SELL": []}
    batch_touched_shark_syms = set()
    shock_ctx = shock_ctx if shock_ctx is not None else get_btc_shock_context()
    is_shock_active = bool((shock_ctx or {}).get("active"))
    shock_crypto_executed = 0

    for cand in top_candidates:
        sym = cand["symbol"]
        sig = cand["signal"]
        stars = cand.get("aligned_count", 0)
        cand_dir = "BUY" if str(sig).upper() in ("BUY", "LONG") else "SELL"
        cand_shark_sym = to_shark_symbol(sym)
        if cand_shark_sym in batch_touched_shark_syms:
            logger.debug(f"Skipping same-batch alias/duplicate for {sym} ({cand_shark_sym})")
            continue
        is_cand_exempt_shock = is_commodity_symbol(sym) or is_stock_symbol(sym)

        # Continuation check across accounts; per-account trail vs fresh entry honors per-account slot cap
        active_pos = await executor.get_open_position(session, sym)
        is_same_dir_continuation = False
        if active_pos:
            pos_qty = abs(float(active_pos.get("quantity") or active_pos.get("positionAmount") or 0))
            if pos_qty > 0:
                pos_dir_raw = str(active_pos.get("positionType") or active_pos.get("positionSide") or active_pos.get("side") or "").upper()
                pos_dir = "BUY" if pos_dir_raw in ("LONG", "BUY") else "SELL"
                if pos_dir == cand_dir:
                    is_same_dir_continuation = True

        # BTC Shock Basket Cap: max 2 crypto chases per cycle during clean cascade (matching 2-slot cap), 1 otherwise
        if is_shock_active and not is_cand_exempt_shock and not is_same_dir_continuation:
            is_clean_cascade_cycle = bool(shock_ctx and shock_ctx.get("is_clean_cascade"))
            shock_cycle_cap = 2 if is_clean_cascade_cycle else 1
            if shock_crypto_executed >= shock_cycle_cap:
                cap_reason = f"BTC Volatility Shock Cap: max {shock_cycle_cap} crypto chase(s) per cycle to prevent simultaneous SLs."
                logger.info(f"Skipping {sym} — {cap_reason}")
                if notify_rejection_cb:
                    await notify_rejection_cb(sym, sig, cap_reason, cand=cand)
                results_summary.append({"symbol": sym, "status": "skipped", "reason": cap_reason})
                continue

        from config import is_btc_symbol
        if cand.get("is_btc_continuation_trail") and not is_same_dir_continuation:
            logger.info(f"Skipping {sym} — BTC continuation trail signal skipped because open position closed.")
            results_summary.append({"symbol": sym, "status": "skipped", "reason": "BTC continuation open position already closed"})
            continue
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
        all_acc_names = {a.name for a in executor.get_all_configured_accounts()}
        if (not is_btc_symbol(sym)) and ((not is_same_dir_continuation and not slot_info["allowed"]) or (all_acc_names and all_acc_names.issubset(set(blocked_acc_names)))):
            basket_reason = slot_info["reason"]
            logger.info(f"Skipping {sym} — {basket_reason}")
            if notify_rejection_cb:
                await notify_rejection_cb(sym, sig, basket_reason, cand=cand)
            results_summary.append({"symbol": sym, "status": "skipped", "reason": basket_reason})
            continue

        if not is_same_dir_continuation and await executor.has_active_trade_on_exchange(session, sym, signal=sig):
            dup_reason = f"Active trade or resting order already exists on Shark Exchange for {sym}."
            logger.info(f"Skipping {sym} — {dup_reason}")
            if notify_rejection_cb:
                await notify_rejection_cb(sym, sig, dup_reason, cand=cand)
            results_summary.append({"symbol": sym, "status": "skipped", "reason": dup_reason})
            continue

        try:
            from indicators import is_choppy_adx_regime
            from market_cache import get_symbol_1h_adx_snapshot
            _a1, _ap = get_symbol_1h_adx_snapshot(sym)
            _e_adx = _a1 if _a1 is not None else (cand.get("entry_adx_1h") or cand.get("adx"))
            if cand.get("entry_adx_1h") is None and _e_adx is not None:
                cand["entry_adx_1h"] = _e_adx
            if "is_choppy_entry" not in cand:
                cand["is_choppy_entry"] = is_choppy_adx_regime(adx1=_a1, adx1_prev=_ap, entry_adx=_e_adx)
            shark_res = await executor.execute_signal_trade(
                session,
                sym,
                sig,
                cand["entry"],
                cand["sl"],
                cand["tp1"],
                cand["tp2"],
                aligned_count=stars,
                adx=cand.get("entry_adx_1h") or cand.get("adx"),
                force_market=bool(cand.get("force_market", False)),
                preserve_tp=bool(cand.get("is_btc_3m_scalp")),
                skip_accounts=blocked_acc_names,
                is_choppy=cand.get("is_choppy_entry"),
            )
        except Exception as e_exec:
            logger.error(f"Unhandled exception executing {sym} [{sig}]: {e_exec}", exc_info=True)
            if notify_rejection_cb:
                await notify_rejection_cb(sym, sig, f"Broker Exception: {e_exec}", cand=cand)
            results_summary.append({"symbol": sym, "status": "error", "reason": str(e_exec)})
            continue

        results_summary.append({"symbol": sym, **(shark_res if isinstance(shark_res, dict) else {"status": "unknown"})})

        if shark_res and shark_res.get("status") in ("success", "partial_success", "trailed"):
            batch_touched_shark_syms.add(cand_shark_sym)
        if shark_res and shark_res.get("status") in ("success", "partial_success"):
            if is_shock_active and not is_cand_exempt_shock:
                shock_crypto_executed += 1
            sh_sym = to_shark_symbol(sym)
            if sh_sym not in batch_submitted_by_dir[cand_dir]:
                batch_submitted_by_dir[cand_dir].append(sh_sym)
            t_qty = shark_res.get("total_qty", 0)
            record_shark_order_state(
                sym,
                sig,
                cand,
                t_qty,
                filled_immediately=bool(shark_res.get("filled_immediately")),
            )
            record_trade_activity_ts()
            try:
                from main import reset_quiet_scan_stats
                reset_quiet_scan_stats()
            except Exception:
                pass
            failed_accs = shark_res.get("failed_accounts") or []
            real_failures = [
                f for f in failed_accs if "already exists" not in str(f.get("reason", "")).lower()
            ]
            if real_failures and notify_rejection_cb:
                part_reason = " | ".join(f"{f['account']}: {f['reason']}" for f in real_failures)
                await notify_rejection_cb(sym, sig, f"Partial Account Rejection: {part_reason}", cand=cand)
        elif shark_res and shark_res.get("status") == "trailed":
            record_trade_activity_ts()
            try:
                from main import reset_quiet_scan_stats
                reset_quiet_scan_stats()
            except Exception:
                pass
        elif shark_res and shark_res.get("status") in ("skipped", "error") and notify_rejection_cb:
            fail_reason = shark_res.get("reason", "Broker execution rejected")
            await notify_rejection_cb(sym, sig, f"Shark Broker: {fail_reason}", cand=cand)

        await asyncio.sleep(0.15)

    return results_summary


signal_worker = SignalFanoutWorker()
