import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from src.api.auth import User, require_role
from src.core.redis_bus import get_job_status, list_active_jobs

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/jobs", tags=["Background Jobs"])

_TASK_META: Dict[str, Dict[str, str]] = {
    "task_sync_ai_db": {"title": "Diagnostic IA Base de Données", "icon": "🤖", "action_url": "/"},
    "task_recalculate_scores": {"title": "Recalcul des scores (BDC & AO)", "icon": "🔄", "action_url": "/"},
    "task_run_bdc_active_sync": {"title": "Ingestion BDC Actifs", "icon": "📥", "action_url": "/admin/ingestion"},
    "task_run_bdc_historical": {"title": "Ingestion Historique BDC", "icon": "📜", "action_url": "/admin/ingestion"},
    "task_run_ingestion_batch": {"title": "Batch d'Ingestion BDC", "icon": "⚙️", "action_url": "/admin/ingestion"},
    "task_run_ao_sync": {"title": "Synchronisation Appels d'Offres", "icon": "🏛️", "action_url": "/admin/ingestion"},
    "task_run_awards_sync": {"title": "Synchronisation Attributions BDC", "icon": "🏆", "action_url": "/admin/ingestion"},
    "task_backfill_ao_awards": {"title": "Rattrapage Attributions AO", "icon": "🏆", "action_url": "/admin/ingestion"},
    "task_drain_retry_queue": {"title": "Rattrapage File d'Attente", "icon": "🔁", "action_url": "/admin/ingestion"},
    "task_attachment_fetch_and_extract": {"title": "Extraction Pièces Jointes", "icon": "📦", "action_url": "/"},
    "task_warm_linked_documents": {"title": "Pré-chargement PDF liés (BDC/Avis)", "icon": "📄", "action_url": "/app"},
}


def _infer_task_meta(job: Dict[str, Any]) -> Dict[str, str]:
    res = job.get("result") if isinstance(job.get("result"), dict) else {}
    tname = str(job.get("task_name") or res.get("task_name") or "")
    if tname in _TASK_META:
        return _TASK_META[tname]
    msg = str(job.get("message") or "").lower()
    if "diagnostic ia" in msg:
        return _TASK_META["task_sync_ai_db"]
    if "pré-chargement pdf" in msg or "pdf liés" in msg:
        return _TASK_META["task_warm_linked_documents"]
    if "recalcul" in msg or "calcul bdc" in msg or "calcul ao" in msg or "score" in msg:
        return _TASK_META["task_recalculate_scores"]
    if "synchronisation profil" in msg or ("profil" in msg and "sync" in msg):
        return {"title": "Synchronisation Profils", "icon": "🎯", "action_url": "/admin/ingestion"}
    if "ao" in msg and "attribution" in msg:
        return _TASK_META["task_backfill_ao_awards"]
    if "attribution" in msg or "awards" in msg:
        return _TASK_META["task_run_awards_sync"]
    if "appel" in msg or "ao" in msg:
        return _TASK_META["task_run_ao_sync"]
    if "historique" in msg or "batch" in msg or "ingestion" in msg:
        return _TASK_META["task_run_ingestion_batch"]
    return {"title": "Tâche en arrière-plan", "icon": "⚡", "action_url": "/"}


@router.get("/linked-docs/{portal_id}")
async def read_linked_docs_progress(
    portal_id: int,
    user: User = Depends(require_role(["admin", "analyst", "viewer"])),
) -> Dict[str, Any]:
    """Per-linked-tender document warming progress (`ready/total`, `dead_link`, `waf_paused`)."""
    from src.database.session import async_session_factory
    from src.engine.linked_doc_warmer import get_linked_docs_progress

    async with async_session_factory() as session:
        return await get_linked_docs_progress(session, int(portal_id))


