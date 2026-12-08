"""
billing.py — Subscription Billing & Webhook Handler (Razorpay India: UPI, Cards & NetBanking in INR + Manual UPI).

Handles:
- Plan catalog (INR only)
- Razorpay Payment Link checkout creation (UPI, Debit/Credit Cards, NetBanking)
- Cryptographic webhook signature verification
- Idempotent subscription activation & renewal in saas_db
"""

import os
import hmac
import time
import json
import hashlib
import logging
from typing import Any, Dict, Optional, Tuple

import aiohttp

from saas_db import PLAN_ENTITLEMENTS, get_saas_db

logger = logging.getLogger("billing")


def get_billing_capabilities() -> Dict[str, Any]:
    rzp_ready = bool(os.getenv("RAZORPAY_KEY_ID") and os.getenv("RAZORPAY_KEY_SECRET"))
    return {
        "razorpay": rzp_ready,
        "manual_upi": True,
        "upi_id": os.getenv("MERCHANT_UPI_ID", ""),
        "currency": "INR",
        "methods": ["UPI", "Cards", "NetBanking"],
    }


def verify_razorpay_signature(raw_body: bytes, signature_header: str, secret: Optional[str] = None) -> bool:
    sec = (secret if secret is not None else os.getenv("RAZORPAY_WEBHOOK_SECRET", "")).strip()
    if not sec or not signature_header:
        return False
    expected = hmac.new(sec.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.strip())


