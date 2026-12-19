"""
saas_routes.py — Multi-tenant SaaS API routes (Auth, Customer Onboarding, Billing, Admin Control).

Mounted onto the aiohttp web server in web_dashboard.py.
Enforces strict JWT/Cookie authentication, per-user isolation, encrypted API-key storage,
payment webhook verification, and admin RBAC.
"""

import os
import re
import hmac
import html
import json
import time
import asyncio
import logging
import ipaddress
import collections
from urllib.parse import urlparse
from typing import Any, Dict, Optional, Tuple

import aiohttp
from aiohttp import web

from saas_db import PLAN_ENTITLEMENTS, PUBLIC_PLAN_CODES, get_configured_admin_emails, get_saas_db
from saas_security import create_access_token, verify_access_token, verify_password, verify_telegram_login
from exchange_adapter import (
    SUPPORTED_EXCHANGES,
    create_exchange_adapter,
    get_configured_proxy_url,
    get_configured_proxy_pool,
)
from billing import (
    get_billing_capabilities,
    create_checkout_link,
    create_razorpay_order,
    verify_razorpay_payment_and_activate,
    activate_subscription_for_payment,
    process_webhook_event,
    verify_checkout_session_status,
    notify_plan_activated_telegram,
    deliver_payment_receipt,
    render_payment_receipt_html,
    send_saas_telegram_dm,
    is_email_delivery_configured,
    send_transactional_email,
    _send_smtp_sync as _shared_send_smtp_sync,
)

logger = logging.getLogger("saas_routes")

AUTH_COOKIE_NAME = "alphasniper_token"

# ── Simple In-Memory Rate Limiter ──────────────────────────────────────────────
_rate_buckets: Dict[str, list] = collections.defaultdict(list)
_RATE_LIMITS = {
    "/api/auth/login": (10, 60),
    "/api/auth/signup": (5, 60),
    "/api/auth/forgot-password": (3, 60),
    "/api/auth/reset-password": (5, 60),
}


def _check_rate_limit(request: web.Request, extra_key: str = "") -> Optional[web.Response]:
    path = request.path
    limits = _RATE_LIMITS.get(path)
    if not limits:
        return None
    max_hits, window_secs = limits
    ip = request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote or "unknown"
    key = f"{ip}:{path}:{extra_key}" if extra_key else f"{ip}:{path}"
    now = time.time()
    _rate_buckets[key] = [t for t in _rate_buckets[key] if now - t < window_secs]
    if len(_rate_buckets[key]) >= max_hits:
        return json_err("Too many attempts. Please wait a minute and try again.", status=429, request=request)
    _rate_buckets[key].append(now)
    return None


def _is_https_request(request: web.Request) -> bool:
    fwd_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    return fwd_proto == "https" or request.scheme == "https"


def _allowed_cors_origins(request: Optional[web.Request] = None) -> set:
    origins = set()
    pub = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if pub:
        origins.add(pub)
    extra = (os.getenv("CORS_ALLOWED_ORIGINS") or "").strip()
    for part in extra.split(","):
        c = part.strip().rstrip("/")
        if c:
            origins.add(c)
    if request is not None and request.host:
        scheme = "https" if _is_https_request(request) else (request.scheme or "http")
        origins.add(f"{scheme}://{request.host}")
    return origins


def _cors_headers(request_origin: str = "", request: Optional[web.Request] = None) -> Dict[str, str]:
    req_orig = (request_origin or (request.headers.get("Origin", "") if request is not None else "")).strip().rstrip("/")
    allowed_set = _allowed_cors_origins(request)
    headers: Dict[str, str] = {
        "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, Authorization",
        "Cache-Control": "no-cache, no-store, must-revalidate",
    }
    if req_orig and (not allowed_set or req_orig in allowed_set):
        headers["Access-Control-Allow-Origin"] = req_orig
        headers["Access-Control-Allow-Credentials"] = "true"
        headers["Vary"] = "Origin"
    elif allowed_set:
        # Use canonical PUBLIC_BASE_URL if configured, without wildcard + credentials conflict
        pub = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
        headers["Access-Control-Allow-Origin"] = pub or next(iter(allowed_set))
        headers["Vary"] = "Origin"
    else:
        headers["Access-Control-Allow-Origin"] = "*"
    return headers


def json_ok(data: Any, status: int = 200, request: Optional[web.Request] = None) -> web.Response:
    return web.json_response(data, status=status, headers=_cors_headers(request=request))


def json_err(
    message: str,
    status: int = 400,
    extra: Optional[Dict[str, Any]] = None,
    request: Optional[web.Request] = None,
) -> web.Response:
    payload: Dict[str, Any] = {"error": message}
    if extra:
        payload.update(extra)
    return web.json_response(payload, status=status, headers=_cors_headers(request=request))


async def options_preflight_handler(request: web.Request) -> web.Response:
    return web.Response(status=204, headers=_cors_headers(request.headers.get("Origin", ""), request=request))