@router.get("/active")
async def read_active_jobs(
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """
    Global active-job discovery endpoint for the unified Centre d'Actions.
    Returns all queued/in-progress ARQ/async jobs plus any live ingestion/sync state.
    """
    active_jobs = await list_active_jobs(
        tenant_id=user.tenant_id,
        is_platform_admin=bool(getattr(user, "is_platform_admin", False)),
    )
    items: List[Dict[str, Any]] = []
    seen_ids = set()

    is_plat_admin = bool(getattr(user, "is_platform_admin", False))
    for j in active_jobs:
        jid = str(j.get("job_id") or "")
        if not jid or jid in seen_ids:
            continue
        seen_ids.add(jid)
        meta = _infer_task_meta(j)
        if not is_plat_admin and str(meta.get("action_url") or "").startswith(("/admin/ingestion", "/admin/crawler", "/admin/platform")):
            continue
        res = j.get("result") if isinstance(j.get("result"), dict) else {}
        items.append({
            "id": f"srv_{jid}",
            "kind": "server",
            "job_id": jid,
            "title": meta["title"],
            "icon": meta["icon"],
            "action_url": meta["action_url"],
            "status": j.get("status", "in_progress"),
            "progress": int(job_get_prog) if (job_get_prog := j.get("progress")) is not None else 0,
            "message": str(j.get("message") or "Traitement en cours..."),
            "steps": res.get("steps") or [],
        })

    # Global BDC/AO live ingestion telemetry is visible strictly to Platform Admins
    if not getattr(user, "is_platform_admin", False):
        return {"count": len(items), "jobs": items}
    try:
        from src.core.redis_bus import get_live_ingestion_state
        from src.engine.batch_manager import batch_manager

        bdc_live = await get_live_ingestion_state("bdc")
        ab = getattr(batch_manager, "active_batch", None)
        d = bdc_live if (isinstance(bdc_live, dict) and bdc_live.get("status") in ("in_progress", "resuming", "running")) else (
            ab.to_dict() if (ab is not None and getattr(ab, "status", "") in ("in_progress", "resuming")) else None
        )
        if d is not None:
            pct = max(2, min(99, int(round(float(d.get("progress_pct") or 0)))))
            if not any("ingestion" in (it.get("action_url") or "") and "bdc" in (it.get("id") or "").lower() for it in items):
                items.append({
                    "id": f"live_batch_{d.get('batch_id', 'bdc')}",
                    "kind": "server_live",
                    "job_id": "",
                    "title": f"Ingestion BDC ({d.get('batch_id', '')})",
                    "icon": "📥",
                    "action_url": "/admin/ingestion",
                    "status": "in_progress",
                    "progress": pct,
                    "message": str(d.get("current_step") or d.get("current_phase") or "Ingestion BDC en cours..."),
                    "steps": [],
                })
    except Exception:
        pass

    try:
        from src.core.redis_bus import get_live_ingestion_state
        from src.ingestion.ao.pipeline import ao_ingestion_manager

        ao_live = await get_live_ingestion_state("ao")
        ao_d = ao_live if (isinstance(ao_live, dict) and ao_live.get("status") in ("in_progress", "resuming", "running")) else (
            dict(ao_ingestion_manager.current_run) if (ao_ingestion_manager.is_running and ao_ingestion_manager.current_run) else None
        )
        if ao_d is not None:
            pct = max(2, min(99, int(round(float(ao_d.get("progress_pct") or 0)))))
            items.append({
                "id": f"live_ao_{ao_d.get('batch_id', 'ao')}",
                "kind": "server_live",
                "job_id": "",
                "title": f"Sync AO ({ao_d.get('batch_id', '')})",
                "icon": "🏛️",
                "action_url": "/admin/ingestion",
                "status": "in_progress",
                "progress": pct,
                "message": str(ao_d.get("current_step") or ao_d.get("phase_label") or ao_d.get("current_item") or "Sync AO en cours..."),
                "steps": [],
            })
    except Exception:
        pass

    try:
        from src.api.routes.awards_ingestion import get_awards_sync_state
        aw = await get_awards_sync_state()
        if isinstance(aw, dict) and aw.get("is_running"):
            aj = aw.get("active_job") or {}
            items.append({
                "id": "live_awards_sync",
                "kind": "server_live",
                "job_id": "",
                "title": "Synchronisation Attributions",
                "icon": "🏆",
                "action_url": "/admin/ingestion",
                "status": "in_progress",
                "progress": int(aj.get("progress_pct") or aw.get("progress") or 40),
                "message": str(aj.get("current_step") or aw.get("message") or "Synchronisation des attributions en cours..."),
                "steps": [],
            })
    except Exception:
        pass

    return {"jobs": items, "count": len(items)}


@router.get("/{job_id}")
async def read_job_status(
    job_id: str,
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Returns real-time status & progress of an offloaded ARQ/async background job."""
    job = await get_job_status(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' introuvable ou expiré.")
    job_tenant_id = job.get("tenant_id")
    if job_tenant_id and not user.is_platform_admin and str(job_tenant_id) != str(user.tenant_id or ""):
        raise HTTPException(status_code=403, detail="Accès refusé à cette tâche.")
    return job


@router.get("/{job_id}/partial", response_class=HTMLResponse)
async def read_job_status_partial(
    job_id: str,
    request: Request,
    user: User = Depends(require_role(["admin", "analyst"])),
):
    """HTMX polling partial returning a compact status badge and stopping poll when complete/failed."""
    job = await get_job_status(job_id)
    if not job:
        return HTMLResponse(
            '<span class="text-xs text-slate-400">Tâche expirée</span>',
            status_code=200,
        )
    job_tenant_id = job.get("tenant_id")
    if job_tenant_id and not user.is_platform_admin and str(job_tenant_id) != str(user.tenant_id or ""):
        raise HTTPException(status_code=403, detail="Accès refusé à cette tâche.")
    status = job.get("status", "queued")
    pct = int(job.get("progress", 0))
    msg = str(job.get("message") or status)
    is_done = status in ("complete", "failed")
    color = "text-emerald-300 border-emerald-500/40 bg-emerald-500/10" if status == "complete" else (
        "text-rose-300 border-rose-500/40 bg-rose-500/10" if status == "failed"
        else "text-amber-300 border-amber-500/40 bg-amber-500/10"
    )
    poll_attrs = "" if is_done else f'hx-get="/api/jobs/{job_id}/partial" hx-trigger="every 2s" hx-swap="outerHTML"'
    html = (
        f'<div {poll_attrs} class="inline-flex items-center gap-2 px-3 py-1 rounded-lg border text-xs font-medium {color}">'
        f'<span>{msg}</span><span class="font-mono">{pct}%</span>'
        f'</div>'
    )
    return HTMLResponse(content=html, status_code=200)
