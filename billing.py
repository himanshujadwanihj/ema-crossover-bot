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


import asyncio
import hashlib
import hmac
import uuid

try:
    import razorpay  # type: ignore
except ImportError:
    razorpay = None


def get_billing_capabilities() -> Dict[str, Any]:
    rzp_key_id = (os.getenv("RAZORPAY_KEY_ID") or "").strip()
    rzp_sec = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    rzp_ready = bool(rzp_key_id and rzp_sec)
    return {
        "razorpay": rzp_ready,
        "key_id": rzp_key_id if rzp_ready else "",
        "manual_upi": not rzp_ready,
        "upi_id": "" if rzp_ready else os.getenv("MERCHANT_UPI_ID", ""),
        "currency": "INR",
        "methods": ["UPI", "Cards", "NetBanking"],
    }


def _get_razorpay_proxy_url() -> Optional[str]:
    explicit = (os.getenv("RAZORPAY_PROXY_URL") or "").strip()
    if explicit:
        return explicit
    try:
        from exchange_adapter import get_configured_proxy_url
        return get_configured_proxy_url()
    except Exception:
        return None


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
    proxy_url = _get_razorpay_proxy_url()
    post_kwargs: Dict[str, Any] = {
        "auth": auth,
        "json": payload,
        "timeout": aiohttp.ClientTimeout(total=12),
    }
    if proxy_url:
        post_kwargs["proxy"] = proxy_url
    async with session.post(
        "https://api.razorpay.com/v1/payment_links",
        **post_kwargs,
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
    if is_auto:
        accs = db.get_user_exchange_accounts(int(user_id), include_secrets=False)
        has_ok_acc = any(a.get("last_test_status") == "ok" and a.get("bot_enabled") for a in accs)
        if has_ok_acc:
            next_msg = (
                f"🚀 <b>Auto-Trading Resumed Immediately!</b>\n"
                f"Your existing Shark Exchange API key is already connected &amp; verified — no re-setup needed.\n"
                f"📊 Live portfolio &amp; positions: {portal_url}"
            )
        elif accs:
            next_msg = (
                f"🔌 <b>Next Step (1 Click):</b>\n"
                f"Your Shark Exchange key is saved — open {portal_url} (Setup tab) to resume or test connection!"
            )
        else:
            next_msg = (
                f"🔗 <b>Next Step (Automatic Setup):</b>\n"
                f"Open {portal_url} — your Shark Exchange API setup screen unlocks automatically so 10x / 4% auto-trading starts right away!"
            )
    else:
        next_msg = f"📡 <b>Signals Active:</b>\nOpen @Alpha_Crypto_SignalBot and tap /filter to customize your pairs & alerts ({portal_url})."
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


def verify_razorpay_checkout_signature(
    order_id: str,
    payment_id: str,
    signature: str,
    secret: Optional[str] = None,
) -> bool:
    """Verify Razorpay Standard Checkout HMAC-SHA256(order_id|payment_id, KEY_SECRET)."""
    sec = (secret if secret is not None else (os.getenv("RAZORPAY_KEY_SECRET") or "")).strip()
    oid = str(order_id or "").strip()
    pid = str(payment_id or "").strip()
    sig = str(signature or "").strip()
    if not (sec and oid and pid and sig):
        return False
    expected = hmac.new(sec.encode("utf-8"), f"{oid}|{pid}".encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


def _is_razorpay_auth_error(exc: Exception) -> bool:
    status_code = getattr(exc, "status_code", None)
    if status_code == 401:
        return True
    msg = str(exc or "").lower()
    return any(tok in msg for tok in ("authentication failed", "unauthorized", "invalid api key", "invalid key"))


def _sdk_create_order_sync(key_id: str, key_sec: str, order_req: Dict[str, Any]) -> Dict[str, Any]:
    if razorpay is None:
        raise RuntimeError("razorpay SDK is not installed on the server.")
    proxy_url = _get_razorpay_proxy_url()
    if proxy_url:
        import requests
        sess = requests.Session()
        sess.proxies = {"http": proxy_url, "https": proxy_url}
        client = razorpay.Client(session=sess, auth=(key_id, key_sec))
    else:
        client = razorpay.Client(auth=(key_id, key_sec))
    return client.order.create(data=order_req)


async def create_razorpay_order(
    user_id: int,
    plan_code: str = "",
    coupon_code: str = "",
    amount_paise: Optional[int] = None,
    currency: str = "INR",
    receipt: str = "",
    customer_email: str = "",
) -> Tuple[int, Dict[str, Any]]:
    """
    Create a Razorpay Order (POST /v1/orders) via official Razorpay SDK for Standard Web Checkout.
    Supports authenticated plan/coupon pricing and explicit amount (>= 100 paise) validation.
    """
    db = get_saas_db()
    plan_clean = str(plan_code or "").strip()
    curr = str(currency or "INR").strip().upper() or "INR"
    base_inr = 0
    discount_inr = 0
    final_inr = 0
    resolved_coupon = ""
    amt_paise = 0

    if plan_clean:
        plan = PLAN_ENTITLEMENTS.get(plan_clean)
        if not plan or int(plan.get("price_inr", 0) or 0) <= 0:
            return 400, {"ok": False, "error": f"Paid plan '{plan_clean}' not found."}
        base_inr = int(plan["price_inr"])
        final_inr = base_inr
        if (coupon_code or "").strip():
            ev = db.validate_coupon_for_user(coupon_code, int(user_id), plan_clean)
            if not ev.get("valid"):
                return 400, {"ok": False, "error": ev.get("error") or "Invalid or expired coupon code."}
            discount_inr = int(ev.get("discount_inr", 0))
            final_inr = int(ev.get("final_inr", max(0, base_inr - discount_inr)))
            resolved_coupon = str(ev.get("code") or "")
        if final_inr <= 0:
            ref_id = f"cpn_{resolved_coupon or 'free'}_{int(user_id)}_{int(time.time() * 1000)}"
            if resolved_coupon:
                claimed = db.claim_coupon_redemption(resolved_coupon, int(user_id), plan_clean, reference_id=ref_id)
                if not claimed:
                    return 400, {"ok": False, "error": "Coupon could not be redeemed (usage limit reached or already used)."}
                db.record_payment_event_if_new(
                    provider="coupon",
                    event_id=ref_id,
                    status="coupon.redeemed_100pct",
                    user_id=int(user_id),
                    plan_code=plan_clean,
                    amount_minor=0,
                    currency=curr,
                    raw_payload=json.dumps({"coupon_code": resolved_coupon, "original_inr": base_inr, "discount_inr": discount_inr}),
                )
            activate_subscription_for_payment(
                user_id=int(user_id),
                plan_code=plan_clean,
                provider="coupon",
                reference_id=ref_id,
                event_id=ref_id,
                amount_minor=0,
                currency=curr,
                coupon_code=resolved_coupon,
                source=f"coupon:{resolved_coupon or 'free'}",
            )
            await notify_plan_activated_telegram(int(user_id), plan_clean)
            return 200, {
                "ok": True,
                "mode": "coupon_free",
                "activated_immediately": True,
                "plan_code": plan_clean,
                "coupon_code": resolved_coupon,
                "base_inr": base_inr,
                "discount_inr": discount_inr,
                "final_inr": 0,
                "amount": 0,
                "currency": curr,
                "entitlements": db.get_entitlements(int(user_id)),
            }
        amt_paise = final_inr * 100
        if amount_paise is not None and not isinstance(amount_paise, bool):
            try:
                if int(amount_paise) < 100:
                    return 400, {"ok": False, "error": "Minimum order amount is 100 paise (INR 1.00)."}
            except (TypeError, ValueError):
                return 400, {"ok": False, "error": "Invalid order amount."}
    else:
        if amount_paise is None or isinstance(amount_paise, bool):
            return 400, {"ok": False, "error": "Order amount (in paise) or plan_code is required."}
        try:
            amt_paise = int(amount_paise)
        except (TypeError, ValueError):
            return 400, {"ok": False, "error": "Order amount must be an integer in paise."}
        if amt_paise < 100:
            return 400, {"ok": False, "error": "Minimum order amount is 100 paise (INR 1.00)."}
        base_inr = amt_paise // 100
        final_inr = base_inr

    key_id = (os.getenv("RAZORPAY_KEY_ID") or "").strip()
    key_sec = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    if not key_id or not key_sec:
        return 401, {"ok": False, "error": "Razorpay API credentials are not configured.", "code": "razorpay_auth_missing"}

    rcpt = str(receipt or f"as_{int(user_id)}_{int(time.time())}_{uuid.uuid4().hex[:6]}").strip()[:40]
    order_req: Dict[str, Any] = {
        "amount": int(amt_paise),
        "currency": curr,
        "receipt": rcpt,
        "payment_capture": 1,
        "notes": {
            "user_id": str(user_id),
            "plan_code": plan_clean or "custom",
            "coupon_code": resolved_coupon,
            "email": str(customer_email or "")[:120],
        },
    }

    try:
        order_res = await asyncio.to_thread(_sdk_create_order_sync, key_id, key_sec, order_req)
    except Exception as exc:
        logger.warning(f"Razorpay order creation failed for user {user_id}: {exc}")
        if _is_razorpay_auth_error(exc):
            return 401, {"ok": False, "error": "Razorpay authentication failed.", "code": "razorpay_auth_error"}
        return 500, {"ok": False, "error": f"Razorpay API error: {exc}", "code": "razorpay_api_error"}

    if not isinstance(order_res, dict) or not order_res.get("id"):
        return 500, {"ok": False, "error": "Razorpay Orders API returned an invalid response.", "code": "razorpay_api_error"}

    order_id = str(order_res["id"]).strip()
    persisted_plan = plan_clean
    db.create_checkout_session(
        user_id=int(user_id),
        plan_code=persisted_plan,
        provider="razorpay",
        reference_id=order_id,
        checkout_url="",
        amount_minor=int(order_res.get("amount", amt_paise)),
        currency=str(order_res.get("currency", curr)),
        coupon_code=resolved_coupon,
        discount_inr=discount_inr,
    )
    db.log_audit(
        int(user_id),
        "billing",
        "order_created",
        f"Created Razorpay order {order_id} for {plan_clean or 'custom'} ({int(amt_paise)} {curr}).",
    )
    return 200, {
        "ok": True,
        "mode": "standard_checkout",
        "order_id": order_id,
        "id": order_id,
        "amount": int(order_res.get("amount", amt_paise)),
        "currency": str(order_res.get("currency", curr)),
        "receipt": str(order_res.get("receipt", rcpt)),
        "key_id": key_id,
        "plan_code": plan_clean,
        "base_inr": base_inr,
        "discount_inr": discount_inr,
        "final_inr": final_inr,
        "coupon_code": resolved_coupon,
        "status": str(order_res.get("status", "created")),
    }


async def verify_razorpay_payment_and_activate(
    user_id: int,
    razorpay_order_id: str,
    razorpay_payment_id: str,
    razorpay_signature: str,
    plan_code: str = "",
    coupon_code: str = "",
) -> Tuple[int, Dict[str, Any]]:
    """Verify Razorpay Standard Checkout HMAC signature and activate user subscription idempotently."""
    oid = str(razorpay_order_id or "").strip()
    pid = str(razorpay_payment_id or "").strip()
    sig = str(razorpay_signature or "").strip()
    if not oid or not pid or not sig:
        return 400, {
            "ok": False,
            "verified": False,
            "error": "Missing required verification fields (razorpay_order_id, razorpay_payment_id, razorpay_signature).",
        }

    key_sec = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    if not key_sec:
        return 500, {"ok": False, "verified": False, "error": "Razorpay API secret is not configured on server."}

    db = get_saas_db()
    if not verify_razorpay_checkout_signature(oid, pid, sig, secret=key_sec):
        db.log_audit(
            int(user_id),
            "billing",
            "signature_failed",
            f"Razorpay payment signature verification failed for order {oid}, payment {pid}.",
        )
        return 400, {"ok": False, "verified": False, "error": "Invalid Razorpay payment signature."}

    sess = db.get_checkout_session(oid)
    if sess is not None and int(sess["user_id"]) != int(user_id):
        return 403, {"ok": False, "verified": False, "error": "Order does not belong to the authenticated account."}
    if sess is None:
        return 400, {"ok": False, "verified": False, "error": "Unknown checkout order session."}

    sess_plan = str(sess.get("plan_code") or "").strip()
    if not sess_plan or sess_plan not in PLAN_ENTITLEMENTS or sess_plan in ("free_trial", "unpaid"):
        return 400, {"ok": False, "verified": False, "error": "Order is not tied to a valid purchasable plan."}
    if plan_code and str(plan_code).strip() != sess_plan:
        return 400, {"ok": False, "verified": False, "error": "Plan mismatch with checkout order session."}

    resolved_plan = sess_plan
    resolved_coupon = str(sess.get("coupon_code") or coupon_code or "").strip()
    default_minor = int(PLAN_ENTITLEMENTS[resolved_plan].get("price_inr", 0) or 0) * 100
    amount_minor = int(sess.get("amount_minor") or default_minor)
    currency = str(sess.get("currency") or "INR")

    db.record_payment_event_if_new(
        provider="razorpay",
        event_id=f"rzp_verify_{pid}",
        status="verified",
        user_id=int(user_id),
        plan_code=resolved_plan,
        amount_minor=amount_minor,
        currency=currency,
        raw_payload=json.dumps({"razorpay_order_id": oid, "razorpay_payment_id": pid}),
    )
    act = activate_subscription_for_payment(
        user_id=int(user_id),
        plan_code=resolved_plan,
        provider="razorpay",
        reference_id=oid,
        event_id=pid,
        amount_minor=amount_minor,
        currency=currency,
        coupon_code=resolved_coupon,
        source="standard_checkout",
    )
    if act.get("status") == "activated":
        await notify_plan_activated_telegram(int(user_id), resolved_plan)

    return 200, {
        "ok": True,
        "verified": True,
        "status": act.get("status", "activated"),
        "order_id": oid,
        "payment_id": pid,
        "plan_code": resolved_plan,
        "entitlements": db.get_entitlements(int(user_id)),
    }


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
    proxy_url = _get_razorpay_proxy_url()
    get_kwargs: Dict[str, Any] = {
        "auth": aiohttp.BasicAuth(key_id, key_sec),
        "timeout": aiohttp.ClientTimeout(total=10),
    }
    if proxy_url:
        get_kwargs["proxy"] = proxy_url
    rzp_url = (
        f"https://api.razorpay.com/v1/orders/{ref_id}"
        if ref_id.startswith("order_")
        else f"https://api.razorpay.com/v1/payment_links/{ref_id}"
    )
    async with session.get(rzp_url, **get_kwargs) as resp:
        if resp.status != 200:
            return {"status": "pending", "http_status": resp.status}
        data = await resp.json()
    p_status = str(data.get("status") or "").lower()
    expected_minor = int(checkout_row.get("amount_minor") or 0)
    paid_minor = int(data.get("amount_paid") or expected_minor or 0)
    if p_status == "paid" and paid_minor >= expected_minor:
        if plan_code not in PLAN_ENTITLEMENTS or plan_code in ("free_trial", "unpaid"):
            return {"status": "skipped", "reason": "non_plan_order"}
        db.record_payment_event_if_new(
            provider="razorpay",
            event_id=f"poll_rzp_{ref_id}",
            status="payment_link.paid",
            user_id=uid,
            plan_code=plan_code,
            amount_minor=paid_minor,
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
    ord_entity = payload.get("payload", {}).get("order", {}).get("entity", {})
    pay_entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
    sub_entity = payload.get("payload", {}).get("subscription", {}).get("entity", {})
    notes = pl_entity.get("notes") or ord_entity.get("notes") or pay_entity.get("notes") or sub_entity.get("notes") or {}
    if not event_id:
        event_id = f"rzp_{event_name}_{pay_entity.get('id') or ord_entity.get('id') or pl_entity.get('id') or sub_entity.get('id') or int(time.time())}"
    user_id = int(notes["user_id"]) if str(notes.get("user_id", "")).isdigit() else None
    plan_code = str(notes.get("plan_code") or "")
    amount_minor = int(pay_entity.get("amount") or pl_entity.get("amount_paid") or 0)
    currency = str(pay_entity.get("currency") or "INR").upper()
    provider_sub_id = str(sub_entity.get("id") or ord_entity.get("id") or pl_entity.get("id") or pay_entity.get("order_id") or "")
    provider_cust_id = str(pay_entity.get("email") or "")
    is_activation = event_name in ("payment_link.paid", "payment.captured", "order.paid", "subscription.activated", "subscription.charged")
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
            sess_row = db.get_checkout_session(provider_sub_id) if provider_sub_id else None
            if sess_row:
                sess_plan = str(sess_row.get("plan_code") or "").strip()
                if not sess_plan or sess_plan not in PLAN_ENTITLEMENTS or sess_plan in ("free_trial", "unpaid"):
                    return 200, {"status": "ignored_non_plan_order", "event_id": event_id}
                if amount_minor and int(sess_row.get("amount_minor") or 0) > amount_minor:
                    return 400, {"error": "Paid amount is lower than order session amount.", "event_id": event_id}
                plan_code = sess_plan
            elif plan_code in ("free_trial", "unpaid"):
                return 200, {"status": "ignored_invalid_plan", "event_id": event_id}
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
