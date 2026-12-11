"""
billing.py — Subscription Billing & Webhook Handler (Razorpay India: UPI, Cards & NetBanking in INR + Manual UPI).

Handles:
- Plan catalog (INR only)
- Razorpay Payment Link checkout creation (UPI, Debit/Credit Cards, NetBanking)
- Cryptographic webhook signature verification
- Idempotent subscription activation & renewal in saas_db
"""

import os
import ssl
import hmac
import html
import time
import json
import uuid
import asyncio
import hashlib
import logging
import smtplib
from email.message import EmailMessage
from typing import Any, Dict, Optional, Tuple

import aiohttp

from saas_db import PLAN_ENTITLEMENTS, get_saas_db

logger = logging.getLogger("billing")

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
        db.create_checkout_session(
            user_id=int(user["id"]),
            plan_code=plan_code,
            provider="coupon",
            reference_id=free_ref,
            amount_minor=0,
            currency="INR",
            coupon_code=norm_coupon,
            discount_inr=discount_inr,
            status="paid",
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
            "receipt": db.get_payment_receipt_by_ref(free_ref, user_id=int(user["id"])),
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


def is_email_delivery_configured() -> bool:
    """True when either Resend API or SMTP credentials are configured."""
    return bool((os.getenv("RESEND_API_KEY") or "").strip() or (os.getenv("SMTP_HOST") or "").strip())


def _send_smtp_sync(smtp_host: str, smtp_port: int, smtp_user: str, smtp_pass: str, msg: EmailMessage) -> None:
    if smtp_port == 465:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10, context=context) as server:
            if smtp_user and smtp_pass:
                server.login(smtp_user, smtp_pass)
            server.send_message(msg)
    else:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
            server.starttls(context=ssl.create_default_context())
            if smtp_user and smtp_pass:
                server.login(smtp_user, smtp_pass)
            server.send_message(msg)


async def send_transactional_email(
    to_email: str,
    subject: str,
    text_body: str,
    html_body: str = "",
    log_label: str = "transactional",
) -> bool:
    """Shared Resend API -> SMTP fallback transactional email sender (plain text + optional HTML)."""
    dest = (to_email or "").strip()
    if "@" not in dest or not subject or not text_body:
        return False

    resend_key = (os.getenv("RESEND_API_KEY") or "").strip()
    if resend_key:
        from_addr = (os.getenv("RESEND_FROM") or os.getenv("SUPPORT_EMAIL") or "onboarding@resend.dev").strip()
        payload: Dict[str, Any] = {
            "from": from_addr,
            "to": [dest],
            "subject": subject,
            "text": text_body,
        }
        if html_body:
            payload["html"] = html_body
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status in (200, 201):
                        logger.info(f"{log_label} email sent via Resend to {dest}")
                        return True
                    err_txt = await resp.text()
                    logger.warning(f"Resend API failed ({resp.status}) for {dest} [{log_label}]: {err_txt[:200]}")
        except Exception as e_res:
            logger.warning(f"Resend request error for {dest} [{log_label}]: {e_res}")

    smtp_host = (os.getenv("SMTP_HOST") or "").strip()
    if smtp_host:
        try:
            smtp_port = int(os.getenv("SMTP_PORT", "587"))
            smtp_user = (os.getenv("SMTP_USER") or "").strip()
            smtp_pass = (os.getenv("SMTP_PASS") or "").strip()
            from_email = (os.getenv("SMTP_FROM") or smtp_user or os.getenv("SUPPORT_EMAIL") or "noreply@alphasniper.app").strip()
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = from_email
            msg["To"] = dest
            msg.set_content(text_body, subtype="plain", charset="utf-8")
            if html_body:
                msg.add_alternative(html_body, subtype="html", charset="utf-8")
            await asyncio.to_thread(_send_smtp_sync, smtp_host, smtp_port, smtp_user, smtp_pass, msg)
            logger.info(f"{log_label} email sent via SMTP to {dest}")
            return True
        except Exception as e_smtp:
            logger.warning(f"SMTP {log_label} email error for {dest}: {e_smtp}")
    return False


