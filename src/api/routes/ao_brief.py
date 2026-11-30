import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.auth import User, get_current_user, require_role
from src.database.session import get_db_session
from src.models.tender import AoDetail, Award, Buyer, Tender
from src.scraper.attachment_worker import AttachmentWorker

logger = logging.getLogger(__name__)

router = APIRouter(tags=["AO AI Brief"])

ATTACHMENTS_CACHE_DIR = Path("data/attachments")
AO_BRIEFS_DIR = Path("data/ao_briefs")
VALID_DECISIONS = {"", "GO", "STUDY", "NO-GO"}


def _brief_path(portal_id: int) -> Path:
    AO_BRIEFS_DIR.mkdir(parents=True, exist_ok=True)
    return AO_BRIEFS_DIR / f"ao_brief_{portal_id}.json"


def load_ao_brief(portal_id: int) -> Dict[str, Any]:
    path = AO_BRIEFS_DIR / f"ao_brief_{portal_id}.json"
    if not path.exists():
        return {
            "portal_id": portal_id,
            "decision": "",
            "summary": "",
            "updated_at": None,
            "updated_by": None,
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {
            "portal_id": portal_id,
            "decision": data.get("decision", ""),
            "summary": data.get("summary", ""),
            "updated_at": data.get("updated_at"),
            "updated_by": data.get("updated_by"),
        }
    except Exception:
        return {
            "portal_id": portal_id,
            "decision": "",
            "summary": "",
            "updated_at": None,
            "updated_by": None,
        }


def save_ao_brief(portal_id: int, decision: str, summary: str, updated_by: str) -> Dict[str, Any]:
    payload = {
        "portal_id": portal_id,
        "decision": decision,
        "summary": summary,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "updated_by": updated_by,
    }
    _brief_path(portal_id).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def classify_dce_file_priority(filename: str) -> Tuple[int, str]:
    """Ranks DCE files so RC/Avis, BPDE, and CPS get priority in the prompt budget."""
    name = (filename or "").lower()
    if re.search(r"(?:^|[^a-z0-9])(rc|reglement|règlement|avis)(?:$|[^a-z0-9])", name):
        return (1, "RC / Avis")
    if re.search(r"(?:^|[^a-z0-9])(bpde|bpu|dqe|bordereau|detail[\s_-]*estimatif|détail[\s_-]*estimatif|prix)(?:$|[^a-z0-9])", name):
        return (2, "BPDE / Prix")
    if re.search(r"(?:^|[^a-z0-9])(cps|cctp|cahier|prescription|technique)(?:$|[^a-z0-9])", name):
        return (3, "CPS / Technique")
    return (4, "Annexe")


def extract_dce_texts_for_prompt(zip_path: Path, max_chars: int = 45000) -> Dict[str, Any]:
    """Extracts and prioritizes text from a cached DCE .zip within a character budget."""
    if not zip_path.exists() or zip_path.stat().st_size == 0:
        return {
            "has_zip": False,
            "files_included": [],
            "files_skipped": [],
            "sections": [],
        }

    worker = AttachmentWorker()
    try:
        result = worker.extract_from_zip_bytes(zip_path.read_bytes(), archive_name=zip_path.name)
    except Exception as e:
        logger.warning(f"DCE zip extraction failed for {zip_path.name}: {e}")
        return {
            "has_zip": True,
            "files_included": [],
            "files_skipped": [f"{zip_path.name} (erreur lecture archive: {e})"],
            "sections": [],
        }

    ranked = sorted(
        result.files,
        key=lambda f: (classify_dce_file_priority(f.filename)[0], f.filename.lower()),
    )

    files_included: List[Dict[str, Any]] = []
    files_skipped: List[str] = []
    sections: List[str] = []
    remaining = max(4000, int(max_chars))

    for idx, ef in enumerate(ranked):
        _, role_label = classify_dce_file_priority(ef.filename)
        text = (ef.text or "").strip()
        if not text:
            files_skipped.append(f"{ef.filename} (aucun texte extractible / scan)")
            continue
        if remaining <= 400:
            files_skipped.append(f"{ef.filename} (budget caractères atteint)")
            continue

        files_left = max(1, len(ranked) - idx)
        # Allow high-priority files (RC/BPDE/CPS) to take a generous slice without starving the rest
        fair_share = max(2500, remaining // files_left)
        slice_limit = min(remaining, max(fair_share, int(max_chars * 0.45)))

        truncated = False
        if len(text) > slice_limit:
            text = text[:slice_limit].rstrip() + "\n[... tronqué pour respecter la limite de contexte ...]"
            truncated = True

        remaining -= len(text)
        sections.append(f"### Fichier : {ef.filename} [{role_label}]\n{text}")
        files_included.append({
            "filename": ef.filename,
            "role": role_label,
            "chars": len(text),
            "truncated": truncated,
        })

    return {
        "has_zip": True,
        "files_included": files_included,
        "files_skipped": files_skipped,
        "sections": sections,
    }


def build_ao_ai_prompt(
    tender: Tender,
    ao_detail: Optional[AoDetail],
    buyer_name: str,
    radar_awards: List[Award],
    dce_bundle: Dict[str, Any],
) -> str:
    """Builds a comprehensive Go/No-Go + Technical/Pricing prompt for any AI chatbot."""
    estimation = getattr(ao_detail, "estimation_mad", None)
    caution = getattr(ao_detail, "caution_provisoire_mad", None)
    procedure_type = getattr(ao_detail, "procedure_type", None) or "AOO"
    attribution_mode = getattr(ao_detail, "attribution_mode", None) or "Moins-disant"
    visite_oblig = getattr(ao_detail, "visite_obligatoire", False)
    visite_date = getattr(ao_detail, "visite_date", None)
    lots = getattr(ao_detail, "lots", None) or []
    refs_req = getattr(ao_detail, "references_requises", None) or []

    deadline_str = tender.deadline_at.strftime("%Y-%m-%d %H:%M") if getattr(tender, "deadline_at", None) else "Non précisée"
    est_line = f"{float(estimation):,.2f} MAD TTC" if estimation is not None else "Non renseignée"
    caution_line = f"{float(caution):,.2f} MAD" if caution is not None else "À vérifier dans le RC"

    # Decree 2-22-431 price thresholds helper
    threshold_notes = "Estimation non disponible — vérifier les seuils dans l'Avis/RC."
    if estimation is not None and float(estimation) > 0:
        est_val = float(estimation)
        threshold_notes = (
            f"Estimation Administration = {est_val:,.2f} MAD TTC. "
            f"Rappel Décret 2-22-431 : repérer tout risque d'offre excessive (> +20% soit {est_val * 1.20:,.2f} MAD) "
            f"ou anormalement basse (< -20% pour travaux / -25% pour fournitures & services, soit {est_val * 0.75:,.2f} à {est_val * 0.80:,.2f} MAD)."
        )

    radar_lines: List[str] = []
    if radar_awards:
        for aw in radar_awards[:8]:
            amt = f"{float(aw.amount_ttc):,.2f} MAD" if getattr(aw, "amount_ttc", None) is not None else "N/A"
            dt = aw.published_at.strftime("%Y-%m-%d") if getattr(aw, "published_at", None) else ""
            radar_lines.append(f"- [{dt}] {aw.reference} | Attributaire: {aw.winner_name} | Montant: {amt} | {aw.title_raw[:120]}")
    else:
        radar_lines.append("- Aucun historique d'attribution trouvé pour cet acheteur dans la base.")

    dce_text_block = "\n\n".join(dce_bundle.get("sections") or [])
    if not dce_text_block:
        dce_text_block = "(Aucun fichier DCE .zip extrait pour le moment — base-toi sur les métadonnées ci-dessus et signale les pièces à vérifier manuellement.)"

    skipped_note = ""
    if dce_bundle.get("files_skipped"):
        skipped_note = "\nFichiers non inclus ou sans texte : " + ", ".join(dce_bundle["files_skipped"])

    return f"""Tu es un expert senior en marchés publics marocains (Décret n° 2-22-431) et en réponse aux Appels d'Offres.
Analyse cet Appel d'Offres (AO) et l'ensemble des pièces du DCE fournies ci-dessous pour produire une synthèse décisionnelle complète avant soumission.

================================================================
1. MÉTADONNÉES DE L'APPEL D'OFFRES
================================================================
- Référence : {tender.reference} (ID Bergag: {tender.portal_id})
- Objet : {tender.title}
- Acheteur public : {buyer_name}
- Procédure / Attribution : {procedure_type} / {attribution_mode}
- Date limite de remise des plis : {deadline_str}
- Lieu d'exécution : {getattr(tender, "execution_location", None) or "Non précisé"}
- Estimation de l'Administration : {est_line}
- Caution provisoire : {caution_line}
- Visite des lieux obligatoire : {"OUI" if visite_oblig else "À vérifier dans le RC"}{f" ({visite_date})" if visite_date else ""}
- Lots connus : {json.dumps(lots, ensure_ascii=False, default=str) if lots else "Unique / à vérifier dans le RC"}
- Qualifications / Références connues : {json.dumps(refs_req, ensure_ascii=False, default=str) if refs_req else "À vérifier dans le RC"}
- Seuils Décret 2-22-431 : {threshold_notes}

================================================================
2. RADAR ACHETEUR & CONCURRENCE (HISTORIQUE BERGAG)
================================================================
{chr(10).join(radar_lines)}

================================================================
3. CONTENU EXTRAIT DES PIÈCES DU DCE (RC · BPDE · CPS)
================================================================
{dce_text_block}{skipped_note}

================================================================
4. FORMAT DE SYNTHÈSE ATTENDU (À PRODUIRE EN MARKDOWN)
================================================================
Réponds uniquement avec une synthèse structurée, factuelle et actionnable (cite les numéros d'articles/pages quand disponibles, et signale explicitement toute information manquante) selon exactement ces 5 sections :

## 1. Verdict Go / No-Go & Risques Éliminatoires
- **Décision recommandée** : `GO` / `GO SOUS RÉSERVE` / `NO-GO` (avec justification en 2 lignes)
- **Date limite & Visite des lieux** : date/heure exacte, visite obligatoire ou non, conséquences
- **Caution provisoire** : montant exact par lot et modalités
- **Qualifications, Agréments & Références exigées** : capacité technique/financière, attestations de bonne exécution, effectifs/matériel
- **Allotissement** : lot unique ou multi-lots (et possibilité de soumissionner à un ou plusieurs lots)

## 2. Analyse Technique & Clauses du CPS
- **Périmètre technique clé** : livrables, normes, marques/équivalences, contraintes majeures
- **Délai d'exécution & Planning** : durée, date de démarrage, livraisons partielles
- **Garantie, SAV & Pénalités** : durée de garantie, retenue de garantie, taux/plafond des pénalités de retard
- **Points de vigilance / pièges contractuels**

## 3. Analyse Financière, BPDE & Décret 2-22-431
- **Postes principaux du BPDE** : résumer les postes à plus fort poids financier/technique
- **Positionnement Prix vs Estimation** : analyse des seuils d'offre excessive / anormalement basse (Décret 2-22-431) et marge de manœuvre

## 4. Intelligence Acheteur & Concurrence
- **Profil de l'acheteur & concurrents probables** (à partir du Radar ci-dessus et du type de marché)
- **Leviers pour se différencier** (technique / prix / délais)

## 5. Checklist Dossier Avant Dépôt (`marchespublics.gov.ma`)
- Liste à cocher (`- [ ] ...`) des pièces exactes exigées pour le **Dossier Administratif**, **Dossier Technique (& Additif)** et **Offre Financière**.
"""


class AoBriefSaveRequest(BaseModel):
    decision: str = ""
    summary: str = ""


@router.get("/api/ao/{portal_id}/ai-prompt")
async def generate_ao_ai_prompt(
    portal_id: int,
    max_chars: int = Query(45000, ge=4000, le=150000),
    include_radar: bool = Query(True),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Generates a complete Go/No-Go + Technical/Pricing AI prompt using AO metadata, Radar, and DCE files."""
    t = (await session.execute(select(Tender).where(Tender.portal_id == portal_id))).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    ao_detail = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
    buyer_name = "Administration publique"
    if getattr(t, "buyer_id", None):
        buyer = (await session.execute(select(Buyer).where(Buyer.id == t.buyer_id))).scalar_one_or_none()
        if buyer:
            buyer_name = getattr(buyer, "official_name", None) or buyer_name

    radar_awards: List[Award] = []
    if include_radar:
        try:
            search_term = (buyer_name or "").split("(")[0].strip()[:40]
            if search_term and search_term != "Administration publique":
                stmt = (
                    select(Award)
                    .where(Award.buyer_name_raw.ilike(f"%{search_term}%"))
                    .order_by(desc(Award.published_at))
                    .limit(8)
                )
                radar_awards = list((await session.execute(stmt)).scalars().all())
        except Exception as e:
            logger.debug(f"Radar lookup skipped for #{portal_id}: {e}")

    zip_path = ATTACHMENTS_CACHE_DIR / f"tender_{portal_id}.zip"
    dce_bundle = extract_dce_texts_for_prompt(zip_path, max_chars=max_chars)
    prompt = build_ao_ai_prompt(t, ao_detail, buyer_name, radar_awards, dce_bundle)

    return {
        "portal_id": portal_id,
        "reference": t.reference,
        "prompt": prompt,
        "char_count": len(prompt),
        "approx_tokens": max(1, len(prompt) // 4),
        "has_zip": dce_bundle["has_zip"],
        "files_included": dce_bundle["files_included"],
        "files_skipped": dce_bundle["files_skipped"],
        "radar_awards_count": len(radar_awards),
    }


@router.get("/api/ao/{portal_id}/ai-brief")
async def get_ao_ai_brief(
    portal_id: int,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Returns the saved AI summary and Go/No-Go decision for an AO."""
    return load_ao_brief(portal_id)


@router.post("/api/ao/{portal_id}/ai-brief")
async def save_ao_ai_brief(
    portal_id: int,
    payload: AoBriefSaveRequest,
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Saves the AI-generated summary and Go/No-Go decision for an AO."""
    decision = (payload.decision or "").strip().upper()
    if decision not in VALID_DECISIONS:
        raise HTTPException(status_code=400, detail="Décision invalide (GO, STUDY, NO-GO ou vide).")
    saved = save_ao_brief(
        portal_id=portal_id,
        decision=decision,
        summary=(payload.summary or "").strip(),
        updated_by=user.email,
    )
    return {"success": True, **saved}