async def create_checkout_link(
    session: aiohttp.ClientSession,
    user: Dict[str, Any],
    plan_code: str,
    provider: str = "razorpay",
    base_url: str = "",
    coupon_code: str = "",
) -> Dict[str, Any]:
    if plan_code not in PLAN_ENTITLEMENTS or plan_code in ("free_trial", "unpaid"):
        return {"ok": False, "error": f"Invalid purchasable plan: {plan_code}"}
    meta = PLAN_ENTITLEMENTS[plan_code]
    prov = (provider or "razorpay").strip().lower()
    if prov != "razorpay":
        return {
            "ok": False,
            "error": f"Unsupported payment provider '{prov}'. Only Razorpay India (INR: UPI / Cards / NetBanking) is enabled.",
        }
    db = get_saas_db()
    original_inr = int(round(float(meta["price_inr"])))
    discount_inr = 0
    final_inr = original_inr
    norm_coupon = ""
    if (coupon_code or "").strip():
        cpn_eval = db.validate_coupon_for_user(coupon_code, user["id"], plan_code)
        if not cpn_eval.get("valid"):
            return {"ok": False, "error": cpn_eval.get("error", "Invalid coupon code.")}
        norm_coupon = str(cpn_eval["code"])
        discount_inr = int(cpn_eval["discount_inr"])
        final_inr = int(cpn_eval["final_inr"])

    # 100% Free coupon redemption -> instant activation with zero payment gateway step
    if final_inr == 0 and norm_coupon:
        free_ref = f"cpn_{norm_coupon}_{user['id']}_{int(time.time() * 1000)}"
        claimed = db.claim_coupon_redemption(norm_coupon, user["id"], plan_code, reference_id=free_ref)
        if not claimed:
            return {"ok": False, "error": "Coupon could not be redeemed (usage limit reached or already used)."}
        db.record_payment_event_if_new(
            provider="coupon",
            event_id=free_ref,
            status="coupon.redeemed_100pct",
            user_id=int(user["id"]),
            plan_code=plan_code,
            amount_minor=0,
            currency="INR",
            raw_payload=json.dumps({"coupon_code": norm_coupon, "original_inr": original_inr, "discount_inr": discount_inr}),
        )
        act_res = activate_subscription_for_payment(
            user_id=int(user["id"]),
            plan_code=plan_code,
            provider="coupon",
            reference_id=free_ref,
            event_id=free_ref,
            amount_minor=0,
            currency="INR",
            coupon_code=norm_coupon,
            source=f"coupon:{norm_coupon}",
        )
        return {
            "ok": True,
            "provider": "coupon",
            "activated_immediately": True,
            "free_by_coupon": True,
            "coupon_code": norm_coupon,
            "original_inr": original_inr,
            "discount_inr": discount_inr,
            "final_inr": 0,
            "plan_code": plan_code,
            "reference_id": free_ref,
            "subscription": act_res.get("subscription"),
        }

    clean_base = (os.getenv("PUBLIC_BASE_URL", "").strip() or base_url).rstrip("/")
    discounted_plan_meta = {
        **meta,
        "original_price_inr": original_inr,
        "discount_inr": discount_inr,
        "price_inr": final_inr,
        "coupon_code": norm_coupon,
    }

    key_id = (os.getenv("RAZORPAY_KEY_ID") or "").strip()
    key_sec = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    if not key_id or not key_sec:
        upi_ref = f"upi_{user['id']}_{int(time.time() * 1000)}"
        db.create_checkout_session(
            user_id=user["id"],
            plan_code=plan_code,
            provider="manual_upi",
            reference_id=upi_ref,
            checkout_url="",
            amount_minor=max(100, int(final_inr * 100)),
            currency="INR",
            coupon_code=norm_coupon,
            discount_inr=discount_inr,
        )
        return {
            "ok": False,
            "mode": "manual_fallback",
            "reference_id": upi_ref,
            "error": "Razorpay keys not configured yet. Pay via Direct UPI above or ask Admin for instant activation.",
            "plan": discounted_plan_meta,
            "coupon_code": norm_coupon,
            "original_inr": original_inr,
            "discount_inr": discount_inr,
            "final_inr": final_inr,
        }
    amount_paise = max(100, int(final_inr * 100))
    desc = f"AlphaSniper {meta['name']}" + (f" (Coupon {norm_coupon}: -₹{discount_inr})" if norm_coupon else "")
    payload: Dict[str, Any] = {
        "amount": amount_paise,
        "currency": "INR",
        "accept_partial": False,
        "description": desc[:250],
        "customer": {
            "name": user.get("full_name") or f"User {user['id']}",
            "email": user.get("email") or f"user{user['id']}@alphasniper.in",
        },
        "notify": {"sms": False, "email": bool(user.get("email"))},
        "notes": {
            "user_id": str(user["id"]),
            "plan_code": plan_code,
            "coupon_code": norm_coupon,
            "discount_inr": str(discount_inr),
        },
    }
    if clean_base:
        payload["callback_url"] = f"{clean_base}/portal?payment=success"
        payload["callback_method"] = "get"
    auth = aiohttp.BasicAuth(key_id, key_sec)
    async with session.post(
        "https://api.razorpay.com/v1/payment_links",
        auth=auth,
        json=payload,
        timeout=aiohttp.ClientTimeout(total=12),
    ) as resp:
        data = await resp.json()
        if resp.status in (200, 201) and data.get("short_url"):
            ref_id = str(data.get("id") or "")
            if ref_id:
                db.create_checkout_session(
                    user_id=user["id"],
                    plan_code=plan_code,
                    provider="razorpay",
                    reference_id=ref_id,
                    checkout_url=data["short_url"],
                    amount_minor=amount_paise,
                    currency="INR",
                    coupon_code=norm_coupon,
                    discount_inr=discount_inr,
                )
            return {
                "ok": True,
                "provider": "razorpay",
                "checkout_url": data["short_url"],
                "reference_id": ref_id,
                "coupon_code": norm_coupon,
                "original_inr": original_inr,
                "discount_inr": discount_inr,
                "final_inr": final_inr,
            }
        return {"ok": False, "provider": "razorpay", "error": str(data)}


