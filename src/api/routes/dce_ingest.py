import hashlib
import io
import json
import logging
import re
import secrets
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Header, Request, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import User, get_current_user, require_role
from src.config.settings import settings
from src.database.session import get_db_session
from src.models.tender import AoDetail, Tender

logger = logging.getLogger(__name__)

router = APIRouter(tags=["DCE Ingest"])

ATTACHMENTS_CACHE_DIR = Path("data/attachments")
DCE_META_DIR = Path("data/ao_details_cache")
TOKEN_TTL_SECONDS = 900  # 15 minutes

# token_sha256 -> { ao_id, user_id, expires_at, used }
_INGEST_TOKENS: Dict[str, Dict[str, Any]] = {}

# Simple sliding-window rate limiters: key -> list[timestamps]
_USER_RATE_LOG: Dict[str, List[float]] = {}
_IP_RATE_LOG: Dict[str, List[float]] = {}


def _check_rate_limit(bucket: Dict[str, List[float]], key: str, max_requests: int = 30, window_sec: float = 60.0) -> None:
    now = time.monotonic()
    entries = [ts for ts in bucket.get(key, []) if (now - ts) < window_sec]
    if len(entries) >= max_requests:
        raise HTTPException(status_code=429, detail="Trop de requêtes. Réessayez dans une minute.")
    entries.append(now)
    bucket[key] = entries


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def sanitize_zip_filename(filename: Optional[str], ao_id: int) -> str:
    base = Path(filename or f"DCE_{ao_id}.zip").name
    clean = re.sub(r"[^a-zA-Z0-9._-]", "_", base).strip("._")
    if not clean:
        clean = f"DCE_{ao_id}.zip"
    if not clean.lower().endswith(".zip"):
        clean += ".zip"
    return clean[:120]


def validate_zip_bytes(raw_bytes: bytes, max_bytes: int) -> str:
    """Validates size, ZIP magic bytes, archive integrity, and zip-slip safety. Returns SHA-256."""
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Fichier vide.")
    if len(raw_bytes) > max_bytes:
        raise HTTPException(status_code=413, detail=f"Archive trop volumineuse (max {max_bytes // (1024 * 1024)} Mo).")
    if not raw_bytes[:4].startswith(b"PK\x03\x04") and not raw_bytes[:4].startswith(b"PK\x05\x06"):
        raise HTTPException(status_code=400, detail="Le fichier n'est pas une archive ZIP valide (magic bytes invalides).")

    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            for member in zf.namelist():
                norm = member.replace("\\", "/")
                if norm.startswith("/") or ".." in norm.split("/") or re.match(r"^[A-Za-z]:", norm):
                    raise HTTPException(status_code=400, detail="Archive rejetée : chemin non sécurisé (zip-slip détecté).")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Archive ZIP corrompue ou illisible.")

    return hashlib.sha256(raw_bytes).hexdigest()


def _meta_path(ao_id: int) -> Path:
    DCE_META_DIR.mkdir(parents=True, exist_ok=True)
    return DCE_META_DIR / f"dce_meta_{ao_id}.json"


def load_dce_meta(ao_id: int) -> Dict[str, Any]:
    path = DCE_META_DIR / f"dce_meta_{ao_id}.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_dce_meta(ao_id: int, meta: Dict[str, Any]) -> None:
    try:
        _meta_path(ao_id).write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        logger.debug(f"Could not write DCE meta for #{ao_id}: {e}")


class IngestTokenRequest(BaseModel):
    ao_id: int


