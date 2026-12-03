import asyncio
import io
import json
import logging
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.api.auth import User, get_current_user, require_role, user_can_access_profile
from src.database.session import get_db_session
from src.engine.award_similarity import AwardSimilarityEngine
from src.models.tender import AoDetail, Award, Buyer, Tender
from src.profiles.loader import load_profile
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


def classify_dce_file_priority(filename: str, source_type: str = "ao") -> Tuple[int, str]:
    """Ranks attachment files; for BDCs, CPS / Cahier des Charges / Fiche Technique get top priority."""
    name = (filename or "").lower()
    is_cps = bool(re.search(r"(?:^|[^a-z0-9])(cps|cctp|tdr|termes|cahier|charge|prescription|technique|descriptif|specification|spécification|fiche)(?:$|[^a-z0-9])", name))
    is_bpde = bool(re.search(r"(?:^|[^a-z0-9])(bpde|bpu|dqe|bordereau|detail[\s_-]*estimatif|détail[\s_-]*estimatif|prix)(?:$|[^a-z0-9])", name))
    is_rc = bool(re.search(r"(?:^|[^a-z0-9])(rc|reglement|règlement|avis)(?:$|[^a-z0-9])", name))

    if source_type == "bdc":
        if is_cps:
            return (1, "CPS / Technique")
        if is_bpde:
            return (2, "BPDE / Prix")
        if is_rc:
            return (3, "RC / Avis")
        return (4, "Annexe")

    if is_rc:
        return (1, "RC / Avis")
    if is_bpde:
        return (2, "BPDE / Prix")
    if is_cps:
        return (3, "CPS / Technique")
    return (4, "Annexe")


