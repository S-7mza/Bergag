"""Workspace control & recall tools for Mostachar AI (Chat + Live Voice).

Tools:
- `switch_sector_profile`: Switch the active sector profile (validates `allowed_profiles`,
  updates `AgentThread.active_profile_slug`, and emits a `switch_sector` UI action so the
  drawer dropdown, navbar, feed, and Live Voice stay in sync).
- `get_pipeline_overview`: Read-only summary of the tenant's active CRM pipeline dossiers
  (stage counts, urgent deadlines, bid amounts, notes).
- `get_recent_activity`: Read-only cross-device workspace trail recall (recently viewed/worked
  BDC/AO dossiers with their latest steps).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from src.core.tenant_context import use_tenant_context
from src.models.agent import AgentThread
from src.models.profile import CompanyProfile

logger = logging.getLogger(__name__)


class _StrictArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SwitchSectorProfileArgs(_StrictArgs):
    sector: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description="Target sector profile slug or display name (e.g. 'btp', 'informatique', 'medical', or exact profile slug).",
    )


class GetPipelineOverviewArgs(_StrictArgs):
    stage: Optional[str] = Field(
        default=None,
        pattern="^(shortlisted|in_preparation|bidded|won|lost|rejected)$",
        description="Optional stage filter. Omit to return summary across all stages.",
    )
    limit: int = Field(default=10, ge=1, le=25)


class GetRecentActivityArgs(_StrictArgs):
    query: Optional[str] = Field(default=None, max_length=120, description="Optional keyword/reference filter.")
    source_type: Optional[str] = Field(default=None, pattern="^(bdc|ao)$")
    only_with_actions: bool = Field(default=False, description="True to list only tenders with real actions (analysis, prep, pipeline).")
    limit: int = Field(default=8, ge=1, le=20)


def _norm_txt(val: str) -> str:
    return re.sub(r"[^a-z0-9\u0600-\u06ff]+", " ", (val or "").lower()).strip()


def _match_profile(
    profiles: List[Any],
    query: str,
) -> Optional[Any]:
    q_raw = (query or "").strip().lower()
    q_norm = _norm_txt(q_raw)
    if not q_norm:
        return None
    # 1. Exact slug or exact name
    for p in profiles:
        slug = (getattr(p, "profile_slug", None) or "").strip().lower()
        name = (getattr(p, "profile_name", None) or "").strip().lower()
        if q_raw == slug or q_raw == name:
            return p
    # 2. Substring match on normalized slug/name
    scored: List[tuple[int, Any]] = []
    q_tokens = set(q_norm.split())
    for p in profiles:
        slug = _norm_txt(getattr(p, "profile_slug", None) or "")
        name = _norm_txt(getattr(p, "profile_name", None) or "")
        hay = f"{slug} {name}".strip()
        if not hay:
            continue
        score = 0
        if q_norm in slug or q_norm in name:
            score += 10
        overlap = len(q_tokens & set(hay.split()))
        if overlap:
            score += overlap * 3
        if score > 0:
            scored.append((score, p))
    if not scored:
        return None
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[0][1]


async def tool_switch_sector_profile(ctx: Any, args: SwitchSectorProfileArgs) -> Dict[str, Any]:
    """Switch the active company sector profile for the chat, Live Voice, and app UI."""
    allowed = list(getattr(ctx, "allowed_profiles", None) or ["*"])
    allow_all = "*" in allowed
    rows = (
        await ctx.session.execute(
            select(CompanyProfile).where(
                CompanyProfile.tenant_id == ctx.tenant_id,
                CompanyProfile.is_active.is_(True),
            )
        )
    ).scalars().all()
    permitted = [
        p
        for p in rows
        if allow_all or ((getattr(p, "profile_slug", None) or getattr(p, "profile_name", "")) in allowed)
    ]
    if not permitted:
        return {
            "ok": False,
            "error": "Aucun profil secteur actif autorisé pour cet utilisateur.",
            "available_profiles": [],
        }

    target = _match_profile(permitted, args.sector)
    if target is None:
        return {
            "ok": False,
            "error": f"Secteur introuvable ou non autorisé : « {args.sector} ».",
            "available_profiles": [
                {"slug": p.profile_slug or p.profile_name, "name": p.profile_name}
                for p in permitted
            ],
        }

    slug = str(target.profile_slug or target.profile_name).strip()
    display_name = str(target.profile_name or slug).strip()
    prev_slug = getattr(ctx, "active_profile_slug", None)

    ctx.active_profile_slug = slug
    if getattr(ctx, "thread_id", None) is not None:
        t_row = (
            await ctx.session.execute(
                select(AgentThread).where(
                    AgentThread.id == ctx.thread_id,
                    AgentThread.tenant_id == ctx.tenant_id,
                )
            )
        ).scalar_one_or_none()
        if t_row is not None:
            t_row.active_profile_slug = slug

    ctx.pending_ui_actions.append({
        "type": "switch_sector",
        "profile_slug": slug,
        "profile_name": display_name,
        "label": f"Secteur activé : {display_name}",
    })
    return {
        "ok": True,
        "previous_profile_slug": prev_slug,
        "active_profile_slug": slug,
        "active_profile_name": display_name,
        "available_profiles": [
            {"slug": p.profile_slug or p.profile_name, "name": p.profile_name}
            for p in permitted
        ],
    }


async def tool_get_pipeline_overview(ctx: Any, args: GetPipelineOverviewArgs) -> Dict[str, Any]:
    """Return read-only counts and urgent items from the tenant's CRM pipeline (Mes Dossiers)."""
    from src.engine.pipeline_manager import pipeline_manager

    with use_tenant_context(ctx.tenant_id):
        all_items = await pipeline_manager.get_pipeline_items(session=ctx.session, action_filter=None)

    stage_counts: Dict[str, int] = {}
    for it in all_items:
        st = str(it.get("action") or "unknown")
        stage_counts[st] = stage_counts.get(st, 0) + 1

    filtered = (
        [it for it in all_items if str(it.get("action") or "") == args.stage]
        if args.stage
        else list(all_items)
    )
    # Sort active items with earliest deadline first
    filtered.sort(key=lambda x: str(x.get("deadline") or x.get("deadline_at") or "9999-12-31"))

    compact: List[Dict[str, Any]] = []
    for it in filtered[: args.limit]:
        pid = it.get("portal_id")
        compact.append({
            "portal_id": pid,
            "reference": it.get("reference") or it.get("tender_ref"),
            "title": str(it.get("title") or it.get("objet") or "")[:120],
            "buyer": str(it.get("buyer") or it.get("buyer_name") or "")[:80],
            "stage": it.get("action"),
            "source_type": it.get("source_type") or "bdc",
            "deadline": it.get("deadline") or it.get("deadline_at"),
            "bid_amount_mad": it.get("bid_amount_mad"),
            "url": f"/avis/{pid}" if pid else "/pipeline",
        })

    ref = "pipeline:overview"
    ctx.retrieved_source_refs.add(ref)
    ctx.collected_citations.append({
        "source_type": "evidence",
        "source_ref": ref,
        "page_or_article": "Mes Dossiers (Pipeline)",
        "excerpt_preview": f"{len(all_items)} dossier(s) suivi(s) — {stage_counts}",
        "verification_status": "VERIFIED",
        "verified": True,
    })
    return {
        "ok": True,
        "total_tracked": len(all_items),
        "stage_counts": stage_counts,
        "filter_stage": args.stage,
        "items": compact,
        "pipeline_url": "/pipeline",
    }


