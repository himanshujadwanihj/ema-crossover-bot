"""
exchange_adapter.py — Multi-Exchange Adapter Abstraction for AlphaSniper SaaS.

Decouples trading strategy, sizing, and SaaS orchestration from exchange-specific REST/HMAC details.
Currently implements SharkExchangeAdapter (production), with clean registry slots for future
exchanges (Delta Exchange, CoinDCX Futures, Binance Futures).
"""

import os
import re
import time
import hmac
import hashlib
import json
import random
import asyncio
import logging
from urllib.parse import urlparse
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from config import SHARK_BASE_URL, clean_contract_symbol, to_shark_symbol

logger = logging.getLogger("exchange_adapter")


def extract_proxy_ip(proxy_url: Optional[str]) -> str:
    """Extracts the proxy host/IP without exposing credentials."""
    raw = (proxy_url or "").strip()
    if not raw:
        return ""
    try:
        return (urlparse(raw).hostname or "").strip()
    except Exception:
        return ""


class _GlobalSharkRateLimiter:
    """
    Sharded async rate pacer + 429 cooldown barrier for Shark Exchange outbound calls.
    Isolates pacing and 429 backoff per (api_key, proxy_host) cohort so one account's
    rate limit never freezes 100+ customers across other API keys or proxy IPs.
    """

    def __init__(self):
        self._loop_id: Optional[int] = None
        self._locks: Dict[str, asyncio.Lock] = {}
        self._key_next_at: Dict[str, float] = {}
        self._proxy_next_at: Dict[str, float] = {}
        self._cooldowns: Dict[str, float] = {}

    def _get_lock(self, bucket: str) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        if self._loop_id != loop_id:
            self._loop_id = loop_id
            self._locks = {}
        lock = self._locks.get(bucket)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[bucket] = lock
        return lock

    def trigger_cooldown(self, seconds: float, api_key: str = "", proxy_url: Optional[str] = None) -> None:
        now = time.monotonic()
        dur = max(0.2, min(float(seconds), 15.0))
        k_tok = (api_key or "").strip()
        p_host = extract_proxy_ip(proxy_url)
        if k_tok:
            key_bucket = f"k:{k_tok}"
            self._cooldowns[key_bucket] = max(self._cooldowns.get(key_bucket, 0.0), now + dur)
        elif p_host:
            prx_bucket = f"p:{p_host}"
            self._cooldowns[prx_bucket] = max(self._cooldowns.get(prx_bucket, 0.0), now + min(dur, 3.0))
        else:
            self._cooldowns["global"] = max(self._cooldowns.get("global", 0.0), now + dur)

    async def acquire(self, api_key: str = "", proxy_url: Optional[str] = None) -> None:
        per_key_rps = max(1.0, float(os.getenv("SHARK_PER_KEY_RPS", os.getenv("SHARK_MAX_RPS", "12.0"))))
        per_proxy_rps = max(per_key_rps, float(os.getenv("SHARK_PER_PROXY_RPS", "60.0")))
        key_gap = 1.0 / per_key_rps
        proxy_gap = 1.0 / per_proxy_rps

        k_tok = (api_key or "").strip()
        p_host = extract_proxy_ip(proxy_url) or "direct"
        key_bucket = f"k:{k_tok or 'anon'}"
        proxy_bucket = f"p:{p_host}"

        key_lock = self._get_lock(key_bucket)
        async with key_lock:
            now = time.monotonic()
            k_wait = max(
                now,
                self._key_next_at.get(key_bucket, 0.0),
                self._cooldowns.get(key_bucket, 0.0),
                self._cooldowns.get("global", 0.0),
            )
            self._key_next_at[key_bucket] = k_wait + key_gap

        proxy_lock = self._get_lock(proxy_bucket)
        async with proxy_lock:
            now2 = time.monotonic()
            p_wait = max(
                now2,
                k_wait,
                self._proxy_next_at.get(proxy_bucket, 0.0),
                self._cooldowns.get(proxy_bucket, 0.0),
            )
            self._proxy_next_at[proxy_bucket] = p_wait + proxy_gap

        sleep_s = p_wait - time.monotonic()
        if sleep_s > 0:
            await asyncio.sleep(sleep_s)


