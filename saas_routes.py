"""
saas_routes.py — Multi-tenant SaaS API routes (Auth, Customer Onboarding, Billing, Admin Control).

Mounted onto the aiohttp web server in web_dashboard.py.
Enforces strict JWT/Cookie authentication, per-user isolation, encrypted API-key storage,
payment webhook verification, and admin RBAC.
"""

import os
import re
import html
import json
import logging
from typing import Any, Dict, Optional, Tuple

import aiohttp
from aiohttp import web

from saas_db import PLAN_ENTITLEMENTS, PUBLIC_PLAN_CODES, get_saas_db
from saas_security import create_access_token, verify_access_token, verify_password, verify_telegram_login
from exchange_adapter import SUPPORTED_EXCHANGES, create_exchange_adapter
from billing import (
    get_billing_capabilities,
    create_checkout_link,
    process_webhook_event,
    verify_checkout_session_status,
    notify_plan_activated_telegram,
)

logger = logging.getLogger("saas_routes")

AUTH_COOKIE_NAME = "alphasniper_token"


def _cors_headers() -> Dict[str, str]:
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, Authorization",
        "Cache-Control": "no-cache, no-store, must-revalidate",
    }


def json_ok(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers=_cors_headers())


def json_err(message: str, status: int = 400, extra: Optional[Dict[str, Any]] = None) -> web.Response:
    payload: Dict[str, Any] = {"error": message}
    if extra:
        payload.update(extra)
    return web.json_response(payload, status=status, headers=_cors_headers())


async def options_preflight_handler(request: web.Request) -> web.Response:
    return web.Response(status=204, headers=_cors_headers())


