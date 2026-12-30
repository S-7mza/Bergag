"""PDF- and vector-grounded required-documents extractor & register merger (Engine v3.x).

Solves the gap where generic AO placeholders ("Dossier administratif (selon RC)") replaced
exact RC Article 9/10/15, Avis, and CPS documentary requirements.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_VALID_CATEGORIES = {
    "submission",
    "conditional_eligibility",
    "after_award",
    "delivery_acceptance_payment",
}
_VALID_REQ_STATUS = {
    "MANDATORY_AT_SUBMISSION",
    "CONDITIONALLY_REQUIRED_AT_SUBMISSION",
    "REQUIRED_AFTER_AWARD",
    "REQUIRED_FOR_DELIVERY",
    "REQUIRED_FOR_PAYMENT",
    "REQUIRED_FOR_ACCEPTANCE",
}
_VALID_PARTIES = {
    "BIDDER",
    "BUYER",
    "SUPPLIER",
    "MANUFACTURER",
    "PARTNER",
    "AUTHORITY",
    "BIDDER_AND_BUYER",
    "BIDDER_OR_PARTNER",
    "SUPPLIER_OR_MANUFACTURER",
}
_VALID_EVIDENCE = {"PROVIDED_AND_VALID", "NOT_APPLICABLE"}
_INVALID_EVIDENCE = {"PROVIDED_BUT_EXPIRED", "PROVIDED_BUT_INCOMPLETE", "PROVIDED_BUT_SCOPE_MISMATCH"}

_DOC_KEYWORD_RE = re.compile(
    r"(?:dossier\s+administratif|dossier\s+technique|offre\s+technique|offre\s+financi[èe]re|"
    r"pi[èe]ce\s*\d|acte\s+d['’]engagement|bordereau\s+des\s+prix|cautionnement\s+provisoire|"
    r"cautionnement\s+d[ée]finitif|retenue\s+de\s+garantie|d[ée]claration\s+sur\s+l['’]honneur|"
    r"attestation\s+(?:fiscale|cnss|de\s+r[ée]f[ée]rence|de\s+l['’][ée]diteur|d['’]assurance|d['’]immatriculation)|"
    r"registre\s+de\s+commerce|mod[èe]le\s*9|statuts|procuration|pouvoirs|"
    r"curriculum\s+vitae|\bcv\b|dipl[ôo]me|certificat|certification|"
    r"groupement|coop[ée]rative|auto[- ]entrepreneur|[ée]tablissement\s+public|"
    r"confidentialit[ée]|assurance|enregistrement|r[ée]ception\s+provisoire|r[ée]ception\s+d[ée]finitive|"
    r"modalit[ée]s\s+de\s+paiement|service\s+fait|pv\s+de\s+r[ée]ception|facture|bon\s+de\s+livraison|"
    r"enveloppe\s+[ée]lectronique|signature\s+[ée]lectronique|article\s*(?:9|10|12|14|15|17|18|20|24|32)\b|"
    r"échantillon|echantillon|prospectus|catalogue|fiche\s+technique|agr[ée]ment|visite\s+des\s+lieux)",
    re.IGNORECASE,
)

DOCUMENT_GROUNDER_SYSTEM_PROMPT = (
    "Tu es un auditeur expert des marchés publics marocains (Décret 2-22-431, Arrêté 1692-23, Arrêté 1689-23).\n"
    "Tâche : à partir EXCLUSIVEMENT des extraits réels du RC, de l'Avis et du CPS fournis ci-dessous, "
    "établir la liste COMPLÈTE, PRÉCISE et VÉRIFIÉE de toutes les pièces exigées.\n\n"
    "Règles strictes :\n"
    "1. ZERO invention : ne cite QUE les documents réellement présents dans les extraits. "
    "Si un document n'apparaît pas dans les extraits, ne l'ajoute pas.\n"
    "2. Remplace les intitulés vagues par les exigences EXACTES et chiffrées lues dans les PDF :\n"
    "   - ex. « Cautionnement provisoire dématérialisé (60 000 DH — via portail uniquement) »\n"
    "   - ex. « Attestations de référence (min. 3, ≥ 2 000 000 DH chacune, cumul ≥ 6 000 000 DH, depuis 2020) »\n"
    "   - ex. « Déclaration sur l'honneur (modèle 9-1, Arrêté 1689-23) »\n"
    "   - ex. « Offre technique — Pièce 5 : CV signés (CP ≥ 8 ans, min. 5 devs ≥ 5 ans, 2 testeurs ≥ 3 ans, ...) »\n"
    "3. Classe chaque document dans la BONNE catégorie :\n"
    "   - 'submission' : obligatoire pour TOUT concurrent au dépôt des plis (Dossier administratif Art. 9-A-1, Dossier technique Art. 9-B, CPS/RC paraphés & signés, Offre technique Pièces 1..N exigées de tous, Offre financière).\n"
    "   - 'conditional_eligibility' : exigé SEULEMENT selon le profil/cas (groupement, coopérative, auto-entrepreneur, établissement public, concurrent étranger, 2 solutions distinctes, sous-traitance, agrément conditionnel, échantillon conditionnel).\n"
    "   - 'after_award' : exigé du concurrent auquel il est envisagé d'attribuer le marché (Art. 43 / Art. 15 : attestation fiscale <1 an, CNSS <1 an, modèle 9 RC, pièces équivalentes étranger) ou avant démarrage/notification (cautionnement définitif, assurances, engagement de confidentialité signé, formalités d'enregistrement).\n"
    "   - 'delivery_acceptance_payment' : livraison, réception provisoire/définitive, PV de service fait, décompte/facture.\n"
    "4. Pour 'responsible_party', utilise UNIQUEMENT : BIDDER | BUYER | SUPPLIER | MANUFACTURER | PARTNER | BIDDER_AND_BUYER | BIDDER_OR_PARTNER.\n"
    "5. Pour 'requirement_status', utilise UNIQUEMENT : MANDATORY_AT_SUBMISSION | CONDITIONALLY_REQUIRED_AT_SUBMISSION | REQUIRED_AFTER_AWARD | REQUIRED_FOR_DELIVERY | REQUIRED_FOR_PAYMENT | REQUIRED_FOR_ACCEPTANCE.\n"
    "6. Cite toujours le nom exact du fichier source ('source_document'), la clause/article ('legal_article'), et un bref extrait exact ('evidence_quote' ≤ 140 car.).\n"
    "7. Garde les libellés courts, clairs et lisibles en français (≤ 100 car. pour 'document_name').\n"
    "8. Maximum 20 documents les plus critiques/distincts (ne fusionne pas les pièces distinctes de l'Offre technique).\n"
    "9. N'utilise JAMAIS de guillemets doubles droits à l'intérieur des valeurs texte (remplace par « »).\n"
    "Réponds UNIQUEMENT en JSON valide conforme au schéma :\n"
    '{"documents":[{"document_name":"string","document_category":"submission|conditional_eligibility|after_award|delivery_acceptance_payment",'
    '"requirement_status":"MANDATORY_AT_SUBMISSION|CONDITIONALLY_REQUIRED_AT_SUBMISSION|REQUIRED_AFTER_AWARD|REQUIRED_FOR_DELIVERY|REQUIRED_FOR_PAYMENT|REQUIRED_FOR_ACCEPTANCE",'
    '"mandatory_reason":"<=140 car.","condition_note":"<=100 car. ou null",'
    '"responsible_party":"BIDDER|BUYER|SUPPLIER|MANUFACTURER|PARTNER|BIDDER_AND_BUYER|BIDDER_OR_PARTNER",'
    '"source_document":"nom exact fichier","legal_article":"<=50 car.","elimination_risk":bool,'
    '"evidence_quote":"<=100 car."}],'
    '"envelopes_summary":"<=220 car. ou null",'
    '"electronic_signature_rule":"<=180 car. ou null",'
    '"missing_or_unreadable_files":["string"]}'
)


def _strip_binary_garbage(text: str) -> str:
    """Drop binary/JPEG noise lines often decoded from legacy OLE `.doc` files while keeping French/Arabic text."""
    clean_lines: List[str] = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if not s:
            clean_lines.append("")
            continue
        if len(s) >= 24 and (
            "ÿÿÿÿ" in s
            or "CDEFGHIJSTUVWXYZ" in s
            or "cdefghijstuvwxyz" in s
            or "INCLUDEPICTURE" in s
        ):
            continue
        # Reject lines dominated by Latin-1 extended mojibake / control symbols (never Arabic \u0600-\u06ff)
        bad = sum(
            1
            for ch in s
            if (0x00 <= ord(ch) < 0x20 and ch not in "\t")
            or ch in ("\ufffd", "ÿ", "þ", "ý", "ø", "ð", "ñ", "Ð", "Ñ", "Þ", "×", "Ø")
        )
        if len(s) >= 10 and (bad / len(s)) > 0.25:
            continue
        clean_lines.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(clean_lines)).strip()


def _file_role_rank(filename: str) -> Tuple[int, str]:
    nm = (filename or "").lower()
    if re.search(r"(?:^|[^a-z0-9])(additif|rectificatif|modificatif|erratum)(?:$|[^a-z0-9])", nm):
        return (0, nm)
    if re.search(r"(?:^|[^a-z0-9])(rc|reglement|règlement)(?:$|[^a-z0-9])", nm):
        return (1, nm)
    if re.search(r"(?:^|[^a-z0-9])(avis)(?:$|[^a-z0-9])", nm):
        return (2, nm)
    if re.search(r"(?:^|[^a-z0-9])(cps|cctp|tdr|cahier|charge|prescription|descriptif)(?:$|[^a-z0-9])", nm):
        return (3, nm)
    if re.search(r"(?:^|[^a-z0-9])(bpde|bpu|dqe|bordereau)(?:$|[^a-z0-9])", nm):
        return (4, nm)
    return (5, nm)


def _basename(fn: str) -> str:
    s = str(fn or "").replace("\\", "/").strip()
    return s.rsplit("/", 1)[-1].strip()


def _is_rc_file(fn: str) -> bool:
    return bool(re.search(r"(?:^|[^a-z0-9])(rc|reglement|règlement)(?:$|[^a-z0-9])", _basename(fn).lower()))


def _is_cps_file(fn: str) -> bool:
    return bool(re.search(r"(?:^|[^a-z0-9])(cps|cctp|tdr|cahier|prescription)(?:$|[^a-z0-9])", _basename(fn).lower()))


def _is_avis_file(fn: str) -> bool:
    return bool(re.search(r"(?:^|[^a-z0-9])(avis)(?:$|[^a-z0-9])", _basename(fn).lower()))


def _classify_official_template(fn: str) -> Optional[Dict[str, str]]:
    """Detect official buyer-supplied PDFs inside a DCE ZIP (AE, DH, BPDE, CPS, RC)."""
    base = _basename(fn)
    low = base.lower()
    if not low:
        return None
    if re.search(r"(?:^|[^a-z0-9])(ae|acte[\s_-]*d[\s'’_-]*engagement)(?:$|[^a-z0-9])", low):
        return {"filename": fn, "basename": base, "kind": "ae", "label": "Acte d'engagement (modèle)", "doc_code": "acte_engagement"}
    if re.search(r"(?:^|[^a-z0-9])(dh|declaration|déclaration[\s_-]*honneur)(?:$|[^a-z0-9])", low):
        return {"filename": fn, "basename": base, "kind": "dh", "label": "Déclaration sur l'honneur (modèle)", "doc_code": "declaration_honneur"}
    if re.search(r"(?:^|[^a-z0-9])(bpde|bpu|dqe|bordereau)(?:$|[^a-z0-9])", low):
        return {"filename": fn, "basename": base, "kind": "bpde", "label": "Bordereau des prix (modèle)", "doc_code": "bpde"}
    if _is_cps_file(base):
        return {"filename": fn, "basename": base, "kind": "cps", "label": "CPS (à parapher & signer)", "doc_code": "cps_rc_signed"}
    if _is_rc_file(base):
        return {"filename": fn, "basename": base, "kind": "rc", "label": "RC (à parapher & signer)", "doc_code": "cps_rc_signed"}
    return None


def _norm_key(text: str) -> str:
    s = re.sub(r"[^a-z0-9àâçéèêëîïôùûüÿ]+", " ", (text or "").lower()).strip()
    return re.sub(r"\s+", " ", s)


def _extract_rc_cps_sections(filename: str, text: str, max_file_chars: int) -> str:
    """Keep high-signal documentary articles from RC/Avis/CPS without losing Art. 9, 10, 15, or CPS annexes."""
    cleaned = _strip_binary_garbage(text)
    if not cleaned:
        return ""
    if len(cleaned) <= max_file_chars:
        return cleaned

    is_rc = _is_rc_file(filename)
    is_cps = _is_cps_file(filename)
    parts: List[str] = []
    used = 0

    def _add_slice(start: int, end: int) -> None:
        nonlocal used
        s = max(0, start)
        e = min(len(cleaned), end)
        if e <= s or used >= max_file_chars:
            return
        chunk = cleaned[s:e].strip()
        if not chunk:
            return
        budget = max_file_chars - used
        if len(chunk) > budget:
            chunk = chunk[:budget].rstrip()
        parts.append(chunk)
        used += len(chunk) + 8

    if is_rc:
        # Always include RC Art. 9 through Art. 16 (capacités, dossiers, dépôt, pièces attributaire)
        m_start = re.search(r"(?:ARTICLE\s+9\b|JUSTIFICATION\s+DES\s+CAPACIT|DOSSIER\s+ADMINISTRATIF)", cleaned, re.I)
        if m_start:
            m_end = re.search(r"ARTICLE\s+1[789]\b", cleaned[m_start.start() + 500:], re.I)
            end_idx = (m_start.start() + 500 + m_end.start()) if m_end else min(len(cleaned), m_start.start() + 20000)
            _add_slice(m_start.start() - 120, end_idx)
        # Also catch any Annexes (Acte d'engagement, déclaration sur l'honneur, etc.)
        m_ann = re.search(r"\bANNEXE\s*(?:1|I)\b", cleaned, re.I)
        if m_ann and used < max_file_chars - 1200:
            _add_slice(m_ann.start() - 40, m_ann.start() + 2500)
        if not parts:
            _add_slice(0, max_file_chars)
        return "\n[...]\n".join(parts)

    if is_cps:
        # Keep targeted articles about cautionnement, assurances, réception, paiement, enregistrement, confidentialité, annexe 1
        seen_ranges: List[Tuple[int, int]] = []
        for m in re.finditer(
            r"(?:^|\n)\s*((?:ARTICLE|Article)\s+\d+[^\n]{0,120}|ANNEXE\s*\d+[^\n]{0,80})",
            cleaned,
        ):
            hdr = m.group(1)
            if re.search(
                r"(caution|garantie|assurance|r[ée]ception|paiement|r[èe]glement|enregistrement|confidentialit|"
                r"d[ée]lai|livrable|appr[ée]ciation|profil|obligation|sous[- ]traitance|annexe|pi[èe]ce)",
                hdr,
                re.I,
            ):
                s = m.start()
                nxt = re.search(r"\n\s*(?:ARTICLE|Article)\s+\d+\s*[:–-]", cleaned[s + 20:])
                e = min(len(cleaned), (s + 20 + nxt.start()) if nxt else s + 1800)
                e = min(e, s + 2200)
                if not any(s < pe and e > ps for ps, pe in seen_ranges):
                    seen_ranges.append((s, e))
        for s, e in seen_ranges:
            if used >= max_file_chars:
                break
            _add_slice(s, e)
        if not parts:
            _add_slice(0, min(len(cleaned), max_file_chars))
        return "\n[...]\n".join(parts)

    # Avis or other attachments: prioritize head + keyword windows
    _add_slice(0, min(len(cleaned), max_file_chars))
    return "\n[...]\n".join(parts)


def extract_doc_requirements_evidence(
    dce_bundle: Optional[Dict[str, Any]],
    *,
    indexed_chunks: Optional[List[Dict[str, Any]]] = None,
    max_chars: int = 38000,
) -> Tuple[str, Dict[str, Any]]:
    """Combine vector-indexed `dce_chunks` and full `dce_bundle` files into clean RC/Avis/CPS evidence + audit metadata."""
    files_inc = list((dce_bundle or {}).get("files_included") or [])
    files_in_zip = [str(f.get("filename") or "") for f in files_inc if f.get("filename")]

    # Aggregate vector coverage stats
    vec_files: Dict[str, int] = {}
    vec_texts_by_file: Dict[str, List[str]] = {}
    for ch in (indexed_chunks or []):
        if not isinstance(ch, dict):
            continue
        fn = str(ch.get("file_name") or "").strip()
        if not fn or fn == "BPDE_VERIFIE_UTILISATEUR.md":
            continue
        vec_files[fn] = vec_files.get(fn, 0) + 1
        tx = _strip_binary_garbage(str(ch.get("text") or ""))
        if tx:
            vec_texts_by_file.setdefault(fn, []).append(tx)

    # Prefer full `dce_bundle` file text (never misses boundaries); supplement with vector-only files
    by_file: Dict[str, str] = {}
    doc_types_by_file: Dict[str, str] = {}
    for f in files_inc:
        fn = str(f.get("filename") or "").strip()
        if not fn:
            continue
        cleaned = _strip_binary_garbage(str(f.get("text") or ""))
        if cleaned:
            by_file[fn] = cleaned
        dt = str(f.get("doc_type") or "").strip().lower()
        if dt:
            doc_types_by_file[fn] = dt
    for fn, chunks_txt in vec_texts_by_file.items():
        if fn not in by_file and chunks_txt:
            by_file[fn] = "\n\n".join(chunks_txt)

    def _eff_rank(fn: str) -> Tuple[int, str]:
        dt = doc_types_by_file.get(fn)
        if dt == "rc":
            return (1, fn.lower())
        if dt == "avis":
            return (2, fn.lower())
        if dt == "cps":
            return (3, fn.lower())
        return _file_role_rank(fn)

    ranked_files = sorted(by_file.keys(), key=_eff_rank)
    sections: List[str] = []
    remaining = max(6000, int(max_chars))
    unreadable_files: List[str] = []

    for fn in files_in_zip:
        if fn not in by_file:
            unreadable_files.append(fn)

    # Allocate generous budget to RC first (Art. 9/10/15), then Avis, then CPS
    for idx, fn in enumerate(ranked_files):
        if remaining <= 600:
            break
        raw_text = by_file[fn]
        dt = doc_types_by_file.get(fn)
        if dt == "rc" or _is_rc_file(fn):
            share = min(remaining, max(16000, int(max_chars * 0.60)))
        elif dt == "avis" or _is_avis_file(fn):
            share = min(remaining, 4500)
        elif dt == "cps" or _is_cps_file(fn):
            share = min(remaining, max(8000, remaining))
        else:
            files_left = max(1, len(ranked_files) - idx)
            share = min(remaining, max(2000, remaining // files_left))
        excerpt = _extract_rc_cps_sections(fn, raw_text, share)
        if not excerpt:
            continue
        sections.append(f"=== FICHIER : {fn} ===\n{excerpt}")
        remaining -= len(excerpt)

    combined = "\n\n".join(sections)
    rc_chunks = sum(c for fn, c in vec_files.items() if _is_rc_file(fn))
    cps_chunks = sum(c for fn, c in vec_files.items() if _is_cps_file(fn))
    avis_chunks = sum(c for fn, c in vec_files.items() if _is_avis_file(fn))
    vec_basenames = {_basename(fn).lower() for fn in vec_files}
    missing_from_vectors = [
        fn for fn in files_in_zip
        if fn in by_file and fn not in vec_files and _basename(fn).lower() not in vec_basenames
    ]
    critical_missing_from_vectors = [
        fn for fn in missing_from_vectors
        if _is_rc_file(fn) or _is_cps_file(fn) or _is_avis_file(fn)
    ]
    official_templates: List[Dict[str, str]] = []
    seen_tpl_keys = set()
    for fn in files_in_zip:
        tpl = _classify_official_template(fn)
        if tpl and (tpl["kind"], tpl["basename"].lower()) not in seen_tpl_keys:
            official_templates.append(tpl)
            seen_tpl_keys.add((tpl["kind"], tpl["basename"].lower()))

    vector_review = {
        "verified_against_pdfs": bool(sections),
        "files_in_zip": files_in_zip,
        "files_in_vectors": sorted(vec_files.keys()),
        "total_chunks_in_vectors": sum(vec_files.values()),
        "rc_chunks_count": rc_chunks,
        "cps_chunks_count": cps_chunks,
        "avis_chunks_count": avis_chunks,
        "missing_from_vectors": missing_from_vectors,
        "critical_missing_from_vectors": critical_missing_from_vectors,
        "official_templates": official_templates,
        "unreadable_files": unreadable_files,
        "clauses_extracted_chars": len(combined),
    }
    return combined, vector_review


async def ground_required_documents_from_pdfs(
    *,
    source_type: str,
    title: str,
    dce_bundle: Optional[Dict[str, Any]],
    indexed_chunks: Optional[List[Dict[str, Any]]] = None,
    config: Optional[Dict[str, Any]] = None,
    stage_caller: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Run a focused PDF + vector extraction pass to obtain exact required documents per category."""
    from src.engine.v3.pipeline import _call_gemini_stage

    evidence_text, vector_review = extract_doc_requirements_evidence(
        dce_bundle,
        indexed_chunks=indexed_chunks,
    )
    if not evidence_text.strip():
        return {
            "status": "skipped_no_evidence",
            "error": None,
            "documents": [],
            "envelopes_summary": None,
            "electronic_signature_rule": None,
            "missing_or_unreadable_files": vector_review.get("unreadable_files") or [],
            "vector_review": vector_review,
            "cost_usd": 0.0,
            "latency_ms": 0,
            "model": None,
        }

    cfg = config or {}
    model = str(cfg.get("v3_stage1_model") or cfg.get("default_model") or "gemini-3.5-flash-lite")
    caller = stage_caller or _call_gemini_stage
    valid_files = set(vector_review.get("files_in_zip") or []) | set(vector_review.get("files_in_vectors") or [])

    user_payload = (
        f"TYPE : {'Bon de commande (BDC Art. 91)' if (source_type or '').lower() != 'ao' else 'Appel d’Offres (AO)'}\n"
        f"OBJET : {title}\n"
        f"FICHIERS DISPONIBLES : {', '.join(sorted(valid_files))}\n\n"
        f"EXTRAITS DES PIÈCES DU DOSSIER :\n{evidence_text}"
    )

    t0 = time.perf_counter()
    res: Optional[Dict[str, Any]] = None
    last_err: Optional[Exception] = None
    total_cost = 0.0
    for attempt in range(2):
        eff_prompt = (
            DOCUMENT_GROUNDER_SYSTEM_PROMPT
            if attempt == 0
            else (
                DOCUMENT_GROUNDER_SYSTEM_PROMPT
                + "\nIMPORTANT : Limite STRICTEMENT à 14 documents clés maximum, champs ultra-courts (<=80 car.), JSON strict sans virgule finale ni guillemets doubles internes."
            )
        )
        try:
            res = await asyncio.wait_for(
                caller(
                    system_instruction=eff_prompt,
                    user_payload=user_payload,
                    model=model,
                    max_output_tokens=6000,
                    temperature=0.0,
                    timeout_s=45,
                    config=cfg,
                ),
                timeout=50,
            )
            total_cost += float(res.get("cost_usd") or 0.0)
            break
        except Exception as exc:
            last_err = exc
            logger.warning("document_grounder attempt %d failed: %s", attempt + 1, exc)
    if res is None:
        return {
            "status": "error",
            "error": str(last_err or "document_grounder_failed")[:240],
            "documents": [],
            "envelopes_summary": None,
            "electronic_signature_rule": None,
            "missing_or_unreadable_files": vector_review.get("unreadable_files") or [],
            "vector_review": vector_review,
            "cost_usd": round(total_cost, 6),
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "model": model,
        }
    lat_ms = int((time.perf_counter() - t0) * 1000)
    parsed = res.get("parsed") if isinstance(res.get("parsed"), dict) else {}

    normalized_docs: List[Dict[str, Any]] = []
    seen_names: set[str] = set()
    cat_counters = {c: 0 for c in _VALID_CATEGORIES}
    cat_prefix = {
        "submission": "DOC-PDF-SUB",
        "conditional_eligibility": "DOC-PDF-COND",
        "after_award": "DOC-PDF-AWD",
        "delivery_acceptance_payment": "DOC-PDF-DEL",
    }
    default_req_by_cat = {
        "submission": "MANDATORY_AT_SUBMISSION",
        "conditional_eligibility": "CONDITIONALLY_REQUIRED_AT_SUBMISSION",
        "after_award": "REQUIRED_AFTER_AWARD",
        "delivery_acceptance_payment": "REQUIRED_FOR_ACCEPTANCE",
    }

    for raw in list(parsed.get("documents") or [])[:32]:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("document_name") or "").strip()
        if not name:
            continue
        nkey = _norm_key(name)
        if nkey in seen_names:
            continue
        seen_names.add(nkey)

        cat = str(raw.get("document_category") or "submission").strip().lower()
        if cat not in _VALID_CATEGORIES:
            cat = "submission"
        req = str(raw.get("requirement_status") or default_req_by_cat[cat]).strip().upper()
        if req not in _VALID_REQ_STATUS:
            req = default_req_by_cat[cat]
        party = str(raw.get("responsible_party") or "BIDDER").strip().upper()
        if party not in _VALID_PARTIES:
            party = "BIDDER"

        src_doc = str(raw.get("source_document") or "").strip() or None
        if src_doc and valid_files and src_doc not in valid_files:
            # Soft-match by substring in case the model stripped a suffix
            match = next((vf for vf in valid_files if src_doc.lower() in vf.lower() or vf.lower() in src_doc.lower()), None)
            src_doc = match or src_doc

        cat_counters[cat] += 1
        did = f"{cat_prefix[cat]}-{cat_counters[cat]:02d}"
        elim = bool(raw.get("elimination_risk", cat == "submission"))
        reason = str(raw.get("mandatory_reason") or "").strip() or "Exigé par les pièces du dossier."
        cond_note = str(raw.get("condition_note") or "").strip() or None
        if cond_note and cond_note.lower() not in reason.lower():
            reason = f"{reason} ({cond_note})"

        normalized_docs.append({
            "document_id": did,
            "document_name": name[:140],
            "document_category": cat,
            "requirement_status": req,
            "evidence_status": "NOT_PROVIDED",
            "mandatory_reason": reason[:260],
            "applicable_scope": "BDC" if (source_type or "").lower() != "ao" else "AO",
            "related_lot_or_line": None,
            "source_document": src_doc,
            "source_page": None,
            "legal_article": str(raw.get("legal_article") or "").strip()[:80] or None,
            "issuing_authority": None,
            "responsible_party": party,
            "who_should_request_it": party,
            "submission_stage": (
                "SUBMISSION" if cat in ("submission", "conditional_eligibility")
                else ("AFTER_AWARD" if cat == "after_award" else "DELIVERY")
            ),
            "required_format": "PDF signé électroniquement" if cat == "submission" else None,
            "validity_period": None,
            "signature_or_stamp_requirement": (
                "Signature électronique individuelle requise" if cat == "submission" else None
            ),
            "consequence_if_missing": (
                "Risque éliminatoire / rejet de l'offre" if elim and cat in ("submission", "conditional_eligibility")
                else ("Retard ou blocage d'exécution/paiement" if cat in ("after_award", "delivery_acceptance_payment") else "Non-conformité potentielle")
            ),
            "priority": "HIGH" if (cat == "submission" or elim) else "MEDIUM",
            "deadline": None,
            "next_action": f"Préparer et vérifier : {name[:100]}",
            "verification_notes": None,
            "evidence_quote": str(raw.get("evidence_quote") or "").strip()[:180] or None,
            "pdf_verified": True,
        })

    return {
        "status": "ok",
        "error": None,
        "documents": normalized_docs,
        "envelopes_summary": str(parsed.get("envelopes_summary") or "").strip()[:320] or None,
        "electronic_signature_rule": str(parsed.get("electronic_signature_rule") or "").strip()[:260] or None,
        "missing_or_unreadable_files": list(
            dict.fromkeys((vector_review.get("unreadable_files") or []) + list(parsed.get("missing_or_unreadable_files") or []))
        ),
        "vector_review": vector_review,
        "cost_usd": round(total_cost, 6),
        "latency_ms": lat_ms,
        "model": res.get("model") or model,
    }


