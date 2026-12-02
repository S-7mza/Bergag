import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from src.api.auth import User, get_current_user
from src.core.redis_bus import get_job_status

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/jobs", tags=["Background Jobs"])


@router.get("/{job_id}")
async def read_job_status(
    job_id: str,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Returns real-time status & progress of an offloaded ARQ/async background job."""
    job = await get_job_status(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' introuvable ou expiré.")
    return job


@router.get("/{job_id}/partial", response_class=HTMLResponse)
async def read_job_status_partial(
    job_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    """HTMX polling partial returning a compact status badge and stopping poll when complete/failed."""
    job = await get_job_status(job_id)
    if not job:
        return HTMLResponse(
            '<span class="text-xs text-slate-400">Tâche expirée</span>',
            status_code=200,
        )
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
