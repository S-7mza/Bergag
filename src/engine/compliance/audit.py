"""Append-only audit trail helper for Company Documents Hub."""

from __future__ import annotations

from typing import Any, Dict, Optional
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from src.models.documents_hub import DocAuditLog


async def record_doc_audit(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    actor_email: str,
    action: str,
    target_type: str,
    target_id: str,
    before_json: Optional[Dict[str, Any]] = None,
    after_json: Optional[Dict[str, Any]] = None,
) -> DocAuditLog:
    entry = DocAuditLog(
        tenant_id=tenant_id,
        actor_email=(actor_email or "system")[:255],
        action=action[:64],
        target_type=target_type[:48],
        target_id=str(target_id)[:96],
        before_json=before_json,
        after_json=after_json,
    )
    session.add(entry)
    return entry