def format_payment_provider_label(provider: str) -> str:
    p = (provider or "").strip().lower()
    if p == "razorpay":
        return "Razorpay India (UPI / Cards / NetBanking)"
    if p == "coupon":
        return "100% Promotional Coupon"
    if p == "manual_upi":
        return "Manual UPI (Admin Verified)"
    return (provider or "Online").replace("_", " ").title()


def _format_inr(amount: Any) -> str:
    try:
        val = int(round(float(amount or 0)))
    except Exception:
        val = 0
    return f"₹{val:,}"


def render_payment_receipt_text(receipt: Dict[str, Any]) -> str:
    biz_name = (os.getenv("BUSINESS_NAME") or "AlphaSniper").strip()
    support_email = (os.getenv("SUPPORT_EMAIL") or "dheeraj.jadwani@gmail.com").strip()
    support_phone = (os.getenv("SUPPORT_PHONE") or "8006223423").strip()
    base_url = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    billing_link = f"{base_url}/portal?tab=billing" if base_url else "/portal?tab=billing"

    lines = [
        f"{biz_name} — OFFICIAL PAYMENT RECEIPT",
        "=" * 44,
        f"Receipt No.   : {receipt.get('receipt_no', '-')}",
        f"Payment Date  : {receipt.get('paid_at_ist') or receipt.get('paid_at') or '-'}",
        f"Status        : {str(receipt.get('status') or 'PAID').upper()}",
        "",
        f"Customer      : {receipt.get('customer_name') or 'Customer'} ({receipt.get('customer_email') or '-'})",
        f"Plan          : {receipt.get('plan_name') or receipt.get('plan_code') or '-'} ({receipt.get('duration_days', 30)} days)",
        f"Valid Until   : {receipt.get('valid_until_ist') or receipt.get('valid_until') or 'Active'}",
        "",
        f"Base Price    : {_format_inr(receipt.get('base_inr'))}",
    ]
    if int(receipt.get("discount_inr") or 0) > 0 or receipt.get("coupon_code"):
        cpn = f" ({receipt.get('coupon_code')})" if receipt.get("coupon_code") else ""
        lines.append(f"Discount{cpn} : -{_format_inr(receipt.get('discount_inr'))}")
    lines.extend([
        f"Net Paid      : {_format_inr(receipt.get('final_inr'))} {receipt.get('currency') or 'INR'}",
        "",
        f"Payment Method: {format_payment_provider_label(receipt.get('provider', ''))}",
        f"Order / Ref ID: {receipt.get('reference_id') or '-'}",
    ])
    if receipt.get("payment_id") and receipt.get("payment_id") != receipt.get("reference_id"):
        lines.append(f"Payment ID    : {receipt.get('payment_id')}")
    lines.extend([
        "",
        f"View / Download PDF Receipt: {billing_link}",
        f"Need help? WhatsApp {support_phone} | Email {support_email}",
        f"— {biz_name}",
    ])
    return "\n".join(lines)


