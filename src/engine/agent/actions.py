"""Server-side action proposal, confirmation, idempotent apply, and undo service (Mostachar AI).

Rules:
- LLM may propose actions via tools; it NEVER has a tool to confirm/apply them.
- `spoken_summary` is built DETERMINISTICALLY from the diff via per-kind, per-language templates.
- `readback_hash = sha256(canonical_json(payload))`.
- Only ONE open proposal (`proposed` | `spoken`) per thread; a new proposal supersedes the old (`expired`).
- `apply()` is idempotent and transactional, saving `before_snapshot_json` for `undo()` (risk_tier <= 2 only).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
import uuid

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.engine.agent.voice_confirm import spell_digits_grouped
from src.models.agent import AgentAction
from src.models.preparation import TenderPreparation
from src.models.tender import AoDetail, Tender

logger = logging.getLogger(__name__)

PROPOSAL_TTL_SECONDS = 120
OPEN_STATUSES = ("proposed", "spoken")


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def compute_readback_hash(payload: Dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _format_amount_spoken(val: Any, lang: str = "fr") -> str:
    try:
        n = float(val)
    except (TypeError, ValueError):
        return str(val)
    grouped = f"{n:,.2f}".replace(",", " ").replace(".00", "")
    if lang.startswith("en"):
        return f"{grouped} dirhams excluding tax"
    if lang.startswith("ar"):
        return f"{grouped} درهم دون احتساب الضريبة"
    if lang.startswith("dar"):
        return f"{grouped} derhem hors taxe"
    return f"{grouped} dirhams hors taxe"


def build_spoken_summary(kind: str, diff: Dict[str, Any], lang: str = "fr") -> str:
    """Deterministically build a short, LLM-free readback sentence from the structured diff."""
    l = (lang or "fr").strip().lower()
    if kind == "update_company_field":
        fld = str(diff.get("field") or "champ")
        val = str(diff.get("new_value") or "")
        spoken_val = spell_digits_grouped(val) if fld.lower() in ("ice", "rc", "cnss", "identifiant_fiscal", "rib", "patente") else val
        if l.startswith("en"):
            return f"Save company profile field {fld} as {spoken_val}."
        if l.startswith("ar") or l.startswith("dar"):
            return f"حفظ {fld} في ملف الشركة بالقيمة {spoken_val}."
        return f"Enregistrer {fld} dans le profil entreprise avec la valeur {spoken_val}."
    if kind == "set_decision":
        dec = str(diff.get("decision") or "")
        rsn = str(diff.get("reason") or "")
        return f"Enregistrer votre décision « {dec} »" + (f" ({rsn})." if rsn else ".")
    if kind == "update_checklist":
        item = str(diff.get("item") or "point")
        done = "terminé" if diff.get("done") else "à faire"
        return f"Mettre « {item} » comme {done} dans la checklist."
    if kind == "set_reminder":
        txt = str(diff.get("text") or "rappel")
        wh = str(diff.get("when") or "24h avant clôture")
        return f"Programmer un rappel le {wh} : {txt}."
    if kind == "cancel_reminder":
        cnt = int(diff.get("count") or 1)
        pid = diff.get("portal_id")
        return f"Annuler {cnt} rappel(s) programmé(s)" + (f" sur le dossier #{pid}." if pid else ".")
    if kind == "watch_entity":
        lbl = str(diff.get("entity_label") or diff.get("entity_key") or "entité")
        act = str(diff.get("action") or "follow")
        etype = str(diff.get("entity_type") or "tender")
        etype_lbl = {"tender": "la consultation", "buyer": "l'acheteur", "competitor": "le concurrent"}.get(etype, etype)
        if act == "unfollow":
            return f"Arrêter la surveillance de {etype_lbl} « {lbl} »."
        if act == "mute":
            return f"Mettre en sourdine les alertes sur {etype_lbl} « {lbl} »."
        return f"Activer la surveillance et les alertes sur {etype_lbl} « {lbl} »."
    if kind == "create_notification_rule":
        nm = str(diff.get("name") or "Nouvelle alerte")
        kws = ", ".join(str(k) for k in (diff.get("include_keywords") or [])[:4])
        return f"Créer la règle d'alerte « {nm} »" + (f" (mots-clés : {kws})." if kws else ".")
    if kind == "update_notification_prefs":
        return "Mettre à jour vos préférences de notifications (canaux / horaires silencieux)."
    if kind == "update_pricing":
        if diff.get("total_ht_after") is not None or any(
            isinstance(ch, dict) and ch.get("before") is not None for ch in (diff.get("lines") or {}).values()
        ):
            from src.engine.agent.pricing_voice import build_pricing_impact_summary
            lchanges = [
                {
                    "line_no": lno,
                    "before": ch.get("before") if isinstance(ch, dict) else None,
                    "after": ch.get("after") if isinstance(ch, dict) else ch,
                }
                for lno, ch in sorted((diff.get("lines") or {}).items(), key=lambda kv: str(kv[0]))
            ]
            if l.startswith("fr") or not l:
                return build_pricing_impact_summary(
                    line_changes=lchanges,
                    margin_before=diff.get("margin_before_pct"),
                    margin_after=diff.get("margin_after_pct"),
                    total_ht_after=diff.get("total_ht_after"),
                    lang=l,
                )
        parts: List[str] = []
        for lno, change in sorted((diff.get("lines") or {}).items(), key=lambda kv: str(kv[0])):
            new_val = change.get("after") if isinstance(change, dict) else change
            amt = _format_amount_spoken(new_val, l)
            if l.startswith("en"):
                parts.append(f"line {lno} to {amt}")
            elif l.startswith("ar"):
                parts.append(f"السطر {lno} إلى {amt}")
            elif l.startswith("dar"):
                parts.append(f"ligne {lno} b {amt}")
            else:
                parts.append(f"ligne {lno} à {amt}")
        if diff.get("logistics_cost_mad") is not None:
            new_log = diff["logistics_cost_mad"].get("after") if isinstance(diff["logistics_cost_mad"], dict) else diff["logistics_cost_mad"]
            amt = _format_amount_spoken(new_log, l)
            parts.append(f"logistique à {amt}" if not l.startswith("en") else f"logistics to {amt}")
        if diff.get("target_margin_pct") is not None:
            new_mg = diff["target_margin_pct"].get("after") if isinstance(diff["target_margin_pct"], dict) else diff["target_margin_pct"]
            parts.append(f"marge cible à {float(new_mg):g} pour cent" if not l.startswith("en") else f"target margin to {float(new_mg):g} percent")
        if diff.get("tva_rate") is not None:
            new_tv = diff["tva_rate"].get("after") if isinstance(diff["tva_rate"], dict) else diff["tva_rate"]
            parts.append(f"TVA à {float(new_tv):g} pour cent" if not l.startswith("en") else f"VAT to {float(new_tv):g} percent")
        if diff.get("ice"):
            sp = spell_digits_grouped(diff["ice"].get("after") if isinstance(diff["ice"], dict) else diff["ice"])
            parts.append(f"ICE {sp}")
        joined = ", ".join(parts) or "chiffrage mis à jour"
        if l.startswith("en"):
            return f"I propose updating {joined}."
        if l.startswith("ar"):
            return f"أقترح تعديل {joined}."
        if l.startswith("dar"):
            return f"Kan9tare7 nbeddel {joined}."
        return f"Je propose de passer {joined}."

    if l.startswith("en"):
        return f"I propose action {kind}."
    if l.startswith("ar"):
        return f"أقترح تنفيذ الإجراء {kind}."
    return f"Je propose l'action {kind}."


def _risk_tier_for_kind(kind: str, payload: Dict[str, Any]) -> int:
    if kind in ("update_pricing", "update_company_field", "set_decision"):
        return 2
    if kind in ("delete_item", "send_email", "submit_bid"):
        return 3
    return 1


async def _apply_update_pricing_handler(
    session: AsyncSession,
    action: AgentAction,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Server-side atomic handler for `update_pricing` (same TenderPreparation row read by UI & exports)."""
    from src.core.tenant_context import parse_tenant_uuid, use_tenant_context
    from src.engine.bid_prep import build_initial_preparation, save_prep_fallback, sync_pricing_override_to_sourcing

    payload = dict(action.payload_json or {})
    pid = int(payload["portal_id"])
    tid = parse_tenant_uuid(action.tenant_id)

    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tid,
                TenderPreparation.portal_id == pid,
            )
        )
    ).scalar_one_or_none()

    if prep is None:
        tender = (
            await session.execute(
                select(Tender)
                .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
                .where(Tender.portal_id == pid)
            )
        ).scalar_one_or_none()
        ao_row = (await session.execute(select(AoDetail).where(AoDetail.tender_id == pid))).scalar_one_or_none()
        if tender is None:
            raise ValueError(f"Consultation #{pid} introuvable.")
        init_p = build_initial_preparation(tender=tender, ao_detail=ao_row, dce_text_blob="")
        prep = TenderPreparation(
            tenant_id=tid,
            portal_id=pid,
            source_type=(getattr(tender, "source_type", "bdc") or "bdc").lower(),
            checklist=init_p.get("checklist") or [],
            sourcing_items=init_p.get("sourcing_items") or [],
            profiles_needed=init_p.get("profiles_needed") or [],
            equipment_needed=init_p.get("equipment_needed") or [],
            analysis_meta=dict(init_p.get("analysis_meta") or {}),
            notes=init_p.get("notes") or "",
            updated_by="agent_action",
        )
        session.add(prep)
        await session.flush()

    before_snapshot = {
        "portal_id": pid,
        "sourcing_items": list(prep.sourcing_items or []),
        "analysis_meta": dict(prep.analysis_meta or {}),
    }

    meta = dict(prep.analysis_meta or {})
    ov = dict(meta.get("pricing_override") or {})
    line_costs = {str(k): v for k, v in (ov.get("line_costs_ht") or {}).items()}
    for k, v in (payload.get("line_costs_ht") or {}).items():
        if v is not None:
            line_costs[str(k)] = round(float(v), 2)
    ov["line_costs_ht"] = line_costs
    if isinstance(payload.get("line_evidence"), dict) and payload["line_evidence"]:
        ev_map = {str(k): dict(v) for k, v in (ov.get("line_evidence") or {}).items() if isinstance(v, dict)}
        for k, v in payload["line_evidence"].items():
            if isinstance(v, dict):
                ev_map[str(k)] = dict(v)
        ov["line_evidence"] = ev_map
    if isinstance(payload.get("cost_components_ht"), dict) and payload["cost_components_ht"]:
        comp_map = {str(k): float(v) for k, v in (ov.get("cost_components_ht") or {}).items() if v is not None}
        for k, v in payload["cost_components_ht"].items():
            if v is not None:
                comp_map[str(k)] = round(max(0.0, float(v)), 2)
        ov["cost_components_ht"] = comp_map
        ov["logistics_cost_mad"] = round(sum(comp_map.values()), 2)
    elif payload.get("logistics_cost_mad") is not None:
        ov["logistics_cost_mad"] = round(float(payload["logistics_cost_mad"]), 2)
    if payload.get("target_margin_pct") is not None:
        ov["target_margin_pct"] = round(float(payload["target_margin_pct"]), 2)
    if payload.get("margin_basis"):
        from src.engine.pricing_math import normalize_margin_basis
        ov["margin_basis"] = normalize_margin_basis(payload["margin_basis"])
    if payload.get("tva_rate") is not None:
        ov["tva_rate"] = round(float(payload["tva_rate"]), 2)
    ov["source"] = "agent_confirmed"
    meta["pricing_override"] = ov

    prep.analysis_meta = meta
    prep.sourcing_items = sync_pricing_override_to_sourcing(prep.sourcing_items or [], ov)
    prep.updated_by = "agent_action"
    await session.flush()

    try:
        with use_tenant_context(tid):
            save_prep_fallback(pid, {
                "portal_id": pid,
                "source_type": prep.source_type,
                "checklist": prep.checklist,
                "sourcing_items": prep.sourcing_items,
                "profiles_needed": prep.profiles_needed,
                "equipment_needed": prep.equipment_needed,
                "analysis_meta": meta,
                "notes": prep.notes or "",
            })
    except Exception:
        pass

    return before_snapshot, {"portal_id": pid, "pricing_override": ov}