def activate_subscription_for_payment(
    user_id: int,
    plan_code: str,
    provider: str,
    reference_id: str = "",
    event_id: str = "",
    provider_customer_id: str = "",
    amount_minor: int = 0,
    currency: str = "INR",
    coupon_code: str = "",
    source: str = "webhook",
) -> Dict[str, Any]:
    """
    Atomically activates a paid subscription once even if both webhook and background poller fire.
    """
    db = get_saas_db()
    resolved_coupon = (coupon_code or "").strip()
    if reference_id:
        existing_cs = db.get_checkout_session(reference_id)
        if existing_cs is not None:
            if not resolved_coupon:
                resolved_coupon = (existing_cs.get("coupon_code") or "").strip()
            claimed = db.claim_pending_checkout_activation(reference_id)
            if claimed is None:
                return {"status": "already_activated", "reference_id": reference_id, "user_id": user_id, "plan_code": plan_code}

    if resolved_coupon and provider != "coupon":
        db.claim_coupon_redemption(resolved_coupon, int(user_id), plan_code, reference_id=reference_id or event_id)

    sub = db.set_subscription(
        user_id=user_id,
        plan_code=plan_code,
        status="active",
        provider=provider,
        provider_customer_id=provider_customer_id,
        provider_sub_id=reference_id or event_id,
    )
    ref_label = event_id or reference_id or source
    cpn_note = f", coupon={resolved_coupon}" if resolved_coupon else ""
    db.log_audit(user_id, "billing", "active", f"Activated {plan_code} via {provider} ({source}: {ref_label}{cpn_note})")
    return {"status": "activated", "user_id": int(user_id), "plan_code": plan_code, "reference_id": reference_id, "coupon_code": resolved_coupon, "subscription": sub}


