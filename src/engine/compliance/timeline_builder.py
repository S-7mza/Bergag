"""Deterministic Moroccan Public Procurement Critical-Path Timeline & Auto-Reminder Builder.

Separates BDC (Art. 91 / Arrêté 1692-23) and AO (Décret 2-22-431 Art. 27/28/29/43)
into lifecycle-accurate milestones:
- `bid_submission`: backward-scheduled from `deadline_at` using Moroccan business days (Mon-Fri).
- `provisional_award`: post-award stage (Art. 43 >= 7 days from invitation, or BDC 24h confirmation).

Never invents statutory expiry rules; every pre-submission milestone is strictly `<= deadline_at`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.agent import DossierReminder

_CASA = ZoneInfo("Africa/Casablanca")
_TERMINAL_STATUSES = {"annule", "annulé", "cancelled", "infructueux", "attribue", "attribué", "replaced", "closed"}


def _to_casa(dt: Any) -> Optional[datetime]:
    if dt is None:
        return None
    if isinstance(dt, str):
        raw = dt.strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            try:
                dt = datetime.strptime(raw[:10], "%Y-%m-%d").replace(hour=9, minute=0, tzinfo=_CASA)
            except ValueError:
                return None
    if not isinstance(dt, datetime):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_CASA)


def subtract_business_days(ref_dt: datetime, business_days: int, *, hour: int = 9, minute: int = 0) -> datetime:
    """Subtract Moroccan working days (Mon-Fri) and anchor at `hour:minute` Casablanca time."""
    cur = ref_dt.astimezone(_CASA)
    remaining = max(0, int(business_days))
    while remaining > 0:
        cur -= timedelta(days=1)
        if cur.weekday() < 5:  # Mon=0 .. Fri=4
            remaining -= 1
    candidate = cur.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate > ref_dt.astimezone(_CASA):
        candidate = ref_dt.astimezone(_CASA)
    return candidate


def _extract_v3_milestone(
    v3_milestones: Optional[Sequence[Dict[str, Any]]],
    m_type: str,
) -> Optional[Dict[str, Any]]:
    for m in (v3_milestones or []):
        if isinstance(m, dict) and str(m.get("type") or "").strip().lower() == m_type:
            return m
    return None


def build_preparation_timeline(
    *,
    portal_id: int,
    source_type: str,
    deadline_at: Any,
    caution_provisoire_mad: Optional[float] = None,
    visite_obligatoire: bool = False,
    visite_date: Optional[str] = None,
    v3_milestones: Optional[Sequence[Dict[str, Any]]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build backward-scheduled critical-path timeline split by lifecycle stage."""
    src = (source_type or "bdc").strip().lower()
    now_casa = _to_casa(now_utc or datetime.now(timezone.utc))
    assert now_casa is not None
    dl_casa = _to_casa(deadline_at)

    steps: List[Dict[str, Any]] = []

    def _add_pre_step(
        key: str,
        title: str,
        *,
        stage: str = "bid_submission",
        source_category: str = "legal_rule",
        business_days_before: Optional[int] = None,
        hours_before: Optional[int] = None,
        explicit_date: Optional[str] = None,
        hour: int = 9,
        document_type_code: Optional[str] = None,
        remind: bool = True,
        mandatory: bool = True,
        detail: str = "",
    ) -> None:
        target_dt: Optional[datetime] = None
        offset_days: Optional[int] = None
        if explicit_date:
            parsed = _to_casa(explicit_date)
            if parsed is not None:
                target_dt = parsed if (dl_casa is None or parsed <= dl_casa) else dl_casa
        if target_dt is None and dl_casa is not None:
            if hours_before is not None:
                target_dt = dl_casa - timedelta(hours=max(0, int(hours_before)))
                offset_days = 0
            elif business_days_before is not None:
                target_dt = subtract_business_days(dl_casa, business_days_before, hour=hour)
                offset_days = max(0, int((dl_casa.date() - target_dt.date()).days))
        if target_dt is not None and dl_casa is not None and target_dt > dl_casa:
            target_dt = dl_casa

        is_past = bool(target_dt is not None and target_dt < now_casa)
        is_urgent = bool(target_dt is not None and not is_past and (target_dt - now_casa) <= timedelta(hours=24))
        steps.append(
            {
                "key": key,
                "title": title,
                "detail": detail,
                "lifecycle_stage": stage,
                "source_category": source_category,
                "target_at": target_dt.astimezone(timezone.utc).isoformat() if target_dt else None,
                "target_label": target_dt.strftime("%d/%m %H:%M") if target_dt else "Date limite non publiée",
                "offset_days": offset_days,
                "document_type_code": document_type_code,
                "remind": remind,
                "mandatory": mandatory,
                "is_post_award": False,
                "is_past": is_past,
                "is_urgent": is_urgent,
            }
        )

    if src == "ao":
        # 1. Caution provisoire (bank lead time: J-7 working days)
        caution_m = _extract_v3_milestone(v3_milestones, "caution")
        if (caution_provisoire_mad and float(caution_provisoire_mad) > 0) or caution_m:
            amt_txt = f" ({float(caution_provisoire_mad):,.0f} DH)" if caution_provisoire_mad else ""
            _add_pre_step(
                "ao_caution",
                f"Demander le cautionnement provisoire banque{amt_txt}",
                source_category="legal_rule",
                business_days_before=7,
                explicit_date=(caution_m or {}).get("date_iso"),
                document_type_code="cautionnement_provisoire",
                detail=(caution_m or {}).get("detail") or "Délai bancaire standard : anticiper au moins 5 à 7 jours ouvrés.",
            )

        # 2. Visite des lieux (if required by AoDetail or Stage 1 milestone)
        visit_m = _extract_v3_milestone(v3_milestones, "site_visit")
        if visite_obligatoire or visite_date or visit_m:
            _add_pre_step(
                "ao_site_visit",
                "Visite des lieux & attestation de visite",
                source_category="tender_specific",
                business_days_before=5,
                explicit_date=visite_date or (visit_m or {}).get("date_iso"),
                mandatory=bool(visite_obligatoire or (visit_m or {}).get("mandatory", True)),
                detail=(visit_m or {}).get("detail") or "Vérifier l'heure et le lieu exacts dans l'avis / RC.",
            )

        # 3. Échantillons / prospectus (if detected by Stage 1)
        samples_m = _extract_v3_milestone(v3_milestones, "samples")
        if samples_m:
            _add_pre_step(
                "ao_samples",
                "Déposer échantillons / prospectus techniques",
                source_category="tender_specific",
                business_days_before=2,
                explicit_date=samples_m.get("date_iso"),
                mandatory=bool(samples_m.get("mandatory", True)),
                detail=samples_m.get("detail") or "Décret 2-22-431 : souvent au plus tard la veille de l'ouverture des plis.",
            )

        # 4. Sourcing & dossier technique/CVs
        _add_pre_step(
            "ao_sourcing_tech",
            "Valider prix fournisseurs, BPDE & dossier technique (CVs / moyens)",
            source_category="internal_pre_sales",
            business_days_before=3,
            detail="Verrouiller les prix d'achat, marges et pièces techniques avant signature.",
        )

        # 5. Signature électronique & dépôt test
        _add_pre_step(
            "ao_esign_upload",
            "Signature électronique & pré-dépôt sur marchespublics.gov.ma",
            source_category="legal_rule",
            business_days_before=1,
            hour=14,
            document_type_code="certificat_signature_electronique",
            detail="Ne jamais attendre la dernière heure (saturation portail / révocation certificat).",
        )

        # 6. Clôture officielle
        _add_pre_step(
            "ao_deadline",
            "Clôture & dépôt officiel des plis",
            source_category="tender_specific",
            hours_before=0,
            remind=False,
            detail="Date et heure limites de remise des offres.",
        )

        # 7. Post-attribution Art. 43 (separate lifecycle stage!)
        steps.append(
            {
                "key": "ao_art43_award",
                "title": "Post-attribution Art. 43 (≥ 7j dès réception invitation)",
                "detail": "Produire attestations fiscale DGI, CNSS & pièces définitives (âge évalué à la date de remise à l'acheteur).",
                "lifecycle_stage": "provisional_award",
                "source_category": "legal_rule",
                "target_at": None,
                "target_label": "À réception invitation Art. 43",
                "offset_days": None,
                "document_type_code": "attestation_fiscale",
                "remind": False,
                "mandatory": True,
                "is_post_award": True,
                "is_past": False,
                "is_urgent": False,
            }
        )
    else:
        # BDC (Art. 91 / Arrêté 1692-23 — fast 48h-72h cycle)
        _add_pre_step(
            "bdc_sourcing",
            "Confirmer prix fournisseurs, stock & délai de livraison",
            source_category="internal_pre_sales",
            hours_before=24,
            detail="Vérifier disponibilité réelle et plafond BDC Art. 91 avant soumission.",
        )
        _add_pre_step(
            "bdc_devis_upload",
            "Finaliser Devis chiffré, Déclaration sur l'honneur & dépôt portail",
            source_category="legal_rule",
            hours_before=6,
            detail="Arrêté 1692-23 : dépôt électronique du devis avant l'heure de clôture.",
        )
        _add_pre_step(
            "bdc_deadline",
            "Clôture officielle du BDC",
            source_category="tender_specific",
            hours_before=0,
            remind=False,
            detail="Heure limite de soumission sur marchespublics.gov.ma.",
        )
        steps.append(
            {
                "key": "bdc_confirm_24h",
                "title": "Post-classement 1er : Confirmation 24h & pièces Art. 43",
                "detail": "Arrêté 1692-23 Art. 45 : confirmer électroniquement sous 24h si classé 1er, puis produire les attestations si demandées.",
                "lifecycle_stage": "provisional_award",
                "source_category": "legal_rule",
                "target_at": None,
                "target_label": "Sous 24h après classement",
                "offset_days": None,
                "document_type_code": "attestation_fiscale",
                "remind": False,
                "mandatory": True,
                "is_post_award": True,
                "is_past": False,
                "is_urgent": False,
            }
        )

    # Sort pre-submission steps chronologically, post-award steps at the end
    pre_steps = [s for s in steps if not s["is_post_award"]]
    post_steps = [s for s in steps if s["is_post_award"]]
    pre_steps.sort(key=lambda s: s["target_at"] or "9999-12-31")
    ordered = pre_steps + post_steps

    next_step = next((s for s in pre_steps if not s["is_past"]), pre_steps[-1] if pre_steps else None)
    return {
        "portal_id": int(portal_id),
        "source_type": src,
        "deadline_at": dl_casa.astimezone(timezone.utc).isoformat() if dl_casa else None,
        "deadline_label": dl_casa.strftime("%d/%m/%Y à %H:%M") if dl_casa else "Non publiée",
        "next_step": next_step,
        "steps": ordered,
    }