async def _undo_update_pricing_handler(
    session: AsyncSession,
    action: AgentAction,
) -> Dict[str, Any]:
    from src.core.tenant_context import parse_tenant_uuid, use_tenant_context
    from src.engine.bid_prep import save_prep_fallback

    snap = dict(action.before_snapshot_json or {})
    pid = int(snap["portal_id"])
    tid = parse_tenant_uuid(action.tenant_id)
    prep = (
        await session.execute(
            select(TenderPreparation).where(
                TenderPreparation.tenant_id == tid,
                TenderPreparation.portal_id == pid,
            )
        )
    ).scalar_one_or_none()
    if prep is None:
        raise ValueError(f"Préparation introuvable pour #{pid}.")
    prep.sourcing_items = list(snap.get("sourcing_items") or [])
    prep.analysis_meta = dict(snap.get("analysis_meta") or {})
    prep.updated_by = "agent_undo"
    await session.flush()
    try:
        with use_tenant_context(tid):
            save_prep_fallback(pid, {
                "portal_id": pid,
                "source_type": prep.source_type,
                "checklist": prep.checklist,
                "sourcing_items": prep.sourcing_items,
                "profiles_needed": prep.profiles_needed,
                "equipment_needed": prep.equipment_needed,
                "analysis_meta": prep.analysis_meta,
                "notes": prep.notes or "",
            })
    except Exception:
        pass
    return {"portal_id": pid, "restored": True}


