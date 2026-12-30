"""Google Identity Services (1-Click Sign-In) ID token verifier & onboarding token helper."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

import httpx

from src.config.settings import settings

logger = logging.getLogger(__name__)

GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
VALID_GOOGLE_ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
GOOGLE_ONBOARDING_TOKEN_TTL_SECONDS = 900  # 15 minutes


@dataclass
class GoogleIdentity:
    sub: str
    email: str
    email_verified: bool
    full_name: str
    picture: Optional[str] = None


def is_google_auth_configured() -> bool:
    return bool((getattr(settings, "google_oauth_client_id", None) or "").strip())


async def verify_google_id_token(id_token: str) -> GoogleIdentity:
    """Validates a Google Identity Services credential JWT against Google's tokeninfo endpoint.

    Raises ValueError with a safe French user-facing message on any validation failure.
    """
    client_id = (getattr(settings, "google_oauth_client_id", None) or "").strip()
    if not client_id:
        raise ValueError("La connexion Google n'est pas encore activée sur cet environnement.")
    raw_token = (id_token or "").strip()
    if not raw_token or raw_token.count(".") != 2:
        raise ValueError("Jeton d'authentification Google invalide.")

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(GOOGLE_TOKENINFO_URL, params={"id_token": raw_token})
    except Exception as exc:
        logger.warning(f"[GoogleAuth] tokeninfo network failure: {exc}")
        raise ValueError("Impossible de vérifier le compte Google momentanément. Réessayez.")

    if resp.status_code != 200:
        raise ValueError("Session Google expirée ou invalide. Veuillez réessayer.")

    data: Dict[str, Any] = resp.json() if resp.content else {}
    aud = str(data.get("aud") or "").strip()
    iss = str(data.get("iss") or "").strip()
    sub = str(data.get("sub") or "").strip()
    email = str(data.get("email") or "").strip().lower()
    email_verified_raw = data.get("email_verified")
    email_verified = email_verified_raw is True or str(email_verified_raw).lower() == "true"

    try:
        exp = int(data.get("exp") or 0)
    except (TypeError, ValueError):
        exp = 0

    if aud != client_id:
        logger.warning(f"[GoogleAuth] Audience mismatch: expected {client_id[:12]}..., got {aud[:12]}...")
        raise ValueError("Jeton Google non autorisé pour cette application.")
    if iss not in VALID_GOOGLE_ISSUERS:
        raise ValueError("Émetteur Google invalide.")
    if exp <= int(time.time()):
        raise ValueError("Le jeton Google a expiré. Veuillez réessayer.")
    if not sub or not email or "@" not in email:
        raise ValueError("Informations de compte Google incomplètes.")
    if not email_verified:
        raise ValueError("Votre adresse e-mail Google n'est pas vérifiée.")

    full_name = str(data.get("name") or "").strip()
    if not full_name:
        given = str(data.get("given_name") or "").strip()
        family = str(data.get("family_name") or "").strip()
        full_name = f"{given} {family}".strip() or email.split("@", 1)[0]

    return GoogleIdentity(
        sub=sub,
        email=email,
        email_verified=True,
        full_name=full_name[:120],
        picture=str(data.get("picture") or "").strip() or None,
    )


def create_google_onboarding_token(identity: GoogleIdentity) -> str:
    """Issues a short-lived HMAC-signed token carrying verified Google identity for 1-step onboarding."""
    payload = {
        "purpose": "google_onboarding",
        "sub": identity.sub,
        "email": identity.email,
        "full_name": identity.full_name,
        "exp": int(time.time()) + GOOGLE_ONBOARDING_TOKEN_TTL_SECONDS,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(settings.jwt_secret_key.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_google_onboarding_token(token: str) -> Optional[GoogleIdentity]:
    try:
        b64, sig = (token or "").strip().split(".", 1)
        expected = hmac.new(settings.jwt_secret_key.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        padded = b64 + "=" * (-len(b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if payload.get("purpose") != "google_onboarding":
            return None
        if int(payload.get("exp") or 0) <= int(time.time()):
            return None
        sub = str(payload.get("sub") or "").strip()
        email = str(payload.get("email") or "").strip().lower()
        if not sub or not email:
            return None
        return GoogleIdentity(
            sub=sub,
            email=email,
            email_verified=True,
            full_name=str(payload.get("full_name") or email.split("@", 1)[0]),
        )
    except Exception:
        return None
