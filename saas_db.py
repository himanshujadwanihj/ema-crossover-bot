"""
saas_db.py — Multi-tenant SQLite WAL database for AlphaSniper SaaS Commercial Platform.

Manages:
- Users (Email/Password + Telegram identity + Admin/Customer roles)
- Subscriptions & entitlements (Free Trial, Signals Only, Auto-Trade Pro, Quarterly, Enterprise)
- Encrypted Exchange Accounts (Shark Exchange + extensible multi-exchange schema)
- Per-user / per-account position & bracket state (eliminates global JSON collision)
- Execution & rejection audit logs per customer
- Idempotent payment webhook ledger
- Global admin platform settings (kill switch)
"""

import os
import re
import hmac
import json
import hashlib
import secrets
import sqlite3
import logging
import threading
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any, Tuple

from saas_security import get_vault, hash_password, mask_secret
from exchange_adapter import get_configured_proxy_pool, get_proxy_pool_max_per_ip, resolve_proxy_url_for_ip

logger = logging.getLogger("saas_db")


def default_db_path() -> str:
    env_path = (os.getenv("SAAS_DB_PATH") or "").strip()
    if env_path:
        return env_path
    if os.path.isdir("/data"):
        return "/data/saas_platform.db"
    base_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_dir, "saas_platform.db")


def get_configured_admin_emails() -> List[str]:
    """
    Returns explicitly configured admin emails from ADMIN_EMAIL and ADMIN_EMAILS.
    Supports comma/semicolon/whitespace separation; never injects default fallback addresses.
    """
    raw = f"{os.getenv('ADMIN_EMAIL') or ''},{os.getenv('ADMIN_EMAILS') or ''}"
    out: List[str] = []
    seen = set()
    for part in re.split(r"[,;\s]+", raw):
        em = part.strip().lower()
        if not em or "@" not in em or "." not in em.split("@")[-1]:
            continue
        if em not in seen:
            seen.add(em)
            out.append(em)
    return out


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(ts_str: Optional[str]) -> Optional[datetime]:
    if not ts_str:
        return None
    try:
        dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


PLAN_ENTITLEMENTS: Dict[str, Dict[str, Any]] = {
    "unpaid": {
        "name": "No Active Plan (Payment Required)",
        "signals": False,
        "autotrade": False,
        "max_accounts": 0,
        "duration_days": 0,
        "price_inr": 0,
    },
    "free_trial": {
        "name": "7-Day Signals Trial",
        "signals": True,
        "autotrade": False,
        "max_accounts": 0,
        "duration_days": 7,
        "price_inr": 0,
    },
    "signals_monthly": {
        "name": "Signals Only (Monthly)",
        "signals": True,
        "autotrade": False,
        "max_accounts": 0,
        "duration_days": 30,
        "price_inr": 1000,
    },
    "autotrade_monthly": {
        "name": "Auto-Trade Monthly (1 Account)",
        "signals": True,
        "autotrade": True,
        "max_accounts": 1,
        "duration_days": 30,
        "price_inr": 1800,
    },
    "autotrade_quarterly": {
        "name": "Auto-Trade Quarterly (1 Account)",
        "signals": True,
        "autotrade": True,
        "max_accounts": 1,
        "duration_days": 90,
        "price_inr": 4800,
    },
}

PUBLIC_PLAN_CODES = ("signals_monthly", "autotrade_monthly", "autotrade_quarterly")


