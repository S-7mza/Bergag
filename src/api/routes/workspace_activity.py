"""API endpoints for the cross-device BDC/AO workspace activity & resume trail."""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import User, get_current_user
from src.database.session import get_db_session
from src.services.workspace_activity import (
    dismiss_workspace_tender,
    get_recent_workspace_tenders,
    record_workspace_event,
)

router = APIRouter(prefix="/api/workspace", tags=["Workspace Activity"])


class VisitPayload(BaseModel):
    portal_id: int = Field(..., gt=0)
    step: str = Field(default="detail", max_length=32)
    step_url: Optional[str] = Field(default=None, max_length=320)
    source_type: Optional[str] = Field(default=None, max_length=16)


@router.get("/recent")
async def list_recent_workspace_tenders(
    limit: int = Query(30, ge=1, le=100),
    only_with_actions: bool = Query(False),
    source_type: Optional[str] = Query(None),
    q: Optional[str] = Query(None, max_length=120),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Returns recently opened/worked BDC & AO with their numbered chronological action steps."""
    return await get_recent_workspace_tenders(
        session,
        tenant_id=user.tenant_id,
        limit=limit,
        only_with_actions=only_with_actions,
        source_type=source_type,
        search=q,
    )


@router.post("/visit")
async def record_workspace_visit(
    payload: VisitPayload,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Logs that the user opened a tender page (deduped for 30 min)."""
    step_labels = {
        "detail": "Fiche consultée",
        "analyse": "Page d'analyse ouverte",
        "preparer": "Page de préparation ouverte",
    }
    label = step_labels.get((payload.step or "detail").lower(), "Fiche consultée")
    await record_workspace_event(
        session,
        tenant_id=user.tenant_id,
        portal_id=payload.portal_id,
        event_type="opened",
        label=label,
        user_id=getattr(user, "id", None),
        user_email=getattr(user, "email", None),
        step_url=payload.step_url,
        meta={"step": payload.step, "source_type": payload.source_type},
        dedupe_seconds=1800,
        commit=True,
    )
    return {"ok": True}


@router.delete("/recent/{portal_id}")
async def clear_workspace_tender_history(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Dismisses explicit workspace history entries for a single tender."""
    removed = await dismiss_workspace_tender(
        session,
        tenant_id=user.tenant_id,
        portal_id=portal_id,
    )
    return {"ok": True, "removed": removed}
