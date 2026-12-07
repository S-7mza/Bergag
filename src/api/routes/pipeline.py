from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.schemas import UserActionRequest, UserActionResponse
from src.database.session import get_db_session
from src.engine.pipeline_manager import pipeline_manager

router = APIRouter(prefix="/api", tags=["CRM Pipeline"])

@router.get("/pipeline")
async def get_team_pipeline(
    action: Optional[str] = Query(None, description="Filter by stage: shortlisted, in_preparation, bidded, won, lost, rejected"),
    session: AsyncSession = Depends(get_db_session)
) -> List[Dict[str, Any]]:
    """
    Returns all opportunities tracked by the team in the procurement pipeline
    (Mes Dossiers: Retenus, En cours de chiffrage, Soumis, Gagnés).
    """
    return await pipeline_manager.get_pipeline_items(session=session, action_filter=action)

@router.post("/actions", response_model=UserActionResponse)
async def record_user_action(
    req: UserActionRequest,
    session: AsyncSession = Depends(get_db_session)
):
    """
    Records or updates a tender's stage in the team pipeline
    (shortlist, in_preparation, bidded, won, lost, rejected).
    """
    entry = await pipeline_manager.record_action(
        portal_id=req.tender_id,
        action=req.action,
        user_notes=req.user_notes,
        bid_amount_mad=req.bid_amount_mad,
        profile_id=req.profile_id,
        session=session,
        tender_metadata=req.tender_metadata
    )
    return UserActionResponse(
        success=True,
        action_id=entry["action_id"],
        action=entry["action"],
        tender_id=entry["portal_id"],
        message=f"Dossier #{req.tender_id} mis à jour : {req.action}"
    )

@router.delete("/pipeline/{portal_id}")
async def remove_from_pipeline(
    portal_id: int,
    session: AsyncSession = Depends(get_db_session)
):
    """Soft-deletes a tender from active pipeline tracking while preserving history."""
    await pipeline_manager.remove_item(portal_id, session=session)
    return {"success": True, "soft_deleted": True, "message": f"Dossier #{portal_id} supprimé."}

