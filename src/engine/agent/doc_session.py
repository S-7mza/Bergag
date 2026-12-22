"""Conversational document drafting engine (Prompt 3).

Replaces long forms with one-question-at-a-time voice/text capture backed by
the persistent `document_drafts` table.

Invariants:
- Never invent prices, company data, or dates. Missing stays blank (`None`).
- Sensitive fields (`identifier`, `amount`, `date`) are format-validated in code,
  read back in digit groups, and stay `verified=False` until explicit yes (Tier 2).
- `prefill_document()` passes unverified fields as blank (`None`) and marks the
  file `BROUILLON` (`final=False`) whenever anything is unverified.
- No email sending is included.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.agent.voice_confirm import classify_reply, spell_digits_grouped
from src.models.agent import DocumentDraft
from src.models.tenant import Tenant

logger = logging.getLogger(__name__)

# Fields allowed for reusable tenant `company_details` updates (Tier 2, admin/analyst only)
REUSABLE_COMPANY_FIELDS = {
    "raison_social",
    "forme_juridique",
    "capital_mad",
    "ice",
    "rc",
    "rc_ville",
    "cnss",
    "identifiant_fiscal",
    "patente",
    "rib",
    "banque_nom",
    "banque_agence",
    "adresse",
    "ville",
    "nom",
    "prenom",
    "representant_qualite",
    "representant_cin",
}

ALLOWED_COMPANY_WRITE_ROLES = {"admin", "company_admin", "platform_admin", "owner", "analyst", "super_admin"}

# (field_key, human_label, sensitivity, required)
FieldSpec = Tuple[str, str, str, bool]

DOC_FIELD_SPECS: Dict[str, List[FieldSpec]] = {
    "declaration_docx": [
        ("raison_social", "Raison sociale de l'entreprise", "text", True),
        ("ice", "Numéro ICE (15 chiffres)", "identifier", True),
        ("rc", "Numéro du Registre de Commerce (RC)", "identifier", True),
        ("cnss", "Numéro d'affiliation CNSS", "identifier", True),
        ("identifiant_fiscal", "Identifiant Fiscal (IF)", "identifier", True),
        ("representant_cin", "Numéro CIN du signataire", "identifier", True),
        ("nom", "Nom du représentant légal", "text", True),
        ("prenom", "Prénom du représentant légal", "text", True),
        ("adresse", "Adresse du siège social", "text", True),
        ("ville", "Ville", "text", True),
        ("date_signature", "Date de signature", "date", False),
    ],
    "acte_docx": [
        ("raison_social", "Raison sociale de l'entreprise", "text", True),
        ("ice", "Numéro ICE (15 chiffres)", "identifier", True),
        ("rc", "Numéro RC", "identifier", True),
        ("cnss", "Numéro CNSS", "identifier", True),
        ("rib", "RIB bancaire (24 chiffres)", "identifier", True),
        ("banque_nom", "Nom de la banque", "text", False),
        ("ville", "Ville de signature", "text", True),
        ("date_signature", "Date de signature", "date", False),
    ],
    "devis_docx": [
        ("raison_social", "Raison sociale de l'entreprise", "text", True),
        ("ice", "Numéro ICE (15 chiffres)", "identifier", True),
        ("rc", "Numéro RC", "identifier", True),
        ("adresse", "Adresse du siège social", "text", True),
        ("date_devis", "Date du devis", "date", False),
    ],
    "devis_xlsx": [
        ("raison_social", "Raison sociale de l'entreprise", "text", True),
        ("ice", "Numéro ICE (15 chiffres)", "identifier", True),
        ("rc", "Numéro RC", "identifier", True),
        ("date_devis", "Date du devis", "date", False),
    ],
    "technique_docx": [
        ("raison_social", "Raison sociale de l'entreprise", "text", True),
        ("methodologie_note", "Note technique / méthodologie d'exécution", "text", True),
        ("delai_propose", "Délai de livraison ou d'exécution proposé", "text", True),
        ("references_similaires", "Références similaires réalisées", "text", False),
    ],
    "rfq_docx": [
        ("raison_social", "Raison sociale de l'entreprise", "text", True),
        ("fournisseur_nom", "Nom du fournisseur sollicité", "text", True),
        ("date_souhaitee", "Date souhaitée de réception du devis", "date", True),
        ("lieu_livraison", "Lieu de livraison", "text", False),
    ],
}

_DATE_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DATE_FR_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
_ORDINAL_MAP = {
    "première": 1, "premiere": 1, "1ère": 1, "1ere": 1, "1": 1,
    "deuxième": 2, "deuxieme": 2, "2ème": 2, "2eme": 2, "2": 2,
    "troisième": 3, "troisieme": 3, "3ème": 3, "3eme": 3, "3": 3,
    "quatrième": 4, "quatrieme": 4, "4ème": 4, "4eme": 4, "4": 4,
    "cinquième": 5, "cinquieme": 5, "5ème": 5, "5eme": 5, "5": 5,
}


def normalize_doc_type(doc_type: str) -> str:
    dt = (doc_type or "").strip().lower()
    if dt in DOC_FIELD_SPECS:
        return dt
    if dt.startswith("devis_"):
        return "devis_xlsx" if "xlsx" in dt or "excel" in dt else "devis_docx"
    if "declar" in dt:
        return "declaration_docx"
    if "acte" in dt:
        return "acte_docx"
    if "tech" in dt:
        return "technique_docx"
    if "rfq" in dt:
        return "rfq_docx"
    raise ValueError(f"Unsupported doc_type: {doc_type}")


def _to_uuid(val: Any) -> uuid.UUID:
    return val if isinstance(val, uuid.UUID) else uuid.UUID(str(val))


def _digits_only(val: Any) -> str:
    return re.sub(r"\D+", "", str(val or ""))


def validate_field_value(field: str, value: Any, sensitivity: str) -> Tuple[bool, Optional[str], Optional[str]]:
    """Validate field value format strictly in code.

    Returns `(is_valid, normalized_value, error_message)`.
    """
    raw = str(value if value is not None else "").strip()
    if not raw:
        return False, None, f"La valeur pour « {field} » est vide."

    fname = field.lower()
    if fname == "ice":
        digits = _digits_only(raw)
        if len(digits) != 15:
            return (
                False,
                None,
                f"L'ICE doit contenir exactement 15 chiffres (reçu : {len(digits)} chiffre(s)). Pouvez-vous le répéter ?",
            )
        return True, digits, None

    if fname == "rib":
        digits = _digits_only(raw)
        if len(digits) != 24:
            return (
                False,
                None,
                f"Le RIB marocain doit contenir exactement 24 chiffres (reçu : {len(digits)} chiffre(s)).",
            )
        return True, digits, None

    if fname in ("cnss", "identifiant_fiscal", "if"):
        digits = _digits_only(raw)
        if len(digits) < 4:
            return False, None, f"Le numéro {fname.upper()} semble incomplet ({len(digits)} chiffre(s))."
        return True, digits, None

    if fname == "rc":
        digits = _digits_only(raw)
        if len(digits) < 2:
            return False, None, "Le numéro RC semble trop court ou invalide."
        return True, digits, None

    if sensitivity == "amount":
        cleaned = raw.replace("\u00a0", "").replace(" ", "").replace(",", ".")
        cleaned = re.sub(r"(?i)(dh|mad|ttc|ht)$", "", cleaned).strip()
        try:
            num = float(cleaned)
        except ValueError:
            return False, None, f"Le montant « {raw} » n'est pas un nombre valide."
        if num <= 0:
            return False, None, "Le montant doit être strictement supérieur à 0."
        return True, f"{num:.2f}", None

    if sensitivity == "date":
        m_iso = _DATE_ISO_RE.match(raw)
        m_fr = _DATE_FR_RE.match(raw)
        if m_iso:
            y, m, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        elif m_fr:
            d, m, y = int(m_fr.group(1)), int(m_fr.group(2)), int(m_fr.group(3))
        else:
            return False, None, "Format de date invalide (attendu : JJ/MM/AAAA ou AAAA-MM-JJ)."
        cur_year = datetime.now().year
        min_year, max_year = cur_year - 5, cur_year + 10
        if not (min_year <= y <= max_year):
            return False, None, f"Année {y} improbable (attendue entre {min_year} et {max_year})."
        try:
            dt = datetime(y, m, d)
        except ValueError:
            return False, None, f"La date {d:02d}/{m:02d}/{y:04d} n'existe pas."
        return True, dt.strftime("%Y-%m-%d"), None

    return True, raw, None


def _build_readback(field: str, label: str, value: str, sensitivity: str) -> str:
    if sensitivity == "identifier":
        grouped = spell_digits_grouped(value)
        return f"J'ai noté {label} : {grouped}. Je confirme ?"
    if sensitivity == "amount":
        return f"J'ai noté {label} : {value} dirhams. Je confirme ?"
    if sensitivity == "date":
        return f"J'ai noté {label} : {value}. Je confirme ?"
    return f"J'ai noté {label} : {value}. Je confirme ?"


def _compute_next_missing(fields: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for key, info in fields.items():
        if info.get("required") and (info.get("value") in (None, "") or info.get("source") == "missing"):
            return {
                "field": key,
                "label": info.get("label") or key,
                "sensitivity": info.get("sensitivity") or "text",
                "question": f"Quel est votre {info.get('label') or key} ?",
            }
    return None


def _compute_unverified(fields: Dict[str, Dict[str, Any]]) -> List[str]:
    return [
        info.get("label") or key
        for key, info in fields.items()
        if not info.get("verified")
    ]


def _serialize_draft(draft: DocumentDraft) -> Dict[str, Any]:
    fields = dict(draft.fields_json or {})
    nxt = _compute_next_missing(fields)
    unverified = _compute_unverified(fields)
    total_req = sum(1 for v in fields.values() if v.get("required"))
    filled_req = sum(1 for v in fields.values() if v.get("required") and v.get("value") not in (None, ""))
    return {
        "session_id": str(draft.id),
        "portal_id": int(draft.portal_id),
        "doc_type": draft.doc_type,
        "status": draft.status,
        "fields": fields,
        "progress": {"filled_required": filled_req, "total_required": total_req},
        "next_missing_field": nxt,
        "next_question": nxt["question"] if nxt else None,
        "unverified_fields": unverified,
    }


async def _load_company_details(session: AsyncSession, tenant_id: uuid.UUID) -> Dict[str, Any]:
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        return {}
    return dict(tenant.company_details or {})


async def start_document_session(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    doc_type: str,
    resume: bool = True,
) -> Dict[str, Any]:
    """Start or resume a conversational document session backed by `document_drafts`."""
    tid = _to_uuid(tenant_id)
    pid = int(portal_id)
    norm_type = normalize_doc_type(doc_type)

    if resume:
        existing = (
            await session.execute(
                select(DocumentDraft)
                .where(
                    DocumentDraft.tenant_id == tid,
                    DocumentDraft.portal_id == pid,
                    DocumentDraft.doc_type == norm_type,
                    DocumentDraft.status.in_(("in_progress", "ready")),
                )
                .order_by(DocumentDraft.updated_at.desc())
            )
        ).scalars().first()
        if existing is not None:
            out = _serialize_draft(existing)
            out["resumed"] = True
            return out

    company = await _load_company_details(session, tid)
    fields: Dict[str, Dict[str, Any]] = {}
    for key, label, sensitivity, required in DOC_FIELD_SPECS[norm_type]:
        raw_val = company.get(key)
        has_val = raw_val is not None and str(raw_val).strip() != ""
        fields[key] = {
            "field": key,
            "label": label,
            "value": str(raw_val).strip() if has_val else None,
            "source": "company_profile" if has_val else "missing",
            "sensitivity": sensitivity,
            "required": required,
            "verified": has_val,
            "spoken_form": None,
        }

    status = "ready" if _compute_next_missing(fields) is None else "in_progress"
    draft = DocumentDraft(
        id=uuid.uuid4(),
        tenant_id=tid,
        portal_id=pid,
        doc_type=norm_type,
        fields_json=fields,
        status=status,
    )
    session.add(draft)
    await session.flush()
    out = _serialize_draft(draft)
    out["resumed"] = False
    return out


async def capture_field(
    session: AsyncSession,
    *,
    tenant_id: Any,
    session_id: Any,
    field: str,
    value: Any,
    spoken_form: Optional[str] = None,
    confirmation_reply: Optional[str] = None,
) -> Dict[str, Any]:
    """Capture and validate one field on a persistent `DocumentDraft`."""
    tid = _to_uuid(tenant_id)
    did = _to_uuid(session_id)

    draft = (
        await session.execute(
            select(DocumentDraft).where(DocumentDraft.id == did, DocumentDraft.tenant_id == tid)
        )
    ).scalar_one_or_none()
    if draft is None:
        return {"ok": False, "status": "not_found", "error": "Session de document introuvable."}

    fields = dict(draft.fields_json or {})
    if field not in fields:
        return {"ok": False, "status": "unknown_field", "error": f"Champ inconnu pour {draft.doc_type} : {field}"}

    entry = dict(fields[field])
    sensitivity = str(entry.get("sensitivity") or "text")
    label = str(entry.get("label") or field)

    valid, norm_val, err = validate_field_value(field, value, sensitivity)
    if not valid:
        return {
            "ok": False,
            "status": "invalid_format",
            "field": field,
            "error": err,
            "readback": err,
            "next_question": f"Quel est votre {label} ?",
        }

    is_sensitive = sensitivity in ("identifier", "amount", "date")
    verified = not is_sensitive
    readback = None

    if is_sensitive:
        readback = _build_readback(field, label, norm_val, sensitivity)
        if confirmation_reply is not None:
            cls = await classify_reply(
                confirmation_reply,
                lang_hint="fr",
                pending={"risk_tier": 2, "key_value": norm_val},
            )
            if cls["decision"] == "yes":
                verified = True
            elif cls["decision"] == "no":
                return {
                    "ok": False,
                    "status": "rejected",
                    "field": field,
                    "error": f"D'accord, je n'enregistre pas cette valeur pour {label}.",
                    "next_question": f"Quel est le bon {label} ?",
                }

    entry.update({
        "value": norm_val,
        "source": "user_input",
        "verified": verified,
        "spoken_form": (spoken_form or "").strip() or None,
    })
    fields[field] = entry
    draft.fields_json = fields
    draft.status = "ready" if _compute_next_missing(fields) is None else "in_progress"
    await session.flush()

    out = _serialize_draft(draft)
    out["ok"] = True
    out["captured_field"] = field
    out["captured_value"] = norm_val
    out["verified"] = verified
    if not verified:
        out["status"] = "pending_verification"
        out["readback"] = readback
    if field in REUSABLE_COMPANY_FIELDS and verified:
        out["offer_save_to_company_profile"] = f"Je garde « {label} » dans votre profil entreprise pour les prochains dossiers ?"
    return out


async def apply_company_field_update(
    session: AsyncSession,
    *,
    tenant_id: Any,
    field: str,
    value: Any,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Persist a single validated company profile field into `tenants.company_details`."""
    tid = _to_uuid(tenant_id)
    fname = (field or "").strip().lower()
    if fname not in REUSABLE_COMPANY_FIELDS:
        raise ValueError(f"Champ entreprise non autorisé : {fname}")
    sensitivity = (
        "identifier" if fname in ("ice", "rc", "cnss", "identifiant_fiscal", "rib", "patente")
        else ("amount" if fname == "capital_mad" else "text")
    )
    ok, norm_val, err = validate_field_value(fname, value, sensitivity)
    if not ok:
        raise ValueError(err or "Valeur invalide")

    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tid))
    ).scalar_one_or_none()
    if tenant is None:
        raise ValueError("Espace entreprise introuvable.")

    details = dict(tenant.company_details or {})
    before_snapshot = {"field": fname, "previous_value": details.get(fname)}
    details[fname] = norm_val
    tenant.company_details = details
    await session.flush()
    return before_snapshot, {"tenant_id": str(tid), "field": fname, "value": norm_val}