def apply_grounded_documents_to_register(
    documentation: Optional[Dict[str, Any]],
    grounded_result: Optional[Dict[str, Any]],
    *,
    evidence_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Merge PDF/vector-grounded documents into the 4+1 register without losing user evidence statuses."""
    reg = dict(documentation or {})
    if not isinstance(grounded_result, dict):
        return reg

    g_docs = [d for d in (grounded_result.get("documents") or []) if isinstance(d, dict)]
    overrides = evidence_overrides if isinstance(evidence_overrides, dict) else {}

    # Also capture prior statuses from existing register rows (by doc_id and normalized name)
    prior_status_by_id: Dict[str, str] = {}
    prior_status_by_name: Dict[str, str] = {}
    for key in (
        "submission_documents",
        "conditional_eligibility_documents",
        "after_award_documents",
        "delivery_acceptance_payment_documents",
        "internal_pre_sales_documents",
    ):
        for item in (reg.get(key) or []):
            if isinstance(item, dict) and item.get("evidence_status") and item["evidence_status"] != "NOT_PROVIDED":
                if item.get("document_id"):
                    prior_status_by_id[str(item["document_id"])] = str(item["evidence_status"])
                prior_status_by_name[_norm_key(str(item.get("document_name") or ""))] = str(item["evidence_status"])

    def _apply_override(doc: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(doc)
        did = str(out.get("document_id") or "")
        nk = _norm_key(str(out.get("document_name") or ""))
        if did in overrides and overrides[did].get("evidence_status"):
            out["evidence_status"] = str(overrides[did]["evidence_status"])
            if overrides[did].get("notes"):
                out["verification_notes"] = overrides[did]["notes"]
        elif did in prior_status_by_id:
            out["evidence_status"] = prior_status_by_id[did]
        elif nk in prior_status_by_name:
            out["evidence_status"] = prior_status_by_name[nk]
        return out

    by_cat: Dict[str, List[Dict[str, Any]]] = {
        "submission": [],
        "conditional_eligibility": [],
        "after_award": [],
        "delivery_acceptance_payment": [],
    }
    for d in g_docs:
        cat = str(d.get("document_category") or "submission")
        if cat in by_cat:
            by_cat[cat].append(_apply_override(d))

    # Preserve regulatory framework checks if they aren't duplicated
    existing_reg_checks = [
        d for d in (reg.get("conditional_eligibility_documents") or [])
        if isinstance(d, dict) and str(d.get("document_id") or "").startswith("DOC-REG-")
    ]

    if by_cat["submission"]:
        reg["submission_documents"] = by_cat["submission"]
    if by_cat["conditional_eligibility"] or existing_reg_checks:
        seen = {_norm_key(d.get("document_name") or "") for d in by_cat["conditional_eligibility"]}
        merged_cond = list(by_cat["conditional_eligibility"])
        for rc_doc in existing_reg_checks:
            if _norm_key(rc_doc.get("document_name") or "") not in seen:
                merged_cond.append(rc_doc)
        if by_cat["conditional_eligibility"]:
            reg["conditional_eligibility_documents"] = merged_cond
    if by_cat["after_award"]:
        # Keep buyer-notified contract doc (DOC-AWD-BC) and 24h confirmation if not already covered
        seen_awd = {_norm_key(d.get("document_name") or "") for d in by_cat["after_award"]}
        merged_awd = list(by_cat["after_award"])
        for old_a in (reg.get("after_award_documents") or []):
            oid = str((old_a or {}).get("document_id") or "")
            if oid in ("DOC-AWD-CONF24", "DOC-AWD-BC") and _norm_key(old_a.get("document_name") or "") not in seen_awd:
                merged_awd.append(old_a)
        reg["after_award_documents"] = merged_awd
    if by_cat["delivery_acceptance_payment"]:
        seen_del = {_norm_key(d.get("document_name") or "") for d in by_cat["delivery_acceptance_payment"]}
        merged_del = list(by_cat["delivery_acceptance_payment"])
        # Ensure standard closing doc (facture / PV) remains if not explicitly mentioned in truncated CPS
        for old_d in (reg.get("delivery_acceptance_payment_documents") or []):
            nm_old = _norm_key(old_d.get("document_name") or "")
            if not any(tok in s for s in seen_del for tok in nm_old.split()[:2] if len(tok) >= 5):
                merged_del.append(old_d)
        reg["delivery_acceptance_payment_documents"] = merged_del

    # Recompute deterministic readiness & missing lists
    sub_docs = list(reg.get("submission_documents") or [])
    cond_docs = list(reg.get("conditional_eligibility_documents") or [])
    awd_docs = list(reg.get("after_award_documents") or [])
    del_docs = list(reg.get("delivery_acceptance_payment_documents") or [])
    int_docs = list(reg.get("internal_pre_sales_documents") or [])
    all_docs = sub_docs + cond_docs + awd_docs + del_docs + int_docs

    def _readiness(items: List[Dict[str, Any]], *, strict_mandatory: bool = True) -> str:
        if not items:
            return "NOT_APPLICABLE"
        targets = (
            [d for d in items if d.get("requirement_status") in ("MANDATORY_AT_SUBMISSION", "CONDITIONALLY_REQUIRED_AT_SUBMISSION")]
            if strict_mandatory else items
        )
        if not targets:
            return "READY"
        if any(d.get("evidence_status") in _INVALID_EVIDENCE for d in targets):
            return "NOT_READY"
        if all(d.get("evidence_status") in _VALID_EVIDENCE for d in targets):
            return "READY"
        if any(d.get("evidence_status") == "PROVIDED_AND_VALID" for d in targets):
            return "READY_WITH_CONDITIONS"
        return "NOT_VERIFIED"

    sub_r = _readiness(sub_docs)
    elig_r = _readiness(cond_docs)
    sup_r = _readiness(int_docs, strict_mandatory=False)
    exec_r = _readiness(awd_docs + del_docs, strict_mandatory=False)

    if sub_r == "NOT_READY" or elig_r == "NOT_READY":
        overall_r = "NOT_READY"
    elif sub_r == "READY" and elig_r in ("READY", "NOT_APPLICABLE"):
        overall_r = "READY"
    elif sub_r in ("READY", "READY_WITH_CONDITIONS") or elig_r == "READY_WITH_CONDITIONS":
        overall_r = "READY_WITH_CONDITIONS"
    else:
        overall_r = "NOT_VERIFIED"

    reg["overall_readiness"] = overall_r
    reg["submission_readiness"] = sub_r
    reg["eligibility_readiness"] = elig_r
    reg["supplier_readiness"] = sup_r
    reg["execution_readiness"] = exec_r
    reg["missing_documents"] = [d["document_name"] for d in sub_docs + cond_docs if d.get("evidence_status") == "NOT_PROVIDED"]
    reg["expired_documents"] = [d["document_name"] for d in all_docs if d.get("evidence_status") == "PROVIDED_BUT_EXPIRED"]
    reg["invalid_or_incomplete_documents"] = [d["document_name"] for d in all_docs if d.get("evidence_status") in _INVALID_EVIDENCE]
    reg["document_actions"] = [d["next_action"] for d in (sub_docs + cond_docs) if d.get("evidence_status") != "PROVIDED_AND_VALID"][:8]
    reg["documentation_warnings"] = (
        [f"{len(reg['expired_documents'])} document(s) expiré(s) détecté(s)."] if reg["expired_documents"] else []
    )
    reg["pdf_grounded_count"] = len(g_docs)
    reg["pdf_verified_at"] = datetime.now(timezone.utc).isoformat()
    reg["envelopes_summary"] = grounded_result.get("envelopes_summary")
    reg["electronic_signature_rule"] = grounded_result.get("electronic_signature_rule")
    reg["missing_or_unreadable_files"] = grounded_result.get("missing_or_unreadable_files") or []
    reg["vector_review"] = grounded_result.get("vector_review") or {}
    return reg
