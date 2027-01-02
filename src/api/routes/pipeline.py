from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import User, require_role
from src.api.schemas import UserActionRequest, UserActionResponse
from src.core.tenant_context import use_tenant_context
from src.database.session import get_db_session
from src.engine.dossier_followup import DossierFollowupService
from src.engine.pipeline_manager import pipeline_manager

router = APIRouter(prefix="/api", tags=["CRM Pipeline"])

@router.get("/pipeline")
async def get_team_pipeline(
    action: Optional[str] = Query(None, description="Filter by stage: shortlisted, in_preparation, bidded, won, lost, rejected"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> List[Dict[str, Any]]:
    """
    Returns all opportunities tracked by the team in the procurement pipeline
    (Mes Dossiers: Retenus, En cours de chiffrage, Soumis, Gagnés).
    """
    with use_tenant_context(user.tenant_id):
        return await pipeline_manager.get_pipeline_items(session=session, action_filter=action)

@router.post("/actions", response_model=UserActionResponse)
async def record_user_action(
    req: UserActionRequest,
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """
    Records or updates a tender's stage in the team pipeline
    (shortlist, in_preparation, bidded, won, lost, rejected).
    """
    with use_tenant_context(user.tenant_id):
        entry = await pipeline_manager.record_action(
            portal_id=req.tender_id,
            action=req.action,
            user_notes=req.user_notes,
            bid_amount_mad=req.bid_amount_mad,
            profile_id=req.profile_id,
            session=session,
            tender_metadata=req.tender_metadata,
            user_email=user.email,
        )
        try:
            from src.services.workspace_activity import record_workspace_event
            stage_labels = {
                "shortlisted": "Retenu dans Mes Dossiers",
                "in_preparation": "Passé en préparation / chiffrage",
                "bidded": "Offre marquée soumise",
                "won": "Marché marqué gagné",
                "lost": "Marché marqué perdu",
                "rejected": "Marché écarté",
            }
            await record_workspace_event(
                session,
                tenant_id=user.tenant_id,
                portal_id=req.tender_id,
                event_type="pipeline_stage",
                label=stage_labels.get(req.action, f"Statut pipeline : {req.action}"),
                user_id=getattr(user, "id", None),
                user_email=user.email,
                meta={"stage": req.action},
                commit=True,
            )
        except Exception:
            pass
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
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """Soft-deletes a tender from active pipeline tracking while preserving history."""
    with use_tenant_context(user.tenant_id):
        await pipeline_manager.remove_item(portal_id, session=session, user_email=user.email)
    return {"success": True, "soft_deleted": True, "message": f"Dossier #{portal_id} supprimé."}


@router.post("/pipeline/{portal_id}/check-followup")
async def check_single_dossier_followup(
    portal_id: int,
    force_live: bool = Query(True, description="Probe live portal if result not yet in local DB"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Resolves award price, winner, or cancellation provenance for a single tracked dossier."""
    with use_tenant_context(user.tenant_id):
        items = await pipeline_manager.get_pipeline_items(session=session)
    match_item = next((i for i in items if int(i.get("portal_id", 0)) == portal_id), None)
    bid_amt = match_item.get("bid_amount_mad") if match_item else None
    outcome = await DossierFollowupService.resolve_dossier_outcome(
        session=session,
        portal_id=portal_id,
        force_live=force_live,
        bid_amount_mad=bid_amt,
    )
    return {"success": True, "portal_id": portal_id, "outcome": outcome}


@router.post("/pipeline/check-followup-all")
async def check_all_dossiers_followup(
    force_live: bool = Query(True, description="Probe live portal for unresolved dossiers"),
    session: AsyncSession = Depends(get_db_session),
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Refreshes follow-up outcomes (awards, prices, cancellations) for all tracked dossiers."""
    with use_tenant_context(user.tenant_id):
        items = await pipeline_manager.get_pipeline_items(session=session)
    checked = 0
    resolved = 0
    for it in items:
        pid = it.get("portal_id")
        if not pid:
            continue
        cur_status = (it.get("outcome") or {}).get("status", "open")
        if cur_status in ("attribue", "infructueux", "annule", "replaced"):
            continue
        outcome = await DossierFollowupService.resolve_dossier_outcome(
            session=session,
            portal_id=int(pid),
            force_live=force_live,
            bid_amount_mad=it.get("bid_amount_mad"),
        )
        checked += 1
        if outcome.get("status") in ("attribue", "infructueux", "annule", "replaced"):
            resolved += 1
    return {
        "success": True,
        "checked_count": checked,
        "resolved_count": resolved,
        "message": f"Suivi vérifié : {checked} dossier(s) analysé(s), {resolved} résultat(s) / annulation(s) détecté(s).",
    }