def _extract_token(request: web.Request) -> str:
    auth_hdr = (request.headers.get("Authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    cookie_tok = (request.cookies.get(AUTH_COOKIE_NAME) or "").strip()
    if cookie_tok:
        return cookie_tok
    # Token-in-query removed for security (prevents token leakage in logs/referrer)
    return ""


def get_auth_user(request: web.Request) -> Optional[Dict[str, Any]]:
    tok = _extract_token(request)
    if not tok:
        return None
    claims = verify_access_token(tok)
    if not claims:
        return None
    uid = claims.get("uid")
    if not uid:
        return None
    user = get_saas_db().get_user_by_id(int(uid))
    if not user or not user.get("is_active", 1):
        return None
    return user


def require_auth(request: web.Request) -> Tuple[Optional[Dict[str, Any]], Optional[web.Response]]:
    user = get_auth_user(request)
    if not user:
        return None, json_err("Authentication required. Please log in.", status=401)
    return user, None


def require_admin(request: web.Request) -> Tuple[Optional[Dict[str, Any]], Optional[web.Response]]:
    # Allow explicit ADMIN_API_SECRET bearer header for automated admin CLI ops if configured
    admin_secret = (os.getenv("ADMIN_API_SECRET") or "").strip()
    auth_hdr = (request.headers.get("Authorization") or "").strip()
    if admin_secret and auth_hdr.lower().startswith("bearer ") and hmac.compare_digest(auth_hdr[7:].strip(), admin_secret):
        return {"id": 0, "role": "admin", "email": "admin-secret"}, None

    user, err_resp = require_auth(request)
    if err_resp is not None:
        return None, err_resp
    if user.get("role") != "admin":
        return None, json_err("Admin privileges required.", status=403)
    return user, None


def _sanitize_user(user: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(user)
    out.pop("password_hash", None)
    return out


async def _read_json_body(request: web.Request) -> Tuple[Optional[Dict[str, Any]], Optional[web.Response]]:
    try:
        data = await request.json()
        if not isinstance(data, dict):
            return None, json_err("JSON object body expected", status=400)
        return data, None
    except Exception:
        return None, json_err("Invalid JSON body", status=400)


def _get_static_egress_ip() -> str:
    explicit = (os.getenv("STATIC_EGRESS_IP") or "").strip()
    if explicit:
        return explicit
    proxy_url = get_configured_proxy_url()
    if proxy_url:
        try:
            host = (urlparse(proxy_url).hostname or "").strip()
            if host:
                ipaddress.ip_address(host)
                return host
        except Exception:
            pass
    return ""


# ── Portal Page ────────────────────────────────────────────────────────────────
async def portal_handler(request: web.Request) -> web.Response:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    html_path = os.path.join(base_dir, "portal.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return web.Response(text=f.read(), content_type="text/html")
    return web.Response(text="<h1>AlphaSniper SaaS Portal</h1><p>portal.html not found</p>", content_type="text/html")


def _normalize_telegram_chat_id(raw: Any) -> Tuple[Optional[str], Optional[str]]:
    val = str(raw or "").strip()
    if not val:
        return None, None
    if not re.fullmatch(r"-?\d{5,15}", val):
        return None, (
            "Please enter your numeric Telegram Chat ID only (e.g. 1010973596 — not @username or phone number). "
            "Open @Alpha_Crypto_SignalBot in Telegram and send /start or /id to get your ID."
        )
    return val, None


# ── Auth Handlers ──────────────────────────────────────────────────────────────
def _schedule_login_email(request: web.Request, user: dict, event_label: str = "Sign In") -> None:
    """Fires a non-blocking login/signup email when SMTP or Resend delivery is configured."""
    try:
        to_email = str((user or {}).get("email") or "").strip()
        if not to_email or "@" not in to_email or not is_email_delivery_configured():
            return
        biz_name = (os.getenv("BUSINESS_NAME") or "AlphaSniper").strip()
        base_url = (os.getenv("PUBLIC_BASE_URL") or "https://alphasniper.online").strip().rstrip("/")
        static_ip = _get_static_egress_ip()
        client_ip = (
            (request.headers.get("CF-Connecting-IP") or "").strip()
            or (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            or (request.remote or "Unknown")
        )
        full_name = str((user or {}).get("full_name") or "Trader").strip()
        from datetime import datetime
        import zoneinfo
        when_ist = datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y, %I:%M %p IST")
        subject = f"[{biz_name}] {event_label} Alert — Your Account Was Accessed"
        ip_note = f"\nShark Exchange Static Whitelist IP: {static_ip}" if static_ip else ""
        text_body = (
            f"Hi {full_name},\n\n"
            f"Your {biz_name} account had a successful {event_label.lower()}.\n\n"
            f"Time (IST): {when_ist}\n"
            f"IP Address: {client_ip}\n"
            f"Portal: {base_url}/portal"
            f"{ip_note}\n\n"
            f"If this was not you, please reset your password immediately at {base_url}/login.\n\n"
            f"Regards,\nTeam {biz_name}"
        )

        async def _send_bg():
            try:
                await send_transactional_email(
                    to_email=to_email,
                    subject=subject,
                    text_body=text_body,
                    log_label="login_alert",
                )
            except Exception as e_mail:
                logger.warning(f"Login alert email failed for {to_email}: {e_mail}")

        return asyncio.create_task(_send_bg())
    except Exception as e_sched:
        logger.debug(f"Could not schedule login alert email: {e_sched}")
        return None


async def api_auth_signup(request: web.Request) -> web.Response:
    rl = _check_rate_limit(request)
    if rl is not None:
        return rl
    body, err = await _read_json_body(request)
    if err is not None:
        return err

    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""
    full_name = (body.get("full_name") or "").strip()
    tg_chat_id, tg_err = _normalize_telegram_chat_id(body.get("telegram_chat_id"))
    referred_by = str(body.get("referred_by") or "").strip()[:64]
    shark_uid = str(body.get("shark_uid") or "").strip()[:64]

    if not email or "@" not in email or "." not in email.split("@")[-1]:
        return json_err("Please enter a valid email address.", status=400)
    if len(password) < 6:
        return json_err("Password must be at least 6 characters.", status=400)
    if tg_err:
        return json_err(tg_err, status=400)

    db = get_saas_db()
    if db.get_user_by_email(email):
        return json_err("An account with this email already exists.", status=409)
    if tg_chat_id and db.get_user_by_telegram(tg_chat_id):
        db.release_unlinked_telegram_placeholder(tg_chat_id)
        if db.get_user_by_telegram(tg_chat_id):
            return json_err("This Telegram Chat ID is already linked to another account.", status=409)

    is_env_admin = email in set(get_configured_admin_emails())
    trial_days = max(0, int(os.getenv("SAAS_DEFAULT_TRIAL_DAYS", "0")))
    user = db.create_user(
        email=email,
        password=password,
        full_name=full_name or email.split("@")[0],
        role="admin" if is_env_admin else "customer",
        telegram_chat_id=tg_chat_id,
        default_plan="autotrade_quarterly" if is_env_admin else ("free_trial" if trial_days > 0 else "unpaid"),
        trial_days=3650 if is_env_admin else trial_days,
        referred_by=referred_by,
        shark_uid=shark_uid,
    )
    if is_env_admin:
        db.log_audit(user["id"], "admin", "promoted", "Created as Admin via ADMIN_EMAIL / ADMIN_EMAILS configuration")
    token = create_access_token(user["id"], role=user["role"], email=user.get("email", ""))
    ent = db.get_entitlements(user["id"])
    _schedule_login_email(request, user, event_label="Welcome Signup")
    _schedule_admin_tg_alert(
        f"🆕 <b>NEW PORTAL SIGNUP</b>\n"
        f"👤 <b>Name:</b> {user.get('full_name') or '-'}\n"
        f"📧 <b>Email:</b> <code>{user.get('email') or '-'}</code>\n"
        f"💬 <b>Telegram ID:</b> <code>{user.get('telegram_chat_id') or 'Not linked'}</code>"
    )
    resp = json_ok({"token": token, "user": _sanitize_user(user), "entitlements": ent}, status=201, request=request)
    resp.set_cookie(AUTH_COOKIE_NAME, token, httponly=True, secure=_is_https_request(request), samesite="Lax", max_age=72 * 3600)
    return resp


async def api_auth_login(request: web.Request) -> web.Response:
    rl = _check_rate_limit(request)
    if rl is not None:
        return rl
    body, err = await _read_json_body(request)
    if err is not None:
        return err

    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""
    db = get_saas_db()
    user = db.get_user_by_email(email)
    if not user or not verify_password(password, user.get("password_hash", "")):
        return json_err("Invalid email or password.", status=401, request=request)
    if not user.get("is_active", 1):
        return json_err("Account has been suspended by administrator.", status=403, request=request)
    if user.get("role") != "admin" and email in set(get_configured_admin_emails()):
        promoted = db.set_user_role(user["id"], "admin")
        if promoted:
            user = promoted
            db.log_audit(user["id"], "admin", "promoted", "Auto-promoted to Admin via ADMIN_EMAIL / ADMIN_EMAILS configuration")

    token = create_access_token(user["id"], role=user["role"], email=user.get("email", ""))
    ent = db.get_entitlements(user["id"])
    _schedule_login_email(request, user, event_label="Login")
    _schedule_admin_tg_alert(
        f"🔐 <b>PORTAL LOGIN</b>\n"
        f"👤 <b>Name:</b> {user.get('full_name') or '-'}\n"
        f"📧 <b>Email:</b> <code>{user.get('email') or '-'}</code>\n"
        f"💬 <b>Telegram ID:</b> <code>{user.get('telegram_chat_id') or 'Not linked'}</code>"
    )
    resp = json_ok({"token": token, "user": _sanitize_user(user), "entitlements": ent}, request=request)
    resp.set_cookie(AUTH_COOKIE_NAME, token, httponly=True, secure=_is_https_request(request), samesite="Lax", max_age=72 * 3600)
    return resp


async def api_auth_telegram(request: web.Request) -> web.Response:
    body, err = await _read_json_body(request)
    if err is not None:
        return err

    from config import TELEGRAM_BOT_TOKEN, FILTER_BOT_TOKEN
    verified = any(
        verify_telegram_login(body, tok)
        for tok in (FILTER_BOT_TOKEN, TELEGRAM_BOT_TOKEN)
        if tok
    )
    if not verified:
        return json_err("Invalid or expired Telegram authentication payload.", status=401, request=request)

    tg_id = str(body.get("id") or "").strip()
    uname = str(body.get("username") or "").strip()
    fname = f"{body.get('first_name') or ''} {body.get('last_name') or ''}".strip() or uname or f"Trader {tg_id[-4:]}"

    db = get_saas_db()
    user = db.get_user_by_telegram(tg_id)
    if not user:
        trial_days = max(0, int(os.getenv("SAAS_DEFAULT_TRIAL_DAYS", "0")))
        user = db.create_user(
            email=None,
            password=None,
            full_name=fname,
            role="customer",
            telegram_chat_id=tg_id,
            telegram_username=uname,
            default_plan="free_trial" if trial_days > 0 else "unpaid",
            trial_days=trial_days,
        )
    elif not user.get("is_active", 1):
        return json_err("Account suspended by administrator.", status=403, request=request)

    token = create_access_token(user["id"], role=user["role"], email=user.get("email") or "")
    ent = db.get_entitlements(user["id"])
    _schedule_login_email(request, user, event_label="Telegram Login")
    resp = json_ok({"token": token, "user": _sanitize_user(user), "entitlements": ent}, request=request)
    resp.set_cookie(AUTH_COOKIE_NAME, token, httponly=True, secure=_is_https_request(request), samesite="Lax", max_age=72 * 3600)
    return resp


async def api_auth_logout(request: web.Request) -> web.Response:
    resp = json_ok({"status": "logged_out"})
    resp.del_cookie(AUTH_COOKIE_NAME)
    return resp


# ── Public Plans & Catalog ─────────────────────────────────────────────────────
async def api_plans_handler(request: web.Request) -> web.Response:
    db = get_saas_db()
    public_plans = {k: PLAN_ENTITLEMENTS[k] for k in PUBLIC_PLAN_CODES if k in PLAN_ENTITLEMENTS}
    return json_ok({
        "plans": public_plans,
        "billing_capabilities": get_billing_capabilities(),
        "email_otp_enabled": _is_email_delivery_configured(),
        "telegram_otp_enabled": _is_telegram_delivery_configured(),
        "supported_exchanges": SUPPORTED_EXCHANGES,
        "static_egress_ip": _get_static_egress_ip(),
        "affiliate": db.get_affiliate_config(),
        "execution_policy": {
            "leverage": 10,
            "margin_pct": 4.0,
            "min_margin_inr": 500.0,
            "max_concurrent_per_side": 5,
            "max_accounts_per_customer": 1,
            "locked_by_platform": True,
        },
    })


def _compute_next_onboarding_step(user: Dict[str, Any], ent: Dict[str, Any], accounts: list) -> str:
    if not ent.get("has_signals") and not ent.get("has_autotrade"):
        return "select_plan"
    if ent.get("has_autotrade"):
        if not accounts:
            return "connect_exchange"
        if not any(a.get("last_test_status") == "ok" for a in accounts):
            return "test_connection"
        return "ready_trading"
    if ent.get("has_signals"):
        if not (user.get("telegram_chat_id") or "").strip():
            return "link_telegram"
        return "ready_signals"
    return "select_plan"


def _attach_ledger_summaries(accounts: list, summaries: dict) -> list:
    """Attaches cached /data ledger summary to serialized SaaS account dicts cleanly."""
    for a in accounts:
        s = summaries.get(f"saas_{a.get('id')}") or {}
        a["ledger"] = {
            "initial_capital_inr": s.get("initial_capital_inr"),
            "bank_withdrawn_inr": s.get("bank_withdrawn_inr"),
            "last_futures_inr": s.get("last_futures_inr"),
            "last_funding_inr": s.get("last_funding_inr"),
            "withdrawal_events": s.get("cashflow_events") or [],
            "external_deposits_inr": s.get("external_deposits_inr"),
            "cashflow_events": s.get("cashflow_events") or [],
        }
    return accounts


def _summarize_worker_payload(w_id: str, name: str, payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if payload and payload.get("status") == "online":
        try:
            from web_dashboard import _archive_dashboard_snapshot
            payload = _archive_dashboard_snapshot(payload)
        except Exception:
            logger.exception("Worker overview evidence archive failed; withholding summary")
            payload = None
    w = (payload or {}).get("wallet") or {}
    sc = (payload or {}).get("scorecard") or {}
    archived = bool((payload or {}).get("evidence", {}).get("status") == "archived")
    exchange_live = archived and "REAL LIVE" in str((payload or {}).get("mode") or "").upper()
    cashflows_verified = exchange_live and w.get("cashflow_coverage_verified") is True
    history_complete = exchange_live and sc.get("history_complete") is True
    return {
        "worker_id": str(w_id),
        "ledger_acc_id": str(w_id),
        "name": name,
        "online": bool(payload and payload.get("status") == "online" and exchange_live),
        "initial_capital_inr": w.get("initial_capital_inr") if cashflows_verified else None,
        "futures_balance_inr": w.get("balance_inr") if exchange_live else None,
        "funding_balance_inr": w.get("funding_balance_inr") if exchange_live else None,
        "bank_withdrawn_inr": w.get("bank_withdrawn_inr") if cashflows_verified else None,
        "external_deposits_inr": w.get("external_deposits_inr") if cashflows_verified else None,
        "net_profit_above_base_inr": sc.get("net_trade_pnl_inr") if cashflows_verified else None,
        "total_account_value_inr": (w.get("total_account_value_inr") if w.get("total_account_value_inr") is not None else w.get("equity_inr")) if exchange_live else None,
        "roi_pct": sc.get("total_roi_trade_pct") if cashflows_verified else None,
        "total_executed": sc.get("total_executed") if history_complete else None,
        "history_complete": history_complete,
        "drawdown_complete": exchange_live and sc.get("drawdown_complete") is True,
        "max_drawdown_inr": sc.get("max_drawdown_inr") if exchange_live and sc.get("drawdown_complete") is True else None,
        "max_drawdown_pct": sc.get("max_drawdown_pct") if exchange_live and sc.get("drawdown_complete") is True else None,
        "cashflow_coverage_verified": cashflows_verified,
        "active_count": len((payload or {}).get("active_positions") or []) if exchange_live else None,
        "withdrawal_events": list(w.get("withdrawal_events") or []),
        "cashflow_events": list(w.get("withdrawal_events") or []) if cashflows_verified else [],
        "evidence_ref": ((payload or {}).get("evidence") or {}).get("reference"),
        "history_status": sc.get("history_status") if exchange_live else "Live exchange data unavailable",
    }


_worker_admin_overview_cache: Dict[str, Any] = {"ts": 0.0, "accounts": []}


async def _get_worker_account_names_async() -> list:
    from web_dashboard import _fetch_worker_live_stats_async
    try:
        d, _ = await asyncio.wait_for(
            _fetch_worker_live_stats_async(account_param="1", admin_mode=True, include_all_accounts=True),
            timeout=6.0,
        )
    except Exception:
        d = None
    all_accs = ((d or {}).get("account") or {}).get("all_accounts") or []
    return [{"worker_id": str(a.get("id")), "name": str(a.get("name") or f"Account {a.get('id')}")} for a in all_accs if a.get("id") is not None]


async def _get_worker_accounts_overview_async() -> list:
    from web_dashboard import _fetch_worker_live_stats_async, get_all_ledger_summaries
    now_m = time.monotonic()
    cached = _worker_admin_overview_cache.get("accounts") or []
    if cached and (now_m - float(_worker_admin_overview_cache.get("ts") or 0.0)) < 20.0:
        return cached

    try:
        d1, _ = await asyncio.wait_for(
            _fetch_worker_live_stats_async(account_param="1", admin_mode=True, include_all_accounts=True),
            timeout=7.5,
        )
    except Exception as e_w1:
        logger.warning(f"Worker #1 overview fetch timed out/failed: {e_w1}")
        d1 = None

    if not d1:
        if cached:
            return cached
        summaries = get_all_ledger_summaries()
        s1 = summaries.get("1") or {}
        return [{
            "worker_id": "1",
            "ledger_acc_id": "1",
            "name": "Main_Account",
            "online": False,
            "initial_capital_inr": s1.get("initial_capital_inr"),
            "futures_balance_inr": s1.get("last_futures_inr"),
            "funding_balance_inr": s1.get("last_funding_inr"),
            "bank_withdrawn_inr": s1.get("bank_withdrawn_inr"),
            "net_profit_above_base_inr": None,
            "total_account_value_inr": None,
            "roi_pct": None,
            "total_executed": None,
            "history_complete": False,
            "active_count": 0,
            "withdrawal_events": list(s1.get("withdrawal_events") or []),
            "status_note": "Worker sync timeout — retrying cleanly",
        }]

    all_accs = ((d1 or {}).get("account") or {}).get("all_accounts") or []
    if not all_accs:
        res = [_summarize_worker_payload("1", "Main_Account", d1)]
        _worker_admin_overview_cache["ts"] = now_m
        _worker_admin_overview_cache["accounts"] = res
        return res

    first_id = str(((d1 or {}).get("account") or {}).get("id") or "1")
    cached_by_id = {str(x.get("worker_id")): x for x in cached}

    async def _fetch_one(a: dict):
        aid = str(a.get("id"))
        aname = str(a.get("name") or f"Account {aid}")
        if aid == first_id and d1:
            return _summarize_worker_payload(aid, aname, d1)
        try:
            payload, _ = await asyncio.wait_for(
                _fetch_worker_live_stats_async(account_param=aid, admin_mode=True),
                timeout=7.5,
            )
            if payload:
                return _summarize_worker_payload(aid, aname, payload)
        except Exception as e_wa:
            logger.warning(f"Worker #{aid} overview fetch timed out/failed: {e_wa}")
        if aid in cached_by_id:
            return cached_by_id[aid]
        return _summarize_worker_payload(aid, aname, None)

    res = list(await asyncio.gather(*[_fetch_one(a) for a in all_accs]))
    _worker_admin_overview_cache["ts"] = time.monotonic()
    _worker_admin_overview_cache["accounts"] = res
    return res


def _get_saas_system_readiness(worker_metrics: Dict[str, Any]) -> Dict[str, Any]:
    db = get_saas_db()
    db_path = db.db_path
    persistent_db = bool(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or db_path.startswith("/data"))
    vault_ok = bool((os.getenv("VAULT_ENCRYPTION_KEY") or "").strip())
    static_ip = _get_static_egress_ip()
    pool_stats = db.get_proxy_pool_stats()
    proxy_ok = bool(get_configured_proxy_pool() or get_configured_proxy_url())
    admin_secret_ok = bool((os.getenv("ADMIN_API_SECRET") or "").strip())
    live_worker_url_ok = bool((os.getenv("LIVE_WORKER_URL") or "").strip())
    tg_ok = bool((os.getenv("TELEGRAM_BOT_TOKEN") or "").strip())
    filter_tg_ok = bool((os.getenv("FILTER_BOT_TOKEN") or "").strip())
    caps = get_billing_capabilities()
    razorpay_keys_ok = bool(caps.get("razorpay"))
    razorpay_webhook_ok = bool((os.getenv("RAZORPAY_WEBHOOK_SECRET") or "").strip())
    email_otp_ok = _is_email_delivery_configured()
    auto_trading_ok = os.getenv("AUTO_TRADING_ENABLED", "true").lower() in ("true", "1", "yes")
    upi_id = str(caps.get("upi_id") or os.getenv("MERCHANT_UPI_ID", "")).strip()
    custom_upi_ok = bool(upi_id and upi_id.lower() != "alphasniper@upi")
    free_cpns = [
        str(c.get("code") or "")
        for c in db.list_coupons(include_inactive=False)
        if c.get("is_active")
        and not c.get("is_expired")
        and not c.get("is_exhausted")
        and str(c.get("discount_type") or "") == "percent"
        and float(c.get("discount_value") or 0) >= 100.0
    ]
    if len(pool_stats) > 1:
        total_used = sum(int(x.get("assigned_users") or 0) for x in pool_stats)
        total_cap = sum(int(x.get("capacity") or 0) for x in pool_stats)
        per_ip_cap = int(pool_stats[0].get("capacity") or 25)
        ip_detail = f"{len(pool_stats)} Static IPs active ({total_used}/{total_cap} slots @ {per_ip_cap}/IP)"
    else:
        ip_detail = f"{static_ip} (Proxy active)" if (static_ip and proxy_ok) else (static_ip or "Missing SHARK_PROXY_URL / STATIC_EGRESS_IP")
    checks = [
        {"key": "persistent_db", "label": "Persistent SQLite Volume (/data)", "ok": persistent_db, "detail": db_path},
        {"key": "vault_encryption", "label": "API Key Vault Encryption", "ok": vault_ok, "detail": "Fernet AES-256 active" if vault_ok else "Using dev fallback key"},
        {"key": "static_ip_proxy", "label": "Dedicated Static Proxy Pool", "ok": bool((static_ip or pool_stats) and proxy_ok), "detail": ip_detail},
        {"key": "customer_autotrade", "label": "Customer SaaS Auto-Trading", "ok": auto_trading_ok, "detail": "AUTO_TRADING_ENABLED=true" if auto_trading_ok else "Set AUTO_TRADING_ENABLED=true"},
        {"key": "worker_bridge", "label": "Worker -> SaaS Execution Bridge", "ok": bool(admin_secret_ok and live_worker_url_ok and worker_metrics.get("running")), "detail": f"Queue={worker_metrics.get('queue_depth', 0)}, Batches={worker_metrics.get('processed_batches', 0)}, ShieldCycles={worker_metrics.get('shield_cycles', 0)}" if (admin_secret_ok and live_worker_url_ok) else "Set LIVE_WORKER_URL & ADMIN_API_SECRET"},
        {"key": "telegram_outbound", "label": "Customer Telegram OTP & Alerts (DM)", "ok": bool(filter_tg_ok or tg_ok), "detail": f"@Alpha_Crypto_SignalBot={'Ready' if filter_tg_ok else 'Missing'} | Main Bot={'Ready' if tg_ok else 'Optional'}"},
        {"key": "razorpay_auto", "label": "Razorpay Instant Checkout & Webhook", "ok": bool(razorpay_keys_ok and razorpay_webhook_ok), "detail": "Live UPI/Cards/Webhook active" if (razorpay_keys_ok and razorpay_webhook_ok) else ("Keys set; add RAZORPAY_WEBHOOK_SECRET" if razorpay_keys_ok else "Manual UPI / Coupon active (add RAZORPAY_KEY_ID + SECRET + WEBHOOK_SECRET for instant auto-pay)")},
        {"key": "manual_upi", "label": "Checkout Mode", "ok": True, "detail": "Automated Razorpay Checkout active (no manual UPI send needed)"} if razorpay_keys_ok else {"key": "manual_upi", "label": "Direct UPI Fallback ID", "ok": custom_upi_ok, "detail": upi_id or "Not configured (add MERCHANT_UPI_ID)"},
        {"key": "email_otp", "label": "Email Password-Reset OTP", "ok": email_otp_ok, "detail": "SMTP / Resend active" if email_otp_ok else "Add RESEND_API_KEY or SMTP_* (Telegram OTP fallback active)"},
        {"key": "promo_safety", "label": "100% Free Promo Check", "ok": not bool(free_cpns), "detail": f"Active 100% OFF code(s): {', '.join(free_cpns)} — pause in Coupon Manager before launch" if free_cpns else "No public 100% free promo active"},
    ]
    return {"checks": checks, "core_trading_ready": bool(persistent_db and vault_ok and static_ip and proxy_ok and auto_trading_ok and admin_secret_ok and live_worker_url_ok and worker_metrics.get("running"))}


# ── Authenticated Customer APIs ────────────────────────────────────────────────
async def api_my_overview(request: web.Request) -> web.Response:
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    from web_dashboard import get_all_ledger_summaries
    db = get_saas_db()
    db.touch_portal_activity(user["id"])
    ent = db.get_entitlements(user["id"])
    accounts = _attach_ledger_summaries(
        db.get_user_exchange_accounts(user["id"], include_secrets=False),
        get_all_ledger_summaries(),
    )
    next_step = _compute_next_onboarding_step(user, ent, accounts)
    if next_step in ("ready_trading", "ready_signals"):
        db.mark_onboarding_completed(user["id"])
    logs = db.get_user_audit_logs(user["id"], limit=30)
    latest_checkout = db.get_latest_user_checkout(user["id"])
    user_proxy = db.get_or_assign_user_proxy(user["id"])
    user_static_ip = user_proxy.get("ip") or _get_static_egress_ip()
    if user_proxy.get("just_changed") and accounts:
        asyncio.create_task(_notify_user_ip_changed(user, user_proxy.get("old_ip", ""), user_static_ip))
    ip_change_notice = db.get_user_ip_change_notice(user["id"])
    user_clean = _sanitize_user(user)
    if user_static_ip:
        user_clean["assigned_proxy_ip"] = user_static_ip
    worker_accounts = await _get_worker_account_names_async() if user.get("role") == "admin" else []
    return json_ok({
        "user": user_clean,
        "entitlements": ent,
        "accounts": accounts,
        "worker_accounts": worker_accounts,
        "audit_logs": logs,
        "latest_checkout": latest_checkout,
        "next_step": next_step,
        "static_egress_ip": user_static_ip,
        "ip_change_notice": ip_change_notice,
        "affiliate": db.get_affiliate_config(),
        "supported_exchanges": SUPPORTED_EXCHANGES,
        "global_trading_paused": db.is_global_trading_paused(),
    })


async def api_my_portal_exit(request: web.Request) -> web.Response:
    """Lightweight beacon recorded when an onboarding user leaves/closes /portal midway."""
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    get_saas_db().mark_portal_left(user["id"])
    return json_ok({"ok": True}, request=request)


async def api_my_profile_update(request: web.Request) -> web.Response:
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    body, err = await _read_json_body(request)
    if err is not None:
        return err

    db = get_saas_db()
    tg_id = body.get("telegram_chat_id")
    if tg_id is not None:
        norm_tg, tg_err = _normalize_telegram_chat_id(tg_id)
        if tg_err:
            return json_err(tg_err, status=400)
        if norm_tg:
            other = db.get_user_by_telegram(norm_tg)
            if other and other["id"] != user["id"]:
                db.release_unlinked_telegram_placeholder(norm_tg, exclude_user_id=user["id"])
                other = db.get_user_by_telegram(norm_tg)
            if other and other["id"] != user["id"]:
                return json_err("Telegram Chat ID is already linked to another registered user.", status=409)
        tg_id = norm_tg or ""

    updated = db.update_user_profile(
        user["id"],
        full_name=body.get("full_name"),
        telegram_chat_id=tg_id,
        telegram_username=body.get("telegram_username"),
        shark_uid=body.get("shark_uid"),
    )
    if body.get("telegram_chat_id") is not None:
        _schedule_admin_tg_alert(
            f"🔗 <b>TELEGRAM LINKED ON PORTAL</b>\n"
            f"👤 <b>User:</b> {user.get('full_name') or user.get('email') or '-'}\n"
            f"💬 <b>Chat ID:</b> <code>{tg_id or 'unlinked'}</code>"
        )
        db.log_audit(
            user["id"],
            "telegram",
            "linked" if (tg_id or "").strip() else "unlinked",
            f"Telegram Chat ID updated to {tg_id or 'none'}.",
        )
    from executor import executor
    executor.reload_accounts()
    return json_ok({"user": _sanitize_user(updated)})


async def api_my_live_stats(request: web.Request) -> web.Response:
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp

    from executor import executor
    from web_dashboard import get_real_live_dashboard_payload_async, _fetch_worker_live_stats_async, _archive_dashboard_snapshot

    acc_id_q = (request.query.get("account_id") or "").strip()
    db = get_saas_db()
    user_accs = db.get_user_exchange_accounts(user["id"], include_secrets=False)

    # Admin viewing Worker live accounts (explicit worker:<id> or Admin with no personal SaaS accounts)
    if user.get("role") == "admin" and (
        acc_id_q.startswith("worker:") or (not acc_id_q and not user_accs)
    ):
        w_id = acc_id_q.split(":", 1)[1].strip() if acc_id_q.startswith("worker:") else "1"
        payload, st_code = await _fetch_worker_live_stats_async(
            account_param=w_id or "1",
            admin_mode=True,
            include_all_accounts=True,
        )
        if payload is None:
            return json_ok({
                "connected": False,
                "source": "worker",
                "message": "Live worker stats temporarily unreachable — click Refresh.",
                "active_positions": [],
                "resting_orders": [],
                "recent_executed_trades": [],
            }, status=st_code if st_code >= 400 else 502)
        out = dict(payload)
        out["connected"] = True
        out["source"] = "worker"
        out["ledger_account_id"] = str((out.get("account") or {}).get("id") or w_id or "1")
        try:
            out = _archive_dashboard_snapshot(out)
        except Exception:
            logger.exception("Worker dashboard evidence archive failed; withholding financial response")
            return json_ok({"connected": False, "source": "worker", "message": "Supporting evidence could not be saved; dashboard data withheld."}, status=503)
        return json_ok(out)

    if not user_accs:
        return json_ok({
            "connected": False,
            "message": "No Shark Exchange account connected yet. Add your Read+Trade API keys in Setup.",
            "active_positions": [],
            "resting_orders": [],
            "recent_executed_trades": [],
        })

    target_id = int(acc_id_q) if acc_id_q.isdigit() else user_accs[0]["id"]
    if not any(a["id"] == target_id for a in user_accs):
        return json_err("Forbidden: account does not belong to you.", status=403)

    target_exec = executor.get_account_by_id(target_id)
    if not target_exec:
        return json_err("Unable to load exchange account.", status=404)

    async with aiohttp.ClientSession() as s:
        payload = await get_real_live_dashboard_payload_async(
            s, isolated=True, target_acc_override=target_exec
        )
    payload["connected"] = True
    payload["source"] = "saas"
    payload["ledger_account_id"] = f"saas_{target_id}"
    try:
        payload = _archive_dashboard_snapshot(payload)
    except Exception:
        logger.exception("SaaS dashboard evidence archive failed; withholding financial response")
        return json_ok({"connected": False, "source": "saas", "message": "Supporting evidence could not be saved; dashboard data withheld."}, status=503)
    return json_ok(payload)


async def api_my_accounts_create(request: web.Request) -> web.Response:
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    body, err = await _read_json_body(request)
    if err is not None:
        return err

    exchange = (body.get("exchange") or "shark").strip().lower()
    if exchange not in SUPPORTED_EXCHANGES:
        return json_err(f"Unsupported exchange: {exchange}", status=400)
    if SUPPORTED_EXCHANGES[exchange]["status"] != "active":
        return json_err(f"{SUPPORTED_EXCHANGES[exchange]['name']} is coming soon. Please select Shark Exchange.", status=400)

    api_key = (body.get("api_key") or "").strip()
    api_secret = (body.get("api_secret") or "").strip()
    if len(api_key) < 10 or len(api_secret) < 10:
        return json_err("Valid API Key and API Secret are required (min 10 chars).", status=400)

    db = get_saas_db()
    db.touch_portal_activity(user["id"])
    aff_cfg = db.get_affiliate_config()
    shark_uid_in = (body.get("shark_uid") or user.get("shark_uid") or "").strip()[:64]
    if aff_cfg.get("require_shark_uid") and not shark_uid_in:
        return json_err(
            "Please enter your Shark Exchange UID (create your Shark Exchange account using the official Partner Link first).",
            status=400,
        )
    if body.get("shark_uid") and shark_uid_in != (user.get("shark_uid") or ""):
        db.update_user_profile(user["id"], shark_uid=shark_uid_in)

    ent = db.get_entitlements(user["id"])
    existing = db.get_user_exchange_accounts(user["id"], include_secrets=False)
    max_allowed = 1 if user.get("role") != "admin" else max(1, int(ent.get("max_accounts") or 10))
    if len(existing) >= max_allowed:
        return json_err(f"Each customer account supports 1 Shark Exchange account only (limit: {max_allowed}).", status=403)

    acc = db.upsert_exchange_account(
        user_id=user["id"],
        api_key=api_key,
        api_secret=api_secret,
        exchange=exchange,
        label=body.get("label") or "Shark Main",
        bot_enabled=bool(body.get("bot_enabled", True)),
        auto_close_opposite_flips=bool(body.get("auto_close_opposite_flips", True)),
    )
    db.log_audit(user["id"], "account", "created", f"Connected {exchange} account ({acc['api_key_masked']})", account_id=acc["id"])
    _schedule_admin_tg_alert(
        f"🏦 <b>SHARK API CONNECTED ON PORTAL</b>\n"
        f"👤 <b>User:</b> {user.get('full_name') or user.get('email') or '-'}\n"
        f"🏷️ <b>Label:</b> {acc.get('label') or 'Shark Main'} (<code>{acc.get('api_key_masked')}</code>)\n"
        f"💬 <b>Telegram ID:</b> <code>{user.get('telegram_chat_id') or 'Not linked'}</code>"
    )
    from executor import executor
    executor.reload_accounts()
    return json_ok({"account": acc}, status=201)


async def api_my_accounts_update(request: web.Request) -> web.Response:
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    acc_id_raw = request.match_info.get("id", "")
    if not acc_id_raw.isdigit():
        return json_err("Invalid account id.", status=400)
    acc_id = int(acc_id_raw)
    body, err = await _read_json_body(request)
    if err is not None:
        return err

    db = get_saas_db()
    existing = db.get_exchange_account(acc_id, include_secrets=False)
    if not existing or existing["user_id"] != user["id"]:
        return json_err("Account not found.", status=404)

    acc = db.upsert_exchange_account(
        user_id=user["id"],
        account_id=acc_id,
        api_key=(body.get("api_key") or "").strip() or None,
        api_secret=(body.get("api_secret") or "").strip() or None,
        exchange=body.get("exchange") or existing["exchange"],
        label=body.get("label") if body.get("label") is not None else existing["label"],
        bot_enabled=bool(body.get("bot_enabled")) if "bot_enabled" in body else existing["bot_enabled"],
        auto_close_opposite_flips=(
            bool(body.get("auto_close_opposite_flips"))
            if "auto_close_opposite_flips" in body
            else existing.get("auto_close_opposite_flips", True)
        ),
    )
    db.log_audit(user["id"], "account", "updated", f"Updated account (bot_enabled={acc['bot_enabled']}, auto_close_opposite_flips={acc['auto_close_opposite_flips']}, 10x / 4% fixed policy)", account_id=acc_id)
    from executor import executor
    executor.reload_accounts()
    return json_ok({"account": acc})


async def api_my_accounts_delete(request: web.Request) -> web.Response:
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    acc_id_raw = request.match_info.get("id", "")
    if not acc_id_raw.isdigit():
        return json_err("Invalid account id.", status=400)
    acc_id = int(acc_id_raw)
    db = get_saas_db()
    deleted = db.delete_exchange_account(acc_id, user["id"])
    if not deleted:
        return json_err("Account not found.", status=404)
    db.log_audit(user["id"], "account", "deleted", f"Disconnected exchange account #{acc_id}")
    from executor import executor
    executor.reload_accounts()
    return json_ok({"deleted": True, "id": acc_id})


async def _run_exchange_account_test(acc_id: int, actor_uid: int) -> Tuple[int, Dict[str, Any]]:
    db = get_saas_db()
    acc = db.get_exchange_account(acc_id, include_secrets=True)
    if not acc:
        return 404, {"error": "Account not found."}
    user_proxy = db.get_or_assign_user_proxy(acc["user_id"])
    proxy_url = acc.get("proxy_url") or user_proxy.get("url") or None
    adapter = create_exchange_adapter(
        exchange=acc["exchange"],
        api_key=acc["api_key"],
        api_secret=acc["api_secret"],
        proxy_url=proxy_url,
    )
    async with aiohttp.ClientSession() as s:
        res = await adapter.test_connection(s)
    db.update_account_test_result(acc_id, "ok" if res.get("ok") else "error", res.get("message", ""))
    db.touch_portal_activity(actor_uid)
    if res.get("ok"):
        db.mark_onboarding_completed(actor_uid)
        db.acknowledge_proxy_ip_change(acc["user_id"])
    db.log_audit(actor_uid, "test_connection", "ok" if res.get("ok") else "error", res.get("message", ""), account_id=acc_id)
    return (200 if res.get("ok") else 400), res


async def api_my_accounts_test(request: web.Request) -> web.Response:
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    acc_id_raw = request.match_info.get("id", "")
    if not acc_id_raw.isdigit():
        return json_err("Invalid account id.", status=400)
    acc_id = int(acc_id_raw)
    acc = get_saas_db().get_exchange_account(acc_id, include_secrets=False)
    if not acc or acc["user_id"] != user["id"]:
        return json_err("Account not found.", status=404)
    st, res = await _run_exchange_account_test(acc_id, user["id"])
    return json_ok(res, status=st)


async def _handle_saas_ledger_calibration(acc_id: int, body: Dict[str, Any], actor_uid: int) -> web.Response:
    from web_dashboard import calibrate_account_ledger
    try:
        summary = calibrate_account_ledger(
            ledger_acc_id=f"saas_{acc_id}",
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
    except (ValueError, TypeError) as ve:
        return json_err(str(ve), status=400)
    except OSError as oe:
        return json_err(str(oe), status=500)
    get_saas_db().log_audit(
        actor_uid,
        "ledger",
        "updated",
        f"Updated evidence-backed ledger for account #{acc_id}",
        account_id=acc_id,
    )
    return json_ok({"ok": True, "ledger": summary})


async def api_my_account_ledger_update(request: web.Request) -> web.Response:
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    acc_id_raw = request.match_info.get("id", "")
    if not acc_id_raw.isdigit():
        return json_err("Invalid account id.", status=400)
    acc_id = int(acc_id_raw)
    acc = get_saas_db().get_exchange_account(acc_id, include_secrets=False)
    if not acc or (acc["user_id"] != user["id"] and user.get("role") != "admin"):
        return json_err("Account not found.", status=404)
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    return await _handle_saas_ledger_calibration(acc_id, body, user["id"])


async def api_create_order(request: web.Request) -> web.Response:
    """Create a Razorpay Standard Web Checkout order (POST /api/create-order)."""
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    get_saas_db().touch_portal_activity(user["id"])
    body, err = await _read_json_body(request)
    if err is not None:
        return err

    raw_amount = body.get("amount", body.get("amount_paise"))
    st, res = await create_razorpay_order(
        user_id=user["id"],
        plan_code=str(body.get("plan_code") or "").strip(),
        coupon_code=str(body.get("coupon_code") or "").strip(),
        amount_paise=raw_amount,
        currency=str(body.get("currency") or "INR").strip(),
        receipt=str(body.get("receipt") or "").strip(),
        customer_email=str(user.get("email") or "").strip(),
    )
    if st >= 400:
        extra = {k: v for k, v in res.items() if k != "error"}
        return json_err(res.get("error", "Order creation failed."), status=st, extra=extra, request=request)

    if res.get("activated_immediately"):
        from executor import executor
        executor.reload_accounts()
        accounts = get_saas_db().get_user_exchange_accounts(user["id"], include_secrets=False)
        res["next_step"] = _compute_next_onboarding_step(user, res["entitlements"], accounts)
    return json_ok(res, status=st, request=request)


async def api_verify_payment(request: web.Request) -> web.Response:
    """Verify Razorpay Standard Checkout HMAC-SHA256 signature and activate plan (POST /api/verify-payment)."""
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    body, err = await _read_json_body(request)
    if err is not None:
        return err

    st, res = await verify_razorpay_payment_and_activate(
        user_id=user["id"],
        razorpay_order_id=str(body.get("razorpay_order_id") or "").strip(),
        razorpay_payment_id=str(body.get("razorpay_payment_id") or "").strip(),
        razorpay_signature=str(body.get("razorpay_signature") or "").strip(),
        plan_code=str(body.get("plan_code") or "").strip(),
        coupon_code=str(body.get("coupon_code") or "").strip(),
    )
    if st >= 400:
        extra = {k: v for k, v in res.items() if k != "error"}
        return json_err(res.get("error", "Payment verification failed."), status=st, extra=extra, request=request)

    from executor import executor
    executor.reload_accounts()
    accounts = get_saas_db().get_user_exchange_accounts(user["id"], include_secrets=False)
    res["next_step"] = _compute_next_onboarding_step(user, res["entitlements"], accounts)
    return json_ok(res, status=st, request=request)


# ── Billing & Webhooks ─────────────────────────────────────────────────────────
async def api_billing_validate_coupon(request: web.Request) -> web.Response:
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    code = (body.get("code") or body.get("coupon_code") or "").strip()
    plan_code = (body.get("plan_code") or "").strip()
    db = get_saas_db()
    if plan_code:
        ev = db.validate_coupon_for_user(code, user["id"], plan_code)
        status_code = 200 if ev.get("valid") else 400
        return json_ok({"ok": bool(ev.get("valid")), **ev}, status=status_code, request=request)

    estimates: Dict[str, Any] = {}
    first_valid = None
    first_err = "Coupon cannot be applied to any public plan."
    for p_code in PUBLIC_PLAN_CODES:
        ev = db.validate_coupon_for_user(code, user["id"], p_code)
        estimates[p_code] = ev
        if ev.get("valid") and first_valid is None:
            first_valid = ev
        elif not ev.get("valid") and first_err == "Coupon cannot be applied to any public plan.":
            first_err = ev.get("error", first_err)
    if first_valid is None:
        return json_ok({"ok": False, "valid": False, "error": first_err, "estimates": estimates}, status=400, request=request)
    return json_ok({
        "ok": True,
        "valid": True,
        "code": first_valid["code"],
        "discount_type": first_valid["discount_type"],
        "discount_value": first_valid["discount_value"],
        "applicable_plans": first_valid["applicable_plans"],
        "note": first_valid.get("note", ""),
        "estimates": estimates,
    }, request=request)


async def api_billing_checkout(request: web.Request) -> web.Response:
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    plan_code = (body.get("plan_code") or "autotrade_monthly").strip()
    provider = (body.get("provider") or "razorpay").strip().lower()
    coupon_code = (body.get("coupon_code") or "").strip()
    if provider != "razorpay":
        return json_err("Only Razorpay India (INR: UPI / Cards / NetBanking) checkout is enabled.", status=400)
    fwd_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip()
    scheme = fwd_proto or request.scheme or "https"
    base_url = f"{scheme}://{request.host}" if request.host else ""
    async with aiohttp.ClientSession() as s:
        res = await create_checkout_link(s, user, plan_code=plan_code, provider=provider, base_url=base_url, coupon_code=coupon_code)
    if res.get("activated_immediately"):
        from executor import executor
        executor.reload_accounts()
        delivery = await deliver_payment_receipt(
            user["id"],
            plan_code,
            reference_id=str(res.get("reference_id") or ""),
            tg_notifier=notify_plan_activated_telegram,
        )
        if not res.get("receipt") and delivery.get("receipt"):
            res["receipt"] = delivery["receipt"]
        res["email_receipt_sent"] = bool(delivery.get("email_sent"))
        res["telegram_receipt_sent"] = bool(delivery.get("telegram_sent"))
        db = get_saas_db()
        ent = db.get_entitlements(user["id"])
        accounts = db.get_user_exchange_accounts(user["id"], include_secrets=False)
        res["entitlements"] = ent
        res["accounts_count"] = len(accounts)
        res["next_step"] = _compute_next_onboarding_step(user, ent, accounts)
    return json_ok(res, status=200 if res.get("ok") or res.get("mode") == "manual_fallback" else 400)


async def api_billing_status(request: web.Request) -> web.Response:
    """
    Polled in background by /portal after payment (or on ?payment=success return).
    Checks any pending gateway checkout session, activates subscription automatically if paid,
    reloads executor accounts, and tells the frontend which setup step to open next.
    """
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp

    db = get_saas_db()
    ref_q = (request.query.get("ref") or "").strip()
    pending_rows = db.get_pending_checkout_sessions(user_id=user["id"])
    if ref_q:
        specific = db.get_checkout_session(ref_q)
        if specific and int(specific["user_id"]) == int(user["id"]) and specific["status"] == "pending":
            if not any(p["reference_id"] == specific["reference_id"] for p in pending_rows):
                pending_rows.insert(0, specific)

    newly_activated = False
    activated_plan = ""
    activated_ref = ""
    if pending_rows:
        async with aiohttp.ClientSession() as s:
            for row in pending_rows:
                try:
                    res = await verify_checkout_session_status(s, row)
                    if res.get("status") == "activated":
                        newly_activated = True
                        activated_plan = res.get("plan_code") or row["plan_code"]
                        activated_ref = str(res.get("reference_id") or row.get("reference_id") or "")
                except Exception as e_chk:
                    logger.warning(f"On-demand billing check error for user {user['id']}: {e_chk}")

    receipt_obj = None
    if newly_activated:
        from executor import executor
        executor.reload_accounts()
        delivery = await deliver_payment_receipt(
            user["id"],
            activated_plan,
            reference_id=activated_ref,
            tg_notifier=notify_plan_activated_telegram,
        )
        receipt_obj = delivery.get("receipt")

    ent = db.get_entitlements(user["id"])
    accounts = db.get_user_exchange_accounts(user["id"], include_secrets=False)
    latest_checkout = db.get_latest_user_checkout(user["id"])
    return json_ok({
        "newly_activated": newly_activated,
        "activated_plan": activated_plan,
        "receipt": receipt_obj,
        "entitlements": ent,
        "latest_checkout": latest_checkout,
        "accounts_count": len(accounts),
        "next_step": _compute_next_onboarding_step(user, ent, accounts),
    })


async def api_billing_receipts(request: web.Request) -> web.Response:
    """List customer's paid payment receipts & billing history (GET /api/billing/receipts)."""
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    try:
        limit = max(1, min(200, int(request.query.get("limit") or "50")))
    except Exception:
        limit = 50
    receipts = get_saas_db().get_user_payment_receipts(user["id"], limit=limit)
    return json_ok({"ok": True, "receipts": receipts}, request=request)


async def api_billing_receipt_detail(request: web.Request) -> web.Response:
    """Get a single payment receipt in JSON or printable HTML (?format=html)."""
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    ref = (request.match_info.get("ref") or "").strip()
    if not ref:
        return json_err("Receipt reference is required.", status=400, request=request)
    is_admin = (user.get("role") or "").strip().lower() == "admin"
    receipt = get_saas_db().get_payment_receipt_by_ref(ref, user_id=None if is_admin else user["id"])
    if not receipt:
        return json_err("Payment receipt not found.", status=404, request=request)
    fmt = (request.query.get("format") or "json").strip().lower()
    if fmt == "html":
        return web.Response(
            text=render_payment_receipt_html(receipt, printable=True),
            content_type="text/html",
            charset="utf-8",
        )
    return json_ok({"ok": True, "receipt": receipt}, request=request)


async def api_webhook_handler(request: web.Request) -> web.Response:
    provider = request.match_info.get("provider", "").strip().lower()
    raw_body = await request.read()
    status, payload = process_webhook_event(provider, dict(request.headers), raw_body)
    if status == 200 and payload.get("status") == "activated":
        from executor import executor
        executor.reload_accounts()
        if payload.get("user_id") and payload.get("plan_code"):
            await deliver_payment_receipt(
                int(payload["user_id"]),
                str(payload["plan_code"]),
                reference_id=str(payload.get("reference_id") or ""),
                event_id=str(payload.get("event_id") or ""),
                tg_notifier=notify_plan_activated_telegram,
            )
    return json_ok(payload, status=status)


# ── Admin RBAC APIs ────────────────────────────────────────────────────────────
async def api_admin_overview(request: web.Request) -> web.Response:
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    from saas_worker import signal_worker
    from web_dashboard import get_all_ledger_summaries
    overview = get_saas_db().get_admin_overview_stats()
    summaries = get_all_ledger_summaries()
    saas_bank_total = 0.0
    saas_deposit_total = 0.0
    saas_cashflows_complete = True
    for u in overview.get("users") or []:
        _attach_ledger_summaries(u.get("accounts") or [], summaries)
        for a in u.get("accounts") or []:
            ledger_row = a.get("ledger") or {}
            if ledger_row.get("bank_withdrawn_inr") is None:
                saas_cashflows_complete = False
            else:
                saas_bank_total += float(ledger_row["bank_withdrawn_inr"])
                saas_deposit_total += float(ledger_row.get("external_deposits_inr") or 0.0)
    worker_accounts = await _get_worker_accounts_overview_async()
    worker_cashflows_complete = all(wa.get("bank_withdrawn_inr") is not None for wa in worker_accounts)
    worker_bank_total = sum(float(wa["bank_withdrawn_inr"]) for wa in worker_accounts if wa.get("bank_withdrawn_inr") is not None)
    worker_deposits_complete = all(wa.get("external_deposits_inr") is not None for wa in worker_accounts)
    worker_deposit_total = sum(float(wa["external_deposits_inr"]) for wa in worker_accounts if wa.get("external_deposits_inr") is not None)
    overview["worker_accounts"] = worker_accounts
    overview["ledger_totals"] = {
        "worker_bank_withdrawn_inr": round(worker_bank_total, 2) if worker_cashflows_complete else None,
        "saas_bank_withdrawn_inr": round(saas_bank_total, 2) if saas_cashflows_complete else None,
        "total_bank_withdrawn_inr": round(worker_bank_total + saas_bank_total, 2) if worker_cashflows_complete and saas_cashflows_complete else None,
        "worker_external_deposits_inr": round(worker_deposit_total, 2) if worker_deposits_complete else None,
        "saas_external_deposits_inr": round(saas_deposit_total, 2) if saas_cashflows_complete else None,
        "total_external_deposits_inr": round(worker_deposit_total + saas_deposit_total, 2) if worker_deposits_complete and saas_cashflows_complete else None,
    }
    worker_metrics = signal_worker.get_metrics()
    proxy_pool = get_saas_db().get_proxy_pool_stats()
    overview["worker"] = worker_metrics
    overview["readiness"] = _get_saas_system_readiness(worker_metrics)
    overview["static_egress_ip"] = _get_static_egress_ip()
    overview["proxy_configured"] = bool(get_configured_proxy_pool() or get_configured_proxy_url())
    overview["proxy_pool"] = proxy_pool
    return json_ok(overview, request=request)


async def api_admin_account_ledger_update(request: web.Request) -> web.Response:
    admin_user, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    acc_id_raw = request.match_info.get("id", "")
    if not acc_id_raw.isdigit():
        return json_err("Invalid account id.", status=400)
    acc_id = int(acc_id_raw)
    acc = get_saas_db().get_exchange_account(acc_id, include_secrets=False)
    if not acc:
        return json_err("SaaS exchange account not found.", status=404)
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    return await _handle_saas_ledger_calibration(acc_id, body, int((admin_user or {}).get("id") or acc["user_id"]))


async def api_admin_worker_ledger_update(request: web.Request) -> web.Response:
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    admin_secret = (os.getenv("ADMIN_API_SECRET") or "").strip()
    if not admin_secret:
        return json_err("ADMIN_API_SECRET is not configured for remote worker ledger updates.", status=503)
    worker_base = (
        os.getenv("LIVE_WORKER_URL")
        or "https://worker-production-e82be7c6.up.railway.app"
    ).strip().rstrip("/")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
            async with s.post(
                f"{worker_base}/api/admin/ledger",
                json=body,
                headers={"Authorization": f"Bearer {admin_secret}"},
            ) as resp:
                data = await resp.json()
                if resp.status != 200:
                    return json_err(data.get("error") or "Worker rejected ledger update.", status=resp.status)
    except Exception as e:
        return json_err(f"Failed to update worker ledger: {e}", status=502)
    import web_dashboard as wd
    wd._worker_proxy_cache.clear()
    return json_ok(data)


async def api_admin_kill_switch(request: web.Request) -> web.Response:
    admin_user, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    paused = bool(body.get("paused"))
    db = get_saas_db()
    db.set_global_trading_paused(paused)
    if admin_user and admin_user.get("id"):
        db.log_audit(admin_user["id"], "kill_switch", "paused" if paused else "resumed", f"Global kill switch set to {paused}")
    return json_ok({"global_trading_paused": paused})


async def api_admin_grant_subscription(request: web.Request) -> web.Response:
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    uid = body.get("user_id")
    plan_code = (body.get("plan_code") or "autotrade_monthly").strip()
    status = (body.get("status") or "active").strip()
    days = body.get("duration_days")
    if not str(uid).isdigit() or plan_code not in PLAN_ENTITLEMENTS:
        return json_err("Valid user_id and plan_code are required.", status=400)
    db = get_saas_db()
    if not db.get_user_by_id(int(uid)):
        return json_err("User not found.", status=404)
    sub = db.set_subscription(
        user_id=int(uid),
        plan_code=plan_code,
        status=status,
        provider="manual",
        duration_days=int(days) if days is not None else None,
    )
    db.log_audit(int(uid), "billing", status, f"Admin granted {plan_code} ({status})")
    from executor import executor
    executor.reload_accounts()
    return json_ok({"subscription": sub, "entitlements": db.get_entitlements(int(uid))})


async def api_admin_toggle_user(request: web.Request) -> web.Response:
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    uid_raw = request.match_info.get("id", "")
    if not uid_raw.isdigit():
        return json_err("Invalid user id.", status=400)
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    is_active = bool(body.get("is_active", True))
    db = get_saas_db()
    updated = db.update_user_profile(int(uid_raw), is_active=is_active)
    if not updated:
        return json_err("User not found.", status=404)
    db.log_audit(int(uid_raw), "account", "activated" if is_active else "suspended", f"Admin set user is_active={is_active}")
    from executor import executor
    executor.reload_accounts()
    return json_ok({"user": _sanitize_user(updated)})


async def api_admin_user_role(request: web.Request) -> web.Response:
    admin_user, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    uid_raw = request.match_info.get("id", "")
    if not uid_raw.isdigit():
        return json_err("Invalid user id.", status=400, request=request)
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    target_uid = int(uid_raw)
    if admin_user and int(admin_user.get("id") or 0) == target_uid:
        return json_err("You cannot change your own admin role while signed in.", status=400, request=request)
    role = str(body.get("role") or "").strip().lower()
    db = get_saas_db()
    try:
        updated = db.set_user_role(target_uid, role)
    except ValueError as ve:
        return json_err(str(ve), status=400, request=request)
    if not updated:
        return json_err("User not found.", status=404, request=request)
    db.log_audit(
        target_uid,
        "admin",
        f"role_{updated['role']}",
        f"Admin #{(admin_user or {}).get('id') or '?'} updated role to {updated['role']}",
    )
    from executor import executor
    executor.reload_accounts()
    return json_ok({"user": _sanitize_user(updated)}, request=request)


async def api_admin_revoke_subscription(request: web.Request) -> web.Response:
    admin_user, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    uid = body.get("user_id")
    if not str(uid).isdigit():
        return json_err("Valid user_id is required.", status=400)
    db = get_saas_db()
    if not db.get_user_by_id(int(uid)):
        return json_err("User not found.", status=404)
    sub = db.set_subscription(
        user_id=int(uid),
        plan_code="unpaid",
        status="cancelled",
        provider="manual",
        duration_days=0,
    )
    db.log_audit(int(uid), "billing", "revoked", f"Admin revoked subscription (by Admin #{(admin_user or {}).get('id') or '?'})")
    from executor import executor
    executor.reload_accounts()
    return json_ok({"subscription": sub, "entitlements": db.get_entitlements(int(uid))})


async def api_admin_account_toggle(request: web.Request) -> web.Response:
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    acc_id_raw = request.match_info.get("id", "")
    if not acc_id_raw.isdigit():
        return json_err("Invalid account id.", status=400)
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    bot_enabled = bool(body.get("bot_enabled", True))
    db = get_saas_db()
    acc = db.set_exchange_account_enabled(int(acc_id_raw), bot_enabled)
    if not acc:
        return json_err("Exchange account not found.", status=404)
    db.log_audit(acc["user_id"], "account", "resumed" if bot_enabled else "paused", f"Admin set bot_enabled={bot_enabled} on account #{acc_id_raw}", account_id=int(acc_id_raw))
    from executor import executor
    executor.reload_accounts()
    return json_ok({"account": acc})


async def api_admin_account_test(request: web.Request) -> web.Response:
    admin_user, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    acc_id_raw = request.match_info.get("id", "")
    if not acc_id_raw.isdigit():
        return json_err("Invalid account id.", status=400)
    st, res = await _run_exchange_account_test(int(acc_id_raw), int((admin_user or {}).get("id") or 1))
    return json_ok(res, status=st)


async def api_admin_approve_checkout(request: web.Request) -> web.Response:
    admin_user, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    ref_id = (request.match_info.get("ref") or "").strip()
    if not ref_id:
        return json_err("Checkout reference_id is required.", status=400)
    db = get_saas_db()
    cs = db.get_checkout_session(ref_id)
    if not cs:
        return json_err("Checkout session not found.", status=404)
    if cs.get("status") == "paid":
        return json_ok({"ok": True, "already_paid": True, "reference_id": ref_id, "entitlements": db.get_entitlements(int(cs["user_id"]))})
    ev_id = f"manual_approved_{ref_id}"
    db.record_payment_event_if_new(
        provider="manual_upi",
        event_id=ev_id,
        status="manual.approved",
        user_id=int(cs["user_id"]),
        plan_code=str(cs["plan_code"]),
        amount_minor=int(cs.get("amount_minor") or 0),
        currency=str(cs.get("currency") or "INR").upper(),
        raw_payload=json.dumps({"approved_by_admin": (admin_user or {}).get("id"), "reference_id": ref_id}),
    )
    act = activate_subscription_for_payment(
        user_id=int(cs["user_id"]),
        plan_code=str(cs["plan_code"]),
        provider="manual_upi",
        reference_id=ref_id,
        event_id=ev_id,
        amount_minor=int(cs.get("amount_minor") or 0),
        currency=str(cs.get("currency") or "INR").upper(),
        coupon_code=str(cs.get("coupon_code") or ""),
        source=f"admin_approved:{(admin_user or {}).get('id') or 'admin'}",
    )
    from executor import executor
    executor.reload_accounts()
    receipt_obj = None
    try:
        delivery = await deliver_payment_receipt(
            int(cs["user_id"]),
            str(cs["plan_code"]),
            reference_id=ref_id,
            event_id=ev_id,
            tg_notifier=notify_plan_activated_telegram,
        )
        receipt_obj = delivery.get("receipt")
    except Exception:
        receipt_obj = db.get_payment_receipt_by_ref(ref_id, user_id=int(cs["user_id"]))
    return json_ok({"ok": True, "activation": act, "receipt": receipt_obj, "entitlements": db.get_entitlements(int(cs["user_id"]))})


async def api_internal_saas_fanout(request: web.Request) -> web.Response:
    """Internal Worker -> SaaS Web bridge endpoint protected by ADMIN_API_SECRET Bearer token."""
    expected = (os.getenv("ADMIN_API_SECRET") or "").strip()
    if not expected:
        return json_err("ADMIN_API_SECRET is not configured.", status=503)
    auth_hdr = (request.headers.get("Authorization") or "").strip()
    token = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
    if not token or not hmac.compare_digest(token, expected):
        return json_err("Unauthorized", status=401)
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    candidates = body.get("candidates")
    if not isinstance(candidates, list):
        return json_err("candidates list is required.", status=400)
    clean_cands = [
        c for c in candidates
        if isinstance(c, dict) and c.get("symbol") and c.get("signal")
        and c.get("entry") is not None and c.get("sl") is not None and c.get("tp1") is not None
    ]
    shock_ctx = body.get("shock_ctx") if isinstance(body.get("shock_ctx"), dict) else None
    from saas_worker import signal_worker
    queued = False
    if clean_cands:
        queued = await signal_worker.enqueue_batch(clean_cands, shock_ctx=shock_ctx)
        logger.info(f"⚡ Internal SaaS signal bridge queued {len(clean_cands)} candidate(s) for multi-tenant execution.")
    return json_ok({"ok": True, "queued": queued, "count": len(clean_cands), "metrics": signal_worker.get_metrics()})


def _schedule_admin_tg_alert(text: str) -> None:
    """Fire-and-forget admin Telegram alert for portal login/signup/account sync events."""
    bot_tok = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    admin_cid = (os.getenv("TELEGRAM_CHAT_ID") or "771305593").strip()
    if not bot_tok or not admin_cid:
        return

    async def _send():
        try:
            import aiohttp
            url = f"https://api.telegram.org/bot{bot_tok}/sendMessage"
            async with aiohttp.ClientSession() as sess:
                await sess.post(url, json={"chat_id": admin_cid, "text": text, "parse_mode": "HTML"}, timeout=aiohttp.ClientTimeout(total=6))
        except Exception:
            pass

    try:
        asyncio.create_task(_send())
    except Exception:
        pass


async def api_internal_saas_sync(request: web.Request) -> web.Response:
    """Internal Worker <- SaaS Web sync endpoint returning users, plans, and connected exchange accounts."""
    expected = (os.getenv("ADMIN_API_SECRET") or "").strip()
    if not expected:
        return json_err("ADMIN_API_SECRET is not configured.", status=503)
    auth_hdr = (request.headers.get("Authorization") or "").strip()
    token = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
    if not token or not hmac.compare_digest(token, expected):
        return json_err("Unauthorized", status=401)
    overview = get_saas_db().get_admin_overview_stats()
    users_out = []
    for u in overview.get("users") or []:
        ent = u.get("entitlements") or {}
        accs = [
            {
                "id": a.get("id"),
                "label": a.get("label"),
                "exchange": a.get("exchange"),
                "bot_enabled": bool(a.get("bot_enabled", 1)),
                "is_active": bool(a.get("is_active", 1)),
                "auto_trade_enabled": bool(a.get("auto_trade_enabled", 1)),
            }
            for a in (u.get("accounts") or [])
        ]
        users_out.append({
            "id": u.get("id"),
            "full_name": u.get("full_name"),
            "email": u.get("email"),
            "role": u.get("role"),
            "telegram_chat_id": str(u.get("telegram_chat_id") or "").strip(),
            "plan_code": ent.get("plan_code") or "unpaid",
            "plan_status": ent.get("status") or "inactive",
            "is_active": bool(u.get("is_active", 1)),
            "accounts": accs,
        })
    return json_ok({"ok": True, "users": users_out, "total_users": len(users_out)})


async def api_admin_affiliate_update(request: web.Request) -> web.Response:
    admin_user, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    body, err = await _read_json_body(request)
    if err is not None:
        return err

    aff_url = body.get("shark_affiliate_url")
    if aff_url is not None:
        clean_url = str(aff_url).strip()
        if clean_url and not clean_url.lower().startswith(("https://", "http://")):
            return json_err("Affiliate URL must start with https:// or http://", status=400)
    else:
        clean_url = None

    aff_code = str(body.get("shark_affiliate_code")).strip() if "shark_affiliate_code" in body and body.get("shark_affiliate_code") is not None else None
    req_uid = bool(body.get("require_shark_uid")) if "require_shark_uid" in body else None

    db = get_saas_db()
    cfg = db.set_affiliate_config(
        shark_affiliate_url=clean_url,
        shark_affiliate_code=aff_code,
        require_shark_uid=req_uid,
    )
    if admin_user and admin_user.get("id"):
        db.log_audit(admin_user["id"], "affiliate", "updated", f"Updated Shark affiliate config (url_set={bool(cfg['shark_affiliate_url'])}, require_uid={cfg['require_shark_uid']})")
    return json_ok({"affiliate": cfg})


async def api_admin_user_affiliate_verify(request: web.Request) -> web.Response:
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    uid_raw = request.match_info.get("id", "")
    if not uid_raw.isdigit():
        return json_err("Invalid user id.", status=400)
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    aff_status = str(body.get("affiliate_status") or "verified").strip().lower()
    if aff_status not in ("pending", "verified", "direct"):
        return json_err("affiliate_status must be pending, verified, or direct.", status=400)

    db = get_saas_db()
    updated = db.update_user_profile(
        int(uid_raw),
        affiliate_status=aff_status,
        shark_uid=body.get("shark_uid") if "shark_uid" in body else None,
    )
    if not updated:
        return json_err("User not found.", status=404)
    db.log_audit(int(uid_raw), "affiliate", aff_status, f"Admin marked partner affiliate status as {aff_status} (UID={updated.get('shark_uid') or '-'})")
    return json_ok({"user": _sanitize_user(updated)})


async def api_admin_reset_user_password(request: web.Request) -> web.Response:
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    uid_raw = request.match_info.get("id", "")
    if not uid_raw.isdigit():
        return json_err("Invalid user id.", status=400)
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    new_pw = str(body.get("new_password") or "")
    if len(new_pw) < 6:
        return json_err("New password must be at least 6 characters.", status=400)
    db = get_saas_db()
    updated = db.reset_user_password(int(uid_raw), new_pw)
    if not updated:
        return json_err("User not found.", status=404)
    db.log_audit(int(uid_raw), "auth", "password_reset", "Admin reset customer portal password.")
    return json_ok({"ok": True, "user_id": int(uid_raw)})


async def api_admin_coupons_list(request: web.Request) -> web.Response:
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    return json_ok({"coupons": get_saas_db().list_coupons(include_inactive=True)}, request=request)


async def api_admin_coupons_create(request: web.Request) -> web.Response:
    admin_user, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    db = get_saas_db()
    try:
        valid_days_raw = body.get("valid_days")
        valid_days = int(valid_days_raw) if str(valid_days_raw or "").strip().isdigit() else None
        cpn = db.create_coupon(
            code=str(body.get("code") or ""),
            discount_type=str(body.get("discount_type") or "percent"),
            discount_value=float(body.get("discount_value") or 0),
            applicable_plans=str(body.get("applicable_plans") or "all"),
            max_uses=int(body.get("max_uses") or 0),
            per_user_limit=int(body.get("per_user_limit") if body.get("per_user_limit") is not None else 1),
            valid_days=valid_days,
            expires_at=str(body.get("expires_at") or ""),
            note=str(body.get("note") or ""),
            is_active=bool(body.get("is_active", True)),
        )
    except (ValueError, TypeError) as ve:
        return json_err(str(ve), status=400, request=request)
    if admin_user and admin_user.get("id"):
        db.log_audit(admin_user["id"], "coupon", "created", f"Admin created coupon {cpn['code']} ({cpn['discount_type']}={cpn['discount_value']}, plans={cpn['applicable_plans']})")
    return json_ok({"coupon": cpn}, status=201, request=request)


async def api_admin_coupons_toggle(request: web.Request) -> web.Response:
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    cid_raw = request.match_info.get("id", "")
    if not cid_raw.isdigit():
        return json_err("Invalid coupon id.", status=400, request=request)
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    cpn = get_saas_db().toggle_coupon(int(cid_raw), bool(body.get("is_active", True)))
    if not cpn:
        return json_err("Coupon not found.", status=404, request=request)
    return json_ok({"coupon": cpn}, request=request)


async def api_admin_coupons_update(request: web.Request) -> web.Response:
    admin_user, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    cid_raw = request.match_info.get("id", "")
    if not cid_raw.isdigit():
        return json_err("Invalid coupon id.", status=400, request=request)
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    db = get_saas_db()
    try:
        cpn = db.update_coupon(
            int(cid_raw),
            max_uses=body.get("max_uses"),
            used_count=body.get("used_count"),
            per_user_limit=body.get("per_user_limit"),
            is_active=body.get("is_active") if "is_active" in body else None,
            note=body.get("note") if "note" in body else None,
        )
    except (ValueError, TypeError) as ve:
        return json_err(str(ve), status=400, request=request)
    if not cpn:
        return json_err("Coupon not found.", status=404, request=request)
    if admin_user and admin_user.get("id"):
        db.log_audit(admin_user["id"], "coupon", "updated", f"Updated coupon {cpn['code']} (used={cpn['used_count']}/{cpn['max_uses']})")
    return json_ok({"coupon": cpn}, request=request)


async def api_admin_coupons_delete(request: web.Request) -> web.Response:
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    cid_raw = request.match_info.get("id", "")
    if not cid_raw.isdigit():
        return json_err("Invalid coupon id.", status=400, request=request)
    ok = get_saas_db().delete_coupon(int(cid_raw))
    if not ok:
        return json_err("Coupon not found.", status=404, request=request)
    return json_ok({"ok": True, "deleted_id": int(cid_raw)}, request=request)


# ── Self-Service Password Management ──────────────────────────────────────────
def _is_email_delivery_configured() -> bool:
    return is_email_delivery_configured()


def _is_telegram_delivery_configured() -> bool:
    return bool((os.getenv("FILTER_BOT_TOKEN") or "").strip() or (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip())


def _send_smtp_sync(smtp_host: str, smtp_port: int, smtp_user: str, smtp_pass: str, msg) -> None:
    _shared_send_smtp_sync(smtp_host, smtp_port, smtp_user, smtp_pass, msg)


async def _send_password_reset_email(
    to_email: str,
    full_name: str,
    reset_link: str,
    otp_code: str,
) -> bool:
    biz_name = (os.getenv("BUSINESS_NAME") or "AlphaSniper").strip()
    subject = f"{otp_code} is your {biz_name} password reset code"
    text_body = (
        f"Hi {full_name or 'there'},\n\n"
        f"Your 6-digit password reset OTP is: {otp_code}\n\n"
        f"Or open this link directly to set a new password:\n{reset_link}\n\n"
        f"This code and link expire in 20 minutes and can only be used once.\n\n"
        f"If you did not request a password reset, please ignore this email.\n\n"
        f"— {biz_name} Team"
    )
    return await send_transactional_email(
        to_email=to_email,
        subject=subject,
        text_body=text_body,
        log_label="password_reset",
    )


async def _send_password_reset_telegram(
    tg_chat_id: str,
    full_name: str,
    reset_link: str,
    otp_code: str,
) -> Tuple[bool, str]:
    if not tg_chat_id:
        return False, "no_chat_id"
    biz_name = (os.getenv("BUSINESS_NAME") or "AlphaSniper").strip()
    msg = (
        f"🔐 <b>{html.escape(biz_name)} Password Reset</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Hi {html.escape(full_name or 'Trader')},\n\n"
        f"Your 6-digit Reset OTP is: <code>{otp_code}</code>\n"
        f"⏱️ Valid for <b>20 minutes</b> (single-use).\n\n"
        f"Or open this direct reset link:\n{html.escape(reset_link)}\n\n"
        f"<i>If you didn't request this, ignore this message — your account stays protected.</i>"
    )
    try:
        return await send_saas_telegram_dm(str(tg_chat_id), msg)
    except Exception as e_tg:
        logger.warning(f"Failed sending Telegram password reset OTP to {tg_chat_id}: {e_tg}")
        return False, str(e_tg)


async def api_auth_forgot_password(request: web.Request) -> web.Response:
    """
    Issues a persistent DB-backed reset token + 6-digit OTP and delivers it via:
    - Telegram DM (@Alpha_Crypto_SignalBot / fallback Main Bot) if the user has a linked Telegram Chat ID
    - Email (Resend HTTPS API or SMTP) if configured
    """
    rl = _check_rate_limit(request)
    if rl is not None:
        return rl
    body, err = await _read_json_body(request)
    if err is not None:
        return err

    identifier = (body.get("identifier") or body.get("email") or "").strip()
    is_email = "@" in identifier and "." in identifier.split("@")[-1]
    is_tg = bool(re.fullmatch(r"-?\d{5,15}", identifier.lstrip("@")))
    if not identifier or (not is_email and not is_tg):
        return json_err("Enter your registered Email Address or numeric Telegram Chat ID.", status=400, request=request)

    email_configured = _is_email_delivery_configured()
    tg_configured = _is_telegram_delivery_configured()
    if not email_configured and not tg_configured:
        return json_err(
            "Password reset delivery is temporarily unavailable (neither Email nor Telegram Bot token is configured on server). Contact Admin.",
            status=503,
            request=request,
        )

    db = get_saas_db()
    user = db.resolve_user_by_identifier(identifier)

    if user and user.get("is_active", 1):
        tg_cid = (user.get("telegram_chat_id") or "").strip()
        user_email = (user.get("email") or "").strip().lower()
        sent_channels = []
        fail_notes = []

        if tg_cid or (user_email and email_configured):
            raw_token, otp_code = db.create_password_reset(user["id"], ttl_minutes=20)
            fwd_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip()
            scheme = fwd_proto or request.scheme or "https"
            req_base = f"{scheme}://{request.host}" if request.host else ""
            base_url = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/") or req_base
            reset_link = f"{base_url}/portal?reset_token={raw_token}" if base_url else f"/portal?reset_token={raw_token}"

            if tg_cid and tg_configured:
                ok_tg, tg_channel = await _send_password_reset_telegram(tg_cid, user.get("full_name", ""), reset_link, otp_code)
                if ok_tg:
                    sent_channels.append(f"telegram:{tg_channel}")
                else:
                    fail_notes.append(f"telegram({tg_channel})")
            elif tg_cid:
                fail_notes.append("telegram(no_bot_token)")

            if user_email and email_configured:
                if await _send_password_reset_email(user_email, user.get("full_name", ""), reset_link, otp_code):
                    sent_channels.append("email")
                else:
                    fail_notes.append("email(failed)")
        else:
            fail_notes.append("no_linked_telegram_or_email")

        fail_suffix = f" | failed: {', '.join(fail_notes)}" if fail_notes else ""
        db.log_audit(
            user["id"],
            "auth",
            "reset_requested",
            f"Password reset OTP requested (delivered: {', '.join(sent_channels) or 'none'}{fail_suffix}).",
        )

    if email_configured:
        msg = (
            "If an active account matches, a 6-digit reset OTP and direct reset link have been sent "
            "to your registered Email and/or linked Telegram (@Alpha_Crypto_SignalBot)."
        )
    else:
        msg = (
            "If your account has Telegram linked and you have tapped Start on @Alpha_Crypto_SignalBot, "
            "a 6-digit reset OTP and direct reset link have been sent to your Telegram DM (valid for 20 min). "
            "Haven't started @Alpha_Crypto_SignalBot yet? Tap Start on the bot in Telegram first, then request again "
            "(or contact Admin if Telegram wasn't linked to your account)."
        )
    return json_ok(
        {
            "ok": True,
            "email_configured": email_configured,
            "telegram_configured": tg_configured,
            "message": msg,
        },
        request=request,
    )


async def api_auth_reset_password(request: web.Request) -> web.Response:
    """Resets password via either email/Telegram magic reset token OR 6-digit OTP."""
    rl = _check_rate_limit(request)
    if rl is not None:
        return rl
    body, err = await _read_json_body(request)
    if err is not None:
        return err

    reset_token = (body.get("token") or "").strip()
    otp_code = (body.get("otp") or body.get("code") or "").strip()
    identifier = (body.get("identifier") or body.get("email") or "").strip()
    new_password = body.get("new_password") or ""

    if len(new_password) < 6:
        return json_err("New password must be at least 6 characters.", status=400, request=request)
    if len(new_password.encode("utf-8")) > 72:
        return json_err("Password cannot exceed 72 characters.", status=400, request=request)

    db = get_saas_db()
    target_uid: Optional[int] = None
    if reset_token:
        target_uid = db.consume_password_reset_by_token(reset_token)
    elif otp_code and identifier:
        if not re.fullmatch(r"\d{6}", otp_code):
            return json_err("Enter the valid 6-digit numeric reset OTP.", status=400, request=request)
        candidate = db.resolve_user_by_identifier(identifier)
        if candidate and candidate.get("is_active", 1):
            target_uid = db.consume_password_reset_by_otp(candidate["id"], otp_code)
    else:
        return json_err("Provide either a reset token link OR your Email/Telegram ID + 6-digit OTP.", status=400, request=request)

    if target_uid is None:
        return json_err("Invalid or expired reset link/OTP. Please request a fresh code.", status=400, request=request)

    updated = db.reset_user_password(target_uid, new_password)
    if not updated:
        return json_err("User not found.", status=404, request=request)

    db.log_audit(target_uid, "auth", "password_reset", "Password reset via self-service token/OTP.")
    return json_ok({
        "ok": True,
        "message": "Password reset successfully! You can now log in with your new password.",
    }, request=request)


async def api_auth_change_password(request: web.Request) -> web.Response:
    """Self-service password change for authenticated users."""
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    body, err = await _read_json_body(request)
    if err is not None:
        return err

    current_password = body.get("current_password") or ""
    new_password = body.get("new_password") or ""

    if len(new_password) < 6:
        return json_err("New password must be at least 6 characters.", status=400, request=request)
    if len(new_password.encode("utf-8")) > 72:
        return json_err("Password cannot exceed 72 characters.", status=400, request=request)

    existing_hash = (user.get("password_hash") or "").strip()
    if existing_hash:
        if not current_password:
            return json_err("Current password is required.", status=400, request=request)
        if not verify_password(current_password, existing_hash):
            return json_err("Current password is incorrect.", status=401, request=request)

    db = get_saas_db()
    updated = db.reset_user_password(user["id"], new_password)
    if not updated:
        return json_err("Failed to update password.", status=500, request=request)

    db.log_audit(user["id"], "auth", "password_changed", "Password changed by user.")
    return json_ok({"ok": True, "message": "Password updated successfully."}, request=request)


_LEGAL_SECTIONS: Dict[str, Tuple[str, str]] = {
    "/terms": (
        "Terms & Conditions",
        """
        <p>By accessing or subscribing to <b>{biz}</b>, you agree to these Terms &amp; Conditions governing our non-custodial technical analysis, Telegram signal filtering, and automated API workflow software.</p>
        <h3>1. Nature of Service (Software-Only Subscription)</h3>
        <p>{biz} provides subscription-based algorithmic signal analytics and order-execution automation software. We do <b>not</b> accept trading deposits, manage pooled capital, provide investment advisory, or act as a broker or exchange.</p>
        <h3>2. Non-Custodial Funds &amp; API Permissions</h3>
        <p>All funds stay inside your own exchange account at all times. You must keep <b>Withdrawals disabled</b> on API keys connected to our portal and whitelist only the server IP displayed inside your setup dashboard.</p>
        <h3>3. Fixed Execution Parameters &amp; Market Risk</h3>
        <p>Automated workflow execution applies system-defined risk controls (10x fixed leverage cap, 4.0% free wallet margin per setup, 1 exchange account per subscription). Automated market execution carries substantial market risk and possible capital loss. Historical backtests or indicator alerts do not guarantee future performance.</p>
        <h3>4. Subscriptions &amp; Auto-Stop</h3>
        <p>Subscriptions cover fixed terms (Signals Monthly ₹1,000/30d, Auto-Trade Monthly ₹1,800/30d, Auto-Trade Quarterly ₹4,800/90d). Automated signal delivery and new order execution stop automatically upon expiry unless renewed.</p>
        """,
    ),
    "/privacy": (
        "Privacy Policy",
        """
        <p>{biz} respects customer privacy and handles account data strictly to deliver portal access, billing verification, and software alerts.</p>
        <h3>1. Data We Collect</h3>
        <p>We collect account registration details (name, email, hashed password), optional Telegram Chat ID for alert delivery, billing transaction references, and encrypted exchange API keys supplied by you.</p>
        <h3>2. Encryption &amp; Security</h3>
        <p>Passwords are salted and hashed with bcrypt. Exchange API keys and secrets are encrypted at rest using Fernet symmetric encryption and never logged or exposed in plaintext after saving.</p>
        <h3>3. Data Sharing &amp; Deletion</h3>
        <p>We do not sell or rent customer data to third parties. Data is shared only with Razorpay India (UPI, Cards &amp; NetBanking payment processor) during checkout verification or when required by applicable law. You can disconnect API keys anytime inside your portal or request account deletion via <b>{email}</b>.</p>
        """,
    ),
    "/refund-policy": (
        "Refund & Cancellation Policy",
        """
        <p>Thank you for choosing <b>{biz}</b>. Because subscriptions grant immediate digital access to software signals and automated infrastructure, please review our cancellation and refund terms below.</p>
        <h3>1. Cancellation</h3>
        <p>You may cancel automated trading or pause your exchange bot anytime from the portal. Cancelling stops future automated order placement and prevents renewal, while any open positions retain exchange SL/TP protection.</p>
        <h3>2. Refund Eligibility</h3>
        <ul>
          <li><b>Duplicate / Failed Charges:</b> Any verified duplicate deduction or failed activation where payment settled is refunded 100%.</li>
          <li><b>Pre-Activation Request:</b> If a customer has not consumed signal delivery or automated trade execution, refund requests raised within <b>48 hours</b> of payment are reviewed on a case-by-case basis.</li>
          <li><b>After Software Usage:</b> Once active subscription days or automated executions have been used, fees for the active period are generally non-refundable.</li>
        </ul>
        <h3>3. Processing Timeline</h3>
        <p>Approved refunds are credited back to the original payment method within <b>5–7 business days</b>. Email payment reference details to <b>{email}</b>.</p>
        """,
    ),
    "/contact": (
        "Contact Us",
        """
        <p>For billing support, Razorpay India (UPI / Cards / NetBanking) activation checks, technical questions, or compliance inquiries, reach our team using the verified channels below:</p>
        <div class="info-box">
          <p><b>Business / Brand Name:</b> {biz}</p>
          <p><b>Support Email:</b> <a href="mailto:{email}">{email}</a></p>
          <p><b>WhatsApp / Support Phone:</b> {phone_html}</p>
          <p><b>Operating Address:</b> {addr}</p>
          <p><b>Telegram Bot Support:</b> @Alpha_Crypto_SignalBot</p>
          <p><b>Support Hours:</b> Monday – Saturday, 10:00 AM – 7:00 PM IST</p>
        </div>
        """,
    ),
}


def _render_legal_page(path: str) -> web.Response:
    canon = "/refund-policy" if path == "/refund" else path
    title, raw_body = _LEGAL_SECTIONS.get(canon, _LEGAL_SECTIONS["/terms"])
    biz = html.escape((os.getenv("BUSINESS_NAME") or "AlphaSniper Software").strip())
    email = html.escape((os.getenv("SUPPORT_EMAIL") or "support@alphasniper.app").strip())
    phone_raw = (os.getenv("SUPPORT_PHONE") or "+91 8006223423").strip()
    phone_digits = re.sub(r"\D+", "", phone_raw)
    if len(phone_digits) == 10:
        wa_digits = "91" + phone_digits
    else:
        wa_digits = phone_digits
    if wa_digits:
        phone_html = f'{html.escape(phone_raw)} (<a href="https://wa.me/{wa_digits}" target="_blank" rel="noopener noreferrer">Chat on WhatsApp ↗</a>)'
    else:
        phone_html = html.escape(phone_raw)
    addr = html.escape((os.getenv("BUSINESS_ADDRESS") or "India (Online SaaS Software Operations)").strip())
    body_html = raw_body.format(biz=biz, email=email, phone=html.escape(phone_raw), phone_html=phone_html, addr=addr)
    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(title)} — {biz}</title>
  <style>
    body {{ margin:0; background:#070b14; color:#cbd5e1; font-family:Inter,system-ui,sans-serif; line-height:1.65; }}
    .wrap {{ max-width:860px; margin:0 auto; padding:28px 18px 60px; }}
    header {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; padding-bottom:18px; border-bottom:1px solid #1e293b; }}
    header a {{ color:#38bdf8; text-decoration:none; font-size:13px; font-weight:600; margin-left:14px; }}
    .brand {{ font-size:18px; font-weight:800; color:#fff; margin-left:0 !important; }}
    main {{ background:rgba(15,23,42,.8); border:1px solid #1e293b; border-radius:16px; padding:28px; margin-top:24px; }}
    h1 {{ color:#fff; margin:0 0 12px; font-size:26px; }}
    h3 {{ color:#38bdf8; margin:22px 0 8px; font-size:15px; }}
    p, li {{ font-size:14px; color:#cbd5e1; }}
    a {{ color:#38bdf8; }}
    .info-box {{ background:#0f172a; border:1px solid #334155; border-radius:12px; padding:16px; margin-top:14px; }}
    footer {{ margin-top:28px; padding-top:16px; border-top:1px solid #1e293b; display:flex; flex-wrap:wrap; gap:16px; font-size:12px; color:#64748b; }}
    footer a {{ color:#94a3b8; text-decoration:none; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <a href="/" class="brand">🦈 {biz}</a>
      <nav>
        <a href="/">Home</a>
        <a href="/#public-pricing">Pricing</a>
        <a href="/terms">Terms</a>
        <a href="/privacy">Privacy</a>
        <a href="/refund-policy">Refund Policy</a>
        <a href="/contact">Contact</a>
      </nav>
    </header>
    <main>
      <h1>{html.escape(title)}</h1>
      {body_html}
    </main>
    <footer>
      <span>&copy; 2026 {biz}. Software-only subscription service.</span>
      <a href="/terms">Terms &amp; Conditions</a>
      <a href="/privacy">Privacy Policy</a>
      <a href="/refund-policy">Refund Policy</a>
      <a href="/contact">Contact Us</a>
    </footer>
  </div>
</body>
</html>"""
    return web.Response(text=doc, content_type="text/html")


async def legal_page_handler(request: web.Request) -> web.Response:
    return _render_legal_page(request.path)


async def _notify_user_ip_changed(user_obj: Dict[str, Any], old_ip: str, new_ip: str) -> Dict[str, bool]:
    """Notifies an existing user via Telegram DM and Email when their static whitelist IP changes."""
    if not new_ip or old_ip == new_ip:
        return {"telegram": False, "email": False}
    biz_name = (os.getenv("BUSINESS_NAME") or "AlphaSniper").strip()
    portal_url = (os.getenv("PUBLIC_BASE_URL") or "https://alphasniper.up.railway.app").strip().rstrip("/") + "/portal"
    full_name = str(user_obj.get("full_name") or "Trader")
    tg_chat_id = str(user_obj.get("telegram_chat_id") or "").strip()
    to_email = str(user_obj.get("email") or "").strip()

    tg_ok = False
    if tg_chat_id:
        tg_msg = (
            f"⚠️ <b>{html.escape(biz_name)}: Server IP Updated</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"Hi {html.escape(full_name)}, your dedicated trading IP has been updated for stability.\n\n"
            f"• <b>Old IP:</b> <code>{html.escape(old_ip or '-')}</code>\n"
            f"• <b>New IP:</b> <code>{html.escape(new_ip)}</code>\n\n"
            f"<b>Action Required (1 min):</b>\n"
            f"1. Open Shark Exchange → Profile → API Management\n"
            f"2. Replace old IP with <code>{html.escape(new_ip)}</code> in your API IP Whitelist\n"
            f"3. Open {html.escape(portal_url)} and click <b>Re-Verify Shark Connection</b>."
        )
        try:
            tg_ok, _ = await send_saas_telegram_dm(tg_chat_id, tg_msg)
        except Exception:
            tg_ok = False

    email_ok = False
    if to_email and "@" in to_email:
        subject = f"[{biz_name}] Action Required: Update Your Shark Exchange Whitelist IP ({new_ip})"
        text_body = (
            f"Hi {full_name},\n\n"
            f"Your dedicated AlphaSniper trading IP has been updated:\n"
            f"  Old IP: {old_ip or '-'}\n"
            f"  New IP: {new_ip}\n\n"
            f"To keep auto-trading uninterrupted:\n"
            f"1. Log in to Shark Exchange -> Profile -> API Management.\n"
            f"2. Update your API Key IP Whitelist to: {new_ip}\n"
            f"3. Open {portal_url} and click 'Re-Verify Shark Connection'.\n\n"
            f"— {biz_name} Team"
        )
        try:
            email_ok = await send_transactional_email(
                to_email=to_email,
                subject=subject,
                text_body=text_body,
                log_label="ip_change_notice",
            )
        except Exception:
            email_ok = False

    return {"telegram": tg_ok, "email": email_ok}


async def api_my_acknowledge_ip_change(request: web.Request) -> web.Response:
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    get_saas_db().acknowledge_proxy_ip_change(user["id"])
    return json_ok({"ok": True})


async def api_admin_notify_ip_changes(request: web.Request) -> web.Response:
    admin_user, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    db = get_saas_db()
    affected = db.reassign_all_stale_proxies()
    notified = []
    for item in affected:
        res = await _notify_user_ip_changed(item, item["old_ip"], item["new_ip"])
        notified.append({**item, "notified": res})
    db.log_audit(admin_user["id"], "admin_ip_migration", "ok", f"Migrated {len(affected)} user(s) off stale proxy IPs")
    return json_ok({"ok": True, "migrated_count": len(affected), "users": notified})


async def api_client_error(request: web.Request) -> web.Response:
    rl = _check_rate_limit(request)
    if rl is not None:
        return rl
    body, body_err = await _read_json_body(request)
    if body_err is not None:
        return body_err
    msg = str(body.get("message") or "").strip()
    if not msg:
        return json_err("Missing error message.", status=400)
    from crash_reporter import record_crash
    uid = None
    try:
        user, _ = require_auth(request)
        if user:
            uid = user.get("id")
    except Exception:
        pass
    ctx = f"{str(body.get('url') or '')[:120]} | {str(body.get('source') or '')[:80]}"
    record_crash("frontend_js", msg[:400], context=ctx, user_id=uid, notify_telegram=False)
    return json_ok({"ok": True})


async def api_admin_crashes(request: web.Request) -> web.Response:
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    from crash_reporter import get_recent_crashes
    return json_ok({"crashes": get_recent_crashes(limit=30)})


@web.middleware
async def crash_analytics_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except Exception as exc:
        from crash_reporter import record_crash
        record_crash("saas_web.route", exc, context=f"{request.method} {request.path}")
        if request.path.startswith("/api/"):
            return json_err("Internal server error.", status=500)
        return web.Response(text="Internal server error.", status=500)


def register_saas_routes(app: web.Application) -> None:
    from crash_reporter import init_crash_analytics, install_global_crash_hooks
    init_crash_analytics("saas_web")
    install_global_crash_hooks("saas_web")
    if crash_analytics_middleware not in app.middlewares:
        app.middlewares.append(crash_analytics_middleware)
    app.router.add_route("OPTIONS", "/api/{tail:.*}", options_preflight_handler)

    # Customer & Admin SaaS Portal UI + Legal / Compliance pages
    for route_path in ("/portal", "/login", "/signup", "/pricing", "/admin", "/app"):
        app.router.add_get(route_path, portal_handler)
    for legal_path in ("/terms", "/privacy", "/refund-policy", "/refund", "/contact"):
        app.router.add_get(legal_path, legal_page_handler)

    # Auth
    app.router.add_post("/api/auth/signup", api_auth_signup)
    app.router.add_post("/api/auth/login", api_auth_login)
    app.router.add_post("/api/auth/telegram", api_auth_telegram)
    app.router.add_post("/api/auth/logout", api_auth_logout)
    app.router.add_post("/api/auth/forgot-password", api_auth_forgot_password)
    app.router.add_post("/api/auth/reset-password", api_auth_reset_password)
    app.router.add_post("/api/auth/change-password", api_auth_change_password)

    # NOTE: /client and /portfolio routes in web_dashboard.py should also require auth.
    # Unauthenticated access to live stats is blocked via /api/my/live-stats requiring auth.

    # Catalog
    app.router.add_get("/api/plans", api_plans_handler)

    # Authenticated Customer Portal
    app.router.add_get("/api/my/overview", api_my_overview)
    app.router.add_post("/api/my/acknowledge-ip-change", api_my_acknowledge_ip_change)
    app.router.add_post("/api/client-error", api_client_error)
    app.router.add_post("/api/my/portal-exit", api_my_portal_exit)
    app.router.add_put("/api/my/profile", api_my_profile_update)
    app.router.add_get("/api/my/live-stats", api_my_live_stats)
    app.router.add_post("/api/my/accounts", api_my_accounts_create)
    app.router.add_put("/api/my/accounts/{id}", api_my_accounts_update)
    app.router.add_delete("/api/my/accounts/{id}", api_my_accounts_delete)
    app.router.add_post("/api/my/accounts/{id}/test", api_my_accounts_test)
    app.router.add_post("/api/my/accounts/{id}/ledger", api_my_account_ledger_update)

    # Billing & Webhooks
    app.router.add_post("/api/create-order", api_create_order)
    app.router.add_post("/api/verify-payment", api_verify_payment)
    app.router.add_post("/api/billing/validate-coupon", api_billing_validate_coupon)
    app.router.add_post("/api/billing/checkout", api_billing_checkout)
    app.router.add_get("/api/billing/status", api_billing_status)
    app.router.add_get("/api/billing/receipts", api_billing_receipts)
    app.router.add_get("/api/billing/receipt/{ref}", api_billing_receipt_detail)
    app.router.add_post("/api/webhooks/{provider}", api_webhook_handler)

    # Admin RBAC
    app.router.add_get("/api/admin/overview", api_admin_overview)
    app.router.add_get("/api/admin/crashes", api_admin_crashes)
    app.router.add_post("/api/admin/notify-ip-changes", api_admin_notify_ip_changes)
    app.router.add_post("/api/admin/accounts/{id}/ledger", api_admin_account_ledger_update)
    app.router.add_post("/api/admin/accounts/{id}/toggle", api_admin_account_toggle)
    app.router.add_post("/api/admin/accounts/{id}/test", api_admin_account_test)
    app.router.add_post("/api/admin/worker-ledger", api_admin_worker_ledger_update)
    app.router.add_post("/api/admin/kill-switch", api_admin_kill_switch)
    app.router.add_post("/api/admin/affiliate", api_admin_affiliate_update)
    app.router.add_post("/api/admin/subscriptions/grant", api_admin_grant_subscription)
    app.router.add_post("/api/admin/subscriptions/revoke", api_admin_revoke_subscription)
    app.router.add_post("/api/admin/checkouts/{ref}/approve", api_admin_approve_checkout)
    app.router.add_post("/api/admin/users/{id}/toggle", api_admin_toggle_user)
    app.router.add_post("/api/admin/users/{id}/role", api_admin_user_role)
    app.router.add_post("/api/admin/users/{id}/affiliate", api_admin_user_affiliate_verify)
    app.router.add_post("/api/admin/users/{id}/reset-password", api_admin_reset_user_password)
    app.router.add_get("/api/admin/coupons", api_admin_coupons_list)
    app.router.add_post("/api/admin/coupons", api_admin_coupons_create)
    app.router.add_put("/api/admin/coupons/{id}", api_admin_coupons_update)
    app.router.add_patch("/api/admin/coupons/{id}", api_admin_coupons_update)
    app.router.add_post("/api/admin/coupons/{id}/toggle", api_admin_coupons_toggle)
    app.router.add_delete("/api/admin/coupons/{id}", api_admin_coupons_delete)

    # Internal Worker -> SaaS Web Signal Bridge
    app.router.add_post("/api/internal/saas-fanout", api_internal_saas_fanout)
    app.router.add_get("/api/internal/saas-sync", api_internal_saas_sync)