class SaaSStore:
    """Thread-safe multi-tenant persistence layer backed by SQLite WAL."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or default_db_path()
        self._lock = threading.RLock()
        self._accounts_revision = 1
        self._global_pause_cache: Optional[Tuple[float, bool]] = None
        self._entitlement_cache: Dict[int, Tuple[float, Dict[str, Any]]] = {}
        self._active_trade_cache: Dict[Tuple[int, str], Tuple[float, Optional[Dict[str, Any]]]] = {}
        self._preloaded_active_accounts: Dict[int, float] = {}
        self._daily_loss_cache: Dict[Tuple[int, str], Tuple[float, float]] = {}
        self._batch_depth: int = 0
        self._queued_trade_upserts: List[Tuple[tuple, dict]] = []
        self._queued_audits: List[tuple] = []
        self._init_schema()

    def get_accounts_revision(self) -> int:
        return int(self._accounts_revision)

    def _bump_accounts_revision(self) -> None:
        self._accounts_revision += 1
        self._entitlement_cache.clear()

    def _pick_proxy_ip_for_conn(self, conn: sqlite3.Connection) -> str:
        """Selects the first static proxy IP with fewer than SHARK_PROXY_MAX_USERS_PER_IP users (25)."""
        pool = get_configured_proxy_pool()
        if not pool:
            return ""
        cap = get_proxy_pool_max_per_ip()
        rows = conn.execute(
            "SELECT assigned_proxy_ip, COUNT(*) AS cnt FROM users WHERE assigned_proxy_ip != '' GROUP BY assigned_proxy_ip"
        ).fetchall()
        counts = {str(r["assigned_proxy_ip"]): int(r["cnt"] or 0) for r in rows}
        for entry in pool:
            ip = entry["ip"]
            if counts.get(ip, 0) < cap:
                return ip
        # Overflow beyond len(pool) * cap: balance across least-loaded slot cleanly
        best = min(pool, key=lambda e: counts.get(e["ip"], 0))
        return best["ip"]

    def _backfill_proxy_assignments_conn(self, conn: sqlite3.Connection) -> int:
        """Pins any existing unassigned users to sticky proxy IP cohorts up to cap per IP."""
        pool = get_configured_proxy_pool()
        if not pool:
            return 0
        rows = conn.execute(
            "SELECT id FROM users WHERE COALESCE(assigned_proxy_ip, '') = '' ORDER BY id ASC"
        ).fetchall()
        updated = 0
        for r in rows:
            ip = self._pick_proxy_ip_for_conn(conn)
            if not ip:
                break
            conn.execute("UPDATE users SET assigned_proxy_ip = ? WHERE id = ?", (ip, int(r["id"])))
            updated += 1
        if updated:
            self._bump_accounts_revision()
        return updated

    def get_or_assign_user_proxy(self, user_id: int) -> Dict[str, Any]:
        """Returns user's sticky assigned static IP & proxy URL, reassigning cleanly if stale/unset."""
        pool = get_configured_proxy_pool()
        pool_ips = {e["ip"] for e in pool}
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT assigned_proxy_ip FROM users WHERE id = ?", (int(user_id),)).fetchone()
            current_ip = str(row["assigned_proxy_ip"] or "").strip() if row else ""
            if current_ip and (not pool_ips or current_ip in pool_ips):
                return {"ip": current_ip, "url": resolve_proxy_url_for_ip(current_ip) or "", "just_changed": False, "old_ip": ""}
            if row and pool:
                new_ip = self._pick_proxy_ip_for_conn(conn)
                if new_ip:
                    just_changed = bool(current_ip and new_ip != current_ip)
                    if just_changed:
                        conn.execute(
                            "UPDATE users SET previous_proxy_ip = ?, assigned_proxy_ip = ?, proxy_ip_changed_at = ?, updated_at = ? WHERE id = ?",
                            (current_ip, new_ip, _utc_now_iso(), _utc_now_iso(), int(user_id)),
                        )
                    else:
                        conn.execute(
                            "UPDATE users SET assigned_proxy_ip = ?, updated_at = ? WHERE id = ?",
                            (new_ip, _utc_now_iso(), int(user_id)),
                        )
                    self._bump_accounts_revision()
                    return {
                        "ip": new_ip,
                        "url": resolve_proxy_url_for_ip(new_ip) or "",
                        "just_changed": just_changed,
                        "old_ip": current_ip if just_changed else "",
                    }
        fb_url = resolve_proxy_url_for_ip(current_ip) or ""
        return {"ip": current_ip or (pool[0]["ip"] if pool else ""), "url": fb_url, "just_changed": False, "old_ip": ""}

    def get_user_ip_change_notice(self, user_id: int) -> Dict[str, Any]:
        """Returns pending IP-change notice details if user's assigned proxy IP changed."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT assigned_proxy_ip, previous_proxy_ip, proxy_ip_changed_at FROM users WHERE id = ?",
                (int(user_id),),
            ).fetchone()
            if not row:
                return {"changed": False, "old_ip": "", "new_ip": "", "changed_at": ""}
            changed_at = str(row["proxy_ip_changed_at"] or "").strip()
            old_ip = str(row["previous_proxy_ip"] or "").strip()
            new_ip = str(row["assigned_proxy_ip"] or "").strip()
            is_changed = bool(changed_at and old_ip and new_ip and old_ip != new_ip)
            return {
                "changed": is_changed,
                "old_ip": old_ip if is_changed else "",
                "new_ip": new_ip,
                "changed_at": changed_at if is_changed else "",
            }

    def acknowledge_proxy_ip_change(self, user_id: int) -> None:
        """Clears the pending IP-change banner once user verifies or dismisses it."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE users SET proxy_ip_changed_at = '', updated_at = ? WHERE id = ?",
                (_utc_now_iso(), int(user_id)),
            )

    def reassign_all_stale_proxies(self) -> List[Dict[str, Any]]:
        """Reassigns all users whose assigned_proxy_ip is no longer in SHARK_PROXY_POOL and returns affected users."""
        pool = get_configured_proxy_pool()
        pool_ips = {e["ip"] for e in pool}
        if not pool_ips:
            return []
        affected: List[Dict[str, Any]] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, email, full_name, telegram_chat_id, assigned_proxy_ip FROM users WHERE COALESCE(assigned_proxy_ip, '') != '' ORDER BY id ASC"
            ).fetchall()
            now_iso = _utc_now_iso()
            for r in rows:
                old_ip = str(r["assigned_proxy_ip"] or "").strip()
                if old_ip and old_ip not in pool_ips:
                    new_ip = self._pick_proxy_ip_for_conn(conn)
                    if new_ip and new_ip != old_ip:
                        conn.execute(
                            "UPDATE users SET previous_proxy_ip = ?, assigned_proxy_ip = ?, proxy_ip_changed_at = ?, updated_at = ? WHERE id = ?",
                            (old_ip, new_ip, now_iso, now_iso, int(r["id"])),
                        )
                        affected.append({
                            "user_id": int(r["id"]),
                            "email": str(r["email"] or ""),
                            "full_name": str(r["full_name"] or ""),
                            "telegram_chat_id": str(r["telegram_chat_id"] or ""),
                            "old_ip": old_ip,
                            "new_ip": new_ip,
                        })
            if affected:
                self._bump_accounts_revision()
        return affected

    def get_proxy_pool_stats(self) -> List[Dict[str, Any]]:
        """Returns per-IP cohort assignment counts and max capacity for Admin monitoring."""
        pool = get_configured_proxy_pool()
        if not pool:
            return []
        cap = get_proxy_pool_max_per_ip()
        with self._lock, self._connect() as conn:
            self._backfill_proxy_assignments_conn(conn)
            rows = conn.execute(
                "SELECT assigned_proxy_ip, COUNT(*) AS cnt FROM users WHERE assigned_proxy_ip != '' GROUP BY assigned_proxy_ip"
            ).fetchall()
        counts = {str(r["assigned_proxy_ip"]): int(r["cnt"] or 0) for r in rows}
        return [
            {
                "slot": idx + 1,
                "ip": entry["ip"],
                "assigned_users": counts.get(entry["ip"], 0),
                "capacity": cap,
                "available": max(0, cap - counts.get(entry["ip"], 0)),
            }
            for idx, entry in enumerate(pool)
        ]

    @contextmanager
    def _connect(self):
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=15000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def batch_writes(self):
        """Coalesces high-scale multi-account trade state + audit writes into one single SQLite commit."""
        with self._lock:
            self._batch_depth += 1
        try:
            yield
        finally:
            should_flush = False
            with self._lock:
                self._batch_depth = max(0, self._batch_depth - 1)
                should_flush = (self._batch_depth == 0)
            if should_flush:
                self.flush_batch()

    def flush_batch(self) -> None:
        """Flushes all queued trade-state upserts and audit logs inside one single SQLite transaction."""
        with self._lock:
            upserts = list(self._queued_trade_upserts)
            audits = list(self._queued_audits)
            self._queued_trade_upserts.clear()
            self._queued_audits.clear()
            if not upserts and not audits:
                return
            with self._connect() as conn:
                for u_args, u_kwargs in upserts:
                    self._upsert_trade_state_conn(conn, *u_args, **u_kwargs)
                if audits:
                    conn.executemany(
                        """
                        INSERT INTO execution_audit_logs (user_id, account_id, symbol, signal, action, status, message, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        audits,
                    )

    def preload_batch_context(
        self,
        user_ids: Optional[List[int]] = None,
        account_ids: Optional[List[int]] = None,
    ) -> None:
        """Preloads global kill switch, entitlements, and active trade states in one SQLite connect."""
        import time as _t
        now_m = _t.monotonic()
        u_ids = sorted({int(uid) for uid in (user_ids or []) if uid is not None})
        a_ids = sorted({int(aid) for aid in (account_ids or []) if aid is not None})
        with self._lock, self._connect() as conn:
            row_p = conn.execute("SELECT value FROM platform_settings WHERE key = 'global_trading_paused'").fetchone()
            paused = (str(row_p["value"]).lower() in ("1", "true", "yes")) if row_p else False
            self._global_pause_cache = (now_m + 3.0, paused)

            if u_ids:
                ph = ",".join("?" for _ in u_ids)
                u_rows = conn.execute(f"SELECT * FROM users WHERE id IN ({ph})", u_ids).fetchall()
                s_rows = conn.execute(f"SELECT * FROM subscriptions WHERE user_id IN ({ph})", u_ids).fetchall()
                s_map = {int(s["user_id"]): dict(s) for s in s_rows}
                for u_r in u_rows:
                    ud = dict(u_r)
                    uid = int(ud["id"])
                    ent = self._compute_entitlements_from_rows(ud, s_map.get(uid))
                    self._entitlement_cache[uid] = (now_m + 10.0, ent)

            if a_ids:
                queued_aids = {
                    int(uq_kw["account_id"])
                    for _, uq_kw in self._queued_trade_upserts
                    if isinstance(uq_kw, dict) and uq_kw.get("account_id") is not None
                }
                load_aids = [aid for aid in a_ids if aid not in queued_aids]
                if load_aids:
                    ph_a = ",".join("?" for _ in load_aids)
                    t_rows = conn.execute(
                        f"SELECT * FROM user_trade_states WHERE account_id IN ({ph_a}) AND status IN ('resting', 'open') ORDER BY id ASC",
                        load_aids,
                    ).fetchall()
                    for aid in load_aids:
                        self._preloaded_active_accounts[aid] = now_m + 5.0
                    for tr in t_rows:
                        td = dict(tr)
                        self._active_trade_cache[(int(td["account_id"]), str(td["symbol"]).upper())] = (now_m + 5.0, td)

    def _init_schema(self) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        email TEXT UNIQUE,
                        password_hash TEXT,
                        full_name TEXT NOT NULL DEFAULT '',
                        role TEXT NOT NULL DEFAULT 'customer',
                        telegram_chat_id TEXT UNIQUE,
                        telegram_username TEXT DEFAULT '',
                        referred_by TEXT DEFAULT '',
                        shark_uid TEXT DEFAULT '',
                        affiliate_status TEXT DEFAULT 'pending',
                        is_active INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS subscriptions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
                        plan_code TEXT NOT NULL DEFAULT 'free_trial',
                        status TEXT NOT NULL DEFAULT 'trialing',
                        provider TEXT NOT NULL DEFAULT 'manual',
                        provider_customer_id TEXT DEFAULT '',
                        provider_sub_id TEXT DEFAULT '',
                        starts_at TEXT NOT NULL,
                        valid_until TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS exchange_accounts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        label TEXT NOT NULL DEFAULT 'Shark Main',
                        exchange TEXT NOT NULL DEFAULT 'shark',
                        encrypted_api_key TEXT NOT NULL,
                        encrypted_api_secret TEXT NOT NULL,
                        api_key_masked TEXT NOT NULL DEFAULT '',
                        bot_enabled INTEGER NOT NULL DEFAULT 1,
                        margin_mode TEXT NOT NULL DEFAULT 'pct',
                        risk_pct REAL NOT NULL DEFAULT 0.04,
                        fixed_margin_inr REAL NOT NULL DEFAULT 2000.0,
                        leverage INTEGER NOT NULL DEFAULT 10,
                        max_concurrent_trades INTEGER NOT NULL DEFAULT 5,
                        max_daily_loss_inr REAL NOT NULL DEFAULT 0.0,
                        auto_close_opposite_flips INTEGER NOT NULL DEFAULT 1,
                        last_test_status TEXT DEFAULT '',
                        last_test_message TEXT DEFAULT '',
                        last_tested_at TEXT DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS user_trade_states (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        account_id INTEGER NOT NULL REFERENCES exchange_accounts(id) ON DELETE CASCADE,
                        symbol TEXT NOT NULL,
                        direction TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'resting',
                        client_order_id TEXT DEFAULT '',
                        entry_price REAL DEFAULT 0.0,
                        initial_sl REAL DEFAULT 0.0,
                        cur_sl REAL DEFAULT 0.0,
                        tp1 REAL DEFAULT 0.0,
                        tp2 REAL DEFAULT 0.0,
                        tp1_hit INTEGER NOT NULL DEFAULT 0,
                        tp1_hit_at TEXT DEFAULT '',
                        quantity REAL DEFAULT 0.0,
                        realized_pnl_inr REAL DEFAULT 0.0,
                        full_trail_mode INTEGER NOT NULL DEFAULT 0,
                        trail_trigger_r REAL DEFAULT 0.0,
                        trail_lock_r REAL DEFAULT 0.0,
                        trail_gap_r REAL DEFAULT 0.0,
                        full_trail_armed INTEGER NOT NULL DEFAULT 0,
                        full_trail_peak_r REAL DEFAULT 0.0,
                        continuation_trailed INTEGER NOT NULL DEFAULT 0,
                        continuation_entry_sl REAL DEFAULT 0.0,
                        entry_adx REAL DEFAULT 0.0,
                        is_choppy_entry INTEGER NOT NULL DEFAULT -1,
                        auto_be_r REAL DEFAULT -1.0,
                        be_hit INTEGER NOT NULL DEFAULT 0,
                        chop_be_locked INTEGER NOT NULL DEFAULT 0,
                        early_cut_locked INTEGER NOT NULL DEFAULT 0,
                        tf_label TEXT DEFAULT '',
                        unique_key TEXT DEFAULT '',
                        opened_at TEXT NOT NULL,
                        closed_at TEXT DEFAULT '',
                        updated_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_uts_lookup
                        ON user_trade_states(account_id, symbol, status);

                    CREATE TABLE IF NOT EXISTS execution_audit_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        account_id INTEGER,
                        symbol TEXT DEFAULT '',
                        signal TEXT DEFAULT '',
                        action TEXT NOT NULL,
                        status TEXT NOT NULL,
                        message TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_audit_user_created
                        ON execution_audit_logs(user_id, created_at DESC);

                    CREATE TABLE IF NOT EXISTS payment_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        provider TEXT NOT NULL,
                        event_id TEXT NOT NULL UNIQUE,
                        user_id INTEGER,
                        plan_code TEXT DEFAULT '',
                        amount_minor INTEGER DEFAULT 0,
                        currency TEXT DEFAULT 'INR',
                        status TEXT NOT NULL,
                        raw_payload TEXT DEFAULT '',
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS checkout_sessions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        plan_code TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        reference_id TEXT NOT NULL UNIQUE,
                        checkout_url TEXT DEFAULT '',
                        amount_minor INTEGER DEFAULT 0,
                        currency TEXT DEFAULT 'INR',
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_cs_status
                        ON checkout_sessions(status, created_at DESC);

                    CREATE TABLE IF NOT EXISTS platform_settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS password_reset_tokens (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        token_hash TEXT NOT NULL UNIQUE,
                        otp_hash TEXT NOT NULL DEFAULT '',
                        attempts INTEGER NOT NULL DEFAULT 0,
                        expires_at TEXT NOT NULL,
                        used_at TEXT DEFAULT '',
                        created_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_prt_user
                        ON password_reset_tokens(user_id, used_at);

                    CREATE TABLE IF NOT EXISTS coupons (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        code TEXT NOT NULL UNIQUE,
                        discount_type TEXT NOT NULL DEFAULT 'percent',
                        discount_value REAL NOT NULL DEFAULT 0.0,
                        applicable_plans TEXT NOT NULL DEFAULT 'all',
                        max_uses INTEGER NOT NULL DEFAULT 0,
                        used_count INTEGER NOT NULL DEFAULT 0,
                        per_user_limit INTEGER NOT NULL DEFAULT 1,
                        expires_at TEXT DEFAULT '',
                        is_active INTEGER NOT NULL DEFAULT 1,
                        note TEXT DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS coupon_redemptions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        coupon_id INTEGER NOT NULL REFERENCES coupons(id) ON DELETE CASCADE,
                        coupon_code TEXT NOT NULL,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        plan_code TEXT NOT NULL,
                        discount_inr INTEGER NOT NULL DEFAULT 0,
                        final_amount_inr INTEGER NOT NULL DEFAULT 0,
                        reference_id TEXT NOT NULL DEFAULT '',
                        redeemed_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_cr_coupon_user
                        ON coupon_redemptions(coupon_id, user_id);

                    CREATE TABLE IF NOT EXISTS onboarding_reminders (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        stage TEXT NOT NULL,
                        reminder_count INTEGER NOT NULL DEFAULT 0,
                        last_sent_at TEXT DEFAULT '',
                        completed_at TEXT DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        UNIQUE(user_id, stage)
                    );

                    CREATE INDEX IF NOT EXISTS idx_or_user_stage
                        ON onboarding_reminders(user_id, stage);
                    """
                )
                # Non-destructive column upgrades for existing SQLite databases
                for col_sql in (
                    "ALTER TABLE users ADD COLUMN referred_by TEXT DEFAULT ''",
                    "ALTER TABLE users ADD COLUMN shark_uid TEXT DEFAULT ''",
                    "ALTER TABLE users ADD COLUMN affiliate_status TEXT DEFAULT 'pending'",
                    "ALTER TABLE users ADD COLUMN last_portal_seen_at TEXT DEFAULT ''",
                    "ALTER TABLE users ADD COLUMN last_portal_left_at TEXT DEFAULT ''",
                    "ALTER TABLE users ADD COLUMN assigned_proxy_ip TEXT DEFAULT ''",
                    "ALTER TABLE users ADD COLUMN previous_proxy_ip TEXT DEFAULT ''",
                    "ALTER TABLE users ADD COLUMN proxy_ip_changed_at TEXT DEFAULT ''",
                    "ALTER TABLE checkout_sessions ADD COLUMN coupon_code TEXT DEFAULT ''",
                    "ALTER TABLE checkout_sessions ADD COLUMN discount_inr INTEGER DEFAULT 0",
                    "ALTER TABLE user_trade_states ADD COLUMN target_r REAL DEFAULT 0.0",
                    "ALTER TABLE user_trade_states ADD COLUMN full_trail_mode INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE user_trade_states ADD COLUMN trail_trigger_r REAL DEFAULT 0.0",
                    "ALTER TABLE user_trade_states ADD COLUMN trail_lock_r REAL DEFAULT 0.0",
                    "ALTER TABLE user_trade_states ADD COLUMN trail_gap_r REAL DEFAULT 0.0",
                    "ALTER TABLE user_trade_states ADD COLUMN full_trail_armed INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE user_trade_states ADD COLUMN full_trail_peak_r REAL DEFAULT 0.0",
                    "ALTER TABLE user_trade_states ADD COLUMN continuation_trailed INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE user_trade_states ADD COLUMN continuation_entry_sl REAL DEFAULT 0.0",
                    "ALTER TABLE user_trade_states ADD COLUMN entry_adx REAL DEFAULT 0.0",
                    "ALTER TABLE user_trade_states ADD COLUMN is_choppy_entry INTEGER NOT NULL DEFAULT -1",
                    "ALTER TABLE user_trade_states ADD COLUMN auto_be_r REAL DEFAULT -1.0",
                    "ALTER TABLE user_trade_states ADD COLUMN be_hit INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE user_trade_states ADD COLUMN chop_be_locked INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE user_trade_states ADD COLUMN early_cut_locked INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE user_trade_states ADD COLUMN tf_label TEXT DEFAULT ''",
                    "ALTER TABLE user_trade_states ADD COLUMN unique_key TEXT DEFAULT ''",
                    "ALTER TABLE exchange_accounts ADD COLUMN auto_close_opposite_flips INTEGER NOT NULL DEFAULT 1",
                    "UPDATE exchange_accounts SET risk_pct = 0.04, fixed_margin_inr = 2000.0 WHERE ABS(risk_pct - 0.02) < 1e-6",
                ):
                    try:
                        conn.execute(col_sql)
                    except sqlite3.OperationalError:
                        pass
                self._backfill_proxy_assignments_conn(conn)

                # Seed starter discount coupons once on fresh installs (non-destructive if deleted later)
                seeded_row = conn.execute(
                    "SELECT value FROM platform_settings WHERE key = 'coupons_seeded_v1'"
                ).fetchone()
                if not seeded_row:
                    now_s = _utc_now_iso()
                    starter_coupons = (
                        ("VIP100", "percent", 100.0, "all", 5, 1, "", 1, "Starter: 100% Free VIP Access (up to 5 accounts)"),
                        ("LAUNCH50", "percent", 50.0, "all", 25, 1, "", 1, "Starter: 50% Launch Discount"),
                        ("SAVE500", "flat_inr", 500.0, "autotrade_monthly,autotrade_quarterly", 20, 1, "", 1, "Starter: Flat ₹500 OFF on Auto-Trade"),
                    )
                    for sc in starter_coupons:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO coupons (
                                code, discount_type, discount_value, applicable_plans, max_uses,
                                used_count, per_user_limit, expires_at, is_active, note, created_at, updated_at
                            )
                            VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)
                            """,
                            (sc[0], sc[1], sc[2], sc[3], sc[4], sc[5], sc[6], sc[7], sc[8], now_s, now_s),
                        )
                    conn.execute(
                        "INSERT OR REPLACE INTO platform_settings (key, value, updated_at) VALUES ('coupons_seeded_v1', '1', ?)",
                        (now_s,),
                    )
            self.sync_configured_admin_emails()

    # ── Platform Settings (Kill Switch, Egress Config, Affiliate Config) ────────
    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM platform_settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO platform_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, str(value), now),
            )
            if key == "global_trading_paused":
                self._global_pause_cache = None

    def is_global_trading_paused(self) -> bool:
        import time as _t
        cached = self._global_pause_cache
        now_m = _t.monotonic()
        if cached is not None and cached[0] > now_m:
            return cached[1]
        paused = self.get_setting("global_trading_paused", "false").lower() in ("1", "true", "yes")
        self._global_pause_cache = (now_m + 3.0, paused)
        return paused

    def set_global_trading_paused(self, paused: bool) -> None:
        self.set_setting("global_trading_paused", "true" if paused else "false")
        import time as _t
        self._global_pause_cache = (_t.monotonic() + 3.0, bool(paused))

    def get_affiliate_config(self) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM platform_settings WHERE key IN ('shark_affiliate_url', 'shark_affiliate_code', 'require_shark_uid')"
            ).fetchall()
            stored = {r["key"]: r["value"] for r in rows}
        url = stored["shark_affiliate_url"].strip() if "shark_affiliate_url" in stored else (os.getenv("SHARK_AFFILIATE_URL") or "").strip()
        code = stored["shark_affiliate_code"].strip() if "shark_affiliate_code" in stored else (os.getenv("SHARK_AFFILIATE_CODE") or "").strip()
        req_raw = stored["require_shark_uid"] if "require_shark_uid" in stored else (os.getenv("SAAS_REQUIRE_SHARK_UID") or "false")
        return {
            "shark_affiliate_url": url,
            "shark_affiliate_code": code,
            "require_shark_uid": str(req_raw).lower() in ("1", "true", "yes"),
        }

    def set_affiliate_config(
        self,
        shark_affiliate_url: Optional[str] = None,
        shark_affiliate_code: Optional[str] = None,
        require_shark_uid: Optional[bool] = None,
    ) -> Dict[str, Any]:
        if shark_affiliate_url is not None:
            self.set_setting("shark_affiliate_url", shark_affiliate_url.strip())
        if shark_affiliate_code is not None:
            self.set_setting("shark_affiliate_code", shark_affiliate_code.strip())
        if require_shark_uid is not None:
            self.set_setting("require_shark_uid", "true" if require_shark_uid else "false")
        return self.get_affiliate_config()

    # ── Users & Auth ───────────────────────────────────────────────────────────
    def create_user(
        self,
        email: Optional[str] = None,
        password: Optional[str] = None,
        full_name: str = "",
        role: str = "customer",
        telegram_chat_id: Optional[str] = None,
        telegram_username: str = "",
        default_plan: str = "unpaid",
        trial_days: int = 0,
        referred_by: str = "",
        shark_uid: str = "",
    ) -> Dict[str, Any]:
        now = _utc_now_iso()
        norm_email = email.strip().lower() if email else None
        tg_cid = str(telegram_chat_id).strip() if telegram_chat_id else None
        pw_hash = hash_password(password) if password else ""
        aff_status = "verified" if role == "admin" else "pending"
        effective_plan = default_plan
        effective_days = max(0, int(trial_days))
        if effective_plan == "free_trial" and effective_days <= 0:
            effective_plan = "unpaid"

        with self._lock, self._connect() as conn:
            assigned_ip = self._pick_proxy_ip_for_conn(conn)
            cur = conn.execute(
                """
                INSERT INTO users (email, password_hash, full_name, role, telegram_chat_id, telegram_username, referred_by, shark_uid, affiliate_status, assigned_proxy_ip, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    norm_email,
                    pw_hash,
                    full_name.strip(),
                    role,
                    tg_cid,
                    telegram_username.strip(),
                    (referred_by or "").strip()[:64],
                    (shark_uid or "").strip()[:64],
                    aff_status,
                    assigned_ip,
                    now,
                    now,
                ),
            )
            uid = cur.lastrowid
            valid_until = (datetime.now(timezone.utc) + timedelta(days=effective_days)).isoformat()
            if effective_plan == "unpaid":
                sub_status = "unpaid"
            elif effective_plan == "free_trial":
                sub_status = "trialing"
            else:
                sub_status = "active"
            conn.execute(
                """
                INSERT INTO subscriptions (user_id, plan_code, status, provider, starts_at, valid_until, updated_at)
                VALUES (?, ?, ?, 'manual', ?, ?, ?)
                """,
                (uid, effective_plan, sub_status, now, valid_until, now),
            )
        return self.get_user_by_id(uid)

    def get_user_by_id(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
            return dict(row) if row else None

    def get_user_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        if not email:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE email = ?", (email.strip().lower(),)).fetchone()
            return dict(row) if row else None

    def get_user_by_telegram(self, telegram_chat_id: str) -> Optional[Dict[str, Any]]:
        if not telegram_chat_id:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE telegram_chat_id = ?", (str(telegram_chat_id).strip(),)).fetchone()
            return dict(row) if row else None

    def release_unlinked_telegram_placeholder(self, telegram_chat_id: str, exclude_user_id: Optional[int] = None) -> bool:
        """
        Safely removes an orphan email-less /start placeholder user so a paid web
        customer can link their own Telegram Chat ID cleanly without 409 conflict.
        Never touches real registered, paid, or exchange-connected accounts.
        """
        cid = str(telegram_chat_id or "").strip()
        if not cid:
            return False
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE telegram_chat_id = ?", (cid,)).fetchone()
            if not row:
                return False
            uid = int(row["id"])
            if exclude_user_id is not None and uid == int(exclude_user_id):
                return False
            if (row["email"] or "").strip() or (row["password_hash"] or "").strip() or row["role"] != "customer":
                return False
            acc_cnt = conn.execute("SELECT COUNT(*) FROM exchange_accounts WHERE user_id = ?", (uid,)).fetchone()[0]
            pay_cnt = conn.execute("SELECT COUNT(*) FROM payment_events WHERE user_id = ?", (uid,)).fetchone()[0]
            chk_cnt = conn.execute("SELECT COUNT(*) FROM checkout_sessions WHERE user_id = ?", (uid,)).fetchone()[0]
            if acc_cnt > 0 or pay_cnt > 0 or chk_cnt > 0:
                return False
            sub = conn.execute("SELECT plan_code FROM subscriptions WHERE user_id = ?", (uid,)).fetchone()
            if sub and sub["plan_code"] not in ("free_trial", "unpaid"):
                return False
            conn.execute("DELETE FROM users WHERE id = ?", (uid,))
            logger.info(f"Released unlinked Telegram placeholder user #{uid} for chat_id={cid}")
            return True

    def update_user_profile(
        self,
        user_id: int,
        full_name: Optional[str] = None,
        telegram_chat_id: Optional[str] = None,
        telegram_username: Optional[str] = None,
        is_active: Optional[bool] = None,
        shark_uid: Optional[str] = None,
        affiliate_status: Optional[str] = None,
        referred_by: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        now = _utc_now_iso()
        fields = ["updated_at = ?"]
        vals: List[Any] = [now]
        if full_name is not None:
            fields.append("full_name = ?")
            vals.append(full_name.strip())
        if telegram_chat_id is not None:
            fields.append("telegram_chat_id = ?")
            vals.append(str(telegram_chat_id).strip() or None)
        if telegram_username is not None:
            fields.append("telegram_username = ?")
            vals.append(telegram_username.strip())
        if is_active is not None:
            fields.append("is_active = ?")
            vals.append(1 if is_active else 0)
        if shark_uid is not None:
            fields.append("shark_uid = ?")
            vals.append(str(shark_uid).strip()[:64])
        if affiliate_status is not None:
            norm_aff = str(affiliate_status).strip().lower()
            if norm_aff in ("pending", "verified", "direct"):
                fields.append("affiliate_status = ?")
                vals.append(norm_aff)
        if referred_by is not None:
            fields.append("referred_by = ?")
            vals.append(str(referred_by).strip()[:64])
        vals.append(int(user_id))
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", vals)
        self._bump_accounts_revision()
        return self.get_user_by_id(user_id)

    def set_user_role(
        self,
        user_id: int,
        role: str,
        allow_last_admin_demote: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Promotes a user to admin or demotes back to customer while protecting the last admin."""
        norm_role = str(role or "").strip().lower()
        if norm_role not in ("admin", "customer"):
            raise ValueError("Role must be 'admin' or 'customer'.")
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
            if not row:
                return None
            if norm_role == "customer" and row["role"] == "admin" and not allow_last_admin_demote:
                cnt_row = conn.execute(
                    "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1"
                ).fetchone()
                if int((cnt_row[0] if cnt_row else 0) or 0) <= 1:
                    raise ValueError("Cannot remove the last active admin.")
            if norm_role == "admin":
                conn.execute(
                    "UPDATE users SET role = 'admin', affiliate_status = 'verified', is_active = 1, updated_at = ? WHERE id = ?",
                    (now, int(user_id)),
                )
            else:
                conn.execute(
                    "UPDATE users SET role = 'customer', updated_at = ? WHERE id = ?",
                    (now, int(user_id)),
                )
        return self.get_user_by_id(user_id)

    def sync_configured_admin_emails(self) -> List[int]:
        """Promotes any existing user matching ADMIN_EMAIL / ADMIN_EMAILS to admin."""
        promoted_ids: List[int] = []
        for em in get_configured_admin_emails():
            u = self.get_user_by_email(em)
            if u and u.get("role") != "admin":
                upd = self.set_user_role(u["id"], "admin")
                if upd:
                    promoted_ids.append(int(upd["id"]))
        return promoted_ids

    def reset_user_password(self, user_id: int, new_password: str) -> Optional[Dict[str, Any]]:
        if not new_password or len(new_password) < 6:
            raise ValueError("Password must be at least 6 characters.")
        now = _utc_now_iso()
        pw_hash = hash_password(new_password)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (pw_hash, now, int(user_id)),
            )
            if cur.rowcount <= 0:
                return None
            # Invalidate any remaining unused reset tokens once password is updated
            conn.execute(
                "UPDATE password_reset_tokens SET used_at = ? WHERE user_id = ? AND used_at = ''",
                (now, int(user_id)),
            )
        return self.get_user_by_id(user_id)

    def resolve_user_by_identifier(self, identifier: str) -> Optional[Dict[str, Any]]:
        """Finds a user by email address or numeric Telegram Chat ID."""
        ident = (identifier or "").strip()
        if not ident:
            return None
        if "@" in ident:
            return self.get_user_by_email(ident.lower())
        cleaned_tg = ident.lstrip("@")
        if cleaned_tg.lstrip("-").isdigit():
            return self.get_user_by_telegram(cleaned_tg)
        return None

    @staticmethod
    def _hash_reset_secret(value: str) -> str:
        return hashlib.sha256((value or "").encode("utf-8")).hexdigest()

    def create_password_reset(self, user_id: int, ttl_minutes: int = 20) -> Tuple[str, str]:
        """Creates a persistent single-use reset token + 6-digit OTP (stored hashed)."""
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        expires_iso = (now_dt + timedelta(minutes=max(5, int(ttl_minutes)))).isoformat()
        raw_token = secrets.token_urlsafe(32)
        otp_code = f"{secrets.randbelow(900000) + 100000}"
        t_hash = self._hash_reset_secret(raw_token)
        o_hash = self._hash_reset_secret(otp_code)
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE password_reset_tokens SET used_at = ? WHERE user_id = ? AND used_at = ''",
                (now_iso, int(user_id)),
            )
            conn.execute(
                "DELETE FROM password_reset_tokens WHERE expires_at < ?",
                (now_iso,),
            )
            conn.execute(
                """
                INSERT INTO password_reset_tokens (user_id, token_hash, otp_hash, attempts, expires_at, used_at, created_at)
                VALUES (?, ?, ?, 0, ?, '', ?)
                """,
                (int(user_id), t_hash, o_hash, expires_iso, now_iso),
            )
        return raw_token, otp_code

    def consume_password_reset_by_token(self, raw_token: str) -> Optional[int]:
        """Atomically consumes a reset link token if valid and unexpired; returns user_id."""
        tok = (raw_token or "").strip()
        if not tok:
            return None
        t_hash = self._hash_reset_secret(tok)
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, user_id, expires_at, used_at FROM password_reset_tokens WHERE token_hash = ?",
                (t_hash,),
            ).fetchone()
            if not row or row["used_at"]:
                return None
            exp_dt = _parse_iso(row["expires_at"])
            if not exp_dt or exp_dt <= now_dt:
                return None
            cur = conn.execute(
                "UPDATE password_reset_tokens SET used_at = ? WHERE id = ? AND used_at = ''",
                (now_iso, row["id"]),
            )
            if cur.rowcount <= 0:
                return None
            return int(row["user_id"])

    def consume_password_reset_by_otp(
        self, user_id: int, otp_code: str, max_attempts: int = 5
    ) -> Optional[int]:
        """Verifies & consumes a 6-digit reset OTP with brute-force attempt lock; returns user_id."""
        code = (otp_code or "").strip()
        if not code:
            return None
        provided_hash = self._hash_reset_secret(code)
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, otp_hash, attempts, expires_at
                FROM password_reset_tokens
                WHERE user_id = ? AND used_at = ''
                ORDER BY id DESC LIMIT 1
                """,
                (int(user_id),),
            ).fetchone()
            if not row:
                return None
            exp_dt = _parse_iso(row["expires_at"])
            if not exp_dt or exp_dt <= now_dt or int(row["attempts"]) >= max_attempts:
                conn.execute("UPDATE password_reset_tokens SET used_at = ? WHERE id = ?", (now_iso, row["id"]))
                return None
            if not hmac.compare_digest(provided_hash, row["otp_hash"] or ""):
                new_attempts = int(row["attempts"]) + 1
                if new_attempts >= max_attempts:
                    conn.execute(
                        "UPDATE password_reset_tokens SET attempts = ?, used_at = ? WHERE id = ?",
                        (new_attempts, now_iso, row["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE password_reset_tokens SET attempts = ? WHERE id = ?",
                        (new_attempts, row["id"]),
                    )
                return None
            cur = conn.execute(
                "UPDATE password_reset_tokens SET used_at = ? WHERE id = ? AND used_at = ''",
                (now_iso, row["id"]),
            )
            if cur.rowcount <= 0:
                return None
            return int(user_id)

    def ensure_admin_user(
        self,
        email: str,
        password: str,
        telegram_chat_id: Optional[str] = None,
        full_name: str = "Master Admin",
    ) -> Dict[str, Any]:
        # Support comma/semicolon-separated ADMIN_EMAIL and ADMIN_EMAILS cleanly
        self.sync_configured_admin_emails()
        parts = [p.strip().lower() for p in re.split(r"[,;\s]+", email or "") if p.strip() and "@" in p]
        primary_email = parts[0] if parts else (email or "").strip().lower()

        existing = self.get_user_by_email(primary_email)
        effective_tg = telegram_chat_id
        if not existing and telegram_chat_id:
            tg_holder = self.get_user_by_telegram(telegram_chat_id)
            if tg_holder:
                holder_email = (tg_holder.get("email") or "").strip().lower()
                if not holder_email or holder_email.endswith("@alphasniper.local"):
                    existing = tg_holder
                else:
                    # Keep old account intact and avoid UNIQUE(telegram_chat_id) collision on new ADMIN_EMAIL
                    effective_tg = None

        if existing:
            if existing.get("role") != "admin":
                self.set_user_role(existing["id"], "admin")
            primary_admin = self.get_user_by_id(existing["id"])
        else:
            primary_admin = self.create_user(
                email=primary_email,
                password=password,
                full_name=full_name,
                role="admin",
                telegram_chat_id=effective_tg,
                default_plan="autotrade_quarterly",
                trial_days=3650,
            )

        for extra_em in parts[1:]:
            u_extra = self.get_user_by_email(extra_em)
            if u_extra and u_extra.get("role") != "admin":
                self.set_user_role(u_extra["id"], "admin")
        return primary_admin

    # ── Subscriptions & Entitlements ───────────────────────────────────────────
    def get_subscription(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM subscriptions WHERE user_id = ?", (int(user_id),)).fetchone()
            return dict(row) if row else None

    def set_subscription(
        self,
        user_id: int,
        plan_code: str,
        status: str = "active",
        provider: str = "manual",
        duration_days: Optional[int] = None,
        valid_until_iso: Optional[str] = None,
        provider_customer_id: str = "",
        provider_sub_id: str = "",
    ) -> Dict[str, Any]:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        plan_meta = PLAN_ENTITLEMENTS.get(plan_code, PLAN_ENTITLEMENTS["signals_monthly"])
        days = duration_days if duration_days is not None else int(plan_meta["duration_days"])

        existing = self.get_subscription(user_id)
        if valid_until_iso:
            vu_iso = valid_until_iso
        else:
            base_dt = now_dt
            if existing and existing.get("status") in ("active", "trialing") and status == "active":
                prev_end = _parse_iso(existing.get("valid_until"))
                prev_code = str(existing.get("plan_code") or "")
                same_plan = prev_code == plan_code
                both_autotrade = (
                    bool(PLAN_ENTITLEMENTS.get(prev_code, {}).get("autotrade"))
                    and bool(plan_meta.get("autotrade"))
                )
                if prev_end and prev_end > now_dt and (same_plan or both_autotrade):
                    base_dt = prev_end
            vu_iso = (base_dt + timedelta(days=days)).isoformat()

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO subscriptions (user_id, plan_code, status, provider, provider_customer_id, provider_sub_id, starts_at, valid_until, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    plan_code = excluded.plan_code,
                    status = excluded.status,
                    provider = excluded.provider,
                    provider_customer_id = CASE WHEN excluded.provider_customer_id != '' THEN excluded.provider_customer_id ELSE subscriptions.provider_customer_id END,
                    provider_sub_id = CASE WHEN excluded.provider_sub_id != '' THEN excluded.provider_sub_id ELSE subscriptions.provider_sub_id END,
                    valid_until = excluded.valid_until,
                    updated_at = excluded.updated_at
                """,
                (int(user_id), plan_code, status, provider, provider_customer_id, provider_sub_id, now, vu_iso, now),
            )
        self._bump_accounts_revision()
        return self.get_subscription(user_id)

    def _compute_entitlements_from_rows(
        self, user: Optional[Dict[str, Any]], sub: Optional[Dict[str, Any]]
    ) -> Dict[str, Any]:
        if not user or not user.get("is_active", 1):
            return {"has_signals": False, "has_autotrade": False, "plan_code": "none", "status": "disabled", "valid_until": None, "days_left": 0, "max_accounts": 0}
        if user.get("role") == "admin":
            return {"has_signals": True, "has_autotrade": True, "plan_code": "autotrade_quarterly", "plan_name": "Master Admin", "status": "active", "valid_until": None, "days_left": 9999, "max_accounts": 10}
        if not sub:
            return {"has_signals": False, "has_autotrade": False, "plan_code": "none", "status": "none", "valid_until": None, "days_left": 0, "max_accounts": 0}

        now_dt = datetime.now(timezone.utc)
        valid_dt = _parse_iso(sub.get("valid_until"))
        is_valid_time = bool(valid_dt and valid_dt > now_dt)
        is_active_status = sub.get("status") in ("active", "trialing")
        active_now = is_valid_time and is_active_status
        plan_code = sub.get("plan_code", "free_trial")
        meta = PLAN_ENTITLEMENTS.get(plan_code, {})
        days_left = max(0, int((valid_dt - now_dt).total_seconds() // 86400)) if valid_dt else 0

        return {
            "has_signals": bool(active_now and meta.get("signals", False)),
            "has_autotrade": bool(active_now and meta.get("autotrade", False)),
            "plan_code": plan_code,
            "plan_name": meta.get("name", plan_code),
            "status": sub.get("status") if active_now else ("expired" if is_active_status else sub.get("status")),
            "valid_until": sub.get("valid_until"),
            "days_left": days_left,
            "max_accounts": int(meta.get("max_accounts", 1)) if active_now else 0,
            "provider": sub.get("provider", "manual"),
        }

    def get_entitlements(self, user_id: int) -> Dict[str, Any]:
        import time as _t
        uid = int(user_id)
        now_m = _t.monotonic()
        cached = self._entitlement_cache.get(uid)
        if cached is not None and cached[0] > now_m:
            return dict(cached[1])
        user = self.get_user_by_id(uid)
        sub = self.get_subscription(uid) if (user and user.get("is_active", 1) and user.get("role") != "admin") else None
        ent = self._compute_entitlements_from_rows(user, sub)
        self._entitlement_cache[uid] = (now_m + 10.0, ent)
        return dict(ent)

    def has_signal_access_by_telegram(self, telegram_chat_id: str) -> bool:
        u = self.get_user_by_telegram(str(telegram_chat_id))
        if not u:
            return False
        return self.get_entitlements(u["id"])["has_signals"]

    # ── Encrypted Exchange Accounts ────────────────────────────────────────────
    def upsert_exchange_account(
        self,
        user_id: int,
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        exchange: str = "shark",
        label: str = "Shark Main",
        bot_enabled: bool = True,
        margin_mode: str = "pct",
        risk_pct: float = 0.04,
        fixed_margin_inr: float = 2000.0,
        leverage: int = 10,
        max_concurrent_trades: int = 5,
        max_daily_loss_inr: float = 0.0,
        auto_close_opposite_flips: Optional[bool] = None,
        account_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        vault = get_vault()
        now = _utc_now_iso()
        norm_exchange = (exchange or "shark").strip().lower()
        # Platform-enforced uniform execution policy for all mass customers:
        # 10x fixed leverage + 4.0% available wallet margin per trade (no per-user override)
        norm_margin_mode = "pct"
        clamped_risk = 0.04
        fixed_margin_val = 2000.0
        clamped_lev = 10
        clamped_max_conc = 5
        clamped_daily_loss = 0.0

        with self._lock, self._connect() as conn:
            if account_id:
                existing = conn.execute(
                    "SELECT * FROM exchange_accounts WHERE id = ? AND user_id = ?",
                    (int(account_id), int(user_id)),
                ).fetchone()
                if not existing:
                    raise ValueError("Exchange account not found")
                enc_key = vault.encrypt(api_key.strip()) if api_key else existing["encrypted_api_key"]
                enc_sec = vault.encrypt(api_secret.strip()) if api_secret else existing["encrypted_api_secret"]
                masked = mask_secret(api_key.strip()) if api_key else existing["api_key_masked"]
                if auto_close_opposite_flips is None:
                    prev_ac = existing["auto_close_opposite_flips"] if "auto_close_opposite_flips" in existing.keys() else 1
                    resolved_auto_close = True if prev_ac is None else bool(prev_ac)
                else:
                    resolved_auto_close = bool(auto_close_opposite_flips)
                unique_upd_label = label.strip() or "Shark Main"
                dup_upd = conn.execute(
                    "SELECT id FROM exchange_accounts WHERE LOWER(label) = LOWER(?) AND user_id != ? AND id != ? LIMIT 1",
                    (unique_upd_label, int(user_id), int(account_id)),
                ).fetchone()
                if dup_upd:
                    unique_upd_label = f"{unique_upd_label} (#{int(user_id)})"
                conn.execute(
                    """
                    UPDATE exchange_accounts
                    SET label = ?, exchange = ?, encrypted_api_key = ?, encrypted_api_secret = ?, api_key_masked = ?,
                        bot_enabled = ?, margin_mode = ?, risk_pct = ?, fixed_margin_inr = ?, leverage = ?,
                        max_concurrent_trades = ?, max_daily_loss_inr = ?, auto_close_opposite_flips = ?, updated_at = ?
                    WHERE id = ? AND user_id = ?
                    """,
                    (
                        unique_upd_label,
                        norm_exchange,
                        enc_key,
                        enc_sec,
                        masked,
                        1 if bot_enabled else 0,
                        norm_margin_mode,
                        clamped_risk,
                        fixed_margin_val,
                        clamped_lev,
                        clamped_max_conc,
                        clamped_daily_loss,
                        1 if resolved_auto_close else 0,
                        now,
                        int(account_id),
                        int(user_id),
                    ),
                )
                target_id = int(account_id)
            else:
                if not api_key or not api_secret:
                    raise ValueError("API key and API secret are required")
                enc_key = vault.encrypt(api_key.strip())
                enc_sec = vault.encrypt(api_secret.strip())
                masked = mask_secret(api_key.strip())
                resolved_auto_close = True if auto_close_opposite_flips is None else bool(auto_close_opposite_flips)
                unique_label = label.strip() or "Shark Main"
                dup_lbl = conn.execute(
                    "SELECT id FROM exchange_accounts WHERE LOWER(label) = LOWER(?) AND user_id != ? LIMIT 1",
                    (unique_label, int(user_id)),
                ).fetchone()
                if dup_lbl:
                    unique_label = f"{unique_label} (#{int(user_id)})"
                cur = conn.execute(
                    """
                    INSERT INTO exchange_accounts (
                        user_id, label, exchange, encrypted_api_key, encrypted_api_secret, api_key_masked,
                        bot_enabled, margin_mode, risk_pct, fixed_margin_inr, leverage,
                        max_concurrent_trades, max_daily_loss_inr, auto_close_opposite_flips, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(user_id),
                        unique_label,
                        norm_exchange,
                        enc_key,
                        enc_sec,
                        masked,
                        1 if bot_enabled else 0,
                        norm_margin_mode,
                        clamped_risk,
                        fixed_margin_val,
                        clamped_lev,
                        clamped_max_conc,
                        clamped_daily_loss,
                        1 if resolved_auto_close else 0,
                        now,
                        now,
                    ),
                )
                target_id = cur.lastrowid
        self._bump_accounts_revision()
        return self.get_exchange_account(target_id, include_secrets=False)

    def get_exchange_account(self, account_id: int, include_secrets: bool = False) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT ea.*, u.email, u.full_name, u.role, u.telegram_chat_id, u.assigned_proxy_ip
                FROM exchange_accounts ea
                JOIN users u ON u.id = ea.user_id
                WHERE ea.id = ?
                """,
                (int(account_id),),
            ).fetchone()
            if not row:
                return None
            return self._hydrate_account(dict(row), include_secrets=include_secrets)

    def get_user_exchange_accounts(self, user_id: int, include_secrets: bool = False) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ea.*, u.email, u.full_name, u.role, u.telegram_chat_id, u.assigned_proxy_ip
                FROM exchange_accounts ea
                JOIN users u ON u.id = ea.user_id
                WHERE ea.user_id = ?
                ORDER BY ea.id ASC
                """,
                (int(user_id),),
            ).fetchall()
            return [self._hydrate_account(dict(r), include_secrets=include_secrets) for r in rows]

    def delete_exchange_account(self, account_id: int, user_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM exchange_accounts WHERE id = ? AND user_id = ?",
                (int(account_id), int(user_id)),
            )
            deleted = cur.rowcount > 0
        if deleted:
            self._bump_accounts_revision()
        return deleted

    def update_account_test_result(self, account_id: int, status: str, message: str) -> None:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE exchange_accounts SET last_test_status = ?, last_test_message = ?, last_tested_at = ?, updated_at = ? WHERE id = ?",
                (status, message[:500], now, now, int(account_id)),
            )

    def set_exchange_account_enabled(self, account_id: int, bot_enabled: bool) -> Optional[Dict[str, Any]]:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE exchange_accounts SET bot_enabled = ?, updated_at = ? WHERE id = ?",
                (1 if bot_enabled else 0, now, int(account_id)),
            )
            if cur.rowcount <= 0:
                return None
        self._bump_accounts_revision()
        return self.get_exchange_account(account_id, include_secrets=False)

    def get_all_configured_accounts(self, include_secrets: bool = True, only_enabled: bool = False) -> List[Dict[str, Any]]:
        """Returns all exchange accounts with owner entitlement flags attached in a single batched DB pass."""
        import time as _t
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ea.*, u.email, u.full_name, u.role, u.telegram_chat_id, u.assigned_proxy_ip, u.is_active AS user_active
                FROM exchange_accounts ea
                JOIN users u ON u.id = ea.user_id
                ORDER BY CASE WHEN u.role = 'admin' THEN 0 ELSE 1 END, ea.id ASC
                """
            ).fetchall()
            sub_rows = conn.execute("SELECT * FROM subscriptions").fetchall()
        sub_by_uid = {int(sr["user_id"]): dict(sr) for sr in sub_rows}

        now_m = _t.monotonic()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            if only_enabled and not d.get("bot_enabled"):
                continue
            uid = int(d["user_id"])
            user_stub = {"id": uid, "role": d.get("role", "customer"), "is_active": d.get("user_active", 1)}
            ent = self._compute_entitlements_from_rows(user_stub, sub_by_uid.get(uid))
            self._entitlement_cache[uid] = (now_m + 10.0, ent)
            hydrated = self._hydrate_account(d, include_secrets=include_secrets)
            hydrated["entitlements"] = dict(ent)
            hydrated["autotrade_allowed"] = bool(ent.get("has_autotrade") and d.get("bot_enabled") and d.get("user_active", 1))
            out.append(hydrated)
        return out

    def _hydrate_account(self, row: Dict[str, Any], include_secrets: bool = False) -> Dict[str, Any]:
        vault = get_vault()
        enc_k = row.pop("encrypted_api_key", "")
        enc_s = row.pop("encrypted_api_secret", "")
        assigned_ip = str(row.get("assigned_proxy_ip") or "").strip()
        row["assigned_proxy_ip"] = assigned_ip
        if include_secrets:
            try:
                row["api_key"] = vault.decrypt(enc_k)
                row["api_secret"] = vault.decrypt(enc_s)
            except Exception as e:
                logger.error(f"Failed decrypting credentials for account {row.get('id')}: {e}")
                row["api_key"] = ""
                row["api_secret"] = ""
            row["proxy_url"] = resolve_proxy_url_for_ip(assigned_ip)
        row["bot_enabled"] = bool(row.get("bot_enabled", 1))
        ac_val = row.get("auto_close_opposite_flips", 1)
        row["auto_close_opposite_flips"] = True if ac_val is None else bool(ac_val)
        return row

    # ── Per-User Trade States (Replaces Shared Global JSON Collision) ──────────
    def upsert_trade_state(
        self,
        user_id: int,
        account_id: int,
        symbol: str,
        direction: str,
        status: str,
        client_order_id: str = "",
        entry_price: float = 0.0,
        initial_sl: float = 0.0,
        cur_sl: float = 0.0,
        tp1: float = 0.0,
        tp2: float = 0.0,
        tp1_hit: bool = False,
        tp1_hit_at: str = "",
        quantity: float = 0.0,
        realized_pnl_inr: float = 0.0,
        target_r: float = 0.0,
        full_trail_mode: Optional[bool] = None,
        trail_trigger_r: float = 0.0,
        trail_lock_r: float = 0.0,
        trail_gap_r: float = 0.0,
        full_trail_armed: Optional[bool] = None,
        full_trail_peak_r: float = 0.0,
        continuation_trailed: Optional[bool] = None,
        continuation_entry_sl: float = 0.0,
        entry_adx: float = 0.0,
        is_choppy_entry: Optional[bool] = None,
        auto_be_r: Optional[float] = None,
        be_hit: Optional[bool] = None,
        chop_be_locked: Optional[bool] = None,
        early_cut_locked: Optional[bool] = None,
        tf_label: str = "",
        unique_key: str = "",
    ) -> None:
        import time as _t
        now = _utc_now_iso()
        sym = str(symbol).upper()
        aid = int(account_id)
        cache_key = (aid, sym)
        now_m = _t.monotonic()

        with self._lock:
            prev_cached = self._active_trade_cache.get(cache_key)
            prev_dict = dict(prev_cached[1]) if (prev_cached and isinstance(prev_cached[1], dict)) else None
            if status in ("closed", "cancelled"):
                self._active_trade_cache[cache_key] = (now_m + 5.0, None)
                self._daily_loss_cache.pop((int(user_id), datetime.now(timezone.utc).strftime("%Y-%m-%d")), None)
            else:
                merged = dict(prev_dict or {
                    "user_id": int(user_id),
                    "account_id": aid,
                    "symbol": sym,
                    "client_order_id": "",
                    "entry_price": 0.0,
                    "initial_sl": 0.0,
                    "cur_sl": 0.0,
                    "tp1": 0.0,
                    "tp2": 0.0,
                    "tp1_hit": 0,
                    "tp1_hit_at": "",
                    "quantity": 0.0,
                    "realized_pnl_inr": 0.0,
                    "target_r": 0.0,
                    "full_trail_mode": 0,
                    "trail_trigger_r": 0.0,
                    "trail_lock_r": 0.0,
                    "trail_gap_r": 0.0,
                    "full_trail_armed": 0,
                    "full_trail_peak_r": 0.0,
                    "continuation_trailed": 0,
                    "continuation_entry_sl": 0.0,
                    "entry_adx": 0.0,
                    "is_choppy_entry": -1,
                    "auto_be_r": -1.0,
                    "be_hit": 0,
                    "chop_be_locked": 0,
                    "early_cut_locked": 0,
                    "tf_label": "",
                    "unique_key": "",
                    "opened_at": now,
                })
                merged["direction"] = direction
                merged["status"] = status
                if client_order_id:
                    merged["client_order_id"] = client_order_id
                if float(entry_price or 0) > 0:
                    merged["entry_price"] = float(entry_price)
                if float(initial_sl or 0) > 0:
                    merged["initial_sl"] = float(initial_sl)
                if float(cur_sl or 0) > 0:
                    merged["cur_sl"] = float(cur_sl)
                elif not merged.get("cur_sl") and float(initial_sl or 0) > 0:
                    merged["cur_sl"] = float(initial_sl)
                if float(tp1 or 0) > 0:
                    merged["tp1"] = float(tp1)
                if float(tp2 or 0) > 0:
                    merged["tp2"] = float(tp2)
                if tp1_hit:
                    merged["tp1_hit"] = 1
                if tp1_hit_at:
                    merged["tp1_hit_at"] = tp1_hit_at
                if float(quantity or 0) > 0:
                    merged["quantity"] = float(quantity)
                if float(realized_pnl_inr or 0) != 0:
                    merged["realized_pnl_inr"] = float(realized_pnl_inr)
                if float(target_r or 0) > 0:
                    merged["target_r"] = float(target_r)
                if full_trail_mode is not None:
                    merged["full_trail_mode"] = 1 if full_trail_mode else 0
                if float(trail_trigger_r or 0) > 0:
                    merged["trail_trigger_r"] = float(trail_trigger_r)
                if float(trail_lock_r or 0) > 0:
                    merged["trail_lock_r"] = float(trail_lock_r)
                if float(trail_gap_r or 0) > 0:
                    merged["trail_gap_r"] = float(trail_gap_r)
                if full_trail_armed:
                    merged["full_trail_armed"] = 1
                if float(full_trail_peak_r or 0) > float(merged.get("full_trail_peak_r") or 0):
                    merged["full_trail_peak_r"] = float(full_trail_peak_r)
                if continuation_trailed:
                    merged["continuation_trailed"] = 1
                if float(continuation_entry_sl or 0) > 0:
                    merged["continuation_entry_sl"] = float(continuation_entry_sl)
                if float(entry_adx or 0) > 0:
                    merged["entry_adx"] = float(entry_adx)
                if is_choppy_entry is not None:
                    merged["is_choppy_entry"] = 1 if is_choppy_entry else 0
                if auto_be_r is not None and float(auto_be_r) >= 0.0:
                    merged["auto_be_r"] = float(auto_be_r)
                if be_hit is not None:
                    merged["be_hit"] = 1 if be_hit else 0
                if chop_be_locked is not None:
                    merged["chop_be_locked"] = 1 if chop_be_locked else 0
                if early_cut_locked is not None:
                    merged["early_cut_locked"] = 1 if early_cut_locked else 0
                if tf_label:
                    merged["tf_label"] = str(tf_label)
                if unique_key:
                    merged["unique_key"] = str(unique_key)
                merged["updated_at"] = now
                cache_ttl = 300.0 if self._batch_depth > 0 else 5.0
                self._active_trade_cache[cache_key] = (now_m + cache_ttl, merged)

            params_kwargs = dict(
                user_id=user_id,
                account_id=aid,
                symbol=sym,
                direction=direction,
                status=status,
                client_order_id=client_order_id,
                entry_price=entry_price,
                initial_sl=initial_sl,
                cur_sl=cur_sl,
                tp1=tp1,
                tp2=tp2,
                tp1_hit=tp1_hit,
                tp1_hit_at=tp1_hit_at,
                quantity=quantity,
                realized_pnl_inr=realized_pnl_inr,
                target_r=target_r,
                full_trail_mode=full_trail_mode,
                trail_trigger_r=trail_trigger_r,
                trail_lock_r=trail_lock_r,
                trail_gap_r=trail_gap_r,
                full_trail_armed=full_trail_armed,
                full_trail_peak_r=full_trail_peak_r,
                continuation_trailed=continuation_trailed,
                continuation_entry_sl=continuation_entry_sl,
                entry_adx=entry_adx,
                is_choppy_entry=is_choppy_entry,
                auto_be_r=auto_be_r,
                be_hit=be_hit,
                chop_be_locked=chop_be_locked,
                early_cut_locked=early_cut_locked,
                tf_label=tf_label,
                unique_key=unique_key,
                _now_ts=now,
            )
            if self._batch_depth > 0:
                self._queued_trade_upserts.append(((), params_kwargs))
                return
            with self._connect() as conn:
                self._upsert_trade_state_conn(conn, **params_kwargs)

    def _upsert_trade_state_conn(
        self,
        conn: sqlite3.Connection,
        user_id: int,
        account_id: int,
        symbol: str,
        direction: str,
        status: str,
        client_order_id: str = "",
        entry_price: float = 0.0,
        initial_sl: float = 0.0,
        cur_sl: float = 0.0,
        tp1: float = 0.0,
        tp2: float = 0.0,
        tp1_hit: bool = False,
        tp1_hit_at: str = "",
        quantity: float = 0.0,
        realized_pnl_inr: float = 0.0,
        target_r: float = 0.0,
        full_trail_mode: Optional[bool] = None,
        trail_trigger_r: float = 0.0,
        trail_lock_r: float = 0.0,
        trail_gap_r: float = 0.0,
        full_trail_armed: Optional[bool] = None,
        full_trail_peak_r: float = 0.0,
        continuation_trailed: Optional[bool] = None,
        continuation_entry_sl: float = 0.0,
        entry_adx: float = 0.0,
        is_choppy_entry: Optional[bool] = None,
        auto_be_r: Optional[float] = None,
        be_hit: Optional[bool] = None,
        chop_be_locked: Optional[bool] = None,
        early_cut_locked: Optional[bool] = None,
        tf_label: str = "",
        unique_key: str = "",
        _now_ts: Optional[str] = None,
    ) -> None:
        now = _now_ts or _utc_now_iso()
        from config import to_shark_symbol
        sym = to_shark_symbol(symbol) or str(symbol).upper()
        ft_mode_i = -1 if full_trail_mode is None else (1 if full_trail_mode else 0)
        ft_arm_i = -1 if full_trail_armed is None else (1 if full_trail_armed else 0)
        cont_tr_i = 1 if continuation_trailed else 0
        chop_i = -1 if is_choppy_entry is None else (1 if is_choppy_entry else 0)
        auto_be_f = -1.0 if auto_be_r is None else float(auto_be_r)
        be_hit_i = -1 if be_hit is None else (1 if be_hit else 0)
        chop_lock_i = -1 if chop_be_locked is None else (1 if chop_be_locked else 0)
        early_cut_i = -1 if early_cut_locked is None else (1 if early_cut_locked else 0)
        existing = conn.execute(
            "SELECT id FROM user_trade_states WHERE account_id = ? AND symbol = ? AND status IN ('resting', 'open') ORDER BY id DESC LIMIT 1",
            (int(account_id), sym),
        ).fetchone()
        closed_at = now if status in ("closed", "cancelled") else ""
        if existing:
                conn.execute(
                    """
                    UPDATE user_trade_states
                    SET direction = ?, status = ?,
                        client_order_id = CASE WHEN ? != '' THEN ? ELSE client_order_id END,
                        entry_price = CASE WHEN ? > 0 THEN ? ELSE entry_price END,
                        initial_sl = CASE WHEN ? > 0 THEN ? ELSE initial_sl END,
                        cur_sl = CASE WHEN ? > 0 THEN ? ELSE cur_sl END,
                        tp1 = CASE WHEN ? > 0 THEN ? ELSE tp1 END,
                        tp2 = CASE WHEN ? > 0 THEN ? ELSE tp2 END,
                        tp1_hit = CASE WHEN ? = 1 THEN 1 ELSE tp1_hit END,
                        tp1_hit_at = CASE WHEN ? != '' THEN ? ELSE tp1_hit_at END,
                        quantity = CASE WHEN ? > 0 THEN ? ELSE quantity END,
                        realized_pnl_inr = CASE WHEN ? != 0 THEN ? ELSE realized_pnl_inr END,
                        target_r = CASE WHEN ? > 0 THEN ? ELSE target_r END,
                        full_trail_mode = CASE WHEN ? >= 0 THEN ? ELSE full_trail_mode END,
                        trail_trigger_r = CASE WHEN ? > 0 THEN ? ELSE trail_trigger_r END,
                        trail_lock_r = CASE WHEN ? > 0 THEN ? ELSE trail_lock_r END,
                        trail_gap_r = CASE WHEN ? > 0 THEN ? ELSE trail_gap_r END,
                        full_trail_armed = CASE WHEN ? = 1 THEN 1 ELSE full_trail_armed END,
                        full_trail_peak_r = CASE WHEN ? > full_trail_peak_r THEN ? ELSE full_trail_peak_r END,
                        continuation_trailed = CASE WHEN ? = 1 THEN 1 ELSE continuation_trailed END,
                        continuation_entry_sl = CASE WHEN ? > 0 THEN ? ELSE continuation_entry_sl END,
                        entry_adx = CASE WHEN ? > 0 THEN ? ELSE entry_adx END,
                        is_choppy_entry = CASE WHEN ? >= 0 THEN ? ELSE is_choppy_entry END,
                        auto_be_r = CASE WHEN ? >= 0.0 THEN ? ELSE auto_be_r END,
                        be_hit = CASE WHEN ? >= 0 THEN ? ELSE be_hit END,
                        chop_be_locked = CASE WHEN ? >= 0 THEN ? ELSE chop_be_locked END,
                        early_cut_locked = CASE WHEN ? >= 0 THEN ? ELSE early_cut_locked END,
                        tf_label = CASE WHEN ? != '' THEN ? ELSE tf_label END,
                        unique_key = CASE WHEN ? != '' THEN ? ELSE unique_key END,
                        closed_at = CASE WHEN ? != '' THEN ? ELSE closed_at END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        direction,
                        status,
                        client_order_id,
                        client_order_id,
                        float(entry_price or 0),
                        float(entry_price or 0),
                        float(initial_sl or 0),
                        float(initial_sl or 0),
                        float(cur_sl or 0),
                        float(cur_sl or 0),
                        float(tp1 or 0),
                        float(tp1 or 0),
                        float(tp2 or 0),
                        float(tp2 or 0),
                        1 if tp1_hit else 0,
                        tp1_hit_at,
                        tp1_hit_at,
                        float(quantity or 0),
                        float(quantity or 0),
                        float(realized_pnl_inr or 0),
                        float(realized_pnl_inr or 0),
                        float(target_r or 0),
                        float(target_r or 0),
                        ft_mode_i,
                        ft_mode_i,
                        float(trail_trigger_r or 0),
                        float(trail_trigger_r or 0),
                        float(trail_lock_r or 0),
                        float(trail_lock_r or 0),
                        float(trail_gap_r or 0),
                        float(trail_gap_r or 0),
                        ft_arm_i,
                        float(full_trail_peak_r or 0),
                        float(full_trail_peak_r or 0),
                        cont_tr_i,
                        float(continuation_entry_sl or 0),
                        float(continuation_entry_sl or 0),
                        float(entry_adx or 0),
                        float(entry_adx or 0),
                        chop_i,
                        chop_i,
                        auto_be_f,
                        auto_be_f,
                        be_hit_i,
                        be_hit_i,
                        chop_lock_i,
                        chop_lock_i,
                        early_cut_i,
                        early_cut_i,
                        str(tf_label or ""),
                        str(tf_label or ""),
                        str(unique_key or ""),
                        str(unique_key or ""),
                        closed_at,
                        closed_at,
                        now,
                        existing["id"],
                    ),
                )
        else:
            conn.execute(
                """
                INSERT INTO user_trade_states (
                    user_id, account_id, symbol, direction, status, client_order_id,
                    entry_price, initial_sl, cur_sl, tp1, tp2, tp1_hit, tp1_hit_at,
                    quantity, realized_pnl_inr, target_r, full_trail_mode,
                    trail_trigger_r, trail_lock_r, trail_gap_r, full_trail_armed,
                    full_trail_peak_r, continuation_trailed, continuation_entry_sl,
                    entry_adx, is_choppy_entry, auto_be_r, be_hit, chop_be_locked,
                    early_cut_locked, tf_label, unique_key,
                    opened_at, closed_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(user_id),
                    int(account_id),
                    sym,
                    direction,
                    status,
                    client_order_id,
                    float(entry_price or 0),
                    float(initial_sl or 0),
                    float(cur_sl or initial_sl or 0),
                    float(tp1 or 0),
                    float(tp2 or 0),
                    1 if tp1_hit else 0,
                    tp1_hit_at,
                    float(quantity or 0),
                    float(realized_pnl_inr or 0),
                    float(target_r or 0),
                    1 if full_trail_mode else 0,
                    float(trail_trigger_r or 0),
                    float(trail_lock_r or 0),
                    float(trail_gap_r or 0),
                    1 if full_trail_armed else 0,
                    float(full_trail_peak_r or 0),
                    cont_tr_i,
                    float(continuation_entry_sl or 0),
                    float(entry_adx or 0),
                    chop_i,
                    auto_be_f,
                    1 if be_hit else 0,
                    1 if chop_be_locked else 0,
                    1 if early_cut_locked else 0,
                    str(tf_label or ""),
                    str(unique_key or ""),
                    now,
                    closed_at,
                    now,
                ),
            )

    def has_open_or_resting_trades(self, account_id: int) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM user_trade_states WHERE account_id = ? AND status IN ('resting', 'open') LIMIT 1",
                (int(account_id),),
            ).fetchone()
            return row is not None

    def expire_lapsed_subscriptions(self) -> List[Dict[str, Any]]:
        """
        Transitions lapsed active/trialing subscriptions to 'expired' (excluding admin users),
        logs an audit entry per user, and returns newly expired user records for 1-time notification.
        """
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        newly_expired: List[Dict[str, Any]] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT s.id AS sub_id, s.user_id, s.plan_code, s.status, s.valid_until,
                       u.email, u.full_name, u.role, u.telegram_chat_id
                FROM subscriptions s
                JOIN users u ON u.id = s.user_id
                WHERE s.status IN ('active', 'trialing') AND u.role != 'admin'
                """
            ).fetchall()
            for r in rows:
                vdt = _parse_iso(r["valid_until"])
                if vdt is not None and vdt <= now_dt:
                    conn.execute(
                        "UPDATE subscriptions SET status = 'expired', updated_at = ? WHERE id = ?",
                        (now_iso, r["sub_id"]),
                    )
                    conn.execute(
                        """
                        INSERT INTO execution_audit_logs (user_id, account_id, symbol, signal, action, status, message, created_at)
                        VALUES (?, NULL, '', '', 'billing', 'expired', ?, ?)
                        """,
                        (
                            int(r["user_id"]),
                            f"Subscription ({r['plan_code']}) expired — auto-trading & filtered signals stopped automatically.",
                            now_iso,
                        ),
                    )
                    newly_expired.append(dict(r))
        if newly_expired:
            self._bump_accounts_revision()
        return newly_expired

    def get_active_trade_state(self, account_id: int, symbol: str) -> Optional[Dict[str, Any]]:
        import time as _t
        from config import to_shark_symbol
        aid = int(account_id)
        sym = to_shark_symbol(symbol) or str(symbol).upper()
        cache_key = (aid, sym)
        now_m = _t.monotonic()
        with self._lock:
            cached = self._active_trade_cache.get(cache_key)
            if cached is not None and cached[0] > now_m:
                return dict(cached[1]) if cached[1] is not None else None
            if self._preloaded_active_accounts.get(aid, 0.0) > now_m:
                return None
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM user_trade_states WHERE account_id = ? AND symbol = ? AND status IN ('resting', 'open') ORDER BY id DESC LIMIT 1",
                    (aid, sym),
                ).fetchone()
                val = dict(row) if row else None
            self._active_trade_cache[cache_key] = (now_m + 5.0, val)
            return dict(val) if val is not None else None

    def get_today_realized_loss_inr(self, user_id: int) -> float:
        import time as _t
        uid = int(user_id)
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        ck = (uid, today_prefix)
        now_m = _t.monotonic()
        cached = self._daily_loss_cache.get(ck)
        if cached is not None and cached[0] > now_m:
            return cached[1]
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(realized_pnl_inr), 0.0) AS net_pnl
                FROM user_trade_states
                WHERE user_id = ? AND status = 'closed' AND closed_at LIKE ?
                """,
                (uid, f"{today_prefix}%"),
            ).fetchone()
            net_pnl = float(row["net_pnl"] or 0.0) if row else 0.0
            res = abs(net_pnl) if net_pnl < 0 else 0.0
        self._daily_loss_cache[ck] = (now_m + 5.0, res)
        return res

    # ── Execution & Billing Audit Logs ─────────────────────────────────────────
    def log_audit(
        self,
        user_id: int,
        action: str,
        status: str,
        message: str,
        account_id: Optional[int] = None,
        symbol: str = "",
        signal: str = "",
    ) -> None:
        now = _utc_now_iso()
        row_t = (int(user_id), account_id, symbol, signal, action, status, str(message)[:1000], now)
        with self._lock:
            if self._batch_depth > 0:
                self._queued_audits.append(row_t)
                return
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO execution_audit_logs (user_id, account_id, symbol, signal, action, status, message, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    row_t,
                )

    def get_user_audit_logs(self, user_id: int, limit: int = 40) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM execution_audit_logs WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (int(user_id), int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    # ── Idempotent Payment Ledger ──────────────────────────────────────────────
    def record_payment_event_if_new(
        self,
        provider: str,
        event_id: str,
        status: str,
        user_id: Optional[int] = None,
        plan_code: str = "",
        amount_minor: int = 0,
        currency: str = "INR",
        raw_payload: str = "",
    ) -> bool:
        """Inserts event_id atomically. Returns True if newly recorded, False if duplicate."""
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO payment_events (provider, event_id, user_id, plan_code, amount_minor, currency, status, raw_payload, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (provider, event_id, user_id, plan_code, int(amount_minor), currency, status, raw_payload[:4000], now),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    # ── Tracked Checkout Sessions (Background Auto-Verification) ───────────────
    def create_checkout_session(
        self,
        user_id: int,
        plan_code: str,
        provider: str,
        reference_id: str,
        checkout_url: str = "",
        amount_minor: int = 0,
        currency: str = "INR",
        coupon_code: str = "",
        discount_inr: int = 0,
        status: str = "pending",
    ) -> Dict[str, Any]:
        now = _utc_now_iso()
        ref = str(reference_id).strip()
        st_clean = str(status or "pending").strip().lower() or "pending"
        norm_cpn = self.normalize_coupon_code(coupon_code) if coupon_code else ""
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO checkout_sessions (
                    user_id, plan_code, provider, reference_id, checkout_url,
                    amount_minor, currency, coupon_code, discount_inr, status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(reference_id) DO UPDATE SET
                    status = CASE WHEN checkout_sessions.status = 'paid' THEN 'paid' ELSE excluded.status END,
                    updated_at = excluded.updated_at
                """,
                (int(user_id), plan_code, provider, ref, checkout_url, int(amount_minor), currency, norm_cpn, int(discount_inr), st_clean, now, now),
            )
            row = conn.execute("SELECT * FROM checkout_sessions WHERE reference_id = ?", (ref,)).fetchone()
            return dict(row) if row else {}

    # ── Discount Coupons & Promo Redemption ────────────────────────────────────
    @staticmethod
    def normalize_coupon_code(raw_code: str) -> str:
        return re.sub(r"[^A-Z0-9_-]", "", str(raw_code or "").strip().upper())[:32]

    @staticmethod
    def _evaluate_coupon_row(row: Dict[str, Any], plan_code: str, user_used_count: int) -> Dict[str, Any]:
        if plan_code not in PLAN_ENTITLEMENTS or plan_code in ("unpaid", "free_trial"):
            return {"valid": False, "error": f"Coupons cannot be applied to plan '{plan_code}'."}
        if not int(row.get("is_active") or 0):
            return {"valid": False, "error": "This coupon is currently paused or inactive."}

        exp_iso = (row.get("expires_at") or "").strip()
        if exp_iso:
            exp_dt = _parse_iso(exp_iso)
            if exp_dt and exp_dt <= datetime.now(timezone.utc):
                return {"valid": False, "error": "This coupon has expired."}

        max_uses = int(row.get("max_uses") or 0)
        used_cnt = int(row.get("used_count") or 0)
        if max_uses > 0 and used_cnt >= max_uses:
            return {"valid": False, "error": "Coupon usage limit has been reached."}

        per_user_lim = int(row.get("per_user_limit") or 0)
        if per_user_lim > 0 and int(user_used_count) >= per_user_lim:
            return {"valid": False, "error": "You have already redeemed this coupon."}

        app_plans = (row.get("applicable_plans") or "all").strip()
        if app_plans.lower() != "all":
            allowed = {p.strip() for p in app_plans.split(",") if p.strip()}
            if plan_code not in allowed:
                return {"valid": False, "error": f"Coupon {row['code']} is not valid for this plan."}

        original_inr = int(round(float(PLAN_ENTITLEMENTS[plan_code]["price_inr"])))
        d_type = (row.get("discount_type") or "percent").strip().lower()
        d_val = float(row.get("discount_value") or 0.0)
        if d_type == "percent":
            raw_disc = int(round(original_inr * (min(100.0, max(0.0, d_val)) / 100.0)))
        else:
            raw_disc = int(round(max(0.0, d_val)))
        discount_inr = max(0, min(original_inr, raw_disc))
        final_inr = max(0, original_inr - discount_inr)

        return {
            "valid": True,
            "coupon_id": int(row["id"]),
            "code": row["code"],
            "discount_type": d_type,
            "discount_value": d_val,
            "applicable_plans": app_plans,
            "plan_code": plan_code,
            "original_inr": original_inr,
            "discount_inr": discount_inr,
            "final_inr": final_inr,
            "is_free": final_inr == 0,
            "max_uses": max_uses,
            "used_count": used_cnt,
            "per_user_limit": per_user_lim,
            "expires_at": exp_iso,
            "note": row.get("note") or "",
        }

    def create_coupon(
        self,
        code: str,
        discount_type: str = "percent",
        discount_value: float = 0.0,
        applicable_plans: str = "all",
        max_uses: int = 0,
        per_user_limit: int = 1,
        valid_days: Optional[int] = None,
        expires_at: str = "",
        note: str = "",
        is_active: bool = True,
    ) -> Dict[str, Any]:
        norm_code = self.normalize_coupon_code(code)
        if len(norm_code) < 3:
            raise ValueError("Coupon code must be at least 3 alphanumeric characters.")
        d_type = (discount_type or "percent").strip().lower()
        if d_type not in ("percent", "flat_inr"):
            raise ValueError("discount_type must be 'percent' or 'flat_inr'.")
        d_val = float(discount_value)
        if d_type == "percent" and (d_val <= 0 or d_val > 100):
            raise ValueError("Percentage discount must be between 1 and 100.")
        if d_type == "flat_inr" and d_val <= 0:
            raise ValueError("Flat INR discount must be greater than 0.")

        app_plans_clean = (applicable_plans or "all").strip()
        if app_plans_clean.lower() != "all":
            valid_picks = [p.strip() for p in app_plans_clean.split(",") if p.strip() in PUBLIC_PLAN_CODES]
            if not valid_picks:
                raise ValueError("Select 'all' or at least one valid public plan.")
            app_plans_clean = ",".join(valid_picks)
        else:
            app_plans_clean = "all"

        exp_iso = (expires_at or "").strip()
        if not exp_iso and valid_days is not None and int(valid_days) > 0:
            exp_iso = (datetime.now(timezone.utc) + timedelta(days=int(valid_days))).isoformat()

        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO coupons (
                        code, discount_type, discount_value, applicable_plans, max_uses, used_count,
                        per_user_limit, expires_at, is_active, note, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        norm_code, d_type, d_val, app_plans_clean,
                        max(0, int(max_uses or 0)), max(0, int(per_user_limit if per_user_limit is not None else 1)),
                        exp_iso, 1 if is_active else 0, str(note or "")[:200], now, now,
                    ),
                )
            except sqlite3.IntegrityError:
                raise ValueError(f"Coupon code '{norm_code}' already exists.")
            row = conn.execute("SELECT * FROM coupons WHERE id = ?", (cur.lastrowid,)).fetchone()
            return self._hydrate_coupon(dict(row))

    @staticmethod
    def _hydrate_coupon(row: Dict[str, Any]) -> Dict[str, Any]:
        exp_iso = (row.get("expires_at") or "").strip()
        exp_dt = _parse_iso(exp_iso) if exp_iso else None
        is_expired = bool(exp_dt and exp_dt <= datetime.now(timezone.utc))
        max_u = int(row.get("max_uses") or 0)
        used_c = int(row.get("used_count") or 0)
        is_exhausted = bool(max_u > 0 and used_c >= max_u)
        return {
            **row,
            "is_active": bool(row.get("is_active")),
            "is_expired": is_expired,
            "is_exhausted": is_exhausted,
        }

    def list_coupons(self, include_inactive: bool = True) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            q = "SELECT * FROM coupons" + ("" if include_inactive else " WHERE is_active = 1") + " ORDER BY id DESC"
            rows = conn.execute(q).fetchall()
            return [self._hydrate_coupon(dict(r)) for r in rows]

    def toggle_coupon(self, coupon_id: int, is_active: bool) -> Optional[Dict[str, Any]]:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE coupons SET is_active = ?, updated_at = ? WHERE id = ?",
                (1 if is_active else 0, now, int(coupon_id)),
            )
            if cur.rowcount <= 0:
                return None
            row = conn.execute("SELECT * FROM coupons WHERE id = ?", (int(coupon_id),)).fetchone()
            return self._hydrate_coupon(dict(row)) if row else None

    def update_coupon(
        self,
        coupon_id: int,
        *,
        max_uses: Optional[int] = None,
        used_count: Optional[int] = None,
        per_user_limit: Optional[int] = None,
        is_active: Optional[bool] = None,
        note: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Update coupon limits, usage counter, status, or note cleanly."""
        sets = []
        vals: List[Any] = []
        if max_uses is not None:
            sets.append("max_uses = ?")
            vals.append(max(0, int(max_uses)))
        if used_count is not None:
            sets.append("used_count = ?")
            vals.append(max(0, int(used_count)))
        if per_user_limit is not None:
            sets.append("per_user_limit = ?")
            vals.append(max(0, int(per_user_limit)))
        if is_active is not None:
            sets.append("is_active = ?")
            vals.append(1 if is_active else 0)
        if note is not None:
            sets.append("note = ?")
            vals.append(str(note)[:200])
        if not sets:
            with self._lock, self._connect() as conn:
                row = conn.execute("SELECT * FROM coupons WHERE id = ?", (int(coupon_id),)).fetchone()
                return self._hydrate_coupon(dict(row)) if row else None
        sets.append("updated_at = ?")
        vals.append(_utc_now_iso())
        vals.append(int(coupon_id))
        with self._lock, self._connect() as conn:
            cur = conn.execute(f"UPDATE coupons SET {', '.join(sets)} WHERE id = ?", tuple(vals))
            if cur.rowcount <= 0:
                return None
            row = conn.execute("SELECT * FROM coupons WHERE id = ?", (int(coupon_id),)).fetchone()
            return self._hydrate_coupon(dict(row)) if row else None

    def delete_coupon(self, coupon_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM coupons WHERE id = ?", (int(coupon_id),))
            return cur.rowcount > 0

    def validate_coupon_for_user(self, code: str, user_id: int, plan_code: str) -> Dict[str, Any]:
        norm_code = self.normalize_coupon_code(code)
        if not norm_code:
            return {"valid": False, "error": "Enter a valid coupon code."}
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM coupons WHERE code = ?", (norm_code,)).fetchone()
            if not row:
                return {"valid": False, "error": f"Coupon code '{norm_code}' does not exist."}
            user_cnt = conn.execute(
                "SELECT COUNT(*) FROM coupon_redemptions WHERE coupon_id = ? AND user_id = ?",
                (int(row["id"]), int(user_id)),
            ).fetchone()[0]
            return self._evaluate_coupon_row(dict(row), plan_code, int(user_cnt))

    def claim_coupon_redemption(
        self,
        code: str,
        user_id: int,
        plan_code: str,
        reference_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Atomically validates and increments coupon usage once per reference_id."""
        norm_code = self.normalize_coupon_code(code)
        ref_clean = str(reference_id or "").strip()
        if not norm_code:
            return None
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            if ref_clean:
                dup = conn.execute(
                    "SELECT * FROM coupon_redemptions WHERE reference_id = ?",
                    (ref_clean,),
                ).fetchone()
                if dup:
                    return dict(dup)
            row = conn.execute("SELECT * FROM coupons WHERE code = ?", (norm_code,)).fetchone()
            if not row:
                return None
            user_cnt = conn.execute(
                "SELECT COUNT(*) FROM coupon_redemptions WHERE coupon_id = ? AND user_id = ?",
                (int(row["id"]), int(user_id)),
            ).fetchone()[0]
            ev = self._evaluate_coupon_row(dict(row), plan_code, int(user_cnt))
            if not ev.get("valid"):
                return None

            cur = conn.execute(
                """
                UPDATE coupons
                SET used_count = used_count + 1, updated_at = ?
                WHERE id = ? AND is_active = 1 AND (max_uses = 0 OR used_count < max_uses)
                """,
                (now, int(row["id"])),
            )
            if cur.rowcount <= 0:
                return None
            conn.execute(
                """
                INSERT INTO coupon_redemptions (
                    coupon_id, coupon_code, user_id, plan_code, discount_inr, final_amount_inr, reference_id, redeemed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(row["id"]), norm_code, int(user_id), plan_code,
                    int(ev["discount_inr"]), int(ev["final_inr"]), ref_clean, now,
                ),
            )
            return ev

    def get_checkout_session(self, reference_id: str) -> Optional[Dict[str, Any]]:
        if not reference_id:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM checkout_sessions WHERE reference_id = ?", (str(reference_id).strip(),)).fetchone()
            return dict(row) if row else None

    def get_latest_user_checkout(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM checkout_sessions WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                (int(user_id),),
            ).fetchone()
            return dict(row) if row else None

    def get_pending_checkout_sessions(self, user_id: Optional[int] = None, max_age_hours: int = 24) -> List[Dict[str, Any]]:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max(1, int(max_age_hours)))).isoformat()
        with self._lock, self._connect() as conn:
            if user_id is not None:
                rows = conn.execute(
                    "SELECT * FROM checkout_sessions WHERE status = 'pending' AND user_id = ? AND created_at >= ? ORDER BY id DESC LIMIT 20",
                    (int(user_id), cutoff),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM checkout_sessions WHERE status = 'pending' AND created_at >= ? ORDER BY id ASC LIMIT 50",
                    (cutoff,),
                ).fetchall()
            return [dict(r) for r in rows]

    def claim_pending_checkout_activation(self, reference_id: str) -> Optional[Dict[str, Any]]:
        """Atomically marks a pending checkout session as 'paid' once; returns row only on first claim."""
        if not reference_id:
            return None
        now = _utc_now_iso()
        ref = str(reference_id).strip()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE checkout_sessions SET status = 'paid', updated_at = ? WHERE reference_id = ? AND status = 'pending'",
                (now, ref),
            )
            if cur.rowcount <= 0:
                return None
            row = conn.execute("SELECT * FROM checkout_sessions WHERE reference_id = ?", (ref,)).fetchone()
            return dict(row) if row else None

    def mark_checkout_session_status(self, reference_id: str, status: str) -> None:
        if not reference_id:
            return
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE checkout_sessions SET status = ?, updated_at = ? WHERE reference_id = ?",
                (str(status).strip().lower(), now, str(reference_id).strip()),
            )

    @staticmethod
    def _format_ist_dt_str(iso_str: str) -> str:
        dt = _parse_iso(iso_str)
        if not dt:
            return str(iso_str or "")
        ist_dt = dt.astimezone(timezone(timedelta(hours=5, minutes=30)))
        return ist_dt.strftime("%d %b %Y, %I:%M %p IST")

    @staticmethod
    def _build_receipt_no(reference_id: str, paid_iso: str) -> str:
        dt = _parse_iso(paid_iso) or datetime.now(timezone.utc)
        ymd = dt.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime("%Y%m%d")
        clean_tail = re.sub(r"[^A-Z0-9]", "", str(reference_id or "").upper())
        suffix = (clean_tail[-6:] if len(clean_tail) >= 6 else clean_tail) or "000000"
        return f"AS-{ymd}-{suffix}"

    @staticmethod
    def _extract_payment_meta_from_raw(raw_payload: str) -> Tuple[str, str, str]:
        """Returns (order_or_ref_id, payment_id, coupon_code) from stored payment_events JSON."""
        if not raw_payload:
            return "", "", ""
        try:
            obj = json.loads(raw_payload)
        except Exception:
            return "", "", ""
        if not isinstance(obj, dict):
            return "", "", ""
        oid = str(obj.get("razorpay_order_id") or obj.get("reference_id") or "").strip()
        pid = str(obj.get("razorpay_payment_id") or obj.get("payment_id") or "").strip()
        cpn = str(obj.get("coupon_code") or "").strip()
        payload_node = obj.get("payload")
        if isinstance(payload_node, dict):
            pay_ent = (payload_node.get("payment") or {}).get("entity") or {}
            ord_ent = (payload_node.get("order") or {}).get("entity") or {}
            pl_ent = (payload_node.get("payment_link") or {}).get("entity") or {}
            sub_ent = (payload_node.get("subscription") or {}).get("entity") or {}
            if not pid:
                pid = str(pay_ent.get("id") or "").strip()
            if not oid:
                oid = str(sub_ent.get("id") or ord_ent.get("id") or pl_ent.get("id") or pay_ent.get("order_id") or "").strip()
            notes = pl_ent.get("notes") or ord_ent.get("notes") or pay_ent.get("notes") or sub_ent.get("notes") or {}
            if not cpn and isinstance(notes, dict):
                cpn = str(notes.get("coupon_code") or "").strip()
        return oid, pid, cpn

    def get_user_payment_receipts(self, user_id: int, limit: int = 50) -> List[Dict[str, Any]]:
        uid = int(user_id)
        with self._lock, self._connect() as conn:
            user_row = conn.execute(
                "SELECT id, full_name, email, telegram_chat_id FROM users WHERE id = ?",
                (uid,),
            ).fetchone()
            if not user_row:
                return []
            sub_row = conn.execute(
                "SELECT plan_code, status, provider_sub_id, starts_at, valid_until FROM subscriptions WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                (uid,),
            ).fetchone()
            cs_rows = conn.execute(
                "SELECT * FROM checkout_sessions WHERE user_id = ? AND status = 'paid' ORDER BY id DESC LIMIT ?",
                (uid, int(limit)),
            ).fetchall()
            ev_rows = conn.execute(
                """
                SELECT * FROM payment_events
                WHERE user_id = ? AND status IN (
                    'verified', 'payment_link.paid', 'payment.captured', 'order.paid',
                    'subscription.activated', 'subscription.charged', 'coupon.redeemed_100pct', 'manual.approved'
                )
                ORDER BY id DESC LIMIT ?
                """,
                (uid, int(limit) * 2),
            ).fetchall()

        cust_name = str(user_row["full_name"] or user_row["email"] or f"Customer #{uid}")
        cust_email = str(user_row["email"] or "")
        cust_tg = str(user_row["telegram_chat_id"] or "")
        sub_dict = dict(sub_row) if sub_row else {}

        pay_by_ref: Dict[str, Tuple[str, str]] = {}
        for ev in ev_rows:
            oid, pid, cpn = self._extract_payment_meta_from_raw(ev["raw_payload"] or "")
            for key_cand in (oid, str(ev["event_id"] or "")):
                if key_cand and (pid or cpn):
                    prev_pid, prev_cpn = pay_by_ref.get(key_cand, ("", ""))
                    pay_by_ref[key_cand] = (pid or prev_pid, cpn or prev_cpn)

        receipts: List[Dict[str, Any]] = []
        seen_refs: set[str] = set()

        def _append_receipt(
            *,
            ref_id: str,
            pay_id: str,
            plan_code: str,
            provider: str,
            amount_minor: int,
            discount_inr: int,
            coupon_code: str,
            currency: str,
            paid_at: str,
        ) -> None:
            if not ref_id or ref_id in seen_refs:
                return
            seen_refs.add(ref_id)
            meta = PLAN_ENTITLEMENTS.get(plan_code, {})
            plan_name = str(meta.get("name") or plan_code)
            dur_days = int(meta.get("duration_days") or 30)
            base_inr = int(meta.get("price_inr") or 0)
            final_inr = round(float(amount_minor or 0) / 100.0, 2)
            disc_val = int(discount_inr or 0)
            if disc_val <= 0 and base_inr > 0 and final_inr < base_inr:
                disc_val = max(0, int(round(base_inr - final_inr)))
            if base_inr <= 0:
                base_inr = int(round(final_inr + disc_val))

            valid_until = ""
            if sub_dict and str(sub_dict.get("provider_sub_id") or "").strip() in (ref_id, pay_id):
                valid_until = str(sub_dict.get("valid_until") or "")
            if not valid_until:
                dt_paid = _parse_iso(paid_at)
                if dt_paid:
                    valid_until = (dt_paid + timedelta(days=dur_days)).isoformat()

            receipts.append({
                "receipt_no": self._build_receipt_no(ref_id, paid_at),
                "reference_id": ref_id,
                "payment_id": pay_id or ref_id,
                "user_id": uid,
                "customer_name": cust_name,
                "customer_email": cust_email,
                "customer_telegram": cust_tg,
                "plan_code": plan_code,
                "plan_name": plan_name,
                "duration_days": dur_days,
                "provider": provider,
                "base_inr": base_inr,
                "discount_inr": disc_val,
                "final_inr": final_inr,
                "currency": str(currency or "INR").upper(),
                "coupon_code": coupon_code,
                "status": "paid",
                "paid_at": paid_at,
                "paid_at_ist": self._format_ist_dt_str(paid_at),
                "valid_until": valid_until,
                "valid_until_ist": self._format_ist_dt_str(valid_until) if valid_until else "",
            })

        for cs in cs_rows:
            ref = str(cs["reference_id"] or "").strip()
            pid, raw_cpn = pay_by_ref.get(ref, ("", ""))
            _append_receipt(
                ref_id=ref,
                pay_id=pid,
                plan_code=str(cs["plan_code"] or ""),
                provider=str(cs["provider"] or "razorpay"),
                amount_minor=int(cs["amount_minor"] or 0),
                discount_inr=int(cs["discount_inr"] or 0),
                coupon_code=str(cs["coupon_code"] or raw_cpn or ""),
                currency=str(cs["currency"] or "INR"),
                paid_at=str(cs["updated_at"] or cs["created_at"] or ""),
            )

        for ev in ev_rows:
            oid, pid, raw_cpn = self._extract_payment_meta_from_raw(ev["raw_payload"] or "")
            ev_id = str(ev["event_id"] or "").strip()
            ref = oid or ev_id
            if not ref or ref in seen_refs or (pid and any(r["payment_id"] == pid for r in receipts)):
                continue
            _append_receipt(
                ref_id=ref,
                pay_id=pid or ev_id,
                plan_code=str(ev["plan_code"] or ""),
                provider=str(ev["provider"] or "razorpay"),
                amount_minor=int(ev["amount_minor"] or 0),
                discount_inr=0,
                coupon_code=raw_cpn,
                currency=str(ev["currency"] or "INR"),
                paid_at=str(ev["created_at"] or ""),
            )

        receipts.sort(key=lambda r: r.get("paid_at") or "", reverse=True)
        return receipts[: int(limit)]

    def get_payment_receipt_by_ref(self, ref: str, user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        target = str(ref or "").strip()
        if not target:
            return None
        if user_id is not None:
            for item in self.get_user_payment_receipts(int(user_id), limit=100):
                if target in (item["reference_id"], item["payment_id"], item["receipt_no"]):
                    return item
            return None

        with self._lock, self._connect() as conn:
            cs_row = conn.execute(
                "SELECT user_id FROM checkout_sessions WHERE reference_id = ? LIMIT 1",
                (target,),
            ).fetchone()
            cand_uids: List[int] = [int(cs_row["user_id"])] if cs_row else []
            if not cand_uids:
                rows = conn.execute(
                    "SELECT DISTINCT user_id FROM payment_events WHERE user_id IS NOT NULL ORDER BY id DESC LIMIT 100"
                ).fetchall()
                cand_uids = [int(r["user_id"]) for r in rows if r["user_id"] is not None]
        for uid_cand in cand_uids:
            found = self.get_user_payment_receipts(uid_cand, limit=100)
            for item in found:
                if target in (item["reference_id"], item["payment_id"], item["receipt_no"]):
                    return item
        return None

    # ── Portal Presence & Onboarding Reminder Persistence ─────────────────────
    def touch_portal_activity(self, user_id: int) -> None:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE users SET last_portal_seen_at = ? WHERE id = ?",
                (now, int(user_id)),
            )

    def mark_portal_left(self, user_id: int) -> None:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE users SET last_portal_left_at = ? WHERE id = ?",
                (now, int(user_id)),
            )

    def get_user_onboarding_reminders(self, user_id: int) -> Dict[str, Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM onboarding_reminders WHERE user_id = ?",
                (int(user_id),),
            ).fetchall()
        return {str(r["stage"]): dict(r) for r in rows}

    def record_onboarding_reminder_sent(self, user_id: int, stage: str) -> None:
        now = _utc_now_iso()
        stg = str(stage or "").strip()
        if not stg:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO onboarding_reminders (user_id, stage, reminder_count, last_sent_at, completed_at, created_at, updated_at)
                VALUES (?, ?, 1, ?, '', ?, ?)
                ON CONFLICT(user_id, stage) DO UPDATE SET
                    reminder_count = onboarding_reminders.reminder_count + 1,
                    last_sent_at = excluded.last_sent_at,
                    completed_at = '',
                    updated_at = excluded.updated_at
                """,
                (int(user_id), stg, now, now, now),
            )

    def mark_onboarding_completed(self, user_id: int) -> None:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE onboarding_reminders SET completed_at = ?, updated_at = ? WHERE user_id = ? AND completed_at = ''",
                (now, now, int(user_id)),
            )

    def list_onboarding_candidates(self) -> List[Dict[str, Any]]:
        """Lists active customer accounts with a linked Telegram Chat ID for setup-completion checks."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM users
                WHERE role = 'customer'
                  AND is_active = 1
                  AND telegram_chat_id IS NOT NULL
                  AND TRIM(telegram_chat_id) != ''
                  AND LOWER(COALESCE(email, '')) NOT LIKE 'legacy\\_%@alphasniper.local' ESCAPE '\\'
                ORDER BY id ASC
                """
            ).fetchall()
        out = []
        for r in rows:
            u = dict(r)
            u.pop("password_hash", None)
            u["subscription"] = self.get_subscription(u["id"])
            u["entitlements"] = self.get_entitlements(u["id"])
            u["accounts"] = self.get_user_exchange_accounts(u["id"], include_secrets=False)
            u["latest_checkout"] = self.get_latest_user_checkout(u["id"])
            u["onboarding_reminders"] = self.get_user_onboarding_reminders(u["id"])
            out.append(u)
        return out

    # ── Admin Aggregations ─────────────────────────────────────────────────────
    def list_all_users_admin(self) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
        out = []
        for r in rows:
            u = dict(r)
            u.pop("password_hash", None)
            u["entitlements"] = self.get_entitlements(u["id"])
            u["accounts"] = self.get_user_exchange_accounts(u["id"], include_secrets=False)
            out.append(u)
        return out

    def get_admin_overview_stats(self) -> Dict[str, Any]:
        users = self.list_all_users_admin()
        total_users = len(users)
        active_signals = sum(1 for u in users if u["entitlements"].get("has_signals"))
        active_autotrade = sum(1 for u in users if u["entitlements"].get("has_autotrade"))
        paid_customers = sum(
            1
            for u in users
            if u.get("role") != "admin"
            and (u["entitlements"].get("has_signals") or u["entitlements"].get("has_autotrade"))
        )
        connected_bots = sum(1 for u in users for a in u["accounts"] if a.get("bot_enabled"))
        with self._lock, self._connect() as conn:
            recent_logs = conn.execute(
                """
                SELECT l.*, u.full_name, u.email
                FROM execution_audit_logs l
                JOIN users u ON u.id = l.user_id
                ORDER BY l.id DESC LIMIT 30
                """
            ).fetchall()
            recent_payments = conn.execute(
                "SELECT id, provider, event_id, user_id, plan_code, amount_minor, currency, status, created_at FROM payment_events ORDER BY id DESC LIMIT 25"
            ).fetchall()
            recent_checkouts = conn.execute(
                """
                SELECT cs.*, u.full_name, u.email, u.telegram_chat_id
                FROM checkout_sessions cs
                JOIN users u ON u.id = cs.user_id
                ORDER BY cs.id DESC LIMIT 30
                """
            ).fetchall()
            rev_row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN status = 'paid' THEN amount_minor ELSE 0 END), 0) AS paid_minor,
                    COALESCE(SUM(CASE WHEN status = 'paid' THEN 1 ELSE 0 END), 0) AS paid_count,
                    COALESCE(SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END), 0) AS pending_count,
                    COALESCE(SUM(discount_inr), 0) AS total_discount_inr
                FROM checkout_sessions
                """
            ).fetchone()
        return {
            "total_users": total_users,
            "paid_customers": paid_customers,
            "active_signals_subscribers": active_signals,
            "active_autotrade_subscribers": active_autotrade,
            "connected_bots": connected_bots,
            "global_trading_paused": self.is_global_trading_paused(),
            "affiliate": self.get_affiliate_config(),
            "users": users,
            "coupons": self.list_coupons(include_inactive=True),
            "recent_logs": [dict(r) for r in recent_logs],
            "recent_payments": [dict(r) for r in recent_payments],
            "recent_checkouts": [dict(r) for r in recent_checkouts],
            "revenue_summary": {
                "total_collected_inr": round(float((rev_row["paid_minor"] if rev_row else 0) or 0) / 100.0, 2),
                "paid_checkouts": int((rev_row["paid_count"] if rev_row else 0) or 0),
                "pending_checkouts": int((rev_row["pending_count"] if rev_row else 0) or 0),
                "total_discount_inr": int((rev_row["total_discount_inr"] if rev_row else 0) or 0),
            },
        }

    # ── One-time Legacy Seeding (Non-Destructive) ──────────────────────────────
    def seed_legacy_state(
        self,
        admin_email: str,
        admin_password: str,
        admin_tg_id: Optional[str],
        legacy_accounts: List[Dict[str, Any]],
        legacy_subscribers_file: Optional[str] = None,
    ) -> None:
        """
        Safely migrates legacy env-configured accounts and JSON subscribers into SQLite
        on initial startup without duplicating existing users or accounts.
        """
        admin = self.ensure_admin_user(admin_email, admin_password, telegram_chat_id=admin_tg_id)
        for idx, cfg in enumerate(legacy_accounts):
            k = (cfg.get("api_key") or "").strip()
            s = (cfg.get("api_secret") or "").strip()
            if not k or not s or len(k) < 10:
                continue
            tg_cid = str(cfg.get("telegram_chat_id") or "").strip() or None
            name = cfg.get("name") or f"Account_{idx+1}"
            is_primary = idx == 0 or (admin_tg_id and tg_cid == str(admin_tg_id))
            if is_primary:
                owner = admin
            else:
                owner = self.get_user_by_telegram(tg_cid) if tg_cid else None
                if not owner:
                    synthetic_email = f"legacy_{tg_cid or idx+1}@alphasniper.local"
                    owner = self.get_user_by_email(synthetic_email) or self.create_user(
                        email=synthetic_email,
                        password=None,
                        full_name=name,
                        role="customer",
                        telegram_chat_id=tg_cid,
                        default_plan="autotrade_monthly",
                        trial_days=365,
                    )
            existing_accs = self.get_user_exchange_accounts(owner["id"], include_secrets=False)
            masked = mask_secret(k)
            if not any(a.get("api_key_masked") == masked for a in existing_accs):
                self.upsert_exchange_account(
                    user_id=owner["id"],
                    api_key=k,
                    api_secret=s,
                    exchange="shark",
                    label=name,
                    bot_enabled=True,
                    margin_mode="pct",
                    risk_pct=float(cfg.get("risk_pct") or 0.04),
                    leverage=int(cfg.get("leverage") or 10),
                )

        if legacy_subscribers_file and os.path.exists(legacy_subscribers_file):
            try:
                with open(legacy_subscribers_file, "r", encoding="utf-8") as f:
                    subs = json.load(f)
                if isinstance(subs, dict):
                    grant_days = int(os.getenv("SAAS_LEGACY_SUB_TRIAL_DAYS", "30"))
                    for cid, info in subs.items():
                        cid_str = str(cid).strip()
                        if not cid_str or self.get_user_by_telegram(cid_str):
                            continue
                        fname = (info.get("first_name") or info.get("username") or f"User {cid_str[-4:]}") if isinstance(info, dict) else f"User {cid_str[-4:]}"
                        uname = (info.get("username") or "") if isinstance(info, dict) else ""
                        self.create_user(
                            email=None,
                            password=None,
                            full_name=fname,
                            role="customer",
                            telegram_chat_id=cid_str,
                            telegram_username=uname,
                            default_plan="signals_monthly",
                            trial_days=grant_days,
                        )
            except Exception as e:
                logger.warning(f"Legacy subscriber migration skipped: {e}")


_saas_db_singleton: Optional[SaaSStore] = None


def get_saas_db() -> SaaSStore:
    global _saas_db_singleton
    if _saas_db_singleton is None:
        _saas_db_singleton = SaaSStore()
    return _saas_db_singleton