def render_payment_receipt_html(receipt: Dict[str, Any], printable: bool = True) -> str:
    """Render an official printable/email-safe HTML payment receipt."""
    biz_name = html.escape((os.getenv("BUSINESS_NAME") or "AlphaSniper").strip())
    support_email = html.escape((os.getenv("SUPPORT_EMAIL") or "dheeraj.jadwani@gmail.com").strip())
    support_phone = html.escape((os.getenv("SUPPORT_PHONE") or "8006223423").strip())
    base_url = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    billing_link = html.escape(f"{base_url}/portal?tab=billing" if base_url else "/portal?tab=billing")

    rec_no = html.escape(str(receipt.get("receipt_no") or "-"))
    paid_ist = html.escape(str(receipt.get("paid_at_ist") or receipt.get("paid_at") or "-"))
    valid_ist = html.escape(str(receipt.get("valid_until_ist") or receipt.get("valid_until") or "Active"))
    cust_name = html.escape(str(receipt.get("customer_name") or "Customer"))
    cust_email = html.escape(str(receipt.get("customer_email") or "-"))
    cust_tg = html.escape(str(receipt.get("customer_telegram") or ""))
    plan_name = html.escape(str(receipt.get("plan_name") or receipt.get("plan_code") or "-"))
    duration_days = int(receipt.get("duration_days") or 30)
    provider_label = html.escape(format_payment_provider_label(str(receipt.get("provider") or "")))
    ref_id = html.escape(str(receipt.get("reference_id") or "-"))
    pay_id = html.escape(str(receipt.get("payment_id") or ""))
    coupon_code = html.escape(str(receipt.get("coupon_code") or ""))
    currency = html.escape(str(receipt.get("currency") or "INR"))
    base_inr = _format_inr(receipt.get("base_inr"))
    discount_val = int(receipt.get("discount_inr") or 0)
    discount_inr = _format_inr(discount_val)
    final_inr = _format_inr(receipt.get("final_inr"))

    discount_row = ""
    if discount_val > 0 or coupon_code:
        cpn_tag = f" ({coupon_code})" if coupon_code else ""
        discount_row = (
            f"<tr><td style=\"padding:8px 0;color:#475569;\">Coupon Discount{cpn_tag}</td>"
            f"<td style=\"padding:8px 0;text-align:right;color:#059669;font-weight:700;\">-{discount_inr}</td></tr>"
        )
    pay_id_row = ""
    if pay_id and pay_id != ref_id:
        pay_id_row = (
            f"<tr><td style=\"padding:6px 0;color:#64748b;\">Payment ID</td>"
            f"<td style=\"padding:6px 0;text-align:right;font-family:monospace;color:#0f172a;\">{pay_id}</td></tr>"
        )
    tg_row = f"<div style=\"color:#475569;font-size:12px;\">Telegram ID: {cust_tg}</div>" if cust_tg else ""
    toolbar_html = (
        "<div class=\"no-print\" style=\"max-width:700px;margin:16px auto 0;display:flex;justify-content:flex-end;gap:10px;\">"
        "<button onclick=\"window.print()\" style=\"background:#0284c7;color:#fff;border:none;padding:10px 18px;border-radius:8px;"
        "font-weight:700;cursor:pointer;font-size:13px;\">Print / Save PDF</button>"
        "<button onclick=\"window.close()\" style=\"background:#e2e8f0;color:#0f172a;border:none;padding:10px 16px;border-radius:8px;"
        "font-weight:600;cursor:pointer;font-size:13px;\">Close</button>"
        "</div>"
        if printable
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{biz_name} Payment Receipt — {rec_no}</title>
<style>
  @media print {{
    body {{ background:#ffffff !important; padding:0 !important; }}
    .no-print {{ display:none !important; }}
    .receipt-sheet {{ box-shadow:none !important; border:1px solid #cbd5e1 !important; margin:0 !important; }}
  }}
</style>
</head>
<body style="margin:0;padding:24px 12px;background:#f1f5f9;font-family:system-ui,-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#0f172a;">
  {toolbar_html}
  <div class="receipt-sheet" style="max-width:700px;margin:16px auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;overflow:hidden;box-shadow:0 10px 30px rgba(15,23,42,0.08);">
    <div style="background:linear-gradient(135deg,#0f172a,#0369a1);color:#ffffff;padding:24px 28px;">
      <table style="width:100%;border-collapse:collapse;">
        <tr>
          <td>
            <div style="font-size:20px;font-weight:800;letter-spacing:0.3px;">{biz_name}</div>
            <div style="font-size:11px;letter-spacing:1.4px;text-transform:uppercase;color:#bae6fd;margin-top:4px;">Official Payment Receipt</div>
          </td>
          <td style="text-align:right;">
            <span style="display:inline-block;background:#10b981;color:#052e16;font-weight:800;font-size:11px;padding:4px 10px;border-radius:999px;letter-spacing:0.6px;">PAID</span>
            <div style="font-family:monospace;font-size:14px;font-weight:700;margin-top:8px;">{rec_no}</div>
            <div style="font-size:12px;color:#cbd5e1;margin-top:2px;">{paid_ist}</div>
          </td>
        </tr>
      </table>
    </div>
    <div style="padding:24px 28px;">
      <table style="width:100%;border-collapse:collapse;margin-bottom:20px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;">
        <tr>
          <td style="padding:14px 16px;vertical-align:top;width:50%;">
            <div style="font-size:11px;font-weight:700;text-transform:uppercase;color:#64748b;margin-bottom:4px;">Billed To</div>
            <div style="font-size:14px;font-weight:700;color:#0f172a;">{cust_name}</div>
            <div style="font-size:12px;color:#475569;">{cust_email}</div>
            {tg_row}
          </td>
          <td style="padding:14px 16px;vertical-align:top;width:50%;text-align:right;">
            <div style="font-size:11px;font-weight:700;text-transform:uppercase;color:#64748b;margin-bottom:4px;">Subscription Validity</div>
            <div style="font-size:14px;font-weight:700;color:#0f172a;">{plan_name}</div>
            <div style="font-size:12px;color:#475569;">{duration_days} Days Access</div>
            <div style="font-size:12px;color:#0369a1;font-weight:600;margin-top:2px;">Valid Until: {valid_ist}</div>
          </td>
        </tr>
      </table>
      <table style="width:100%;border-collapse:collapse;font-size:13px;border-top:1px solid #e2e8f0;border-bottom:1px solid #e2e8f0;margin-bottom:18px;">
        <tr>
          <td style="padding:10px 0;color:#475569;">{plan_name} ({duration_days} Days)</td>
          <td style="padding:10px 0;text-align:right;font-weight:600;color:#0f172a;">{base_inr}</td>
        </tr>
        {discount_row}
        <tr style="border-top:2px solid #cbd5e1;">
          <td style="padding:12px 0;font-size:15px;font-weight:800;color:#0f172a;">Total Amount Paid ({currency})</td>
          <td style="padding:12px 0;text-align:right;font-size:18px;font-weight:800;color:#0369a1;">{final_inr}</td>
        </tr>
      </table>
      <table style="width:100%;border-collapse:collapse;font-size:12px;margin-bottom:18px;">
        <tr>
          <td style="padding:6px 0;color:#64748b;">Payment Method</td>
          <td style="padding:6px 0;text-align:right;color:#0f172a;font-weight:600;">{provider_label}</td>
        </tr>
        <tr>
          <td style="padding:6px 0;color:#64748b;">Order / Reference ID</td>
          <td style="padding:6px 0;text-align:right;font-family:monospace;color:#0f172a;">{ref_id}</td>
        </tr>
        {pay_id_row}
      </table>
      <div style="text-align:center;margin-top:20px;padding-top:16px;border-top:1px dashed #cbd5e1;font-size:12px;color:#64748b;">
        <div style="margin-bottom:6px;">View full billing history anytime at <a href="{billing_link}" style="color:#0284c7;text-decoration:none;font-weight:600;">{biz_name} Billing Portal</a></div>
        <div>Support WhatsApp: <b>{support_phone}</b> &bull; Email: <b>{support_email}</b></div>
        <div style="font-size:11px;color:#94a3b8;margin-top:6px;">This is a computer-generated payment receipt and requires no physical signature.</div>
      </div>
    </div>
  </div>
</body>
</html>"""


async def send_payment_receipt_email(receipt: Dict[str, Any]) -> bool:
    """Send branded HTML + plain-text payment receipt email when email delivery is configured."""
    if not receipt or not is_email_delivery_configured():
        return False
    to_email = (receipt.get("customer_email") or "").strip()
    if "@" not in to_email:
        return False
    biz_name = (os.getenv("BUSINESS_NAME") or "AlphaSniper").strip()
    rec_no = str(receipt.get("receipt_no") or "").strip()
    plan_name = str(receipt.get("plan_name") or receipt.get("plan_code") or "Subscription").strip()
    subject = f"Payment Receipt {rec_no} — {biz_name} ({plan_name})"
    text_body = render_payment_receipt_text(receipt)
    html_body = render_payment_receipt_html(receipt, printable=False)
    return await send_transactional_email(
        to_email=to_email,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        log_label="payment_receipt",
    )


async def notify_plan_activated_telegram(
    user_id: int,
    plan_code: str,
    receipt: Optional[Dict[str, Any]] = None,
    reference_id: str = "",
) -> bool:
    """Sends 1-time confirmation + detailed payment receipt to customer's linked Telegram DM."""
    db = get_saas_db()
    user = db.get_user_by_id(int(user_id))
    if not user:
        return False
    tg_cid = (user.get("telegram_chat_id") or "").strip()
    if not tg_cid:
        return False

    rec = receipt
    if rec is None and reference_id:
        rec = db.get_payment_receipt_by_ref(reference_id, user_id=int(user_id))
    if rec is None:
        recent = db.get_user_payment_receipts(int(user_id), limit=1)
        if recent:
            rec = recent[0]

    meta = PLAN_ENTITLEMENTS.get(plan_code, {})
    plan_name = (rec or {}).get("plan_name") or meta.get("name", plan_code)
    duration_days = (rec or {}).get("duration_days") or meta.get("duration_days", 30)
    is_auto = bool(meta.get("autotrade"))
    base_url = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    portal_url = f"{base_url}/portal?payment=success" if base_url else "/portal"
    billing_url = f"{base_url}/portal?tab=billing&payment=success" if base_url else "/portal?tab=billing"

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
        next_msg = f"📡 <b>Signals Active:</b>\nOpen @Alpha_Crypto_SignalBot and tap /filter to customize your pairs &amp; alerts ({portal_url})."

    receipt_block = ""
    if rec:
        rec_no = html.escape(str(rec.get("receipt_no") or "-"))
        ref_id = html.escape(str(rec.get("reference_id") or reference_id or "-"))
        pay_id = html.escape(str(rec.get("payment_id") or ""))
        valid_ist = html.escape(str(rec.get("valid_until_ist") or rec.get("valid_until") or "Active"))
        paid_ist = html.escape(str(rec.get("paid_at_ist") or ""))
        base_inr = _format_inr(rec.get("base_inr"))
        disc_val = int(rec.get("discount_inr") or 0)
        final_inr = _format_inr(rec.get("final_inr"))
        cpn = html.escape(str(rec.get("coupon_code") or ""))

        lines = [f"🧾 <b>Receipt No.:</b> <code>{rec_no}</code>"]
        if paid_ist:
            lines.append(f"🕒 <b>Paid On:</b> {paid_ist}")
        lines.append(f"💵 <b>Plan Price:</b> {base_inr} INR")
        if disc_val > 0 or cpn:
            cpn_label = f" ({cpn})" if cpn else ""
            lines.append(f"🏷 <b>Discount{cpn_label}:</b> -{_format_inr(disc_val)} INR")
        lines.append(f"✅ <b>Amount Paid:</b> <b>{final_inr} {html.escape(str(rec.get('currency') or 'INR'))}</b>")
        lines.append(f"🪪 <b>Order / Ref ID:</b> <code>{ref_id}</code>")
        if pay_id and pay_id != ref_id:
            lines.append(f"💳 <b>Payment ID:</b> <code>{pay_id}</code>")
        lines.append(f"📅 <b>Valid Until:</b> {valid_ist}")
        lines.append(f"📄 <b>Download / Print PDF:</b> <a href=\"{billing_url}\">Open Portal → Billing</a>")
        receipt_block = "\n".join(lines) + "\n\n"

    msg = (
        f"🧾 <b>PAYMENT RECEIPT &amp; PLAN ACTIVATED!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📦 <b>Plan:</b> {html.escape(str(plan_name))}\n"
        f"⏳ <b>Duration:</b> {duration_days} days\n\n"
        f"{receipt_block}"
        f"{next_msg}"
    )
    try:
        ok_tg, tg_reason = await send_saas_telegram_dm(tg_cid, msg)
        if not ok_tg:
            logger.debug(f"Could not send activation notice to {tg_cid}: {tg_reason}")
        return bool(ok_tg)
    except Exception as e_tg:
        logger.debug(f"Could not send activation notice to {tg_cid}: {e_tg}")
        return False


async def deliver_payment_receipt(
    user_id: int,
    plan_code: str,
    reference_id: str = "",
    event_id: str = "",
    tg_notifier=None,
) -> Dict[str, Any]:
    """
    Deliver 1-time idempotent payment receipt across Telegram DM and Email (if configured).
    Safe against duplicate triggers from Razorpay webhook + browser verify + status poller.
    """
    db = get_saas_db()
    uid = int(user_id)
    receipt = None
    for candidate_ref in (reference_id, event_id):
        c_ref = (candidate_ref or "").strip()
        if c_ref:
            receipt = db.get_payment_receipt_by_ref(c_ref, user_id=uid)
            if receipt:
                break
    if receipt is None:
        recent = db.get_user_payment_receipts(uid, limit=1)
        if recent:
            receipt = recent[0]

    receipt_key = str((receipt or {}).get("receipt_no") or reference_id or event_id or f"u{uid}_{plan_code}")
    is_new = db.record_payment_event_if_new(
        provider="receipt",
        event_id=f"receipt_delivered_{receipt_key}",
        status="receipt.sent",
        user_id=uid,
        plan_code=plan_code,
        amount_minor=int((receipt or {}).get("final_inr") or 0) * 100,
        currency=str((receipt or {}).get("currency") or "INR"),
        raw_payload=json.dumps({
            "receipt_no": receipt_key,
            "reference_id": reference_id,
            "event_id": event_id,
        }),
    )
    if not is_new:
        return {
            "receipt": receipt,
            "telegram_sent": False,
            "email_sent": False,
            "deduplicated": True,
        }

    notifier = tg_notifier or notify_plan_activated_telegram
    tg_coro = notifier(uid, plan_code, receipt=receipt, reference_id=reference_id or event_id)
    email_coro = send_payment_receipt_email(receipt) if receipt else asyncio.sleep(0, result=False)
    tg_ok, email_ok = await asyncio.gather(tg_coro, email_coro, return_exceptions=True)
    return {
        "receipt": receipt,
        "telegram_sent": bool(tg_ok) if not isinstance(tg_ok, Exception) else False,
        "email_sent": bool(email_ok) if not isinstance(email_ok, Exception) else False,
        "deduplicated": False,
    }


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
            db.create_checkout_session(
                user_id=int(user_id),
                plan_code=plan_clean,
                provider="coupon",
                reference_id=ref_id,
                amount_minor=0,
                currency=curr,
                coupon_code=resolved_coupon,
                discount_inr=discount_inr,
                status="paid",
            )
            delivery = await deliver_payment_receipt(
                int(user_id),
                plan_clean,
                reference_id=ref_id,
                event_id=ref_id,
            )
            return 200, {
                "ok": True,
                "mode": "coupon_free",
                "activated_immediately": True,
                "plan_code": plan_clean,
                "coupon_code": resolved_coupon,
                "reference_id": ref_id,
                "base_inr": base_inr,
                "discount_inr": discount_inr,
                "final_inr": 0,
                "amount": 0,
                "currency": curr,
                "receipt": delivery.get("receipt"),
                "email_receipt_sent": bool(delivery.get("email_sent")),
                "telegram_receipt_sent": bool(delivery.get("telegram_sent")),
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
    delivery: Dict[str, Any] = {}
    if act.get("status") == "activated":
        delivery = await deliver_payment_receipt(
            int(user_id),
            resolved_plan,
            reference_id=oid,
            event_id=pid,
        )
    receipt_obj = delivery.get("receipt") or db.get_payment_receipt_by_ref(oid, user_id=int(user_id))

    return 200, {
        "ok": True,
        "verified": True,
        "status": act.get("status", "activated"),
        "order_id": oid,
        "payment_id": pid,
        "plan_code": resolved_plan,
        "receipt": receipt_obj,
        "email_receipt_sent": bool(delivery.get("email_sent")),
        "telegram_receipt_sent": bool(delivery.get("telegram_sent")),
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
                "reference_id": provider_sub_id,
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