async def tool_get_recent_activity(ctx: Any, args: GetRecentActivityArgs) -> Dict[str, Any]:
    """Return recently viewed or worked BDC/AO dossiers from the cross-device workspace trail."""
    from src.services.workspace_activity import get_recent_workspace_tenders

    data = await get_recent_workspace_tenders(
        ctx.session,
        tenant_id=ctx.tenant_id,
        limit=args.limit,
        only_with_actions=args.only_with_actions,
        source_type=args.source_type,
        search=args.query,
    )
    items = list(data.get("items") or []) if isinstance(data, dict) else []
    compact: List[Dict[str, Any]] = []
    for it in items[: args.limit]:
        pid = it.get("portal_id")
        compact.append({
            "portal_id": pid,
            "reference": it.get("reference"),
            "title": str(it.get("title") or "")[:120],
            "source_type": it.get("source_type") or "bdc",
            "last_step": it.get("last_step") or it.get("last_event_type"),
            "last_at": it.get("last_at") or it.get("updated_at"),
            "url": it.get("last_step_url") or (f"/avis/{pid}" if pid else "/app"),
        })

    ref = "workspace:recent"
    ctx.retrieved_source_refs.add(ref)
    return {
        "ok": True,
        "count": len(compact),
        "items": compact,
    }