async def _post_telegram_bot_dm(bot_token: str, chat_id: str, html_msg: str) -> Tuple[bool, str]:
    """Delivers a single Telegram Bot API HTML DM without long multi-second retry stalls."""
    tok = (bot_token or "").strip()
    cid = str(chat_id or "").strip()
    if not tok or not cid:
        return False, "missing_token_or_chat"
    url = f"https://api.telegram.org/bot{tok}/sendMessage"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                url,
                json={
                    "chat_id": cid,
                    "text": html_msg,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                raw_txt = await resp.text()
                try:
                    data = json.loads(raw_txt) if raw_txt else {}
                except Exception:
                    data = {}
                if resp.status == 200 and data.get("ok"):
                    return True, "ok"
                desc = data.get("description") or raw_txt[:160] or f"HTTP {resp.status}"
                return False, desc
    except Exception as e_api:
        return False, str(e_api)


async def send_saas_telegram_dm(chat_id: str, html_msg: str) -> Tuple[bool, str]:
    """
    Sends a Telegram DM to a SaaS customer preferring @Alpha_Crypto_SignalBot (FILTER_BOT_TOKEN)
    and falling back to TELEGRAM_BOT_TOKEN (Main Bot) if unavailable or rejected.
    """
    cid = str(chat_id or "").strip()
    if not cid or not html_msg:
        return False, "missing_chat_or_message"

    try:
        import config as _cfg
        cfg_filter = getattr(_cfg, "FILTER_BOT_TOKEN", "") or ""
        cfg_main = getattr(_cfg, "TELEGRAM_BOT_TOKEN", "") or ""
    except Exception:
        cfg_filter = ""
        cfg_main = ""

    filter_tok = (os.getenv("FILTER_BOT_TOKEN") or cfg_filter).strip()
    main_tok = (os.getenv("TELEGRAM_BOT_TOKEN") or cfg_main).strip()

    candidates = []
    if filter_tok:
        candidates.append(("filter_bot", filter_tok))
    if main_tok and main_tok != filter_tok:
        candidates.append(("main_bot", main_tok))

    if not candidates:
        return False, "no_bot_token_configured"

    last_err = "delivery_failed"
    for label, tok in candidates:
        ok, detail = await _post_telegram_bot_dm(tok, cid, html_msg)
        if ok:
            return True, label
        last_err = f"{label}: {detail}"
        logger.warning(f"Telegram DM via {label} failed for chat {cid}: {detail}")
    return False, last_err


async def notify_plan_activated_telegram(user_id: int, plan_code: str) -> None:
    """Sends 1-time confirmation to customer's linked Telegram DM with automatic setup link."""
    db = get_saas_db()
    user = db.get_user_by_id(int(user_id))
    if not user:
        return
    tg_cid = (user.get("telegram_chat_id") or "").strip()
    if not tg_cid:
        return
    meta = PLAN_ENTITLEMENTS.get(plan_code, {})
    plan_name = meta.get("name", plan_code)
    is_auto = bool(meta.get("autotrade"))
    base_url = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    portal_url = f"{base_url}/portal?payment=success" if base_url else "/portal"
    next_msg = (
        f"🔗 <b>Next Step (Automatic Setup):</b>\n"
        f"Open {portal_url} — your Shark Exchange API setup screen unlocks automatically so 10x / 4% auto-trading starts right away!"
        if is_auto
        else f"📡 <b>Signals Active:</b>\nOpen @Alpha_Crypto_SignalBot and tap /filter to customize your pairs & alerts ({portal_url})."
    )
    msg = (
        f"✅ <b>PAYMENT VERIFIED — PLAN ACTIVATED!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📦 <b>Plan:</b> {plan_name}\n"
        f"⏳ <b>Duration:</b> {meta.get('duration_days', 30)} days\n\n"
        f"{next_msg}"
    )
    try:
        ok_tg, tg_reason = await send_saas_telegram_dm(tg_cid, msg)
        if not ok_tg:
            logger.debug(f"Could not send activation notice to {tg_cid}: {tg_reason}")
    except Exception as e_tg:
        logger.debug(f"Could not send activation notice to {tg_cid}: {e_tg}")


async def verify_checkout_session_status(
    session: aiohttp.ClientSession,
    checkout_row: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Background verification fallback: queries Razorpay directly for a pending checkout session
    and activates the plan automatically if payment succeeded.
    """
    db = get_saas_db()
    prov = (checkout_row.get("provider") or "").strip().lower()
    ref_id = (checkout_row.get("reference_id") or "").strip()
    uid = int(checkout_row["user_id"])
    plan_code = str(checkout_row["plan_code"])

    if not ref_id or checkout_row.get("status") != "pending":
        return {"status": checkout_row.get("status", "unknown")}

    if prov != "razorpay":
        return {"status": "unsupported_provider", "provider": prov}

    key_id = (os.getenv("RAZORPAY_KEY_ID") or "").strip()
    key_sec = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    if not key_id or not key_sec:
        return {"status": "pending", "reason": "razorpay keys not configured"}
    async with session.get(
        f"https://api.razorpay.com/v1/payment_links/{ref_id}",
        auth=aiohttp.BasicAuth(key_id, key_sec),
        timeout=aiohttp.ClientTimeout(total=10),
    ) as resp:
        if resp.status != 200:
            return {"status": "pending", "http_status": resp.status}
        data = await resp.json()
    p_status = str(data.get("status") or "").lower()
    if p_status == "paid":
        db.record_payment_event_if_new(
            provider="razorpay",
            event_id=f"poll_rzp_{ref_id}",
            status="payment_link.paid",
            user_id=uid,
            plan_code=plan_code,
            amount_minor=int(data.get("amount_paid") or checkout_row.get("amount_minor") or 0),
            currency=str(data.get("currency") or "INR").upper(),
            raw_payload=json.dumps(data)[:4000],
        )
        return activate_subscription_for_payment(
            user_id=uid,
            plan_code=plan_code,
            provider="razorpay",
            reference_id=ref_id,
            event_id=f"poll_rzp_{ref_id}",
            source="background_poller",
        )
    if p_status in ("expired", "cancelled"):
        db.mark_checkout_session_status(ref_id, p_status)
        return {"status": p_status, "reference_id": ref_id}
    return {"status": "pending", "provider_status": p_status}


def process_webhook_event(
    provider: str,
    headers: Dict[str, str],
    raw_body: bytes,
    secret_override: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """
    Verifies Razorpay webhook HMAC signature, enforces idempotency via event_id,
    and updates user's subscription entitlement atomically.
    """
    prov = (provider or "").strip().lower()
    lower_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}

    if prov != "razorpay":
        return 400, {"error": f"Unsupported billing provider: {prov}. Only razorpay (INR) is enabled."}

    sig = lower_headers.get("x-razorpay-signature", "")
    if not verify_razorpay_signature(raw_body, sig, secret=secret_override):
        return 401, {"error": "Invalid Razorpay signature"}

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return 400, {"error": "Invalid JSON payload"}

    event_name = str(payload.get("event") or payload.get("type") or "").lower()
    event_id = str(payload.get("id") or lower_headers.get("x-razorpay-event-id") or "")
    pl_entity = payload.get("payload", {}).get("payment_link", {}).get("entity", {})
    pay_entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
    sub_entity = payload.get("payload", {}).get("subscription", {}).get("entity", {})
    notes = pl_entity.get("notes") or pay_entity.get("notes") or sub_entity.get("notes") or {}
    if not event_id:
        event_id = f"rzp_{event_name}_{pay_entity.get('id') or pl_entity.get('id') or sub_entity.get('id') or int(time.time())}"
    user_id = int(notes["user_id"]) if str(notes.get("user_id", "")).isdigit() else None
    plan_code = str(notes.get("plan_code") or "")
    amount_minor = int(pay_entity.get("amount") or pl_entity.get("amount_paid") or 0)
    currency = str(pay_entity.get("currency") or "INR").upper()
    provider_sub_id = str(sub_entity.get("id") or pl_entity.get("id") or "")
    provider_cust_id = str(pay_entity.get("email") or "")
    is_activation = event_name in ("payment_link.paid", "payment.captured", "subscription.activated", "subscription.charged")
    is_cancellation = event_name in ("subscription.cancelled", "subscription.halted", "payment.failed")

    db = get_saas_db()
    is_new = db.record_payment_event_if_new(
        provider=prov,
        event_id=event_id,
        status=event_name or "received",
        user_id=user_id,
        plan_code=plan_code,
        amount_minor=amount_minor,
        currency=currency,
        raw_payload=raw_body.decode("utf-8", errors="replace"),
    )
    if not is_new:
        return 200, {"status": "duplicate_ignored", "event_id": event_id}

    if user_id and plan_code in PLAN_ENTITLEMENTS:
        if is_activation:
            act_res = activate_subscription_for_payment(
                user_id=user_id,
                plan_code=plan_code,
                provider=prov,
                reference_id=provider_sub_id,
                event_id=event_id,
                provider_customer_id=provider_cust_id,
                amount_minor=amount_minor,
                currency=currency,
                coupon_code=str(notes.get("coupon_code") or ""),
                source="webhook",
            )
            return 200, {
                "status": act_res["status"],
                "event_id": event_id,
                "user_id": user_id,
                "plan_code": plan_code,
                "subscription": act_res.get("subscription"),
            }
        if is_cancellation:
            sub = db.set_subscription(
                user_id=user_id,
                plan_code=plan_code,
                status="past_due",
                provider=prov,
                duration_days=0,
                provider_customer_id=provider_cust_id,
                provider_sub_id=provider_sub_id,
            )
            db.log_audit(user_id, "billing", "past_due", f"Subscription event {event_name} via {prov}")
            return 200, {"status": "updated", "event_id": event_id, "subscription": sub}

    return 200, {"status": "recorded", "event_id": event_id}