@router.post("/api/dce/ingest-token")
async def create_dce_ingest_token(
    payload: IngestTokenRequest,
    request: Request,
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Issues a single-use, 15-minute token bound to one ao_id. Only the SHA-256 hash is stored."""
    client_ip = request.client.host if request.client else "unknown"
    _check_rate_limit(_USER_RATE_LOG, str(user.id or user.email), max_requests=30, window_sec=60.0)
    _check_rate_limit(_IP_RATE_LOG, f"tok:{client_ip}", max_requests=60, window_sec=60.0)

    raw_token = secrets.token_urlsafe(32)
    token_hash = _hash_token(raw_token)
    now_ts = time.time()

    # Prune expired tokens opportunistically
    expired = [k for k, v in _INGEST_TOKENS.items() if v["expires_at"] < now_ts]
    for k in expired:
        _INGEST_TOKENS.pop(k, None)

    _INGEST_TOKENS[token_hash] = {
        "ao_id": int(payload.ao_id),
        "user_id": str(user.id or user.email),
        "expires_at": now_ts + TOKEN_TTL_SECONDS,
        "used": False,
    }

    return {
        "token": raw_token,
        "ao_id": int(payload.ao_id),
        "expires_in_seconds": TOKEN_TTL_SECONDS,
    }


@router.post("/api/dce/ingest")
async def ingest_dce_archive(
    request: Request,
    file: UploadFile = File(...),
    ao_id: int = Form(...),
    filename: Optional[str] = Form(None),
    x_ingest_token: Optional[str] = Header(None, alias="X-Ingest-Token"),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """
    Receives a DCE .ZIP forwarded by the Tampermonkey userscript or CLI watcher.
    Authenticates strictly via single-use X-Ingest-Token bound to ao_id.
    """
    client_ip = request.client.host if request.client else "unknown"
    _check_rate_limit(_IP_RATE_LOG, f"ing:{client_ip}", max_requests=20, window_sec=60.0)

    if not x_ingest_token or not x_ingest_token.strip():
        raise HTTPException(status_code=401, detail="En-tête X-Ingest-Token manquant.")

    token_hash = _hash_token(x_ingest_token.strip())
    record = _INGEST_TOKENS.get(token_hash)
    if not record:
        raise HTTPException(status_code=401, detail="Jeton d'ingestion invalide.")
    if record["used"]:
        raise HTTPException(status_code=409, detail="Jeton d'ingestion déjà utilisé.")
    if time.time() > record["expires_at"]:
        raise HTTPException(status_code=401, detail="Jeton d'ingestion expiré.")
    if int(record["ao_id"]) != int(ao_id):
        raise HTTPException(status_code=403, detail="Jeton non autorisé pour cet Appel d'Offres.")

    max_bytes = max(1, int(settings.dce_max_upload_mb)) * 1024 * 1024
    raw_bytes = await file.read()
    sha256 = validate_zip_bytes(raw_bytes, max_bytes=max_bytes)
    safe_name = sanitize_zip_filename(filename or file.filename, ao_id)

    t = (await session.execute(select(Tender).where(Tender.portal_id == ao_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{ao_id} introuvable.")

    ATTACHMENTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = ATTACHMENTS_CACHE_DIR / f"tender_{ao_id}.zip"

    existing_meta = load_dce_meta(ao_id)
    is_duplicate = (
        cache_file.exists()
        and cache_file.stat().st_size > 0
        and existing_meta.get("sha256") == sha256
    )

    if not is_duplicate:
        tmp_path = cache_file.with_suffix(".tmp")
        tmp_path.write_bytes(raw_bytes)
        tmp_path.replace(cache_file)

    now_iso = datetime.now(timezone.utc).isoformat()
    if not t.attachment_available:
        t.attachment_available = True
        await session.commit()

    try:
        from src.api.routes.attachments import schedule_background_attachment_extraction
        schedule_background_attachment_extraction(int(ao_id), cache_file, is_ao=True)
    except Exception:
        pass

    meta = {
        "ao_id": int(ao_id),
        "sha256": sha256,
        "size_bytes": len(raw_bytes),
        "original_filename": safe_name,
        "received_at": now_iso,
        "source": "userscript",
    }
    save_dce_meta(ao_id, meta)

    # Mark token used only after storage succeeds
    record["used"] = True

    from src.api.routes.feed import _build_attachment_files_payload, _normalize_ao_dce_url

    ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == ao_id))).scalar_one_or_none()
    portal_direct_url = _normalize_ao_dce_url(ao_row.dce_url if ao_row else t.attachment_url, ao_row, ao_id)
    payload = _build_attachment_files_payload(cache_file, ao_id, portal_direct_url)
    payload["status"] = "already_exists" if is_duplicate else "ingested"
    payload["sha256"] = sha256
    payload["size_bytes"] = len(raw_bytes)
    payload["source"] = "userscript"
    return payload


@router.get("/api/ao/{portal_id}/dce-status")
async def get_ao_dce_status(
    portal_id: int,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Polled by the AO card/popup to detect when the forwarded DCE .ZIP has arrived."""
    cache_file = ATTACHMENTS_CACHE_DIR / f"tender_{portal_id}.zip"
    meta = load_dce_meta(portal_id)
    available = cache_file.exists() and cache_file.stat().st_size > 0
    return {
        "portal_id": portal_id,
        "status": "received" if available else "waiting",
        "available": available,
        "sha256": meta.get("sha256"),
        "size_bytes": cache_file.stat().st_size if available else 0,
        "received_at": meta.get("received_at"),
        "source": meta.get("source"),
    }