def extract_dce_texts_for_prompt(
    zip_path: Path,
    max_chars: int = 45000,
    source_type: str = "ao",
) -> Dict[str, Any]:
    """Extracts and prioritizes text from a cached DCE/BDC .zip within a character budget."""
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
        key=lambda f: (classify_dce_file_priority(f.filename, source_type=source_type)[0], f.filename.lower()),
    )

    files_included: List[Dict[str, Any]] = []
    files_skipped: List[str] = []
    sections: List[str] = []
    remaining = max(4000, int(max_chars))

    for idx, ef in enumerate(ranked):
        prio, role_label = classify_dce_file_priority(ef.filename, source_type=source_type)
        raw_lines = [re.sub(r"[ \t]{3,}", "  ", ln).rstrip() for ln in (ef.text or "").splitlines()]
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(raw_lines)).strip()
        if not text:
            files_skipped.append(f"{ef.filename} (aucun texte extractible / scan)")
            continue
        if remaining <= 400:
            files_skipped.append(f"{ef.filename} (budget caractères atteint)")
            continue

        files_left = max(1, len(ranked) - idx)
        fair_share = max(2500, remaining // files_left)
        # For BDCs, allow CPS / priority-1 document to consume up to 60% of the DCE budget
        top_share_ratio = 0.60 if (source_type == "bdc" and prio == 1) else 0.45
        slice_limit = min(remaining, max(fair_share, int(max_chars * top_share_ratio)))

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


def build_bdc_ai_prompt(
    tender: Tender,
    buyer_name: str,
    radar_awards: List[Award],
    similarity_data: Dict[str, Any],
    dce_bundle: Dict[str, Any],
    target_margin_pct: float = 25.0,
    tjm_mad: float = 1500.0,
    profile: Optional[Any] = None,
    fetch_warning: Optional[str] = None,
) -> str:
    """Builds a local-AI-friendly Go/No-Go + Detailed Devis & Effort Costing prompt for a BDC."""
    deadline_str = tender.deadline_at.strftime("%Y-%m-%d %H:%M") if getattr(tender, "deadline_at", None) else "Non précisée"
    line_items = list(getattr(tender, "line_items", None) or [])

    if line_items:
        item_rows = ["| N° | Désignation | Spécifications techniques | Unité | Qté | TVA % | Garantie | Marque |",
                     "|---:|---|---|---|---:|---:|---|---|"]
        for it in line_items:
            qty_str = f"{float(it.quantity):g}" if getattr(it, "quantity", None) is not None else "1"
            tva_str = f"{float(it.tva_rate):g}%" if getattr(it, "tva_rate", None) is not None else "20%"
            des = (getattr(it, "designation", None) or "").replace("\n", " ").replace("|", "/")[:300]
            specs = (getattr(it, "technical_specs", None) or "—").replace("\n", " ").replace("|", "/")[:1200]
            unit = (getattr(it, "unit", None) or "U").replace("|", "/")
            warr = (getattr(it, "warranty_required", None) or "—").replace("|", "/")[:60]
            brand = (getattr(it, "extracted_brand", None) or "—").replace("|", "/")[:60]
            item_rows.append(f"| {it.item_order} | {des} | {specs} | {unit} | {qty_str} | {tva_str} | {warr} | {brand} |")
        items_block = "\n".join(item_rows)
    else:
        items_block = "(Aucune ligne structurée en base — analyser à partir de l'objet et des pièces jointes.)"

    # Market Corridor & Competitors from AwardSimilarityEngine
    pe = (similarity_data or {}).get("price_estimation") or {}
    if pe.get("sample_size"):
        corridor_lines = [
            f"- Échantillon BDC similaires : {pe.get('sample_size')} attributions (confiance : {pe.get('confidence', 'N/A')})",
            f"- P25 (Positionnement agressif) : {float(pe.get('p25_mad', 0)):,.2f} MAD TTC",
            f"- Médiane marché : {float(pe.get('median_mad', 0)):,.2f} MAD TTC",
            f"- Moyenne pondérée : {float(pe.get('weighted_avg_mad', 0)):,.2f} MAD TTC",
            f"- P75 (Positionnement confort) : {float(pe.get('p75_mad', 0)):,.2f} MAD TTC",
        ]
    else:
        corridor_lines = ["- Aucun corridor historique similaire disponible pour cet objet."]

    top_comps = (similarity_data or {}).get("top_competitors") or []
    if top_comps:
        comp_strs = [
            f"{c.get('winner_name') or c.get('name') or 'Concurrent'} ({c.get('wins_count', 1)} gain(s), moy. {float(c.get('avg_amount_mad', 0)):,.0f} MAD)"
            for c in top_comps[:5]
        ]
        corridor_lines.append("- Concurrents récurrents sur ce segment : " + " | ".join(comp_strs))

    sim_awards = (similarity_data or {}).get("similar_awards") or []
    if sim_awards:
        corridor_lines.append("- Top BDC similaires attribués :")
        for aw in sim_awards[:5]:
            amt = f"{float(aw.get('amount_ttc', 0)):,.2f} MAD" if aw.get("amount_ttc") is not None else "N/A"
            devis_n = aw.get("devis_received_count") or "?"
            corridor_lines.append(
                f"  * [{aw.get('published_at', '')[:10]}] {aw.get('winner_name', 'N/A')} — {amt} "
                f"({devis_n} devis reçus) | {str(aw.get('title_raw', ''))[:90]}"
            )

    buyer_hist_lines: List[str] = []
    if radar_awards:
        for aw in radar_awards[:5]:
            amt = f"{float(aw.amount_ttc):,.2f} MAD" if getattr(aw, "amount_ttc", None) is not None else "N/A"
            dt = aw.published_at.strftime("%Y-%m-%d") if getattr(aw, "published_at", None) else ""
            buyer_hist_lines.append(f"- [{dt}] {aw.winner_name} — {amt} | {aw.title_raw[:90]}")
    else:
        buyer_hist_lines.append("- Aucune attribution antérieure trouvée pour cet acheteur.")

    dce_text_block = "\n\n".join(dce_bundle.get("sections") or [])
    skipped_files = dce_bundle.get("files_skipped") or []
    if not dce_text_block:
        if dce_bundle.get("has_zip") and skipped_files:
            listed = "\n".join(f"- {s}" for s in skipped_files)
            dce_text_block = (
                "⚠️ Pièce(s) jointe(s) présente(s) dans le dossier .zip mais sans couche texte extractible "
                "(PDF scanné / image — OCR indisponible sur ce nœud) :\n"
                f"{listed}\n"
                "→ Téléchargez ce PDF depuis Bergag et joignez-le directement à votre IA pour lecture visuelle complète."
            )
        else:
            warn_suffix = f" ({fetch_warning})" if fetch_warning else ""
            dce_text_block = f"(Aucune pièce jointe .zip extraite{warn_suffix} — chiffrer sur la base du bordereau et des spécifications ci-dessus.)"
    elif skipped_files:
        dce_text_block += "\n\n[Pièces non extraites / scannées : " + ", ".join(skipped_files) + "]"

    profile_block = "- Profil générique Marchés Publics Maroc (aucun filtre sectoriel spécifique)."
    if profile is not None:
        p_name = getattr(profile, "profile_name", "") or getattr(profile, "profile_id", "")
        p_desc = (getattr(profile, "description", "") or "").strip()
        catalog_items = [getattr(c, "category", "") or getattr(c, "name", "") for c in (getattr(profile, "catalog", None) or [])][:8]
        neg_kws = list(getattr(getattr(profile, "negative_constraints", None), "keywords", None) or [])[:12]
        profile_block = "\n".join([
            f"- Entreprise / Profil actif : {p_name}",
            f"- Positionnement : {p_desc or 'Spécialiste métier'}",
            f"- Domaines catalogue : {', '.join(k for k in catalog_items if k) or 'Voir description'}",
            f"- Exclusions / Hors périmètre : {', '.join(neg_kws) or 'Aucune'}",
        ])

    return f"""Tu es un ingénieur avant-vente & expert achats publics marocains (Décret n° 2-22-431, Article 91 — Bons de Commande ≤ 500 000 MAD TTC).
Analyse ce Bon de Commande (BDC) de bout en bout pour aider à décider **GO / NO-GO** et produire une **proposition complète de Devis chiffré** (coût matériel, effort jours-homme, marge et positionnement marché).

================================================================
0. PROFIL ENTREPRISE & CAPACITÉS
================================================================
{profile_block}

================================================================
1. FICHE BDC & CADRE LÉGAL (ART. 91)
================================================================
- Référence : {tender.reference} (ID Bergag: {tender.portal_id})
- Objet : {tender.title}
- Catégorie / Prestation : {getattr(tender, "main_category", "Fournitures")} / {getattr(tender, "prestation_type", None) or "Standard"}
- Acheteur public : {buyer_name}
- Lieu d'exécution : {getattr(tender, "execution_location", None) or "Non précisé"}
- Date limite de remise des devis : {deadline_str}
- Plafond légal BDC (Art. 91) : 500 000,00 MAD TTC maximum (vérifier cumul annuel acheteur sur cette ligne)
- Paramètres internes de chiffrage : Marge nette cible = {target_margin_pct:.1f}% | TJM Main-d'œuvre / Ingénierie = {tjm_mad:,.0f} MAD HT/jour

================================================================
2. ARTICLES AU BORDEREAU ({len(line_items)} LIGNE(S))
================================================================
{items_block}

================================================================
3. CORRIDOR EMPIRIQUE & RADAR CONCURRENCE
================================================================
{chr(10).join(corridor_lines)}

Historique récent de cet acheteur :
{chr(10).join(buyer_hist_lines)}

================================================================
4. EXTRAIT CPS / PIÈCES JOINTES
================================================================
{dce_text_block}

================================================================
5. FORMAT DE RÉPONSE ATTENDU (EN MARKDOWN STRICT)
================================================================
Réponds directement de façon concise, chiffrée et réaliste pour le marché marocain selon exactement ces 5 sections :

## 1. Verdict Go / No-Go BDC & Audit CPS
- **Décision recommandée** : `GO` / `GO SOUS RÉSERVE` / `NO-GO` (alignement avec le profil entreprise ci-dessus, justification en 2–3 lignes)
- **Audit CPS & Exigences Cachées** : délais d'exécution, garantie exigée, certifications/agréments, livraison/installation, pénalités et écarts bloquants détectés dans le CPS
- **Faisabilité délai & livraison** : charge vs date limite, disponibilité stock/import, lieu d'exécution
- **Pièges techniques & marques** : contraintes de marques, conformité technique poste par poste ou risque plafond 500 000 MAD TTC
- **Intensité concurrentielle** : niveau de guerre des prix attendu selon le nombre de devis historiques

## 2. Estimation Effort & Coûts Internes
Détaille l'estimation de coût de revient réel (HT) :
- **Coût matériel / fournitures / licences (HT)** : fourchette réaliste poste par poste au Maroc
- **Effort mise en œuvre (Jours/Homme)** : nombre de jours estimés × {tjm_mad:,.0f} MAD HT/j (étude, paramétrage, installation, tests, recette)
- **Logistique, transport, garantie & imprévus (HT)**
- **Total Prix Plancher (Seuil de rentabilité)** : Total HT et Total TTC (marge 0%)

## 3. Proposition de Devis Client Détaillé
Produis obligatoirement ce tableau en reprenant **chaque ligne du bordereau** :
| N° | Désignation | Unité | Qté | Coût Revient HT | Marge % | PU Proposé HT | Total HT | Total TTC |
|---:|---|---|---:|---:|---:|---:|---:|---:|

Suivi du récapitulatif :
- **Total HT Proposé**
- **TVA (20%)**
- **Total TTC Proposé** (confirmer qu'il reste `≤ 500 000 MAD TTC`)

## 4. 3 Scénarios de Positionnement Prix
Compare avec le corridor historique ci-dessus :
- **Scénario Agressif (P25)** : montant TTC, marge estimée %, probabilité de gain
- **Scénario Équilibré (Médiane)** : montant TTC, marge estimée %, arbitrage recommandé
- **Scénario Confort (P75)** : montant TTC, marge estimée %, quand l'utiliser

## 5. Checklist Avant Dépôt TGR & Questions à Valider
- Liste `- [ ] ...` des vérifications immédiates (fiches techniques/catalogues, attestation fiscale & CNSS, validité offre, délai livraison engageant).
"""


class AoBriefSaveRequest(BaseModel):
    decision: str = ""
    summary: str = ""


async def _ensure_bdc_zip_cached(
    tender: Tender,
    zip_path: Path,
    session: AsyncSession,
) -> Tuple[bool, Optional[str]]:
    """Auto-fetches and caches a BDC attachment .zip from TGR if missing locally."""
    if zip_path.exists() and zip_path.stat().st_size > 0:
        return False, None

    from src.scraper.client import PortalHttpClient
    from src.scraper.detail_spider import DetailSpider

    ATTACHMENTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    client = PortalHttpClient()
    try:
        attachment_url = getattr(tender, "attachment_url", None)
        if not attachment_url:
            _, detail_data = await asyncio.wait_for(
                DetailSpider(client).fetch_detail(tender.portal_id),
                timeout=10.0,
            )
            attachment_url = detail_data.get("attachment_url")
            if attachment_url:
                tender.attachment_url = attachment_url

        if not attachment_url:
            return False, "aucune pièce jointe publiée sur TGR"

        zip_bytes = await asyncio.wait_for(client.download_binary(attachment_url), timeout=12.0)
        if not zip_bytes or not zipfile.is_zipfile(io.BytesIO(zip_bytes)):
            return False, "fichier TGR non-ZIP ou inaccessible"

        zip_path.write_bytes(zip_bytes)
        tender.attachment_available = True
        await session.commit()
        return True, None
    except Exception as e:
        logger.debug(f"Auto-fetch BDC ZIP skipped for #{tender.portal_id}: {e}")
        return False, f"téléchargement TGR différé ({type(e).__name__})"
    finally:
        await client.close()


@router.get("/api/tenders/{portal_id}/ai-prompt")
@router.get("/api/ao/{portal_id}/ai-prompt")
async def generate_ao_ai_prompt(
    portal_id: int,
    max_chars: int = Query(32000, ge=3000, le=150000),
    include_radar: bool = Query(True),
    target_margin_pct: float = Query(25.0, ge=0.0, le=100.0),
    tjm_mad: float = Query(1500.0, ge=0.0, le=50000.0),
    profile_name: Optional[str] = Query(None, description="Optional sector profile ID"),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Generates a complete Go/No-Go + Technical/Pricing/Devis AI prompt for either an AO or a BDC."""
    stmt = (
        select(Tender)
        .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
        .where(Tender.portal_id == portal_id)
    )
    t = (await session.execute(stmt)).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail=f"Consultation #{portal_id} introuvable.")

    resolved_profile_id = profile_name or getattr(user, "default_profile", None)
    if resolved_profile_id and not user_can_access_profile(user, resolved_profile_id):
        resolved_profile_id = getattr(user, "default_profile", None)
    active_profile = None
    if resolved_profile_id and resolved_profile_id not in ("all", "*"):
        try:
            active_profile = load_profile(resolved_profile_id)
        except FileNotFoundError:
            active_profile = None

    source_type = (getattr(t, "source_type", None) or "bdc").lower()
    buyer_name = "Administration publique"
    if getattr(t, "buyer", None):
        buyer_name = getattr(t.buyer, "official_name", None) or buyer_name
    elif getattr(t, "buyer_id", None):
        buyer = (await session.execute(select(Buyer).where(Buyer.id == t.buyer_id))).scalar_one_or_none()
        if buyer:
            buyer_name = getattr(buyer, "official_name", None) or buyer_name

    radar_awards: List[Award] = []
    if include_radar:
        try:
            search_term = (buyer_name or "").split("(")[0].strip()[:40]
            if search_term and search_term != "Administration publique":
                aw_stmt = (
                    select(Award)
                    .where(Award.buyer_name_raw.ilike(f"%{search_term}%"))
                    .order_by(desc(Award.published_at))
                    .limit(8)
                )
                radar_awards = list((await session.execute(aw_stmt)).scalars().all())
        except Exception as e:
            logger.debug(f"Radar lookup skipped for #{portal_id}: {e}")

    zip_path = ATTACHMENTS_CACHE_DIR / f"tender_{portal_id}.zip"
    auto_fetched_zip = False
    fetch_warning: Optional[str] = None

    from src.api.routes.feed import await_background_attachment_extraction

    if source_type == "ao":
        ao_detail = (await session.execute(select(AoDetail).where(AoDetail.tender_id == portal_id))).scalar_one_or_none()
        await await_background_attachment_extraction(portal_id)
        dce_bundle = await asyncio.to_thread(
            extract_dce_texts_for_prompt, zip_path, max_chars=max_chars, source_type="ao"
        )
        prompt = build_ao_ai_prompt(t, ao_detail, buyer_name, radar_awards, dce_bundle)
    else:
        auto_fetched_zip, fetch_warning = await _ensure_bdc_zip_cached(t, zip_path, session)
        await await_background_attachment_extraction(portal_id)
        similarity_data: Dict[str, Any] = {}
        if include_radar:
            try:
                similarity_data = await AwardSimilarityEngine.find_similar_awards(
                    session=session,
                    tender=t,
                    min_similarity=20.0,
                    limit=8,
                )
            except Exception as e:
                logger.debug(f"Similarity lookup skipped for BDC #{portal_id}: {e}")

        # Reserve budget for BDC line-item table + corridor so compact 12k local AI prompts stay lean
        dce_budget = max(2500, max_chars - 3500)
        dce_bundle = await asyncio.to_thread(
            extract_dce_texts_for_prompt, zip_path, max_chars=dce_budget, source_type="bdc"
        )
        prompt = build_bdc_ai_prompt(
            tender=t,
            buyer_name=buyer_name,
            radar_awards=radar_awards,
            similarity_data=similarity_data,
            dce_bundle=dce_bundle,
            target_margin_pct=target_margin_pct,
            tjm_mad=tjm_mad,
            profile=active_profile,
            fetch_warning=fetch_warning,
        )

    cps_included = any(
        "cps" in (f.get("role") or "").lower() or "cps" in (f.get("filename") or "").lower()
        for f in (dce_bundle.get("files_included") or [])
    )

    return {
        "portal_id": portal_id,
        "source_type": source_type,
        "reference": t.reference,
        "profile_id": resolved_profile_id,
        "prompt": prompt,
        "char_count": len(prompt),
        "approx_tokens": max(1, len(prompt) // 4),
        "has_zip": dce_bundle["has_zip"],
        "cps_included": cps_included,
        "auto_fetched_zip": auto_fetched_zip,
        "fetch_warning": fetch_warning,
        "files_included": dce_bundle["files_included"],
        "files_skipped": dce_bundle["files_skipped"],
        "radar_awards_count": len(radar_awards),
    }


@router.get("/api/tenders/{portal_id}/ai-brief")
@router.get("/api/ao/{portal_id}/ai-brief")
async def get_ao_ai_brief(
    portal_id: int,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Returns the saved AI summary and Go/No-Go decision for an AO or BDC."""
    return load_ao_brief(portal_id)


@router.post("/api/tenders/{portal_id}/ai-brief")
@router.post("/api/ao/{portal_id}/ai-brief")
async def save_ao_ai_brief(
    portal_id: int,
    payload: AoBriefSaveRequest,
    user: User = Depends(require_role(["admin", "analyst"])),
) -> Dict[str, Any]:
    """Saves the AI-generated summary and Go/No-Go decision for an AO or BDC."""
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