async def arm_dossier_timeline_reminders(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    portal_id: int,
    user_id: Optional[uuid.UUID],
    timeline: Dict[str, Any],
    tender_status: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Idempotently schedule `DossierReminder` rows for pre-submission timeline milestones."""
    ref_now = now_utc or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    if (tender_status or "").strip().lower() in _TERMINAL_STATUSES:
        return {"created": 0, "existing": 0, "skipped_terminal": True, "reminders": []}

    dl_dt = _to_casa(timeline.get("deadline_at"))
    dl_utc = dl_dt.astimezone(timezone.utc) if dl_dt else None

    created = 0
    existing = 0
    for step in (timeline.get("steps") or []):
        if not step.get("remind") or step.get("is_post_award"):
            continue
        target_iso = step.get("target_at")
        if not target_iso:
            continue
        target_dt = _to_casa(target_iso)
        if target_dt is None:
            continue
        target_utc = target_dt.astimezone(timezone.utc)
        # Skip milestones already expired by more than 1 hour
        if target_utc < ref_now - timedelta(hours=1):
            continue
        if target_utc < ref_now:
            target_utc = ref_now + timedelta(minutes=5)

        idem_key = f"prep_tl:{tenant_id}:{int(portal_id)}:{step['key']}"[:128]
        ex = (
            await session.execute(
                select(DossierReminder).where(DossierReminder.idempotency_key == idem_key).limit(1)
            )
        ).scalar_one_or_none()
        if ex is not None:
            existing += 1
            continue

        row = DossierReminder(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            portal_id=int(portal_id),
            user_id=user_id,
            remind_at=target_utc,
            text=str(step.get("title") or "Étape préparation dossier")[:240],
            document_type_code=step.get("document_type_code"),
            offset_days=step.get("offset_days"),
            last_deadline_at=dl_utc,
            channel="in_app_and_email",
            status="scheduled",
            idempotency_key=idem_key,
        )
        session.add(row)
        created += 1

    if created > 0:
        await session.flush()

    rows = (
        await session.execute(
            select(DossierReminder)
            .where(
                DossierReminder.tenant_id == tenant_id,
                DossierReminder.portal_id == int(portal_id),
                DossierReminder.status == "scheduled",
            )
            .order_by(DossierReminder.remind_at.asc())
        )
    ).scalars().all()

    return {
        "created": created,
        "existing": existing,
        "skipped_terminal": False,
        "reminders": [
            {
                "id": str(r.id),
                "text": r.text,
                "remind_at": r.remind_at.isoformat() if r.remind_at else None,
                "status": r.status,
                "document_type_code": r.document_type_code,
            }
            for r in rows
        ],
    }