def _extract_token(request: web.Request) -> str:
    auth_hdr = (request.headers.get("Authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    cookie_tok = (request.cookies.get(AUTH_COOKIE_NAME) or "").strip()
    if cookie_tok:
        return cookie_tok
    q_tok = (request.query.get("token") or "").strip()
    return q_tok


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
    if admin_secret and auth_hdr == f"Bearer {admin_secret}":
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
    return (os.getenv("STATIC_EGRESS_IP") or "").strip()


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
async def api_auth_signup(request: web.Request) -> web.Response:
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

    trial_days = max(0, int(os.getenv("SAAS_DEFAULT_TRIAL_DAYS", "0")))
    user = db.create_user(
        email=email,
        password=password,
        full_name=full_name or email.split("@")[0],
        role="customer",
        telegram_chat_id=tg_chat_id,
        default_plan="free_trial" if trial_days > 0 else "unpaid",
        trial_days=trial_days,
        referred_by=referred_by,
        shark_uid=shark_uid,
    )
    token = create_access_token(user["id"], role=user["role"], email=user.get("email", ""))
    ent = db.get_entitlements(user["id"])
    resp = json_ok({"token": token, "user": _sanitize_user(user), "entitlements": ent}, status=201)
    resp.set_cookie(AUTH_COOKIE_NAME, token, httponly=True, samesite="Lax", max_age=72 * 3600)
    return resp


async def api_auth_login(request: web.Request) -> web.Response:
    body, err = await _read_json_body(request)
    if err is not None:
        return err

    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""
    db = get_saas_db()
    user = db.get_user_by_email(email)
    if not user or not verify_password(password, user.get("password_hash", "")):
        return json_err("Invalid email or password.", status=401)
    if not user.get("is_active", 1):
        return json_err("Account has been suspended by administrator.", status=403)

    token = create_access_token(user["id"], role=user["role"], email=user.get("email", ""))
    ent = db.get_entitlements(user["id"])
    resp = json_ok({"token": token, "user": _sanitize_user(user), "entitlements": ent})
    resp.set_cookie(AUTH_COOKIE_NAME, token, httponly=True, samesite="Lax", max_age=72 * 3600)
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
        return json_err("Invalid or expired Telegram authentication payload.", status=401)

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
        return json_err("Account suspended by administrator.", status=403)

    token = create_access_token(user["id"], role=user["role"], email=user.get("email") or "")
    ent = db.get_entitlements(user["id"])
    resp = json_ok({"token": token, "user": _sanitize_user(user), "entitlements": ent})
    resp.set_cookie(AUTH_COOKIE_NAME, token, httponly=True, samesite="Lax", max_age=72 * 3600)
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
        "supported_exchanges": SUPPORTED_EXCHANGES,
        "static_egress_ip": _get_static_egress_ip(),
        "affiliate": db.get_affiliate_config(),
        "execution_policy": {
            "leverage": 10,
            "margin_pct": 2.0,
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


# ── Authenticated Customer APIs ────────────────────────────────────────────────
async def api_my_overview(request: web.Request) -> web.Response:
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    db = get_saas_db()
    ent = db.get_entitlements(user["id"])
    accounts = db.get_user_exchange_accounts(user["id"], include_secrets=False)
    logs = db.get_user_audit_logs(user["id"], limit=30)
    latest_checkout = db.get_latest_user_checkout(user["id"])
    return json_ok({
        "user": _sanitize_user(user),
        "entitlements": ent,
        "accounts": accounts,
        "audit_logs": logs,
        "latest_checkout": latest_checkout,
        "next_step": _compute_next_onboarding_step(user, ent, accounts),
        "static_egress_ip": _get_static_egress_ip(),
        "affiliate": db.get_affiliate_config(),
        "supported_exchanges": SUPPORTED_EXCHANGES,
        "global_trading_paused": db.is_global_trading_paused(),
    })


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
    from web_dashboard import get_real_live_dashboard_payload_async

    acc_id_q = request.query.get("account_id")
    db = get_saas_db()
    user_accs = db.get_user_exchange_accounts(user["id"], include_secrets=False)
    if not user_accs:
        return json_ok({
            "connected": False,
            "message": "No Shark Exchange account connected yet. Add your Read+Trade API keys in Setup.",
            "active_positions": [],
            "resting_orders": [],
            "recent_executed_trades": [],
        })

    target_id = int(acc_id_q) if (acc_id_q and acc_id_q.isdigit()) else user_accs[0]["id"]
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
    )
    db.log_audit(user["id"], "account", "created", f"Connected {exchange} account ({acc['api_key_masked']})", account_id=acc["id"])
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
    )
    db.log_audit(user["id"], "account", "updated", f"Updated account (bot_enabled={acc['bot_enabled']}, 10x / 2% fixed policy)", account_id=acc_id)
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


async def api_my_accounts_test(request: web.Request) -> web.Response:
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    acc_id_raw = request.match_info.get("id", "")
    if not acc_id_raw.isdigit():
        return json_err("Invalid account id.", status=400)
    acc_id = int(acc_id_raw)
    db = get_saas_db()
    acc = db.get_exchange_account(acc_id, include_secrets=True)
    if not acc or acc["user_id"] != user["id"]:
        return json_err("Account not found.", status=404)

    adapter = create_exchange_adapter(
        exchange=acc["exchange"],
        api_key=acc["api_key"],
        api_secret=acc["api_secret"],
    )
    async with aiohttp.ClientSession() as s:
        res = await adapter.test_connection(s)
    db.update_account_test_result(acc_id, "ok" if res.get("ok") else "error", res.get("message", ""))
    db.log_audit(user["id"], "test_connection", "ok" if res.get("ok") else "error", res.get("message", ""), account_id=acc_id)
    return json_ok(res, status=200 if res.get("ok") else 400)


# ── Billing & Webhooks ─────────────────────────────────────────────────────────
async def api_billing_checkout(request: web.Request) -> web.Response:
    user, err_resp = require_auth(request)
    if err_resp is not None:
        return err_resp
    body, err = await _read_json_body(request)
    if err is not None:
        return err
    plan_code = (body.get("plan_code") or "autotrade_monthly").strip()
    provider = (body.get("provider") or "razorpay").strip().lower()
    if provider != "razorpay":
        return json_err("Only Razorpay India (INR: UPI / Cards / NetBanking) checkout is enabled.", status=400)
    fwd_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip()
    scheme = fwd_proto or request.scheme or "https"
    base_url = f"{scheme}://{request.host}" if request.host else ""
    async with aiohttp.ClientSession() as s:
        res = await create_checkout_link(s, user, plan_code=plan_code, provider=provider, base_url=base_url)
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
    if pending_rows:
        async with aiohttp.ClientSession() as s:
            for row in pending_rows:
                try:
                    res = await verify_checkout_session_status(s, row)
                    if res.get("status") == "activated":
                        newly_activated = True
                        activated_plan = res.get("plan_code") or row["plan_code"]
                except Exception as e_chk:
                    logger.warning(f"On-demand billing check error for user {user['id']}: {e_chk}")

    if newly_activated:
        from executor import executor
        executor.reload_accounts()
        await notify_plan_activated_telegram(user["id"], activated_plan)

    ent = db.get_entitlements(user["id"])
    accounts = db.get_user_exchange_accounts(user["id"], include_secrets=False)
    latest_checkout = db.get_latest_user_checkout(user["id"])
    return json_ok({
        "newly_activated": newly_activated,
        "activated_plan": activated_plan,
        "entitlements": ent,
        "latest_checkout": latest_checkout,
        "accounts_count": len(accounts),
        "next_step": _compute_next_onboarding_step(user, ent, accounts),
    })


async def api_webhook_handler(request: web.Request) -> web.Response:
    provider = request.match_info.get("provider", "").strip().lower()
    raw_body = await request.read()
    status, payload = process_webhook_event(provider, dict(request.headers), raw_body)
    if status == 200 and payload.get("status") == "activated":
        from executor import executor
        executor.reload_accounts()
        if payload.get("user_id") and payload.get("plan_code"):
            await notify_plan_activated_telegram(int(payload["user_id"]), str(payload["plan_code"]))
    return json_ok(payload, status=status)


# ── Admin RBAC APIs ────────────────────────────────────────────────────────────
async def api_admin_overview(request: web.Request) -> web.Response:
    _, err_resp = require_admin(request)
    if err_resp is not None:
        return err_resp
    from saas_worker import signal_worker
    overview = get_saas_db().get_admin_overview_stats()
    overview["worker"] = signal_worker.get_metrics()
    return json_ok(overview)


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
    from executor import executor
    executor.reload_accounts()
    return json_ok({"user": _sanitize_user(updated)})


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
        <p>Automated execution uses system-defined risk rules (10x fixed leverage, 2.0% free wallet margin per setup, 1 exchange account per subscription). Trading futures and digital assets carries substantial market risk and possible capital loss. Past backtests or signals do not guarantee future profits.</p>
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
          <p><b>Support Phone:</b> {phone}</p>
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
    email = html.escape((os.getenv("SUPPORT_EMAIL") or os.getenv("ADMIN_EMAIL") or "support@alphasniper.app").strip())
    phone = html.escape((os.getenv("SUPPORT_PHONE") or "Email / Telegram Ticket Support").strip())
    addr = html.escape((os.getenv("BUSINESS_ADDRESS") or "India (Online SaaS Software Operations)").strip())
    body_html = raw_body.format(biz=biz, email=email, phone=phone, addr=addr)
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


def register_saas_routes(app: web.Application) -> None:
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

    # Catalog
    app.router.add_get("/api/plans", api_plans_handler)

    # Authenticated Customer Portal
    app.router.add_get("/api/my/overview", api_my_overview)
    app.router.add_put("/api/my/profile", api_my_profile_update)
    app.router.add_get("/api/my/live-stats", api_my_live_stats)
    app.router.add_post("/api/my/accounts", api_my_accounts_create)
    app.router.add_put("/api/my/accounts/{id}", api_my_accounts_update)
    app.router.add_delete("/api/my/accounts/{id}", api_my_accounts_delete)
    app.router.add_post("/api/my/accounts/{id}/test", api_my_accounts_test)

    # Billing & Webhooks
    app.router.add_post("/api/billing/checkout", api_billing_checkout)
    app.router.add_get("/api/billing/status", api_billing_status)
    app.router.add_post("/api/webhooks/{provider}", api_webhook_handler)

    # Admin RBAC
    app.router.add_get("/api/admin/overview", api_admin_overview)
    app.router.add_post("/api/admin/kill-switch", api_admin_kill_switch)
    app.router.add_post("/api/admin/affiliate", api_admin_affiliate_update)
    app.router.add_post("/api/admin/subscriptions/grant", api_admin_grant_subscription)
    app.router.add_post("/api/admin/users/{id}/toggle", api_admin_toggle_user)
    app.router.add_post("/api/admin/users/{id}/affiliate", api_admin_user_affiliate_verify)
    app.router.add_post("/api/admin/users/{id}/reset-password", api_admin_reset_user_password)
