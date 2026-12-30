"""Redis-backed 6-digit Email OTP service with offline in-memory fallback.

Supports two purposes:
- ``verify_email``: 30-minute TTL, used for deferred 12-hour signup verification.
- ``login_otp``: 15-minute TTL, used for passwordless 6-digit login on /connexion.

Security properties:
- Codes are generated with ``secrets.randbelow(1_000_000)`` (CSPRNG).
- Stored ONLY as salted SHA-256 hashes, never plaintext.
- Constant-time comparison via ``hmac.compare_digest``.
- 60-second resend cooldown per (purpose, email).
- Max 5 wrong guesses per code (invalidates code on 5th miss).
- Sliding rate limits: 5 sends / 15 min per email, 15 sends / 15 min per IP.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from src.config.settings import settings

logger = logging.getLogger(__name__)

OTP_TTL_BY_PURPOSE: Dict[str, int] = {
    "verify_email": 1800,  # 30 minutes
    "login_otp": 900,      # 15 minutes
}
OTP_COOLDOWN_SECONDS = 60
OTP_MAX_ATTEMPTS = 5
OTP_RL_WINDOW_SECONDS = 900  # 15 minutes
OTP_RL_MAX_PER_EMAIL = 5
OTP_RL_MAX_PER_IP = 15


@dataclass
class OtpIssueResult:
    ok: bool
    code: Optional[str] = None
    expires_in: int = 0
    retry_after: int = 0
    error_code: Optional[str] = None
    message: str = ""


@dataclass
class OtpVerifyResult:
    ok: bool
    error_code: Optional[str] = None
    message: str = ""
    attempts_remaining: int = 0


class _MemoryKvBackend:
    """Thread/async-safe local fallback when Redis is unavailable (e.g., offline unit tests)."""

    def __init__(self) -> None:
        self._store: Dict[str, Tuple[str, float]] = {}

    def _prune(self, key: str) -> None:
        item = self._store.get(key)
        if item and item[1] <= time.time():
            self._store.pop(key, None)

    async def get(self, key: str) -> Optional[str]:
        self._prune(key)
        item = self._store.get(key)
        return item[0] if item else None

    async def setex(self, key: str, ttl: int, value: str) -> None:
        self._store[key] = (value, time.time() + max(1, int(ttl)))

    async def delete(self, key: str) -> None:
        self._store.pop(key, None)

    async def ttl(self, key: str) -> int:
        self._prune(key)
        item = self._store.get(key)
        if not item:
            return -2
        return max(0, int(item[1] - time.time()))

    async def incr_with_ttl(self, key: str, ttl: int) -> int:
        self._prune(key)
        item = self._store.get(key)
        if not item:
            self._store[key] = ("1", time.time() + max(1, int(ttl)))
            return 1
        new_val = int(item[0]) + 1
        self._store[key] = (str(new_val), item[1])
        return new_val

    def clear(self) -> None:
        self._store.clear()


class EmailOtpService:
    """Manages 6-digit email OTP issuance, cooldown, rate-limiting, and verification."""

    def __init__(self) -> None:
        self._memory = _MemoryKvBackend()
        self._redis = None
        self._redis_failed_at: float = 0.0

    async def _get_redis(self):
        if self._redis is not None:
            return self._redis
        # Avoid hammering a dead Redis in local/offline unit tests
        if self._redis_failed_at and (time.time() - self._redis_failed_at) < 30.0:
            return None
        url = (getattr(settings, "redis_url", None) or "").strip()
        if not url:
            return None
        try:
            import redis.asyncio as aioredis

            client = aioredis.from_url(url, encoding="utf-8", decode_responses=True, socket_connect_timeout=1.0, socket_timeout=1.5)
            await client.ping()
            self._redis = client
            return self._redis
        except Exception as exc:
            self._redis_failed_at = time.time()
            logger.debug(f"[OTP] Redis unavailable, using in-memory fallback: {exc}")
            return None

    async def _kv_get(self, key: str) -> Optional[str]:
        r = await self._get_redis()
        if r is not None:
            try:
                return await r.get(key)
            except Exception:
                self._redis = None
                self._redis_failed_at = time.time()
        return await self._memory.get(key)

    async def _kv_setex(self, key: str, ttl: int, value: str) -> None:
        r = await self._get_redis()
        if r is not None:
            try:
                await r.setex(key, int(ttl), value)
                return
            except Exception:
                self._redis = None
                self._redis_failed_at = time.time()
        await self._memory.setex(key, int(ttl), value)

    async def _kv_delete(self, key: str) -> None:
        r = await self._get_redis()
        if r is not None:
            try:
                await r.delete(key)
                return
            except Exception:
                self._redis = None
                self._redis_failed_at = time.time()
        await self._memory.delete(key)

    async def _kv_ttl(self, key: str) -> int:
        r = await self._get_redis()
        if r is not None:
            try:
                return int(await r.ttl(key))
            except Exception:
                self._redis = None
                self._redis_failed_at = time.time()
        return await self._memory.ttl(key)

    async def _kv_incr_with_ttl(self, key: str, ttl: int) -> int:
        r = await self._get_redis()
        if r is not None:
            try:
                val = await r.incr(key)
                if val == 1:
                    await r.expire(key, int(ttl))
                return int(val)
            except Exception:
                self._redis = None
                self._redis_failed_at = time.time()
        return await self._memory.incr_with_ttl(key, int(ttl))

    @staticmethod
    def _email_digest(email: str) -> str:
        return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:32]

    @staticmethod
    def _hash_code(purpose: str, email: str, code: str) -> str:
        secret = (getattr(settings, "jwt_secret_key", "") or "mostachar-otp").encode("utf-8")
        payload = f"{purpose}:{email.strip().lower()}:{code.strip()}".encode("utf-8")
        return hmac.new(secret, payload, hashlib.sha256).hexdigest()

    async def issue_code(
        self,
        email: str,
        *,
        purpose: str = "verify_email",
        client_ip: str = "unknown",
        bypass_cooldown: bool = False,
    ) -> OtpIssueResult:
        clean_email = (email or "").strip().lower()
        if not clean_email or "@" not in clean_email:
            return OtpIssueResult(ok=False, error_code="INVALID_EMAIL", message="Adresse e-mail invalide.")

        ttl_sec = OTP_TTL_BY_PURPOSE.get(purpose, 900)
        edig = self._email_digest(clean_email)
        cooldown_key = f"otp:cooldown:{purpose}:{edig}"

        if not bypass_cooldown:
            rem = await self._kv_ttl(cooldown_key)
            if rem and rem > 0:
                return OtpIssueResult(
                    ok=False,
                    retry_after=rem,
                    error_code="COOLDOWN",
                    message=f"Veuillez patienter {rem}s avant de demander un nouveau code.",
                )

        # Sliding rate limits
        email_rl_key = f"otp:rl_email:{purpose}:{edig}"
        ip_rl_key = f"otp:rl_ip:{hashlib.sha256((client_ip or 'unknown').encode('utf-8')).hexdigest()[:20]}"
        email_hits = await self._kv_incr_with_ttl(email_rl_key, OTP_RL_WINDOW_SECONDS)
        if email_hits > OTP_RL_MAX_PER_EMAIL:
            return OtpIssueResult(
                ok=False,
                retry_after=max(60, await self._kv_ttl(email_rl_key)),
                error_code="RATE_LIMITED",
                message="Trop de codes demandés pour cette adresse. Réessayez dans quelques minutes.",
            )
        ip_hits = await self._kv_incr_with_ttl(ip_rl_key, OTP_RL_WINDOW_SECONDS)
        if ip_hits > OTP_RL_MAX_PER_IP:
            return OtpIssueResult(
                ok=False,
                retry_after=max(60, await self._kv_ttl(ip_rl_key)),
                error_code="RATE_LIMITED",
                message="Trop de demandes depuis cette connexion. Réessayez dans quelques minutes.",
            )

        code = f"{secrets.randbelow(1_000_000):06d}"
        record = {
            "hash": self._hash_code(purpose, clean_email, code),
            "attempts": 0,
            "issued_at": int(time.time()),
        }
        code_key = f"otp:code:{purpose}:{edig}"
        await self._kv_setex(code_key, ttl_sec, json.dumps(record))
        await self._kv_setex(cooldown_key, OTP_COOLDOWN_SECONDS, "1")
        return OtpIssueResult(ok=True, code=code, expires_in=ttl_sec)

    async def verify_code(
        self,
        email: str,
        code: str,
        *,
        purpose: str = "verify_email",
    ) -> OtpVerifyResult:
        clean_email = (email or "").strip().lower()
        clean_code = "".join(ch for ch in str(code or "") if ch.isdigit())
        if len(clean_code) != 6:
            return OtpVerifyResult(
                ok=False,
                error_code="INVALID_FORMAT",
                message="Veuillez saisir un code à 6 chiffres.",
                attempts_remaining=OTP_MAX_ATTEMPTS,
            )

        edig = self._email_digest(clean_email)
        code_key = f"otp:code:{purpose}:{edig}"
        raw = await self._kv_get(code_key)
        if not raw:
            return OtpVerifyResult(
                ok=False,
                error_code="EXPIRED_OR_MISSING",
                message="Code expiré ou introuvable. Cliquez sur « Renvoyer » pour recevoir un nouveau code.",
                attempts_remaining=0,
            )

        try:
            rec: Dict[str, Any] = json.loads(raw)
        except Exception:
            await self._kv_delete(code_key)
            return OtpVerifyResult(ok=False, error_code="EXPIRED_OR_MISSING", message="Code invalide. Demandez un nouveau code.")

        expected_hash = str(rec.get("hash") or "")
        provided_hash = self._hash_code(purpose, clean_email, clean_code)
        if hmac.compare_digest(expected_hash, provided_hash):
            await self._kv_delete(code_key)
            return OtpVerifyResult(ok=True, message="Code vérifié avec succès.")

        attempts = int(rec.get("attempts") or 0) + 1
        remaining = max(0, OTP_MAX_ATTEMPTS - attempts)
        if attempts >= OTP_MAX_ATTEMPTS:
            await self._kv_delete(code_key)
            return OtpVerifyResult(
                ok=False,
                error_code="TOO_MANY_ATTEMPTS",
                message="Trop de tentatives erronées. Veuillez demander un nouveau code.",
                attempts_remaining=0,
            )

        rec["attempts"] = attempts
        rem_ttl = max(30, await self._kv_ttl(code_key))
        await self._kv_setex(code_key, rem_ttl, json.dumps(rec))
        return OtpVerifyResult(
            ok=False,
            error_code="INVALID_CODE",
            message=f"Code incorrect ({remaining} essai{'s' if remaining > 1 else ''} restant{'s' if remaining > 1 else ''}).",
            attempts_remaining=remaining,
        )

    async def clear_for_email(self, email: str, purpose: str = "verify_email") -> None:
        edig = self._email_digest(email)
        await self._kv_delete(f"otp:code:{purpose}:{edig}")
        await self._kv_delete(f"otp:cooldown:{purpose}:{edig}")


email_otp_service = EmailOtpService()