async def _apply_update_company_field_handler(
    session: AsyncSession, action: AgentAction
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    from src.engine.agent.doc_session import apply_company_field_update

    payload = action.payload_json or {}
    return await apply_company_field_update(
        session,
        tenant_id=action.tenant_id,
        field=str(payload.get("field") or ""),
        value=payload.get("value"),
    )


async def _undo_update_company_field_handler(
    session: AsyncSession, action: AgentAction
) -> Dict[str, Any]:
    from src.engine.agent.doc_session import undo_company_field_update

    return await undo_company_field_update(
        session,
        tenant_id=action.tenant_id,
        before_snapshot=dict(action.before_snapshot_json or {}),
    )


async def _apply_set_decision_handler(session: AsyncSession, action: AgentAction) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    from src.engine.agent.submission_audit import apply_set_decision

    p = action.payload_json or {}
    return await apply_set_decision(
        session,
        tenant_id=action.tenant_id,
        portal_id=int(p.get("portal_id") or 0),
        user_id=action.user_id,
        decision=str(p.get("decision") or ""),
        reason=str(p.get("reason") or ""),
        suggested_decision=p.get("suggested_decision"),
        suggested_confidence=p.get("suggested_confidence"),
    )


async def _undo_set_decision_handler(session: AsyncSession, action: AgentAction) -> Dict[str, Any]:
    from src.engine.agent.submission_audit import undo_set_decision

    return await undo_set_decision(session, before_snapshot=dict(action.before_snapshot_json or {}))


async def _apply_update_checklist_handler(session: AsyncSession, action: AgentAction) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    from src.engine.agent.submission_audit import apply_update_checklist

    p = action.payload_json or {}
    return await apply_update_checklist(
        session,
        tenant_id=action.tenant_id,
        portal_id=int(p.get("portal_id") or 0),
        item=str(p.get("item") or ""),
        done=bool(p.get("done", True)),
    )


async def _undo_update_checklist_handler(session: AsyncSession, action: AgentAction) -> Dict[str, Any]:
    from src.engine.agent.submission_audit import undo_update_checklist

    return await undo_update_checklist(session, tenant_id=action.tenant_id, before_snapshot=dict(action.before_snapshot_json or {}))


async def _apply_set_reminder_handler(session: AsyncSession, action: AgentAction) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    from src.engine.agent.submission_audit import apply_set_reminder

    p = action.payload_json or {}
    return await apply_set_reminder(
        session,
        tenant_id=action.tenant_id,
        portal_id=int(p.get("portal_id") or 0),
        user_id=action.user_id,
        when=p.get("when"),
        text=str(p.get("text") or ""),
        deadline_at=p.get("deadline_at"),
        offset_days=p.get("offset_days"),
        offset_hours=p.get("offset_hours"),
        document_type_code=p.get("document_type_code"),
    )


async def _undo_set_reminder_handler(session: AsyncSession, action: AgentAction) -> Dict[str, Any]:
    from src.engine.agent.submission_audit import undo_set_reminder

    return await undo_set_reminder(session, before_snapshot=dict(action.before_snapshot_json or {}))


async def _apply_cancel_reminder_handler(session: AsyncSession, action: AgentAction) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    from src.engine.agent.notification_tools import apply_cancel_reminder

    p = action.payload_json or {}
    return await apply_cancel_reminder(
        session,
        tenant_id=action.tenant_id,
        reminder_id=p.get("reminder_id"),
        portal_id=p.get("portal_id"),
    )


async def _undo_cancel_reminder_handler(session: AsyncSession, action: AgentAction) -> Dict[str, Any]:
    from src.engine.agent.notification_tools import undo_cancel_reminder

    return await undo_cancel_reminder(session, before_snapshot=dict(action.before_snapshot_json or {}))


async def _apply_watch_entity_handler(session: AsyncSession, action: AgentAction) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    from src.engine.agent.notification_tools import apply_watch_entity

    p = action.payload_json or {}
    return await apply_watch_entity(
        session,
        tenant_id=action.tenant_id,
        user_id=action.user_id,
        entity_type=str(p.get("entity_type") or "tender"),
        entity_key=str(p.get("entity_key") or ""),
        entity_label=p.get("entity_label"),
        watch_action=str(p.get("action") or "follow"),
    )


async def _undo_watch_entity_handler(session: AsyncSession, action: AgentAction) -> Dict[str, Any]:
    from src.engine.agent.notification_tools import undo_watch_entity

    return await undo_watch_entity(session, before_snapshot=dict(action.before_snapshot_json or {}))


async def _apply_create_notification_rule_handler(session: AsyncSession, action: AgentAction) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    from src.engine.agent.notification_tools import apply_create_notification_rule

    p = action.payload_json or {}
    return await apply_create_notification_rule(
        session,
        tenant_id=action.tenant_id,
        user_id=action.user_id,
        rule_payload=dict(p.get("rule_payload") or p),
    )


async def _undo_create_notification_rule_handler(session: AsyncSession, action: AgentAction) -> Dict[str, Any]:
    from src.engine.agent.notification_tools import undo_create_notification_rule

    return await undo_create_notification_rule(session, before_snapshot=dict(action.before_snapshot_json or {}))


async def _apply_update_notification_prefs_handler(session: AsyncSession, action: AgentAction) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    from src.engine.agent.notification_tools import apply_update_notification_prefs

    p = action.payload_json or {}
    return await apply_update_notification_prefs(
        session,
        tenant_id=action.tenant_id,
        user_id=action.user_id,
        updates=dict(p.get("updates") or p),
    )


async def _undo_update_notification_prefs_handler(session: AsyncSession, action: AgentAction) -> Dict[str, Any]:
    from src.engine.agent.notification_tools import undo_update_notification_prefs

    return await undo_update_notification_prefs(session, before_snapshot=dict(action.before_snapshot_json or {}))


ActionHandler = Callable[[AsyncSession, AgentAction], Awaitable[Tuple[Dict[str, Any], Dict[str, Any]]]]
ACTION_HANDLERS: Dict[str, ActionHandler] = {
    "update_pricing": _apply_update_pricing_handler,
    "update_company_field": _apply_update_company_field_handler,
    "set_decision": _apply_set_decision_handler,
    "update_checklist": _apply_update_checklist_handler,
    "set_reminder": _apply_set_reminder_handler,
    "cancel_reminder": _apply_cancel_reminder_handler,
    "watch_entity": _apply_watch_entity_handler,
    "create_notification_rule": _apply_create_notification_rule_handler,
    "update_notification_prefs": _apply_update_notification_prefs_handler,
}
UNDO_HANDLERS: Dict[str, Callable[[AsyncSession, AgentAction], Awaitable[Dict[str, Any]]]] = {
    "update_pricing": _undo_update_pricing_handler,
    "update_company_field": _undo_update_company_field_handler,
    "set_decision": _undo_set_decision_handler,
    "update_checklist": _undo_update_checklist_handler,
    "set_reminder": _undo_set_reminder_handler,
    "cancel_reminder": _undo_cancel_reminder_handler,
    "watch_entity": _undo_watch_entity_handler,
    "create_notification_rule": _undo_create_notification_rule_handler,
    "update_notification_prefs": _undo_update_notification_prefs_handler,
}


def serialize_action(action: AgentAction) -> Dict[str, Any]:
    return {
        "id": str(action.id),
        "thread_id": str(action.thread_id),
        "kind": action.kind,
        "risk_tier": int(action.risk_tier),
        "tier": int(action.risk_tier),
        "payload": action.payload_json,
        "diff": action.diff_json,
        "spoken_summary": action.spoken_summary,
        "readback_hash": action.readback_hash,
        "status": action.status,
        "expires_at": action.expires_at.isoformat() if action.expires_at else None,
        "spoken_at": action.spoken_at.isoformat() if action.spoken_at else None,
        "applied_at": action.applied_at.isoformat() if action.applied_at else None,
    }


async def create_proposal(
    session: AsyncSession,
    *,
    tenant_id: Any,
    thread_id: Any,
    user_id: Optional[Any],
    kind: str,
    payload: Dict[str, Any],
    diff: Dict[str, Any],
    lang: str = "fr",
    message_id: Optional[Any] = None,
    risk_tier: Optional[int] = None,
    ttl_seconds: int = PROPOSAL_TTL_SECONDS,
    idempotency_key: Optional[str] = None,
) -> AgentAction:
    """Create a single open proposal per thread (superseding any previous open one)."""
    now = datetime.now(timezone.utc)
    if idempotency_key:
        existing = (
            await session.execute(select(AgentAction).where(AgentAction.idempotency_key == idempotency_key))
        ).scalar_one_or_none()
        if existing is not None:
            return existing

    # Supersede any prior open proposal in this thread
    prior_open = (
        await session.execute(
            select(AgentAction).where(
                AgentAction.thread_id == thread_id,
                AgentAction.status.in_(OPEN_STATUSES),
            )
        )
    ).scalars().all()
    for p in prior_open:
        p.status = "expired"

    tier = int(risk_tier) if risk_tier is not None else _risk_tier_for_kind(kind, payload)
    readback_hash = compute_readback_hash(payload)
    spoken_summary = build_spoken_summary(kind, diff, lang=lang)

    action = AgentAction(
        tenant_id=tenant_id,
        thread_id=thread_id,
        message_id=message_id,
        user_id=user_id,
        kind=kind,
        risk_tier=tier,
        payload_json=payload,
        diff_json=diff,
        spoken_summary=spoken_summary,
        readback_hash=readback_hash,
        status="proposed",
        expires_at=now + timedelta(seconds=max(10, int(ttl_seconds))),
        idempotency_key=idempotency_key,
    )
    session.add(action)
    await session.flush()
    return action


async def get_open_proposal(
    session: AsyncSession,
    *,
    thread_id: Any,
    tenant_id: Optional[Any] = None,
) -> Optional[AgentAction]:
    stmt = (
        select(AgentAction)
        .where(
            AgentAction.thread_id == thread_id,
            AgentAction.status.in_(OPEN_STATUSES),
        )
        .order_by(desc(AgentAction.created_at))
        .limit(1)
    )
    if tenant_id is not None:
        stmt = stmt.where(AgentAction.tenant_id == tenant_id)
    action = (await session.execute(stmt)).scalar_one_or_none()
    if action is None:
        return None
    exp = action.expires_at
    if exp is not None:
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp <= datetime.now(timezone.utc):
            action.status = "expired"
            await session.flush()
            return None
    return action


async def mark_spoken(session: AsyncSession, action_id: Any) -> Optional[AgentAction]:
    action = (await session.execute(select(AgentAction).where(AgentAction.id == action_id))).scalar_one_or_none()
    if action is None or action.status not in OPEN_STATUSES:
        return action
    action.status = "spoken"
    action.spoken_at = datetime.now(timezone.utc)
    await session.flush()
    return action


async def apply_action(
    session: AsyncSession,
    action_id: Any,
    *,
    tenant_id: Optional[Any] = None,
    expected_readback_hash: Optional[str] = None,
    require_spoken: bool = False,
) -> Dict[str, Any]:
    """Idempotently execute a confirmed proposal inside the current DB transaction."""
    stmt = select(AgentAction).where(AgentAction.id == action_id)
    if tenant_id is not None:
        stmt = stmt.where(AgentAction.tenant_id == tenant_id)
    action = (await session.execute(stmt)).scalar_one_or_none()
    if action is None:
        return {"ok": False, "error": "not_found", "status": None}

    # Idempotent replay: already applied -> return success without re-executing
    if action.status == "applied":
        return {"ok": True, "replayed": True, "status": "applied", "action": serialize_action(action)}

    if action.status not in OPEN_STATUSES:
        return {"ok": False, "error": f"invalid_status:{action.status}", "status": action.status}

    now = datetime.now(timezone.utc)
    exp = action.expires_at
    if exp is not None:
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp <= now:
            action.status = "expired"
            await session.flush()
            return {"ok": False, "error": "expired", "status": "expired"}

    if require_spoken and action.status != "spoken":
        return {"ok": False, "error": "readback_not_spoken", "status": action.status}

    cur_hash = compute_readback_hash(dict(action.payload_json or {}))
    if cur_hash != action.readback_hash or (expected_readback_hash and expected_readback_hash != action.readback_hash):
        return {"ok": False, "error": "readback_hash_mismatch", "status": action.status}

    handler = ACTION_HANDLERS.get(action.kind)
    if handler is None:
        action.status = "failed"
        await session.flush()
        return {"ok": False, "error": f"no_handler:{action.kind}", "status": "failed"}

    try:
        before_snap, result = await handler(session, action)
        action.before_snapshot_json = before_snap
        action.status = "applied"
        action.applied_at = now
        await session.flush()
        return {"ok": True, "replayed": False, "status": "applied", "result": result, "action": serialize_action(action)}
    except Exception as exc:
        logger.warning("Action apply failed id=%s kind=%s err=%s:%s", action.id, action.kind, type(exc).__name__, str(exc)[:200])
        action.status = "failed"
        await session.flush()
        return {"ok": False, "error": str(exc)[:200], "status": "failed"}


async def reject_action(
    session: AsyncSession,
    action_id: Any,
    *,
    tenant_id: Optional[Any] = None,
) -> Dict[str, Any]:
    stmt = select(AgentAction).where(AgentAction.id == action_id)
    if tenant_id is not None:
        stmt = stmt.where(AgentAction.tenant_id == tenant_id)
    action = (await session.execute(stmt)).scalar_one_or_none()
    if action is None:
        return {"ok": False, "error": "not_found"}
    if action.status in OPEN_STATUSES:
        action.status = "rejected"
        await session.flush()
    return {"ok": True, "status": action.status, "action": serialize_action(action)}


async def undo_action(
    session: AsyncSession,
    action_id: Any,
    *,
    tenant_id: Optional[Any] = None,
) -> Dict[str, Any]:
    stmt = select(AgentAction).where(AgentAction.id == action_id)
    if tenant_id is not None:
        stmt = stmt.where(AgentAction.tenant_id == tenant_id)
    action = (await session.execute(stmt)).scalar_one_or_none()
    if action is None:
        return {"ok": False, "error": "not_found"}
    if action.status == "undone":
        return {"ok": True, "replayed": True, "status": "undone", "action": serialize_action(action)}
    if action.status != "applied":
        return {"ok": False, "error": f"cannot_undo_status:{action.status}", "status": action.status}
    if int(action.risk_tier) > 2:
        return {"ok": False, "error": "tier_not_undoable", "status": action.status}
    handler = UNDO_HANDLERS.get(action.kind)
    if handler is None or not action.before_snapshot_json:
        return {"ok": False, "error": "no_undo_snapshot", "status": action.status}
    await handler(session, action)
    action.status = "undone"
    await session.flush()
    return {"ok": True, "replayed": False, "status": "undone", "action": serialize_action(action)}


async def get_last_undoable(
    session: AsyncSession,
    *,
    thread_id: Any,
    tenant_id: Optional[Any] = None,
) -> Optional[AgentAction]:
    stmt = (
        select(AgentAction)
        .where(
            AgentAction.thread_id == thread_id,
            AgentAction.status == "applied",
            AgentAction.risk_tier <= 2,
        )
        .order_by(desc(AgentAction.applied_at), desc(AgentAction.created_at))
        .limit(1)
    )
    if tenant_id is not None:
        stmt = stmt.where(AgentAction.tenant_id == tenant_id)
    return (await session.execute(stmt)).scalar_one_or_none()
