"""
billing.py — Multi-provider Subscription Billing & Webhook Handler (Razorpay, Cashfree, Stripe, Manual).

Handles:
- Plan catalog (INR & USD)
- Payment checkout link / session creation
- Cryptographic webhook signature verification
- Idempotent subscription activation & renewal in saas_db
"""

import os
import hmac
import time
import json
import base64
import hashlib
import logging
from typing import Any, Dict, Optional, Tuple

import aiohttp

from saas_db import PLAN_ENTITLEMENTS, get_saas_db

logger = logging.getLogger("billing")


def get_billing_capabilities() -> Dict[str, Any]:
    rzp_ready = bool(os.getenv("RAZORPAY_KEY_ID") and os.getenv("RAZORPAY_KEY_SECRET"))
    stripe_ready = bool(os.getenv("STRIPE_SECRET_KEY"))
    cashfree_ready = bool(os.getenv("CASHFREE_APP_ID") and os.getenv("CASHFREE_SECRET_KEY"))
    return {
        "razorpay": rzp_ready,
        "stripe": stripe_ready,
        "cashfree": cashfree_ready,
        "manual_upi": True,
        "upi_id": os.getenv("MERCHANT_UPI_ID", ""),
    }


def verify_razorpay_signature(raw_body: bytes, signature_header: str, secret: Optional[str] = None) -> bool:
    sec = (secret if secret is not None else os.getenv("RAZORPAY_WEBHOOK_SECRET", "")).strip()
    if not sec or not signature_header:
        return False
    expected = hmac.new(sec.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.strip())


def verify_cashfree_signature(
    raw_body: bytes, timestamp_header: str, signature_header: str, secret: Optional[str] = None
) -> bool:
    sec = (secret if secret is not None else os.getenv("CASHFREE_WEBHOOK_SECRET") or os.getenv("CASHFREE_SECRET_KEY", "")).strip()
    if not sec or not timestamp_header or not signature_header:
        return False
    signed_payload = timestamp_header.encode("utf-8") + raw_body
    digest = hmac.new(sec.encode("utf-8"), signed_payload, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature_header.strip())


def verify_stripe_signature(
    raw_body: bytes, stripe_sig_header: str, secret: Optional[str] = None, tolerance_seconds: int = 300
) -> bool:
    sec = (secret if secret is not None else os.getenv("STRIPE_WEBHOOK_SECRET", "")).strip()
    if not sec or not stripe_sig_header:
        return False
    timestamp = None
    v1_sigs = []
    for item in stripe_sig_header.split(","):
        if "=" not in item:
            continue
        k, v = item.strip().split("=", 1)
        if k == "t":
            timestamp = v
        elif k == "v1":
            v1_sigs.append(v)
    if not timestamp or not v1_sigs:
        return False
    try:
        ts_int = int(timestamp)
    except ValueError:
        return False
    if abs(int(time.time()) - ts_int) > tolerance_seconds:
        return False
    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    expected = hmac.new(sec.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, sig) for sig in v1_sigs)


