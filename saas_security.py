"""
saas_security.py — Authentication, password hashing, HMAC tokens, and API-key encryption vault.

Provides:
- bcrypt password hashing & verification
- Fernet symmetric encryption for exchange API keys/secrets at rest
- Signed stateless access tokens (HMAC-SHA256) with expiry & role claims
- Telegram Login Widget HMAC verification
- Secret masking helpers so credentials never leak to logs or UI responses
"""

import os
import json
import hmac
import time
import base64
import hashlib
import secrets
import logging
from typing import Optional, Dict, Any

import bcrypt
from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger("saas_security")


def _secret_file_path(filename: str) -> str:
    if os.path.isdir("/data"):
        return os.path.join("/data", filename)
    base_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_dir, filename)


def _load_or_create_secret(env_name: str, fallback_filename: str, is_fernet: bool = False) -> bytes:
    env_val = (os.getenv(env_name) or "").strip()
    if env_val:
        if is_fernet:
            try:
                raw = env_val.encode("utf-8")
                Fernet(raw)
                return raw
            except Exception:
                # Derive a valid 32-byte urlsafe base64 Fernet key deterministically from arbitrary passphrase
                digest = hashlib.sha256(env_val.encode("utf-8")).digest()
                return base64.urlsafe_b64encode(digest)
        return env_val.encode("utf-8")

    path = _secret_file_path(fallback_filename)
    if os.path.exists(path):
        try:
            with open(path, "rb") as f:
                stored = f.read().strip()
            if stored:
                if is_fernet:
                    Fernet(stored)
                return stored
        except Exception as e:
            logger.warning(f"Failed reading persisted secret {path}: {e}")

    generated = Fernet.generate_key() if is_fernet else secrets.token_urlsafe(48).encode("utf-8")
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "wb") as f:
            f.write(generated)
        logger.warning(
            f"{env_name} env var is not set; generated local key at {path}. "
            f"Set {env_name} in production environment variables before deploying."
        )
    except Exception as e:
        logger.warning(f"Could not persist generated secret to {path}: {e}")
    return generated


class VaultCipher:
    """Fernet-backed envelope encryption helper for customer API credentials."""

    def __init__(self, key: Optional[bytes] = None):
        self._key = key or _load_or_create_secret("VAULT_ENCRYPTION_KEY", ".vault_key", is_fernet=True)
        self._fernet = Fernet(self._key)

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        token = self._fernet.encrypt(plaintext.encode("utf-8"))
        return token.decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        if not ciphertext:
            return ""
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken:
            logger.error("Vault decryption failed (InvalidToken) — verify VAULT_ENCRYPTION_KEY matches stored ciphertext.")
            raise ValueError("Unable to decrypt API credentials with current VAULT_ENCRYPTION_KEY.")


_vault_instance: Optional[VaultCipher] = None


def get_vault() -> VaultCipher:
    global _vault_instance
    if _vault_instance is None:
        _vault_instance = VaultCipher()
    return _vault_instance


def reset_vault_cache() -> None:
    """Resets cached vault cipher (primarily for isolated tests)."""
    global _vault_instance
    _vault_instance = None


def hash_password(password: str) -> str:
    pw_bytes = (password or "").encode("utf-8")[:72]
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(pw_bytes, salt).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    if not password or not password_hash:
        return False
    try:
        pw_bytes = password.encode("utf-8")[:72]
        return bcrypt.checkpw(pw_bytes, password_hash.encode("utf-8"))
    except Exception:
        return False


def mask_secret(value: str, prefix: int = 4, suffix: int = 4) -> str:
    s = (value or "").strip()
    if not s:
        return ""
    if len(s) <= prefix + suffix:
        return "*" * len(s)
    return f"{s[:prefix]}...{s[-suffix:]}"


def _get_jwt_secret() -> bytes:
    return _load_or_create_secret("SAAS_JWT_SECRET", ".jwt_secret", is_fernet=False)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(s: str) -> bytes:
    pad = "=" * ((4 - (len(s) % 4)) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("ascii"))


def create_access_token(
    user_id: int,
    role: str = "customer",
    email: str = "",
    ttl_seconds: int = 72 * 3600,
    extra: Optional[Dict[str, Any]] = None,
) -> str:
    """Creates an HMAC-SHA256 signed JWT-compatible access token."""
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload: Dict[str, Any] = {
        "sub": str(user_id),
        "uid": int(user_id),
        "role": role,
        "email": email or "",
        "iat": now,
        "exp": now + int(ttl_seconds),
    }
    if extra:
        payload.update(extra)

    h_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = hmac.new(_get_jwt_secret(), signing_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{_b64url_encode(sig)}"


def verify_access_token(token: str) -> Optional[Dict[str, Any]]:
    """Verifies signature and expiration of an access token. Returns payload dict or None."""
    if not token or not isinstance(token, str):
        return None
    parts = token.strip().split(".")
    if len(parts) != 3:
        return None
    h_b64, p_b64, sig_b64 = parts
    try:
        signing_input = f"{h_b64}.{p_b64}".encode("ascii")
        expected_sig = hmac.new(_get_jwt_secret(), signing_input, hashlib.sha256).digest()
        provided_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return None
        payload = json.loads(_b64url_decode(p_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def verify_telegram_login(auth_data: Dict[str, Any], bot_token: str, max_age_seconds: int = 86400) -> bool:
    """Verifies Telegram Login Widget payload using SHA256(bot_token) as HMAC key."""
    if not bot_token or not isinstance(auth_data, dict):
        return False
    check_hash = str(auth_data.get("hash") or "").strip().lower()
    if not check_hash:
        return False
    try:
        auth_date = int(auth_data.get("auth_date") or 0)
    except (TypeError, ValueError):
        return False
    if abs(int(time.time()) - auth_date) > max_age_seconds:
        return False

    pairs = []
    for k in sorted(auth_data.keys()):
        if k == "hash":
            continue
        v = auth_data[k]
        if v is not None and v != "":
            pairs.append(f"{k}={v}")
    data_check_string = "\n".join(pairs)
    secret_key = hashlib.sha256(bot_token.encode("utf-8")).digest()
    computed = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest().lower()
    return hmac.compare_digest(computed, check_hash)
