"""Tenant-isolated, content-addressed VaultStorageService with private-key rejection."""

from __future__ import annotations

import hashlib
import mimetypes
import re
from pathlib import Path
from typing import Optional, Tuple
import uuid

from src.core.tenant_context import tenant_scoped_dir

VAULT_BASE_DIR = Path("data/vault")
MAX_VAULT_FILE_BYTES = 25 * 1024 * 1024  # 25 MB

ALLOWED_EXTENSIONS = {
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".txt",
}

FORBIDDEN_EXTENSIONS = {
    ".p12",
    ".pfx",
    ".key",
    ".jks",
    ".keystore",
    ".kdbx",
}

_PRIVATE_KEY_HEADER_RE = re.compile(
    rb"-----BEGIN\s+(?:RSA\s+|EC\s+|ENCRYPTED\s+|OPENSSH\s+|DSA\s+)?PRIVATE\s+KEY-----",
    re.IGNORECASE,
)


class VaultSecurityError(ValueError):
    """Raised when an upload violates file-type, size, or private-key security rules."""


class VaultStorageService:
    """Swappable storage abstraction (local tenant-scoped disk today; S3/MinIO-ready interface)."""

    def __init__(self, base_dir: Path = VAULT_BASE_DIR) -> None:
        self.base_dir = Path(base_dir)

    def validate_upload(self, file_name: str, data: bytes, mime_type: Optional[str] = None) -> Tuple[str, str]:
        """Validates filename, extension, size, and rejects any private key material."""
        safe_name = Path(file_name or "document.pdf").name.strip() or "document.pdf"
        ext = Path(safe_name).suffix.lower()

        if ext in FORBIDDEN_EXTENSIONS:
            raise VaultSecurityError(
                f"Extension interdite ({ext}) : le coffre Bergag n'accepte jamais de clé privée ni de magasin de clés."
            )
        if ext not in ALLOWED_EXTENSIONS:
            raise VaultSecurityError(
                f"Format non autorisé ({ext or 'inconnu'}). Formats acceptés : {', '.join(sorted(ALLOWED_EXTENSIONS))}."
            )
        if not data:
            raise VaultSecurityError("Le fichier téléversé est vide.")
        if len(data) > MAX_VAULT_FILE_BYTES:
            raise VaultSecurityError(
                f"Taille maximale dépassée ({len(data)} octets > {MAX_VAULT_FILE_BYTES} octets)."
            )
        # Inspect header bytes for PEM private keys regardless of extension
        if _PRIVATE_KEY_HEADER_RE.search(data[:16384]):
            raise VaultSecurityError(
                "Fichier rejeté : une clé privée PEM a été détectée. Stockez uniquement les métadonnées publiques du certificat."
            )

        resolved_mime = (mime_type or "").strip() or mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        return safe_name[:255], resolved_mime[:120]

    def store(self, tenant_id: uuid.UUID, file_name: str, data: bytes, mime_type: Optional[str] = None) -> dict:
        """Persists validated bytes under content-addressed tenant path and returns storage metadata."""
        safe_name, resolved_mime = self.validate_upload(file_name, data, mime_type)
        sha256 = hashlib.sha256(data).hexdigest()
        tenant_root = tenant_scoped_dir(self.base_dir, tenant_id, preserve_default=False)
        rel_path = Path(sha256[:2]) / sha256
        abs_path = tenant_root / rel_path
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        if not abs_path.exists():
            abs_path.write_bytes(data)
        return {
            "file_name": safe_name,
            "mime_type": resolved_mime,
            "byte_size": len(data),
            "sha256": sha256,
            "storage_rel_path": rel_path.as_posix(),
        }

    def resolve_path(self, tenant_id: uuid.UUID, storage_rel_path: str) -> Path:
        """Resolves a relative storage key safely inside the tenant root (blocks path traversal)."""
        tenant_root = tenant_scoped_dir(self.base_dir, tenant_id, preserve_default=False).resolve()
        candidate = (tenant_root / storage_rel_path).resolve()
        if tenant_root not in candidate.parents and candidate != tenant_root:
            raise VaultSecurityError("Accès au chemin de stockage interdit (path traversal détecté).")
        return candidate

    def read_bytes(self, tenant_id: uuid.UUID, storage_rel_path: str) -> bytes:
        path = self.resolve_path(tenant_id, storage_rel_path)
        if not path.exists():
            raise FileNotFoundError(f"Fichier introuvable dans le coffre du tenant ({storage_rel_path}).")
        return path.read_bytes()