async def undo_company_field_update(
    session: AsyncSession,
    *,
    tenant_id: Any,
    before_snapshot: Dict[str, Any],
) -> Dict[str, Any]:
    tid = _to_uuid(tenant_id)
    fname = before_snapshot.get("field")
    prev = before_snapshot.get("previous_value")
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tid))
    ).scalar_one_or_none()
    if tenant is None or not fname:
        return {"restored": False}
    details = dict(tenant.company_details or {})
    if prev is None:
        details.pop(fname, None)
    else:
        details[fname] = prev
    tenant.company_details = details
    await session.flush()
    return {"restored": True, "field": fname}


async def prefill_document(
    session: AsyncSession,
    *,
    tenant_id: Any,
    session_id: Any,
    tender: Any = None,
    prep: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Generate the real file via `doc_generator` leaving unverified fields BLANK."""
    from src.engine import doc_generator as dg

    tid = _to_uuid(tenant_id)
    did = _to_uuid(session_id)
    draft = (
        await session.execute(
            select(DocumentDraft).where(DocumentDraft.id == did, DocumentDraft.tenant_id == tid)
        )
    ).scalar_one_or_none()
    if draft is None:
        return {"ok": False, "status": "not_found", "error": "Session de document introuvable."}

    fields = dict(draft.fields_json or {})
    nxt = _compute_next_missing(fields)
    if nxt is not None:
        return {
            "ok": False,
            "status": "missing_required_fields",
            "missing_field": nxt,
            "error": f"Il manque encore : {nxt['label']}.",
            "next_question": nxt["question"],
        }

    # Only verified values enter the generated document — unverified stay blank!
    base_company = await _load_company_details(session, tid)
    safe_company: Dict[str, Any] = dict(base_company)
    unverified_labels: List[str] = []
    for key, info in fields.items():
        if info.get("verified") and info.get("value") not in (None, ""):
            safe_company[key] = info["value"]
        else:
            safe_company[key] = None
            unverified_labels.append(info.get("label") or key)

    is_draft = bool(unverified_labels)
    final = not is_draft
    eff_prep = dict(prep or {"sourcing_items": [], "analysis_meta": {}, "notes": ""})
    if fields.get("methodologie_note", {}).get("verified") and fields["methodologie_note"].get("value"):
        eff_prep["notes"] = fields["methodologie_note"]["value"]

    class _StubTender:
        portal_id = int(draft.portal_id)
        reference = f"REF-{draft.portal_id}"
        title = "Marché public"
        buyer_name = "Acheteur public"
        source_type = "bdc"

    eff_tender = tender if tender is not None else _StubTender()

    doc_type = draft.doc_type
    if doc_type == "declaration_docx":
        raw_bytes = dg.generate_declaration_honneur_docx(eff_tender, eff_prep, safe_company, final=final)
        file_name = f"declaration_honneur_{draft.portal_id}.docx"
    elif doc_type == "acte_docx":
        raw_bytes = dg.generate_acte_engagement_docx(eff_tender, eff_prep, safe_company, final=final)
        file_name = f"acte_engagement_{draft.portal_id}.docx"
    elif doc_type == "devis_docx":
        raw_bytes = dg.generate_devis_docx(eff_tender, eff_prep, safe_company, final=final)
        file_name = f"devis_{draft.portal_id}.docx"
    elif doc_type == "devis_xlsx":
        raw_bytes = dg.generate_devis_xlsx(eff_tender, eff_prep, safe_company, final=final)
        file_name = f"devis_{draft.portal_id}.xlsx"
    elif doc_type == "technique_docx":
        raw_bytes = dg.generate_dossier_technique_docx(eff_tender, eff_prep, safe_company, final=final)
        file_name = f"dossier_technique_{draft.portal_id}.docx"
    elif doc_type == "rfq_docx":
        raw_bytes = dg.generate_rfq_fournisseur_docx(eff_tender, eff_prep, safe_company)
        file_name = f"rfq_fournisseur_{draft.portal_id}.docx"
    else:
        return {"ok": False, "status": "unsupported_doc_type", "error": f"Type non supporté : {doc_type}"}

    draft.status = "generated"
    await session.flush()

    remaining = list(unverified_labels)
    if "Signature et cachet" not in remaining:
        remaining.append("la signature et le cachet")
    spoken_left = (
        f"Brouillon généré. Il reste à vérifier : {', '.join(remaining)}."
        if is_draft
        else "Document généré. Il ne reste plus que la signature et le cachet."
    )

    return {
        "ok": True,
        "status": "generated",
        "session_id": str(draft.id),
        "portal_id": int(draft.portal_id),
        "doc_type": doc_type,
        "file_name": file_name,
        "bytes_size": len(raw_bytes),
        "is_draft": is_draft,
        "watermark": "BROUILLON" if is_draft else None,
        "blanked_unverified_fields": unverified_labels,
        "remaining_to_check": remaining,
        "spoken_summary": spoken_left,
    }


async def draft_clarification_request(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    topic: str,
    dce_chunks: Sequence[Dict[str, Any]] = (),
) -> Dict[str, Any]:
    """Draft a formal clarification request (FR, plus AR when DCE is bilingual). Never sends."""
    tid = _to_uuid(tenant_id)
    pid = int(portal_id)
    clean_topic = (topic or "précision technique").strip()

    refs = [f"{c.get('file_name', 'DCE')} p.{c.get('page', 1)}" for c in list(dce_chunks)[:2]]
    ref_str = ", ".join(refs) if refs else f"Dossier #{pid}"
    is_bilingual = any(str(c.get("language") or "") in ("ar", "mixed") for c in dce_chunks)

    fr_body = (
        f"Objet : Demande d'éclaircissement — Consultation #{pid}\n\n"
        f"Madame, Monsieur,\n"
        f"Après examen des pièces du dossier ({ref_str}), nous vous prions de bien vouloir nous "
        f"apporter des précisions concernant le point suivant : {clean_topic}.\n"
        f"Dans l'attente de votre retour, nous vous prions d'agréer nos salutations distinguées."
    )
    ar_body = None
    if is_bilingual:
        ar_body = (
            f"الموضوع : طلب توضيح — الاستشارة رقم {pid}\n\n"
            f"تحية طيبة وبعد،\n"
            f"بعد الاطلاع على وثائق الملف ({ref_str})، نرجو منكم التكرم بتوضيح النقطة التالية : {clean_topic}.\n"
            f"وتفضلوا بقبول فائق الاحترام والتقدير."
        )

    draft = DocumentDraft(
        id=uuid.uuid4(),
        tenant_id=tid,
        portal_id=pid,
        doc_type="clarification_request",
        fields_json={
            "topic": clean_topic,
            "references": refs,
            "fr": fr_body,
            "ar": ar_body,
            "sent": False,
        },
        status="draft_clarification",
    )
    session.add(draft)
    await session.flush()

    return {
        "ok": True,
        "status": "draft_saved",
        "draft_id": str(draft.id),
        "portal_id": pid,
        "references": refs,
        "bilingual": is_bilingual,
        "fr": fr_body,
        "ar": ar_body,
        "sent": False,
        "spoken_summary": f"J'ai préparé le brouillon de demande d'éclaircissement sur « {clean_topic} » (référence : {ref_str}). Aucun envoi n'est effectué.",
    }


def edit_dictation_text(paragraph: str, instruction: str) -> Dict[str, Any]:
    """Voice-friendly paragraph editing (`change la deuxième phrase`, `ajoute ...`)."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", (paragraph or "").strip()) if s.strip()]
    inst = (instruction or "").strip()

    m_change = re.match(
        r"(?i)(?:change|remplace|modifie)\s+la\s+(\S+)\s+phrase\s*(?:par|:)\s*(.+)$",
        inst,
    )
    if m_change:
        ord_key = m_change.group(1).lower()
        new_sent = m_change.group(2).strip()
        if new_sent and new_sent[-1] not in ".!?":
            new_sent += "."
        idx = _ORDINAL_MAP.get(ord_key)
        if idx is None or idx < 1 or idx > len(sentences):
            return {"ok": False, "error": f"Phrase « {ord_key} » introuvable (le texte contient {len(sentences)} phrase(s)).", "sentences": sentences}
        sentences[idx - 1] = new_sent
        updated = " ".join(sentences)
        return {"ok": True, "action": "replaced", "sentence_index": idx, "text": updated, "sentences": sentences}

    m_add = re.match(r"(?i)(?:ajoute|add|زيد)\s*:?\s*(.+)$", inst)
    if m_add:
        addition = m_add.group(1).strip()
        if addition and addition[-1] not in ".!?":
            addition += "."
        sentences.append(addition)
        updated = " ".join(sentences)
        return {"ok": True, "action": "appended", "text": updated, "sentences": sentences}

    return {"ok": False, "error": "Instruction non reconnue. Dites « change la deuxième phrase : ... » ou « ajoute ... ».", "sentences": sentences}
