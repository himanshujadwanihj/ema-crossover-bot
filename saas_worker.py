"""
saas_worker.py — Decoupled Multi-Tenant Signal Fan-Out Queue & Background Execution Worker.

Prevents hundreds of customer broker calls from blocking the 1-minute market scanner loop.
Enforces bounded concurrency, per-user error isolation, and audit logging.
"""

import os
import html
import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

logger = logging.getLogger("saas_worker")

MAX_EXECUTION_CONCURRENCY = int(
    os.getenv("SAAS_MAX_EXEC_CONCURRENCY", "200" if os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes") else "10")
)


class SignalFanoutWorker:
    """Async background queue that processes ranked trade candidate batches across active tenants."""

    def __init__(self, max_queue_size: int = 200):
        self._queue: Optional[asyncio.Queue] = None
        self._seq: int = 0
        self._task: Optional[asyncio.Task] = None
        self._expiry_task: Optional[asyncio.Task] = None
        self._payment_task: Optional[asyncio.Task] = None
        self._shield_task: Optional[asyncio.Task] = None
        self._onboarding_task: Optional[asyncio.Task] = None
        self._ledger_sync_task: Optional[asyncio.Task] = None
        self._max_queue_size = max_queue_size
        self._running = False
        self._processed_batches = 0
        self._shield_cycles = 0
        self._last_batch_at: Optional[float] = None
        self._last_error = ""

    def ensure_started(self, session: aiohttp.ClientSession, enable_shield: bool = False) -> None:
        if self._queue is None:
            self._queue = asyncio.PriorityQueue(maxsize=self._max_queue_size)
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
        if enable_shield and (self._onboarding_task is None or self._onboarding_task.done()):
            self._onboarding_task = asyncio.create_task(self._onboarding_reminder_loop())
            logger.info("🔔 SaaS Onboarding Reminder Watcher started.")
        if self._ledger_sync_task is None or self._ledger_sync_task.done():
            self._ledger_sync_task = asyncio.create_task(self._ledger_sync_loop(session))
            logger.info("📒 SaaS Continuous Shark Ledger & Transaction Sync Watcher started.")

    async def stop(self) -> None:
        self._running = False
        for t in (self._task, self._expiry_task, self._payment_task, self._shield_task, self._onboarding_task, self._ledger_sync_task):
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass

    async def _ledger_sync_loop(self, session: aiohttp.ClientSession) -> None:
        """Continuously archives Shark transactions & closed trades and detects unlogged deposits/cashflows 24/7."""
        interval = max(2.0, float(os.getenv("SHARK_LEDGER_SYNC_INTERVAL_SECONDS", "5.0")))
        tick = 0
        while self._running:
            try:
                from web_dashboard import sync_all_ledgers_background_once
                await sync_all_ledgers_background_once(session, poll_closed=(tick % 4 == 0))
                tick += 1
            except asyncio.CancelledError:
                break
            except Exception as e_ls:
                logger.warning(f"SaaS background ledger sync error: {e_ls}")
            await asyncio.sleep(interval)

    async def _saas_shield_loop(self, session: aiohttp.ClientSession) -> None:
        """Runs SL/TP trailing, Auto-BE, bracket heal, and 30m sweeper for DB SaaS customer bots in SAAS_WEB_ONLY mode."""
        interval = max(5, int(os.getenv("SAAS_SHIELD_INTERVAL_SECONDS", "6")))
        while self._running:
            try:
                from executor import executor
                executor.reload_accounts()
                is_saas_web = os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes")
                has_live_worker = bool((os.getenv("LIVE_WORKER_URL") or "").strip())
                import time as _sh_t
                now_sh = _sh_t.monotonic()
                shield_accs = [
                    acc for acc in executor.accounts
                    if acc.is_configured()
                    and float(getattr(acc, "_ip_whitelist_blocked_until", 0.0) or 0.0) <= now_sh
                    and (
                        not (is_saas_web and has_live_worker)
                        or getattr(acc, "user_id", None) is not None
                        or getattr(acc, "account_id", None) is not None
                    )
                ]
                if shield_accs:
                    await executor.sync_and_manage_live_orders(session, target_accounts=shield_accs)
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

    async def _onboarding_reminder_loop(self) -> None:
        interval = max(20, int(os.getenv("SAAS_ONBOARDING_CHECK_INTERVAL_SECONDS", "60")))
        try:
            await asyncio.sleep(15)
        except asyncio.CancelledError:
            return
        while self._running:
            try:
                await process_onboarding_reminders()
            except asyncio.CancelledError:
                break
            except Exception as e_rem:
                logger.warning(f"Onboarding reminder watcher error: {e_rem}")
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
            self._queue = asyncio.PriorityQueue(maxsize=self._max_queue_size)
        if self._queue.full():
            logger.warning("SaaS signal queue full; dropping oldest item to prioritize fresh signals.")
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except Exception:
                pass
        job = {
            "candidates": list(candidates),
            "notify_rejection_cb": notify_rejection_cb,
            "shock_ctx": shock_ctx,
        }
        if isinstance(self._queue, asyncio.PriorityQueue):
            is_express = any(
                c.get("force_market") or c.get("is_btc_3m_scalp") or c.get("is_btc_continuation_trail")
                for c in candidates
            )
            priority = 0 if is_express else 1
            self._seq += 1
            await self._queue.put((priority, self._seq, job))
        else:
            await self._queue.put(job)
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
                raw_item = await self._queue.get()
                job = (
                    raw_item[2]
                    if (isinstance(raw_item, tuple) and len(raw_item) == 3 and isinstance(raw_item[2], dict))
                    else raw_item
                )
                try:
                    if os.getenv("SAAS_WEB_ONLY", "false").lower() not in ("1", "true", "yes"):
                        asyncio.create_task(forward_batch_to_saas_web(job["candidates"], job.get("shock_ctx")))
                    await dispatch_candidate_batch(
                        session=session,
                        top_candidates=job["candidates"],
                        notify_rejection_cb=job.get("notify_rejection_cb"),
                        shock_ctx=job.get("shock_ctx"),
                        _skip_remote_forward=True,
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
    from billing import verify_checkout_session_status, deliver_payment_receipt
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
            await deliver_payment_receipt(
                act["user_id"],
                act["plan_code"],
                reference_id=str(act.get("reference_id") or ""),
            )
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
    base_url = (os.getenv("PUBLIC_BASE_URL") or "https://alphasniper.up.railway.app").strip().rstrip("/")
    renew_url = f"{base_url}/portal?tab=billing" if base_url else "/portal?tab=billing"

    for u in expired_users:
        tg_cid = (u.get("telegram_chat_id") or "").strip()
        if not tg_cid:
            continue
        accs = db.get_user_exchange_accounts(int(u["user_id"]), include_secrets=False)
        saved_note = (
            "• <b>API Key Saved Safely:</b> Renew to resume auto-trading immediately (no re-setup needed)\n"
            if accs else ""
        )
        msg = (
            f"⏸️ <b>SUBSCRIPTION EXPIRED — AUTO-TRADING STOPPED</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"Your <b>{u.get('plan_code')}</b> plan has ended.\n\n"
            f"• <b>New Auto-Trades:</b> Stopped automatically\n"
            f"• <b>Open Positions (if any):</b> SL/TP protection stays active until closed\n"
            f"{saved_note}"
            f"• <b>Renew in 1 click:</b> {renew_url}"
        )
        try:
            from billing import send_saas_telegram_dm
            await send_saas_telegram_dm(tg_cid, msg)
        except Exception as e_tg:
            logger.debug(f"Could not send expiry notice to Telegram {tg_cid}: {e_tg}")

    logger.info(f"Processed {len(expired_users)} lapsed subscription(s); auto-trading halted for expired accounts.")
    return expired_users


def _resolve_static_ip_hint() -> str:
    try:
        from saas_routes import _get_static_egress_ip
        return _get_static_egress_ip()
    except Exception:
        return (os.getenv("STATIC_EGRESS_IP") or "").strip()


def classify_onboarding_reminder_stage(candidate: Dict[str, Any]) -> Tuple[str, Optional[datetime]]:
    """
    Determines whether a customer left portal onboarding incomplete and returns
    (stage, reference_activity_dt). Returns ('complete', None) or ('skip', None)
    when no reminder should be sent.
    """
    from saas_db import _parse_iso

    ent = candidate.get("entitlements") or {}
    accounts = candidate.get("accounts") or []
    sub = candidate.get("subscription") or {}
    latest_chk = candidate.get("latest_checkout") or {}

    if not ent.get("has_signals") and not ent.get("has_autotrade"):
        if ent.get("status") == "expired":
            sub_updated_dt = _parse_iso(sub.get("updated_at"))
            left_dt = _parse_iso(candidate.get("last_portal_left_at"))
            # Only remind expired users if they actively logged in after expiry & left checkout midway
            if sub_updated_dt and left_dt and left_dt > sub_updated_dt:
                return "pending_payment", left_dt
            return "skip", None
        ref_dt = _parse_iso(latest_chk.get("created_at")) or _parse_iso(candidate.get("created_at"))
        return "pending_payment", ref_dt

    if ent.get("has_autotrade"):
        if not accounts:
            ref_dt = _parse_iso(sub.get("updated_at")) or _parse_iso(latest_chk.get("updated_at")) or _parse_iso(candidate.get("created_at"))
            return "connect_exchange", ref_dt
        if not any(a.get("last_test_status") == "ok" for a in accounts):
            latest_acc = accounts[0]
            ref_dt = (
                _parse_iso(latest_acc.get("last_tested_at"))
                or _parse_iso(latest_acc.get("updated_at"))
                or _parse_iso(latest_acc.get("created_at"))
            )
            return "test_connection", ref_dt
        return "complete", None

    # Signals-only active user with Telegram linked is ready
    return "complete", None


def format_onboarding_reminder_message(
    candidate: Dict[str, Any],
    stage: str,
    portal_url: str,
    static_ip: str = "",
    reminder_num: int = 1,
) -> str:
    """Formats a courteous, consultative Telegram DM for an incomplete SaaS setup stage."""
    raw_name = (candidate.get("full_name") or "").strip()
    first_name = html.escape(raw_name.split()[0] if raw_name else "Trader")
    ent = candidate.get("entitlements") or {}
    accounts = candidate.get("accounts") or []
    latest_chk = candidate.get("latest_checkout") or {}
    plan_name = html.escape(str(ent.get("plan_name") or ent.get("plan_code") or "AlphaSniper Plan"))
    days_left = int(ent.get("days_left") or 0)
    prefix = "Final Gentle Reminder • " if reminder_num >= 2 else ""

    base = portal_url.rstrip("/")
    setup_link = f"{base}?tab=setup"
    billing_link = f"{base}?tab=billing"
    ip_line = (
        f"• Add Static Server IP <code>{html.escape(static_ip)}</code> to your Shark IP Whitelist\n"
        if static_ip else
        "• Whitelist the Static Server IP displayed in your Setup tab\n"
    )

    if stage == "pending_payment":
        chk_plan = str(latest_chk.get("plan_code") or "")
        is_expired_return = (ent.get("status") == "expired")
        has_verified_acc = any(a.get("last_test_status") == "ok" for a in accounts)
        if is_expired_return and has_verified_acc:
            started_note = (
                "We noticed you visited the renewal page — your Shark Exchange API key is already connected &amp; verified. "
                "Complete renewal anytime to resume automated trading immediately with zero re-setup."
            )
        elif is_expired_return:
            started_note = "We noticed you opened the portal to renew your plan before completing payment."
        elif chk_plan:
            started_note = "We noticed you started checkout for your AlphaSniper subscription before completing payment."
        else:
            started_note = "Your AlphaSniper portal account is registered, and your subscription isn't active yet."
        return (
            f"👋 <b>{prefix}Complete Your AlphaSniper Onboarding</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"Hi {first_name},\n\n"
            f"{started_note}\n\n"
            f"<b>Why traders connect AlphaSniper:</b>\n"
            f"• <b>100% Non-Custodial:</b> Capital stays inside your own Shark Exchange account\n"
            f"• <b>Automated Risk Rules:</b> Fixed 10x leverage, 3–4% dynamic margin, Auto-BE &amp; 1:1+ Full-Trail shields\n"
            f"• <b>Instant INR Checkout:</b> UPI, Cards &amp; NetBanking via Razorpay India (from ₹1,000/mo)\n\n"
            f"👉 <b>Resume Checkout Anytime:</b> {html.escape(billing_link)}\n\n"
            f"<i>Questions before activating? WhatsApp +91 8006223423 — happy to assist.</i>"
        )

    if stage == "connect_exchange":
        return (
            f"⚡ <b>{prefix}Action Needed: Connect Shark Exchange API</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"Hi {first_name},\n\n"
            f"Your <b>{plan_name}</b> plan is <b>Paid &amp; Active</b> ({days_left}d remaining), "
            f"but your Shark Exchange API key is not connected yet — so auto-trading hasn't started.\n\n"
            f"<b>2-Minute Setup Checklist:</b>\n"
            f"1. Shark Exchange → <b>Profile → API Management → Create New Key</b>\n"
            f"2. Enable <b>Read</b> + <b>Trade</b> permissions (keep <b>Withdrawals OFF</b>)\n"
            f"{ip_line}"
            f"4. Paste your Key &amp; Secret in Setup and click <b>Test Connection</b>\n\n"
            f"👉 <b>Finish Setup Now:</b> {html.escape(setup_link)}\n\n"
            f"<i>Your funds never leave Shark Exchange. Need setup assistance? WhatsApp +91 8006223423.</i>"
        )

    # stage == "test_connection"
    acc = accounts[0] if accounts else {}
    label = html.escape(str(acc.get("label") or "Shark Main"))
    last_status = str(acc.get("last_test_status") or "").strip().lower()
    raw_err = str(acc.get("last_test_message") or "").strip()

    if last_status == "error":
        err_snip = html.escape(raw_err[:120]) if raw_err else "Authentication or IP whitelist mismatch"
        return (
            f"⚠️ <b>{prefix}Shark Exchange API Needs Verification</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"Hi {first_name},\n\n"
            f"Your encrypted API key (<b>{label}</b>) could not pass its connection test yet, "
            f"so your <b>{plan_name}</b> auto-trader is still paused.\n\n"
            f"<b>Last Check Note:</b> <code>{err_snip}</code>\n\n"
            f"<b>Quick Fixes:</b>\n"
            f"{ip_line}"
            f"• Confirm <b>Read</b> + <b>Trade</b> permissions are enabled (Withdrawals OFF)\n"
            f"• Re-save API Key &amp; Secret without extra spaces and click <b>Test Connection</b>\n\n"
            f"👉 <b>Verify Connection:</b> {html.escape(setup_link)}\n\n"
            f"<i>Need help troubleshooting? Message WhatsApp +91 8006223423.</i>"
        )

    return (
        f"🔌 <b>{prefix}1 Click Left to Activate Auto-Trading</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Hi {first_name},\n\n"
        f"Your Shark Exchange key (<b>{label}</b>) is securely saved &amp; encrypted, "
        f"but <b>Test Connection</b> hasn't been completed yet on your <b>{plan_name}</b> plan.\n\n"
        f"{ip_line}"
        f"• Open the Setup tab and click <b>Test Connection</b> once so live entries &amp; SL/TP protection unlock.\n\n"
        f"👉 <b>Complete Test Connection:</b> {html.escape(setup_link)}\n\n"
        f"<i>Questions? WhatsApp +91 8006223423.</i>"
    )


async def process_onboarding_reminders(now_dt: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """
    Sends courteous, anti-spam Telegram setup reminders to customers who left the portal
    midway before finishing payment, Shark API linking, or connection testing.
    """
    if os.getenv("SAAS_ONBOARDING_REMINDERS_ENABLED", "true").lower() not in ("1", "true", "yes"):
        return []

    from saas_db import get_saas_db, _parse_iso
    from billing import send_saas_telegram_dm

    db = get_saas_db()
    candidates = db.list_onboarding_candidates()
    if not candidates:
        return []

    now = now_dt or datetime.now(timezone.utc)
    base_url = (os.getenv("PUBLIC_BASE_URL") or "https://alphasniper.up.railway.app").strip().rstrip("/")
    portal_url = f"{base_url}/portal" if base_url else "/portal"
    static_ip = _resolve_static_ip_hint()

    paid_leave_min = max(1, int(os.getenv("SAAS_PAID_LEAVE_REMINDER_MINUTES", "3")))
    paid_idle_min = max(3, int(os.getenv("SAAS_PAID_IDLE_REMINDER_MINUTES", "10")))
    unpaid_leave_min = max(2, int(os.getenv("SAAS_UNPAID_LEAVE_REMINDER_MINUTES", "15")))
    unpaid_idle_min = max(5, int(os.getenv("SAAS_UNPAID_IDLE_REMINDER_MINUTES", "25")))
    followup_hours = max(2, int(os.getenv("SAAS_SETUP_FOLLOWUP_HOURS", "24")))
    unpaid_lookback_hours = max(12, int(os.getenv("SAAS_ONBOARDING_UNPAID_LOOKBACK_HOURS", "72")))

    sent_results: List[Dict[str, Any]] = []
    for cand in candidates:
        uid = int(cand["id"])
        tg_cid = str(cand.get("telegram_chat_id") or "").strip()
        if not tg_cid:
            continue

        stage, ref_dt = classify_onboarding_reminder_stage(cand)
        if stage == "complete":
            db.mark_onboarding_completed(uid)
            continue
        if stage == "skip":
            continue

        seen_dt = _parse_iso(cand.get("last_portal_seen_at"))
        left_dt = _parse_iso(cand.get("last_portal_left_at"))
        explicitly_left = bool(left_dt and (not seen_dt or left_dt >= seen_dt))

        # Avoid interrupting a customer currently interacting with the portal
        if not explicitly_left and seen_dt and (now - seen_dt).total_seconds() < 120:
            continue

        rem_map = cand.get("onboarding_reminders") or {}
        stage_rem = rem_map.get(stage)
        sent_count = int(stage_rem.get("reminder_count") or 0) if stage_rem else 0
        if sent_count >= 2:
            continue

        # Cross-stage cooldown: never message same customer twice within 5 minutes
        recent_any = any(
            (_parse_iso(r.get("last_sent_at")) and (now - _parse_iso(r.get("last_sent_at"))).total_seconds() < 300)
            for r in rem_map.values()
        )
        if recent_any:
            continue

        if sent_count == 0:
            anchor_candidates = [dt for dt in (ref_dt, seen_dt, left_dt) if dt is not None]
            if not anchor_candidates:
                continue
            latest_touch = max(anchor_candidates)

            if stage == "pending_payment":
                if (now - latest_touch).total_seconds() > unpaid_lookback_hours * 3600:
                    continue
                wait_min = unpaid_leave_min if explicitly_left else unpaid_idle_min
            else:
                wait_min = paid_leave_min if explicitly_left else paid_idle_min

            wait_base = left_dt if (explicitly_left and left_dt) else latest_touch
            if (now - wait_base).total_seconds() < wait_min * 60:
                continue
        else:
            last_sent_dt = _parse_iso(stage_rem.get("last_sent_at") if stage_rem else "")
            if not last_sent_dt or (now - last_sent_dt).total_seconds() < followup_hours * 3600:
                continue

        reminder_num = sent_count + 1
        user_ip_hint = str(cand.get("assigned_proxy_ip") or "").strip() or static_ip
        msg = format_onboarding_reminder_message(
            cand,
            stage=stage,
            portal_url=portal_url,
            static_ip=user_ip_hint,
            reminder_num=reminder_num,
        )
        ok_tg, tg_reason = await send_saas_telegram_dm(tg_cid, msg)
        if ok_tg:
            db.record_onboarding_reminder_sent(uid, stage)
            db.log_audit(
                uid,
                "onboarding",
                f"reminder_{reminder_num}",
                f"Sent polite Telegram setup reminder #{reminder_num} for stage '{stage}' via {tg_reason}.",
            )
            sent_results.append({
                "user_id": uid,
                "telegram_chat_id": tg_cid,
                "stage": stage,
                "reminder_num": reminder_num,
                "channel": tg_reason,
            })
        else:
            logger.debug(f"Onboarding reminder skipped/failed for user {uid} ({stage}): {tg_reason}")

    if sent_results:
        logger.info(f"Sent {len(sent_results)} polite onboarding reminder(s) via Telegram.")
    return sent_results


def _serialize_fanout_candidate(cand: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k in (
        "symbol", "signal", "entry", "sl", "tp1", "tp2",
        "aligned_count", "adx", "entry_adx_1h", "is_choppy_entry",
        "force_market", "is_btc_3m_scalp", "is_runaway_chase",
        "is_btc_continuation_trail", "setup_type", "reason",
        "target_r", "full_trail_mode", "trail_trigger_r", "trail_lock_r",
        "trail_gap_r", "auto_be_r", "limit_expire_mins", "unique_key", "tf_label",
        "candle_ts", "is_eth_tight_squeeze", "quality_score",
    ):
        if k in cand:
            v = cand[k]
            if isinstance(v, (str, int, float, bool)) or v is None:
                out[k] = v
    return out


async def _post_remote_saas_fanout(url: str, secret: str, payload: Dict[str, Any]) -> bool:
    async with aiohttp.ClientSession() as s:
        async with s.post(
            url,
            json=payload,
            headers={"Authorization": f"Bearer {secret}"},
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            if resp.status == 200:
                return True
            txt = await resp.text()
            logger.warning(f"Worker->SaaS signal fanout returned {resp.status}: {txt[:160]}")
            return False


async def forward_batch_to_saas_web(
    candidates: List[Dict[str, Any]],
    shock_ctx: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    Forwards signal batches from Worker service to SaaS Web (/api/internal/saas-fanout)
    so paying portal subscribers execute entries concurrently.
    """
    if os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes"):
        return False
    if os.getenv("SAAS_REMOTE_FANOUT_ENABLED", "true").lower() not in ("1", "true", "yes"):
        return False
    secret = (os.getenv("ADMIN_API_SECRET") or "").strip()
    if not secret:
        return False

    explicit_url = (os.getenv("SAAS_FANOUT_URL") or "").strip().rstrip("/")
    db_path = (os.getenv("SAAS_DB_PATH") or "").lower()
    if not explicit_url and ("temp" in db_path or "alphasniper_saas_test_" in db_path):
        return False

    base_url = explicit_url or (os.getenv("PUBLIC_BASE_URL") or "https://alphasniper.up.railway.app").strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        return False

    clean_cands = [
        _serialize_fanout_candidate(c)
        for c in (candidates or [])
        if isinstance(c, dict) and c.get("symbol") and c.get("signal")
    ]
    if not clean_cands:
        return False

    safe_shock = {}
    if isinstance(shock_ctx, dict):
        for sk in ("active", "is_clean_cascade", "direction", "reason", "pct_move"):
            if sk in shock_ctx and (isinstance(shock_ctx[sk], (str, int, float, bool)) or shock_ctx[sk] is None):
                safe_shock[sk] = shock_ctx[sk]

    target_endpoint = base_url if base_url.endswith("/api/internal/saas-fanout") else f"{base_url}/api/internal/saas-fanout"
    try:
        return await _post_remote_saas_fanout(target_endpoint, secret, {"candidates": clean_cands, "shock_ctx": safe_shock})
    except Exception as e_fwd:
        logger.warning(f"Worker->SaaS signal fanout failed (non-blocking): {e_fwd}")
        return False


async def dispatch_candidate_batch(
    session: aiohttp.ClientSession,
    top_candidates: List[Dict[str, Any]],
    notify_rejection_cb=None,
    shock_ctx: Optional[Dict[str, Any]] = None,
    _skip_remote_forward: bool = False,
) -> List[Dict[str, Any]]:
    """
    Executes a ranked batch of signal candidates through MultiAccountExecutor:
    1. Prewarms positions, open orders, and wallet margins across all accounts in 1 parallel wave.
    2. Evaluates continuation, duplicate, shock, and per-account directional slot budgets in parallel.
    3. Dispatches all eligible coins concurrently across all accounts in 1 network wave.
    """
    is_saas_web = os.getenv("SAAS_WEB_ONLY", "false").lower() in ("1", "true", "yes")
    if not _skip_remote_forward and not is_saas_web:
        asyncio.create_task(forward_batch_to_saas_web(top_candidates, shock_ctx))

    from executor import executor, to_shark_symbol
    from state import record_shark_order_state, record_trade_activity_ts
    from indicators import get_btc_shock_context, is_choppy_adx_regime
    from market_cache import get_symbol_1h_adx_snapshot, is_commodity_symbol, is_stock_symbol
    from config import is_btc_symbol

    executor.reload_accounts()
    configured_accs = executor.get_all_configured_accounts()
    if is_saas_web and not configured_accs:
        logger.debug("SAAS_WEB_ONLY dispatch skipped: 0 active customer exchange accounts configured.")
        return []
    if not top_candidates:
        return []

    if configured_accs and hasattr(executor, "prewarm_account_snapshots"):
        prewarm_fn = getattr(executor, "prewarm_account_snapshots")
        if asyncio.iscoroutinefunction(prewarm_fn):
            await prewarm_fn(session, accounts=configured_accs)

    shock_ctx = shock_ctx if shock_ctx is not None else get_btc_shock_context()
    is_shock_active = bool((shock_ctx or {}).get("active"))
    is_clean_cascade_cycle = bool(shock_ctx and shock_ctx.get("is_clean_cascade"))
    shock_cycle_cap = 2 if is_clean_cascade_cycle else 1
    all_acc_names = {a.name for a in configured_accs}
    acc_by_name = {a.name: a for a in configured_accs}

    # Deduplicate same Shark contract aliases in ranked order before fanout
    unique_cands: List[Dict[str, Any]] = []
    seen_shark_syms = set()
    for cand in top_candidates:
        sh_s = to_shark_symbol(cand["symbol"])
        if sh_s in seen_shark_syms:
            logger.debug(f"Skipping same-batch alias/duplicate for {cand['symbol']} ({sh_s})")
            continue
        seen_shark_syms.add(sh_s)
        unique_cands.append(cand)

    # Phase 1: Evaluate all candidates against prewarmed exchange snapshots (in-memory pass when accounts loaded)
    if configured_accs and hasattr(executor, "probe_batch_candidates_from_snapshot") and callable(getattr(executor, "probe_batch_candidates_from_snapshot")):
        probes = executor.probe_batch_candidates_from_snapshot(
            unique_cands,
            accounts=configured_accs,
            is_shock_active=is_shock_active,
        )
    else:
        async def _probe_candidate(cand: Dict[str, Any]) -> Dict[str, Any]:
            sym = cand["symbol"]
            sig = cand["signal"]
            cand_dir = "BUY" if str(sig).upper() in ("BUY", "LONG") else "SELL"
            is_comm_slot = is_commodity_symbol(sym)
            slot_cap = 2 if (is_comm_slot or (is_shock_active and not (is_comm_slot or is_stock_symbol(sym))) or cand.get("is_runaway_chase")) else 5

            active_pos = await executor.get_open_position(session, sym)
            is_same_dir_cont = False
            if active_pos:
                pos_qty = abs(float(active_pos.get("quantity") or active_pos.get("positionAmount") or 0))
                if pos_qty > 0:
                    pos_dir_raw = str(active_pos.get("positionType") or active_pos.get("positionSide") or active_pos.get("side") or "").upper()
                    pos_dir = "BUY" if pos_dir_raw in ("LONG", "BUY") else "SELL"
                    if pos_dir == cand_dir:
                        is_same_dir_cont = True

            if is_btc_symbol(sym):
                slot_info = {"allowed": True, "at_risk_count": 0, "at_risk_syms": [], "breakeven_syms": [], "blocked_accounts": [], "account_at_risk_counts": {}, "reason": "OK (BTC Exempt)"}
                has_active_all = False if is_same_dir_cont else await executor.has_active_trade_on_exchange(session, sym, signal=sig)
            elif not is_same_dir_cont:
                slot_info, has_active_all = await asyncio.gather(
                    executor.get_directional_risk_slots(session, signal=sig, max_at_risk=slot_cap, batch_submitted_syms=[], symbol=sym),
                    executor.has_active_trade_on_exchange(session, sym, signal=sig),
                )
            else:
                slot_info = await executor.get_directional_risk_slots(session, signal=sig, max_at_risk=slot_cap, batch_submitted_syms=[], symbol=sym)
                has_active_all = False

            cont_acc_names = set()
            if is_same_dir_cont and configured_accs:
                pos_list = await asyncio.gather(
                    *[acc.get_open_position(session, sym) for acc in configured_accs],
                    return_exceptions=True,
                )
                for acc_o, p_o in zip(configured_accs, pos_list):
                    if isinstance(p_o, dict):
                        b_qty = abs(float(p_o.get("quantity") or p_o.get("positionAmount") or 0))
                        if b_qty > 0:
                            b_dir_raw = str(p_o.get("positionType") or p_o.get("positionSide") or p_o.get("side") or "").upper()
                            b_dir = "BUY" if b_dir_raw in ("LONG", "BUY") else "SELL"
                            if b_dir == cand_dir:
                                cont_acc_names.add(acc_o.name)

            return {
                "cand": cand,
                "sym": sym,
                "sig": sig,
                "cand_dir": cand_dir,
                "is_comm_slot": is_comm_slot,
                "is_exempt_shock": is_comm_slot or is_stock_symbol(sym),
                "slot_cap": slot_cap,
                "is_same_dir_cont": is_same_dir_cont,
                "slot_info": slot_info or {"allowed": True, "blocked_accounts": [], "reason": "OK"},
                "has_active_all": bool(has_active_all),
                "cont_acc_names": cont_acc_names,
            }

        probes = await asyncio.gather(*[_probe_candidate(c) for c in unique_cands])

    # Phase 2A: Allocate deterministic shock + per-account in-batch directional budgets in ranked order (<1ms)
    results_by_idx: Dict[int, Dict[str, Any]] = {}
    eligible_tasks_meta: List[Tuple[int, Dict[str, Any], List[str], bool]] = []
    shock_crypto_reserved = 0
    virtual_extra_slots: Dict[Tuple[str, str, str], int] = {}

    for idx, pr in enumerate(probes):
        cand = pr["cand"]
        sym = pr["sym"]
        sig = pr["sig"]
        cand_dir = pr["cand_dir"]
        is_same_dir_cont = pr["is_same_dir_cont"]
        slot_info = pr["slot_info"]

        all_accs_cont = len(configured_accs) <= 1 or len(pr["cont_acc_names"]) >= len(configured_accs)
        if is_shock_active and not pr["is_exempt_shock"] and not all_accs_cont:
            if shock_crypto_reserved >= shock_cycle_cap:
                cap_reason = f"BTC Volatility Shock Cap: max {shock_cycle_cap} crypto chase(s) per cycle to prevent simultaneous SLs."
                logger.info(f"Skipping {sym} — {cap_reason}")
                if notify_rejection_cb:
                    await notify_rejection_cb(sym, sig, cap_reason, cand=cand)
                results_by_idx[idx] = {"symbol": sym, "status": "skipped", "reason": cap_reason}
                continue

        if cand.get("is_btc_continuation_trail") and not is_same_dir_cont:
            logger.info(f"Skipping {sym} — BTC continuation trail signal skipped because open position closed.")
            results_by_idx[idx] = {"symbol": sym, "status": "skipped", "reason": "BTC continuation open position already closed"}
            continue

        blocked_acc_names = list(slot_info.get("blocked_accounts") or [])
        if is_same_dir_cont and blocked_acc_names:
            blocked_acc_names = [b for b in blocked_acc_names if b not in pr["cont_acc_names"]]

        scope_key = "comm" if pr["is_comm_slot"] else "crypto"
        slot_cap = pr["slot_cap"]
        acc_at_risk_map = slot_info.get("account_at_risk_counts") or {}
        if (not is_btc_symbol(sym)) and configured_accs and acc_at_risk_map:
            blocked_set = set(blocked_acc_names)
            for acc_o in configured_accs:
                aname = acc_o.name
                if aname in blocked_set:
                    continue
                if is_same_dir_cont and aname in pr["cont_acc_names"]:
                    continue
                eff_cnt = int(acc_at_risk_map.get(aname, 0) or 0) + virtual_extra_slots.get((aname, scope_key, cand_dir), 0)
                if eff_cnt >= slot_cap:
                    blocked_set.add(aname)
            blocked_acc_names = [b for b in [a.name for a in configured_accs] if b in blocked_set]

        if (not is_btc_symbol(sym)) and ((not is_same_dir_cont and not slot_info.get("allowed", True)) or (all_acc_names and all_acc_names.issubset(set(blocked_acc_names)))):
            basket_reason = slot_info.get("reason", f"Directional {cand_dir} slot limit reached")
            logger.info(f"Skipping {sym} — {basket_reason}")
            if notify_rejection_cb:
                await notify_rejection_cb(sym, sig, basket_reason, cand=cand)
            results_by_idx[idx] = {"symbol": sym, "status": "skipped", "reason": basket_reason}
            continue

        if not is_same_dir_cont and pr["has_active_all"]:
            dup_reason = f"Active trade or resting order already exists on Shark Exchange for {sym}."
            logger.info(f"Skipping {sym} — {dup_reason}")
            if notify_rejection_cb:
                await notify_rejection_cb(sym, sig, dup_reason, cand=cand)
            results_by_idx[idx] = {"symbol": sym, "status": "skipped", "reason": dup_reason}
            continue

        if is_shock_active and not pr["is_exempt_shock"] and not all_accs_cont:
            shock_crypto_reserved += 1
        if (not is_btc_symbol(sym)) and configured_accs:
            blocked_set_now = set(blocked_acc_names)
            for acc_o in configured_accs:
                aname = acc_o.name
                if aname not in blocked_set_now and aname not in pr["cont_acc_names"]:
                    vk = (aname, scope_key, cand_dir)
                    virtual_extra_slots[vk] = virtual_extra_slots.get(vk, 0) + 1

        eligible_tasks_meta.append((idx, cand, blocked_acc_names, pr["is_exempt_shock"]))

    # Phase 2B: Launch ALL eligible coins concurrently across ALL configured accounts simultaneously
    coin_conc = max(1, int(os.getenv("SAAS_COIN_CONCURRENCY", "6") or "6"))
    coin_sem = asyncio.Semaphore(coin_conc)

    async def _exec_one_coin(idx: int, cand: Dict[str, Any], blocked_acc_names: List[str], is_exempt_shock: bool):
        sym = cand["symbol"]
        sig = cand["signal"]
        stars = cand.get("aligned_count", 0)
        _a1, _ap = get_symbol_1h_adx_snapshot(sym)
        _e_adx = _a1 if _a1 is not None else (cand.get("entry_adx_1h") or cand.get("adx"))
        if cand.get("entry_adx_1h") is None and _e_adx is not None:
            cand["entry_adx_1h"] = _e_adx
        if "is_choppy_entry" not in cand:
            cand["is_choppy_entry"] = is_choppy_adx_regime(adx1=_a1, adx1_prev=_ap, entry_adx=_e_adx)

        async with coin_sem:
            try:
                from indicators import FULL_TRAIL_DEFAULT_TARGET_R
                cand_tr = float(cand.get("target_r") or 0.0)
                if cand_tr <= 0 and float(cand.get("entry") or 0) > 0 and float(cand.get("sl") or 0) > 0 and float(cand["entry"]) != float(cand["sl"]) and float(cand.get("tp1") or 0) > 0:
                    cand_tr = round(abs(float(cand["tp1"]) - float(cand["entry"])) / abs(float(cand["entry"]) - float(cand["sl"])), 2)
                if cand_tr <= 0:
                    cand_tr = FULL_TRAIL_DEFAULT_TARGET_R
                shark_res = await executor.execute_signal_trade(
                    session,
                    sym,
                    sig,
                    cand["entry"],
                    cand["sl"],
                    cand["tp1"],
                    cand.get("tp2"),
                    aligned_count=stars,
                    adx=cand.get("entry_adx_1h") or cand.get("adx"),
                    force_market=bool(cand.get("force_market", False)),
                    preserve_tp=bool(cand.get("is_btc_3m_scalp")),
                    skip_accounts=blocked_acc_names,
                    is_choppy=cand.get("is_choppy_entry"),
                    target_r=cand_tr,
                    full_trail_mode=bool(cand.get("full_trail_mode", True)),
                    trail_trigger_r=float(cand.get("trail_trigger_r") or 1.25),
                    trail_lock_r=float(cand.get("trail_lock_r") or 1.02),
                    trail_gap_r=float(cand.get("trail_gap_r") or 0.0),
                    auto_be_r=cand.get("auto_be_r"),
                    tf_label=str(cand.get("tf_label") or ""),
                    unique_key=str(cand.get("unique_key") or ""),
                    is_runaway_chase=bool(cand.get("is_runaway_chase", False)),
                )
            except Exception as e_exec:
                logger.error(f"Unhandled exception executing {sym} [{sig}]: {e_exec}", exc_info=True)
                return idx, cand, {"status": "error", "reason": str(e_exec), "__exception__": True}
        return idx, cand, shark_res

    from saas_db import get_saas_db
    with get_saas_db().batch_writes():
        exec_outcomes = await asyncio.gather(
            *[_exec_one_coin(idx, c, b_accs, ex_sh) for idx, c, b_accs, ex_sh in eligible_tasks_meta]
        )

    for idx, cand, shark_res in exec_outcomes:
        sym = cand["symbol"]
        sig = cand["signal"]
        if isinstance(shark_res, dict) and shark_res.get("__exception__"):
            if notify_rejection_cb:
                await notify_rejection_cb(sym, sig, f"Broker Exception: {shark_res.get('reason')}", cand=cand)
            results_by_idx[idx] = {"symbol": sym, "status": "error", "reason": shark_res.get("reason")}
            continue

        results_by_idx[idx] = {"symbol": sym, **(shark_res if isinstance(shark_res, dict) else {"status": "unknown"})}
        if shark_res and shark_res.get("status") in ("success", "partial_success"):
            t_qty = shark_res.get("total_qty", 0)
            try:
                if not is_saas_web:
                    record_shark_order_state(
                        sym,
                        sig,
                        cand,
                        t_qty,
                        filled_immediately=bool(shark_res.get("filled_immediately")),
                        executed_res=shark_res,
                    )
                record_trade_activity_ts()
            except Exception as e_st:
                logger.debug(f"Non-fatal state update error for {sym}: {e_st}")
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
        elif shark_res and shark_res.get("status") in ("skipped", "error"):
            fail_reason = shark_res.get("reason", "Broker execution rejected")
            if shark_res.get("unsupported_contract"):
                if not is_saas_web:
                    try:
                        from state import update_trade_outcome, _make_key
                        st_k = _make_key(sym, cand.get("unique_key"), sig, cand.get("candle_ts"))
                        update_trade_outcome(st_k, "SIGNAL_ONLY_UNSUPPORTED")
                    except Exception:
                        pass
                logger.info(f"ℹ️ SIGNAL-ONLY (NOT LISTED ON SHARK): {sym} [{sig}] — {fail_reason}")
            else:
                if shark_res.get("status") == "error" and not is_saas_web:
                    try:
                        from state import update_trade_outcome, release_unfilled_cooldowns, _make_key
                        st_k = _make_key(sym, cand.get("unique_key"), sig, cand.get("candle_ts"))
                        update_trade_outcome(st_k, "REJECTED_EXCHANGE")
                        release_unfilled_cooldowns(sym)
                    except Exception:
                        pass
                if notify_rejection_cb:
                    await notify_rejection_cb(sym, sig, f"Shark Broker: {fail_reason}", cand=cand)

    return [results_by_idx[i] for i in sorted(results_by_idx)]


signal_worker = SignalFanoutWorker()