_RATE_LIMITER = _GlobalSharkRateLimiter()
# Short-TTL per-(api_key, endpoint, params) response cache: {(key, endpoint, q): (expires_monotonic, status, data)}
_SHARK_GET_CACHE: Dict[Tuple[str, str, str], Tuple[float, int, Any]] = {}


def invalidate_shark_cache(api_key: str = "") -> None:
    if not api_key:
        _SHARK_GET_CACHE.clear()
        return
    prefix = str(api_key).strip()
    for k in [ck for ck in _SHARK_GET_CACHE if ck[0] == prefix]:
        _SHARK_GET_CACHE.pop(k, None)


def reset_shark_rate_limiter_for_tests() -> None:
    global _RATE_LIMITER
    _RATE_LIMITER = _GlobalSharkRateLimiter()
    _SHARK_GET_CACHE.clear()


def sanitize_payload(obj: Any) -> Any:
    """
    Normalizes floats for Node.js HMAC parity:
    Node.js JSON.stringify(10.0) outputs '10' instead of '10.0'.
    Converting whole-number floats to int ensures exact signature parity.
    """
    if isinstance(obj, dict):
        return {k: sanitize_payload(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_payload(v) for v in obj]
    if isinstance(obj, float):
        if obj.is_integer():
            return int(obj)
        return round(obj, 6)
    return obj


SUPPORTED_EXCHANGES: Dict[str, Dict[str, Any]] = {
    "shark": {
        "id": "shark",
        "name": "Shark Exchange (India Futures)",
        "status": "active",
        "requires_ip_whitelist": True,
        "instructions": "Create API Key with Read + Trade enabled and Withdrawals OFF. Whitelist our Static Server IP.",
    },
    "delta": {
        "id": "delta",
        "name": "Delta Exchange India",
        "status": "coming_soon",
        "requires_ip_whitelist": True,
        "instructions": "Delta Exchange adapter slot ready — coming soon.",
    },
    "coindcx": {
        "id": "coindcx",
        "name": "CoinDCX Futures",
        "status": "coming_soon",
        "requires_ip_whitelist": True,
        "instructions": "CoinDCX adapter slot ready — coming soon.",
    },
    "binance": {
        "id": "binance",
        "name": "Binance Futures",
        "status": "coming_soon",
        "requires_ip_whitelist": True,
        "instructions": "Binance Futures adapter slot ready — coming soon.",
    },
}


def get_configured_proxy_url(proxy_url: Optional[str] = None) -> Optional[str]:
    """Resolves the primary static-IP outbound proxy URL from explicit arg or standard env vars."""
    for candidate in (
        proxy_url,
        os.getenv("SHARK_PROXY_URL"),
        os.getenv("OUTBOUND_PROXY_URL"),
        os.getenv("FIXIE_URL"),
        os.getenv("QUOTAGUARDSTATIC_URL"),
    ):
        val = (candidate or "").strip()
        if val:
            return val
    return None


def get_proxy_pool_max_per_ip() -> int:
    """Maximum customer accounts assigned per static proxy IP cohort (default 25)."""
    try:
        return max(1, int(os.getenv("SHARK_PROXY_MAX_USERS_PER_IP", "25") or "25"))
    except Exception:
        return 25


def get_configured_proxy_pool() -> List[Dict[str, str]]:
    """
    Parses ordered static proxy pool from SHARK_PROXY_POOL (plus primary SHARK_PROXY_URL).
    Returns [{"ip": "198.23.243.226", "url": "http://user:pass@198.23.243.226:6361"}, ...]
    deduplicated by IP in deterministic cohort order.
    """
    raw_pool = (os.getenv("SHARK_PROXY_POOL") or "").strip()
    candidates: List[str] = []
    primary = get_configured_proxy_url()
    if raw_pool:
        for part in re.split(r"[\s,;]+", raw_pool):
            val = part.strip()
            if val:
                candidates.append(val)
    if primary:
        p_ip = extract_proxy_ip(primary)
        if not candidates or (p_ip and all(extract_proxy_ip(c) != p_ip for c in candidates)):
            candidates.insert(0, primary)

    out: List[Dict[str, str]] = []
    seen_ips = set()
    for url_str in candidates:
        ip = extract_proxy_ip(url_str)
        if not ip or ip in seen_ips:
            continue
        seen_ips.add(ip)
        out.append({"ip": ip, "url": url_str})
    return out


def resolve_proxy_url_for_ip(assigned_ip: Optional[str] = None) -> Optional[str]:
    """Resolves full authenticated proxy URL for a user's sticky assigned_proxy_ip."""
    target_ip = (assigned_ip or "").strip()
    pool = get_configured_proxy_pool()
    if target_ip:
        for entry in pool:
            if entry["ip"] == target_ip:
                return entry["url"]
    if pool:
        return pool[0]["url"]
    return get_configured_proxy_url()


class ExchangeAdapter(ABC):
    """Normalized async contract implemented by all supported derivatives exchanges."""

    exchange_name: str = "base"

    def __init__(
        self,
        api_key: str = "",
        api_secret: str = "",
        base_url: str = "",
        proxy_url: Optional[str] = None,
    ):
        self.api_key = (api_key or "").strip()
        self.api_secret = (api_secret or "").strip()
        self.base_url = (base_url or "").strip().rstrip("/")
        self.proxy_url = get_configured_proxy_url(proxy_url)

    def is_configured(self) -> bool:
        return len(self.api_key) > 10 and len(self.api_secret) > 10

    @abstractmethod
    async def test_connection(self, session: aiohttp.ClientSession) -> Dict[str, Any]:
        """Verifies API credentials, permissions, and fetches futures balance."""

    @abstractmethod
    async def get_wallet_details(self, session: aiohttp.ClientSession) -> Tuple[int, Any]:
        """Returns (http_status, futures wallet details)."""

    @abstractmethod
    async def get_funding_wallet_details(self, session: aiohttp.ClientSession) -> Tuple[int, Any]:
        """Returns (http_status, funding/spot wallet details)."""

    @abstractmethod
    async def get_open_positions(self, session: aiohttp.ClientSession) -> Tuple[bool, List[Dict[str, Any]]]:
        """Returns (fetch_ok, list_of_active_positions)."""

    @abstractmethod
    async def get_open_orders(
        self, session: aiohttp.ClientSession, symbol: Optional[str] = None
    ) -> Tuple[bool, List[Dict[str, Any]]]:
        """Returns (fetch_ok, list_of_open_orders)."""

    @abstractmethod
    async def get_closed_positions(self, session: aiohttp.ClientSession) -> Tuple[int, Any]:
        """Returns (http_status, closed_positions)."""

    @abstractmethod
    async def get_trade_history(self, session: aiohttp.ClientSession) -> Tuple[int, Any]:
        """Returns (http_status, trade_history)."""

    @abstractmethod
    async def update_leverage(self, session: aiohttp.ClientSession, symbol: str, leverage: int) -> bool:
        """Sets symbol leverage."""

    @abstractmethod
    async def place_order(self, session: aiohttp.ClientSession, payload: Dict[str, Any]) -> Tuple[int, Any]:
        """Submits an order to the exchange."""

    @abstractmethod
    async def cancel_order_raw(self, session: aiohttp.ClientSession, payload: Dict[str, Any]) -> Tuple[int, Any]:
        """Cancels an order on the exchange."""


class SharkExchangeAdapter(ExchangeAdapter):
    """Concrete ExchangeAdapter for Shark Exchange Native REST API (India)."""

    exchange_name = "shark"

    def __init__(
        self,
        api_key: str = "",
        api_secret: str = "",
        base_url: str = "",
        proxy_url: Optional[str] = None,
    ):
        super().__init__(
            api_key=api_key,
            api_secret=api_secret,
            base_url=base_url or os.getenv("SHARK_BASE_URL", SHARK_BASE_URL),
            proxy_url=proxy_url,
        )

    def _headers(self, sig: str) -> Dict[str, str]:
        return {
            "api-key": self.api_key,
            "signature": sig,
            "Content-Type": "application/json",
        }

    async def signed_get(
        self,
        session: aiohttp.ClientSession,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        bypass_cache: bool = False,
        _retries: int = 3,
    ) -> Tuple[int, Any]:
        clean_params = {k: v for k, v in (params or {}).items() if k != "timestamp"}
        cache_q = "&".join(f"{k}={v}" for k, v in sorted(clean_params.items()))
        cache_key = (self.api_key, endpoint, cache_q)
        ttl = max(0.0, float(os.getenv("SHARK_GET_CACHE_TTL", "3.0")))
        if not bypass_cache and ttl > 0:
            cached = _SHARK_GET_CACHE.get(cache_key)
            if cached is not None and cached[0] > time.monotonic():
                return cached[1], cached[2]

        for attempt in range(1, max(1, _retries) + 1):
            await _RATE_LIMITER.acquire(self.api_key, self.proxy_url)
            p = dict(clean_params)
            p["timestamp"] = str(int(time.time() * 1000))
            query_str = "&".join(f"{k}={v}" for k, v in sorted(p.items()))
            sig = hmac.new(self.api_secret.encode("utf-8"), query_str.encode("utf-8"), hashlib.sha256).hexdigest()
            url = f"{self.base_url}{endpoint}?{query_str}"
            try:
                async with session.get(
                    url,
                    headers=self._headers(sig),
                    proxy=self.proxy_url,
                    timeout=aiohttp.ClientTimeout(total=8),
                ) as resp:
                    try:
                        data = await resp.json()
                    except Exception:
                        data = await resp.text()
                    if resp.status == 429 and attempt < _retries:
                        retry_hdr = resp.headers.get("Retry-After") if hasattr(resp, "headers") and resp.headers else None
                        try:
                            wait_s = float(retry_hdr) if retry_hdr else (1.0 * attempt + random.uniform(0.1, 0.4))
                        except Exception:
                            wait_s = 1.0 * attempt + random.uniform(0.1, 0.4)
                        wait_s = max(0.3, min(wait_s, 10.0))
                        _RATE_LIMITER.trigger_cooldown(wait_s, self.api_key, self.proxy_url)
                        logger.warning(f"Shark GET {endpoint} -> 429 Rate Limit; backing off {wait_s:.2f}s (attempt {attempt}/{_retries})")
                        await asyncio.sleep(wait_s)
                        continue
                    if resp.status == 200 and ttl > 0:
                        if len(_SHARK_GET_CACHE) > 500:
                            now_m = time.monotonic()
                            for ck in [k for k, v in _SHARK_GET_CACHE.items() if v[0] <= now_m]:
                                _SHARK_GET_CACHE.pop(ck, None)
                        _SHARK_GET_CACHE[cache_key] = (time.monotonic() + ttl, resp.status, data)
                    return resp.status, data
            except Exception as e:
                if attempt < _retries:
                    await asyncio.sleep(0.5 * attempt)
                    continue
                logger.error(f"Shark GET {endpoint} error: {e}")
                return 500, str(e)
        return 429, {"error": "429", "message": "Rate limit exceeded"}

    async def signed_post(
        self, session: aiohttp.ClientSession, endpoint: str, payload: Dict[str, Any], _retries: int = 3, _retry_on_exc: bool = True
    ) -> Tuple[int, Any]:
        clean = sanitize_payload(payload)
        url = f"{self.base_url}{endpoint}"
        for attempt in range(1, _retries + 1):
            await _RATE_LIMITER.acquire(self.api_key, self.proxy_url)
            try:
                clean["timestamp"] = int(time.time() * 1000)
                body_str = json.dumps(clean, separators=(",", ":"))
                sig = hmac.new(self.api_secret.encode("utf-8"), body_str.encode("utf-8"), hashlib.sha256).hexdigest()
                async with session.post(
                    url,
                    headers=self._headers(sig),
                    data=body_str,
                    proxy=self.proxy_url,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    try:
                        data = await resp.json()
                    except Exception:
                        data = await resp.text()
                    if resp.status == 429 and attempt < _retries:
                        retry_hdr = resp.headers.get("Retry-After") if hasattr(resp, "headers") and resp.headers else None
                        try:
                            wait_s = float(retry_hdr) if retry_hdr else (1.5 * attempt + random.uniform(0.1, 0.5))
                        except Exception:
                            wait_s = 1.5 * attempt + random.uniform(0.1, 0.5)
                        wait_s = max(0.5, min(wait_s, 10.0))
                        _RATE_LIMITER.trigger_cooldown(wait_s, self.api_key, self.proxy_url)
                        logger.warning(f"Shark POST {endpoint} -> 429 Rate Limit; backing off {wait_s:.2f}s (attempt {attempt}/{_retries})")
                        await asyncio.sleep(wait_s)
                        continue
                    is_3029 = resp.status in (500, 503) and "3029" in str(data)
                    if is_3029 and attempt < _retries:
                        delay = (1.5 * attempt) + random.uniform(0.1, 0.4)
                        logger.warning(f"Shark POST {endpoint} -> 3029 retry {attempt}/{_retries} in {delay:.2f}s")
                        await asyncio.sleep(delay)
                        continue
                    if resp.status in (200, 201):
                        invalidate_shark_cache(self.api_key)
                    return resp.status, data
            except Exception as e:
                logger.error(f"Shark POST {endpoint} error (attempt {attempt}): {e}")
                if not _retry_on_exc:
                    invalidate_shark_cache(self.api_key)
                    return 500, {"error": "network_timeout", "message": str(e)}
                if attempt < _retries:
                    await asyncio.sleep((1.5 * attempt) + random.uniform(0.1, 0.4))
        return 500, {"error": "3029", "message": "Max retries exceeded"}

    async def signed_delete(
        self, session: aiohttp.ClientSession, endpoint: str, payload: Dict[str, Any], _retries: int = 2
    ) -> Tuple[int, Any]:
        clean = sanitize_payload(payload)
        url = f"{self.base_url}{endpoint}"
        for attempt in range(1, max(1, _retries) + 1):
            await _RATE_LIMITER.acquire(self.api_key, self.proxy_url)
            clean["timestamp"] = int(time.time() * 1000)
            body_str = json.dumps(clean, separators=(",", ":"))
            sig = hmac.new(self.api_secret.encode("utf-8"), body_str.encode("utf-8"), hashlib.sha256).hexdigest()
            try:
                async with session.request(
                    "DELETE",
                    url,
                    headers=self._headers(sig),
                    data=body_str,
                    proxy=self.proxy_url,
                    timeout=aiohttp.ClientTimeout(total=8),
                ) as resp:
                    try:
                        data = await resp.json()
                    except Exception:
                        data = await resp.text()
                    if resp.status == 429 and attempt < _retries:
                        wait_s = 1.2 * attempt + random.uniform(0.1, 0.4)
                        _RATE_LIMITER.trigger_cooldown(wait_s, self.api_key, self.proxy_url)
                        await asyncio.sleep(wait_s)
                        continue
                    if resp.status in (200, 201):
                        invalidate_shark_cache(self.api_key)
                    return resp.status, data
            except Exception as e:
                logger.error(f"Shark DELETE {endpoint} error: {e}")
                return 500, str(e)
        return 429, {"error": "429", "message": "Rate limit exceeded"}

    async def get_wallet_details(self, session: aiohttp.ClientSession, bypass_cache: bool = False) -> Tuple[int, Any]:
        return await self.signed_get(session, "/v1/wallet/futures-wallet/details", bypass_cache=bypass_cache)

    async def get_funding_wallet_details(self, session: aiohttp.ClientSession) -> Tuple[int, Any]:
        return await self.signed_get(session, "/v1/wallet/funding-wallet/details")

    async def get_closed_positions(self, session: aiohttp.ClientSession) -> Tuple[int, Any]:
        return await self.signed_get(session, "/v1/positions/CLOSED")

    async def get_trade_history(self, session: aiohttp.ClientSession) -> Tuple[int, Any]:
        return await self.signed_get(session, "/v1/user-data/trade-history")

    async def get_open_orders(
        self, session: aiohttp.ClientSession, symbol: Optional[str] = None
    ) -> Tuple[bool, List[Dict[str, Any]]]:
        status, response = await self.signed_get(session, "/v1/order/open-orders")
        if status == 200:
            if isinstance(response, list):
                data = response
            elif isinstance(response, dict):
                data = response.get("data", [])
            else:
                data = []
            if isinstance(data, list):
                if symbol:
                    clean_sym = clean_contract_symbol(symbol)
                    return True, [
                        o for o in data
                        if clean_contract_symbol(o.get("symbol") or o.get("contractPair") or o.get("contractName") or "") == clean_sym
                    ]
                return True, data
        logger.warning(f"Shark get_open_orders returned status {status}: {response}")
        return False, []

    async def get_open_positions(self, session: aiohttp.ClientSession) -> Tuple[bool, List[Dict[str, Any]]]:
        status, response = await self.signed_get(session, "/v1/positions/OPEN")
        if status == 200:
            if isinstance(response, list):
                data = response
            elif isinstance(response, dict):
                data = response.get("data") or response.get("positions") or response.get("list") or []
            else:
                data = []
            if isinstance(data, list):
                result: List[Dict[str, Any]] = []
                for p in data:
                    if not isinstance(p, dict):
                        continue
                    qty = 0.0
                    for k in ("quantity", "holdQty", "positionAmount", "amount", "size", "volume", "openQty", "posQty"):
                        val = p.get(k)
                        if val is not None:
                            try:
                                v = abs(float(val))
                                if v > 0:
                                    qty = v
                                    break
                            except Exception:
                                pass
                    if qty > 0:
                        result.append(p)
                return True, result
        logger.warning(f"Shark get_open_positions returned status {status}: {response}")
        return False, []

    async def update_leverage(self, session: aiohttp.ClientSession, symbol: str, leverage: int) -> bool:
        clean_sym = to_shark_symbol(symbol)
        if "PAXG" in clean_sym.upper():
            return False
        status, data = await self.signed_post(
            session, "/v1/exchange/update/leverage", {"contractName": clean_sym, "leverage": int(leverage)}
        )
        if status in (200, 201):
            return True
        logger.warning(f"Failed to update Shark leverage for {clean_sym}: {data}")
        return False

    async def place_order(self, session: aiohttp.ClientSession, payload: Dict[str, Any]) -> Tuple[int, Any]:
        return await self.signed_post(session, "/v1/order/place-order", payload)

    async def cancel_order_raw(self, session: aiohttp.ClientSession, payload: Dict[str, Any]) -> Tuple[int, Any]:
        return await self.signed_delete(session, "/v1/order/delete-order", payload)

    async def test_connection(self, session: aiohttp.ClientSession) -> Dict[str, Any]:
        if not self.is_configured():
            return {"ok": False, "status_code": 400, "message": "API key or secret missing."}
        st_w, resp_w = await self.get_wallet_details(session, bypass_cache=True)
        st_p, resp_p = await self.signed_get(session, "/v1/positions/OPEN", bypass_cache=True)
        if st_w == 200 and st_p == 200:
            w_data = resp_w.get("data") if isinstance(resp_w, dict) and isinstance(resp_w.get("data"), dict) else (resp_w if isinstance(resp_w, dict) else {})
            bal = float(w_data.get("walletBalance") or w_data.get("inrBalance") or w_data.get("totalBalance") or 0.0)
            avail = float(w_data.get("marginBalance") or w_data.get("withdrawableBalance") or w_data.get("availableBalance") or bal)
            return {
                "ok": True,
                "status_code": 200,
                "balance_inr": round(bal, 2),
                "available_margin_inr": round(avail, 2),
                "open_positions_count": len(resp_p) if isinstance(resp_p, list) else 0,
                "message": f"Connected to Shark Exchange (Balance: ₹{bal:,.2f}, Free: ₹{avail:,.2f})",
            }
        err_detail = resp_w if st_w != 200 else resp_p
        hint = ""
        err_lower = str(err_detail).lower()
        if "ip" in err_lower or "403" in str(st_w) or "403" in str(st_p):
            hint = " — Ensure our Static Server IP is whitelisted in Shark Exchange API Management."
        return {
            "ok": False,
            "status_code": st_w if st_w != 200 else st_p,
            "message": f"Connection failed ({st_w}/{st_p}): {err_detail}{hint}",
        }


def create_exchange_adapter(
    exchange: str,
    api_key: str = "",
    api_secret: str = "",
    base_url: str = "",
    proxy_url: Optional[str] = None,
) -> ExchangeAdapter:
    ex = (exchange or "shark").strip().lower()
    if ex == "shark":
        return SharkExchangeAdapter(api_key=api_key, api_secret=api_secret, base_url=base_url, proxy_url=proxy_url)
    raise NotImplementedError(f"Exchange '{ex}' adapter is not implemented yet. Currently supported: shark.")