async def create_checkout_link(
    session: aiohttp.ClientSession,
    user: Dict[str, Any],
    plan_code: str,
    provider: str = "razorpay",
    base_url: str = "",
) -> Dict[str, Any]:
    if plan_code not in PLAN_ENTITLEMENTS or plan_code == "free_trial":
        return {"ok": False, "error": f"Invalid purchasable plan: {plan_code}"}
    meta = PLAN_ENTITLEMENTS[plan_code]
    prov = (provider or "razorpay").strip().lower()
    clean_base = (os.getenv("PUBLIC_BASE_URL", "").strip() or base_url).rstrip("/")

    if prov == "razorpay":
        key_id = (os.getenv("RAZORPAY_KEY_ID") or "").strip()
        key_sec = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
        if not key_id or not key_sec:
            return {
                "ok": False,
                "mode": "manual_fallback",
                "error": "Razorpay keys not configured yet. Ask admin to activate via Admin Grant or set RAZORPAY_KEY_ID/RAZORPAY_KEY_SECRET.",
                "plan": meta,
            }
        amount_paise = int(meta["price_inr"] * 100)
        payload: Dict[str, Any] = {
            "amount": amount_paise,
            "currency": "INR",
            "accept_partial": False,
            "description": f"AlphaSniper {meta['name']}",
            "customer": {
                "name": user.get("full_name") or f"User {user['id']}",
                "email": user.get("email") or f"user{user['id']}@alphasniper.in",
            },
            "notify": {"sms": False, "email": bool(user.get("email"))},
            "notes": {"user_id": str(user["id"]), "plan_code": plan_code},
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
                    get_saas_db().create_checkout_session(
                        user_id=user["id"],
                        plan_code=plan_code,
                        provider="razorpay",
                        reference_id=ref_id,
                        checkout_url=data["short_url"],
                        amount_minor=amount_paise,
                        currency="INR",
                    )
                return {"ok": True, "provider": "razorpay", "checkout_url": data["short_url"], "reference_id": ref_id}
            return {"ok": False, "provider": "razorpay", "error": str(data)}

    if prov == "stripe":
        sec_key = (os.getenv("STRIPE_SECRET_KEY") or "").strip()
        if not sec_key:
            return {
                "ok": False,
                "mode": "manual_fallback",
                "error": "Stripe key not configured yet. Set STRIPE_SECRET_KEY in environment.",
                "plan": meta,
            }
        amount_cents = int(meta["price_usd"] * 100)
        success_url = f"{clean_base}/portal?payment=success&session_id={{CHECKOUT_SESSION_ID}}" if clean_base else "https://example.com/success"
        cancel_url = f"{clean_base}/portal?payment=cancelled" if clean_base else "https://example.com/cancel"
        form = {
            "mode": "payment",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "line_items[0][price_data][currency]": "usd",
            "line_items[0][price_data][unit_amount]": str(amount_cents),
            "line_items[0][price_data][product_data][name]": f"AlphaSniper {meta['name']}",
            "line_items[0][quantity]": "1",
            "metadata[user_id]": str(user["id"]),
            "metadata[plan_code]": plan_code,
        }
        if user.get("email"):
            form["customer_email"] = user["email"]
        async with session.post(
            "https://api.stripe.com/v1/checkout/sessions",
            headers={"Authorization": f"Bearer {sec_key}"},
            data=form,
            timeout=aiohttp.ClientTimeout(total=12),
        ) as resp:
            data = await resp.json()
            if resp.status in (200, 201) and data.get("url"):
                ref_id = str(data.get("id") or "")
                if ref_id:
                    get_saas_db().create_checkout_session(
                        user_id=user["id"],
                        plan_code=plan_code,
                        provider="stripe",
                        reference_id=ref_id,
                        checkout_url=data["url"],
                        amount_minor=amount_cents,
                        currency="USD",
                    )
                return {"ok": True, "provider": "stripe", "checkout_url": data["url"], "reference_id": ref_id}
            return {"ok": False, "provider": "stripe", "error": str(data)}

    return {"ok": False, "error": f"Unsupported checkout provider: {prov}"}


def activate_subscription_for_payment(
    user_id: int,
    plan_code: str,
    provider: str,
    reference_id: str = "",
    event_id: str = "",
    provider_customer_id: str = "",
    amount_minor: int = 0,
    currency: str = "INR",
    source: str = "webhook",
) -> Dict[str, Any]:
    """
    Atomically activates a paid subscription once even if both webhook and background poller fire.
    """
    db = get_saas_db()
    if reference_id:
        existing_cs = db.get_checkout_session(reference_id)
        if existing_cs is not None:
            claimed = db.claim_pending_checkout_activation(reference_id)
            if claimed is None:
                return {"status": "already_activated", "reference_id": reference_id, "user_id": user_id, "plan_code": plan_code}

    sub = db.set_subscription(
        user_id=user_id,
        plan_code=plan_code,
        status="active",
        provider=provider,
        provider_customer_id=provider_customer_id,
        provider_sub_id=reference_id or event_id,
    )
    ref_label = event_id or reference_id or source
    db.log_audit(user_id, "billing", "active", f"Activated {plan_code} via {provider} ({source}: {ref_label})")
    return {"status": "activated", "user_id": int(user_id), "plan_code": plan_code, "reference_id": reference_id, "subscription": sub}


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
        f"Open {portal_url} — your Shark Exchange API setup screen unlocks automatically so 10x / 2% auto-trading starts right away!"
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
        from telegram_bot import send_text_to_chat
        await send_text_to_chat(tg_cid, msg)
    except Exception as e_tg:
        logger.debug(f"Could not send activation notice to {tg_cid}: {e_tg}")


async def verify_checkout_session_status(
    session: aiohttp.ClientSession,
    checkout_row: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Background verification fallback: queries Razorpay / Stripe directly for a pending checkout session
    and activates the plan automatically if payment succeeded.
    """
    db = get_saas_db()
    prov = (checkout_row.get("provider") or "").strip().lower()
    ref_id = (checkout_row.get("reference_id") or "").strip()
    uid = int(checkout_row["user_id"])
    plan_code = str(checkout_row["plan_code"])

    if not ref_id or checkout_row.get("status") != "pending":
        return {"status": checkout_row.get("status", "unknown")}

    if prov == "razorpay":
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

    if prov == "stripe":
        sec_key = (os.getenv("STRIPE_SECRET_KEY") or "").strip()
        if not sec_key:
            return {"status": "pending", "reason": "stripe key not configured"}
        async with session.get(
            f"https://api.stripe.com/v1/checkout/sessions/{ref_id}",
            headers={"Authorization": f"Bearer {sec_key}"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                return {"status": "pending", "http_status": resp.status}
            data = await resp.json()
        pay_st = str(data.get("payment_status") or "").lower()
        sess_st = str(data.get("status") or "").lower()
        if pay_st == "paid" or (sess_st == "complete" and pay_st in ("paid", "no_payment_required")):
            db.record_payment_event_if_new(
                provider="stripe",
                event_id=f"poll_stripe_{ref_id}",
                status="checkout.session.completed",
                user_id=uid,
                plan_code=plan_code,
                amount_minor=int(data.get("amount_total") or checkout_row.get("amount_minor") or 0),
                currency=str(data.get("currency") or "USD").upper(),
                raw_payload=json.dumps(data)[:4000],
            )
            return activate_subscription_for_payment(
                user_id=uid,
                plan_code=plan_code,
                provider="stripe",
                reference_id=ref_id,
                event_id=f"poll_stripe_{ref_id}",
                provider_customer_id=str(data.get("customer") or ""),
                source="background_poller",
            )
        if sess_st == "expired":
            db.mark_checkout_session_status(ref_id, "expired")
            return {"status": "expired", "reference_id": ref_id}
        return {"status": "pending", "provider_status": f"{sess_st}/{pay_st}"}

    return {"status": "pending"}


def process_webhook_event(
    provider: str,
    headers: Dict[str, str],
    raw_body: bytes,
    secret_override: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """
    Verifies webhook cryptographic signature, enforces idempotency via event_id,
    and updates user's subscription entitlement atomically.
    """
    prov = (provider or "").strip().lower()
    lower_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}

    if prov == "razorpay":
        sig = lower_headers.get("x-razorpay-signature", "")
        if not verify_razorpay_signature(raw_body, sig, secret=secret_override):
            return 401, {"error": "Invalid Razorpay signature"}
    elif prov == "stripe":
        sig = lower_headers.get("stripe-signature", "")
        if not verify_stripe_signature(raw_body, sig, secret=secret_override):
            return 401, {"error": "Invalid Stripe signature"}
    elif prov == "cashfree":
        sig = lower_headers.get("x-webhook-signature", "")
        ts = lower_headers.get("x-webhook-timestamp", "")
        if not verify_cashfree_signature(raw_body, ts, sig, secret=secret_override):
            return 401, {"error": "Invalid Cashfree signature"}
    else:
        return 400, {"error": f"Unknown billing provider: {prov}"}

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return 400, {"error": "Invalid JSON payload"}

    event_name = str(payload.get("event") or payload.get("type") or "").lower()
    event_id = str(payload.get("id") or lower_headers.get("x-razorpay-event-id") or "")
    user_id = None
    plan_code = ""
    amount_minor = 0
    currency = "INR"
    provider_sub_id = ""
    provider_cust_id = ""
    is_activation = False
    is_cancellation = False

    if prov == "razorpay":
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
        if event_name in ("payment_link.paid", "payment.captured", "subscription.activated", "subscription.charged"):
            is_activation = True
        elif event_name in ("subscription.cancelled", "subscription.halted", "payment.failed"):
            is_cancellation = True

    elif prov == "stripe":
        obj = payload.get("data", {}).get("object", {})
        meta = obj.get("metadata") or {}
        if not event_id:
            event_id = f"stripe_{event_name}_{obj.get('id') or int(time.time())}"
        user_id = int(meta["user_id"]) if str(meta.get("user_id", "")).isdigit() else None
        plan_code = str(meta.get("plan_code") or "")
        amount_minor = int(obj.get("amount_total") or obj.get("amount_paid") or 0)
        currency = str(obj.get("currency") or "USD").upper()
        provider_sub_id = str(obj.get("subscription") or obj.get("id") or "")
        provider_cust_id = str(obj.get("customer") or "")
        if event_name in ("checkout.session.completed", "invoice.paid"):
            is_activation = True
        elif event_name in ("customer.subscription.deleted", "invoice.payment_failed"):
            is_cancellation = True

    elif prov == "cashfree":
        data = payload.get("data", {})
        order = data.get("order", {})
        tags = order.get("order_tags") or data.get("customer_details") or {}
        if not event_id:
            event_id = f"cf_{event_name}_{order.get('order_id') or int(time.time())}"
        user_id = int(tags["user_id"]) if str(tags.get("user_id", "")).isdigit() else None
        plan_code = str(tags.get("plan_code") or "")
        amount_minor = int(float(order.get("order_amount") or 0) * 100)
        currency = str(order.get("order_currency") or "INR").upper()
        provider_sub_id = str(order.get("order_id") or "")
        if "success" in event_name or event_name in ("payment_success_webhook",):
            is_activation = True
        elif "fail" in event_name or "cancel" in event_name:
            is_cancellation = True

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
