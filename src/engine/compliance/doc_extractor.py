"""Document text & AI-assisted metadata extraction for uploaded vault documents.

Hard invariant:
- NEVER infer a missing expiry date from market practice (e.g., never add +365 days automatically).
- If a date is absent or uncertain, return `None` and flag `needs_confirmation = True`.
"""

from __future__ import annotations

from datetime import date
import io
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from src.engine.compliance.taxonomy import DOC_TYPE_META, get_folder_code_for_doc_type

logger = logging.getLogger(__name__)

_DOC_CLASSIFY_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("attestation_fiscale", re.compile(r"(r[ée]gularit[ée]\s+fiscale|direction\s+g[ée]n[ée]rale\s+des\s+imp[oô]ts|\bsimpl\b|situation\s+fiscale)", re.I)),
    ("attestation_cnss", re.compile(r"(attestation\s+cnss|caisse\s+nationale\s+de\s+s[ée]curit[ée]\s+sociale|damancom|situation\s+de\s+paiement.*cnss)", re.I)),
    ("bds_cnss", re.compile(r"(bordereau\s+de\s+d[ée]claration\s+des\s+salaires|\bbds\b.*cnss)", re.I)),
    ("paiement_cnss", re.compile(r"(bordereau\s+de\s+paiement.*cnss|r[ée]c[ée]piss[ée]\s+de\s+paiement.*cotisations)", re.I)),
    ("rc_modele_9", re.compile(r"(mod[èe]le\s*9|mod[èe]le\s*j|registre\s+du\s+commerce|tribunal\s+de\s+commerce|extrait\s+du\s+rc)", re.I)),
    ("declaration_honneur", re.compile(r"(d[ée]claration\s+sur\s+l['’]honneur|article\s+29)", re.I)),
    ("statuts_societe", re.compile(r"(statuts?\s+(?:de\s+la\s+soci[ée]t[ée]|mis\s+[àa]\s+jour)|acte\s+constitutif)", re.I)),
    ("procuration_pouvoirs", re.compile(r"(procuration|d[ée]l[ée]gation\s+de\s+pouvoir|pv\s+de\s+nomination|d[ée]cision\s+de\s+nomination)", re.I)),
    ("rib", re.compile(r"(relev[ée]\s+d['’]identit[ée]\s+bancaire|\brib\b|\biban\b)", re.I)),
    ("taxe_professionnelle", re.compile(r"(taxe\s+professionnelle|\bpatente\b)", re.I)),
    ("auto_entrepreneur_reg", re.compile(r"(registre\s+national\s+de\s+l['’]auto[\s-]?entrepreneur|auto[\s-]?entrepreneur|\brnae\b)", re.I)),
    ("cooperative_reg", re.compile(r"(registre\s+local\s+des\s+coop[ée]ratives|\bodco\b)", re.I)),
    ("cautionnement_provisoire", re.compile(r"(cautionnement\s+provisoire|caution\s+bancaire\s+provisoire|r[ée]c[ée]piss[ée]\s+de\s+consignation)", re.I)),
    ("convention_groupement", re.compile(r"(convention\s+(?:constitutive\s+)?de\s+groupement)", re.I)),
    ("btp_qualification", re.compile(r"(qualification\s+et\s+(?:de\s+)?classification|entreprises\s+de\s+btp)", re.I)),
    ("bet_agrement", re.compile(r"(agr[ée]ment.*bureau\s+d['’][ée]tudes|d[ée]cision\s+d['’]agr[ée]ment.*bet)", re.I)),
    ("semac_iso_17025", re.compile(r"(semac|iso[\s/]*iec\s*17025)", re.I)),
    ("semac_iso_15189", re.compile(r"(iso\s*15189)", re.I)),
    ("semac_iso_17020", re.compile(r"(iso[\s/]*iec\s*17020)", re.I)),
    ("architect_order_attestation", re.compile(r"(ordre\s+national\s+des\s+architectes)", re.I)),
    ("gardiennage_autorisation", re.compile(r"(autorisation.*gardiennage|wilaya.*gardiennage|surveillance\s+priv[ée]e)", re.I)),
    ("agent_carte_pro", re.compile(r"(carte\s+professionnelle.*agent|agent\s+de\s+s[ée]curit[ée])", re.I)),
    ("onssa_approval", re.compile(r"(\bonssa\b|agr[ée]ment\s+sanitaire|autorisation\s+sanitaire)", re.I)),
    ("food_handler_medical", re.compile(r"(manipulateur.*aliments?|aptitude\s+m[ée]dicale.*aliment|983[\s-]13)", re.I)),
    ("medical_establishment_decl", re.compile(r"(d[ée]claration\s+d['’][ée]tablissement.*dispositifs?\s+m[ée]dicaux|\bammps\b)", re.I)),
    ("medical_device_reg", re.compile(r"(enregistrement.*dispositif\s+m[ée]dical|certificat\s+d['’]enregistrement)", re.I)),
    ("waste_medical_auth", re.compile(r"(d[ée]chets?\s+m[ée]dicaux|pharmaceutiques.*collecte)", re.I)),
    ("waste_hazardous_auth", re.compile(r"(d[ée]chets?\s+dangereux.*collecte|loi\s*28[\s-]00)", re.I)),
    ("passi_provider", re.compile(r"(\bpassi\b.*\bdgssi\b|\bdgssi\b.*qualification.*audit)", re.I)),
    ("anrt_equipment_approval", re.compile(r"(\banrt\b.*agr[ée]ment|homologation.*anrt)", re.I)),
    ("oem_authorization", re.compile(r"(manufacturer['’]?s?\s+authorization|autorisation\s+constructeur|lettre\s+d['’]autorisation.*fabricant|\bmaf\b)", re.I)),
    ("reseller_certificate", re.compile(r"(partenaire\s+officiel|revendeur\s+agr[ée][ée]|authorized\s+partner)", re.I)),
    ("transport_vehicle_auth", re.compile(r"(carte\s+d['’]autorisation.*transport|664[\s-]03)", re.I)),
    ("visite_technique", re.compile(r"(visite\s+technique|\bnarsa\b.*contr[ôo]le\s+technique)", re.I)),
    ("assurance_accidents_travail", re.compile(r"(accidents?\s+du\s+travail|\bat\b.*police\s+d['’]assurance)", re.I)),
    ("assurance_trc", re.compile(r"(tous\s+risques\s+chantier|\btrc\b)", re.I)),
    ("assurance_rc_pro", re.compile(r"(responsabilit[ée]\s+civile\s+professionnelle|assurance\s+d[ée]cennale|attestation\s+d['’]assurance)", re.I)),
    ("iso_certificate", re.compile(r"(iso\s*9001|iso\s*14001|iso\s*45001|iso\s*27001|iso\s*13485)", re.I)),
    ("technical_reference", re.compile(r"(attestation\s+de\s+bonne\s+ex[ée]cution|attestation\s+de\s+r[ée]f[ée]rence)", re.I)),
    ("calibration_certificate", re.compile(r"(certificat\s+d['’][ée]talonnage|calibration\s+certificate)", re.I)),
    ("financial_statements", re.compile(r"(bilan|compte\s+de\s+produits\s+et\s+charges|\bcpc\b|[ée]tats\s+de\s+synth[èe]se)", re.I)),
    ("cv_diploma", re.compile(r"(curriculum\s+vitae|\bdipl[ôo]me\b|attestation\s+de\s+travail)", re.I)),
    ("esign_certificate_meta", re.compile(r"(signature\s+[ée]lectronique|barid\s*esign|certificat\s+qualifi[ée])", re.I)),
]

_ISO_DATE_RE = re.compile(r"\b(20\d{2})[-/](0?[1-9]|1[0-2])[-/](0?[1-9]|[12]\d|3[01])\b")
_DMY_DATE_RE = re.compile(r"\b(0?[1-9]|[12]\d|3[01])[/\-.](0?[1-9]|1[0-2])[/\-.](20\d{2})\b")
_ISSUE_HINT_RE = re.compile(r"(?:d[ée]livr[ée]e?|fait\s+[àa]|date\s+d['’][ée]mission|le)\s*[:\-]?\s*([0-9]{1,2}[/\-.][0-9]{1,2}[/\-.]20\d{2}|20\d{2}-[0-9]{2}-[0-9]{2})", re.I)
_EXPIRY_HINT_RE = re.compile(r"(?:valable\s+jusqu|expir\w*|fin\s+de\s+validit[ée]|valid\s+until|validit[ée]\s+au)\s*[:\-]?\s*(?:au|le)?\s*([0-9]{1,2}[/\-.][0-9]{1,2}[/\-.]20\d{2}|20\d{2}-[0-9]{2}-[0-9]{2})", re.I)
_CERT_NUM_RE = re.compile(r"(?:n[°o]\s*[:.]?\s*|r[ée]f(?:[ée]rence)?\s*[:.]?\s*)([A-Z0-9][A-Z0-9/\-_]{3,32})", re.I)
_SIGNATURE_RE = re.compile(r"(sign[ée]\s+[ée]lectroniquement|cachet|signature|le\s+directeur|le\s+pr[ée]sident)", re.I)


def _parse_date_token(tok: str) -> Optional[str]:
    if not tok:
        return None
    m_iso = _ISO_DATE_RE.search(tok)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))).isoformat()
        except ValueError:
            return None
    m_dmy = _DMY_DATE_RE.search(tok)
    if m_dmy:
        try:
            return date(int(m_dmy.group(3)), int(m_dmy.group(2)), int(m_dmy.group(1))).isoformat()
        except ValueError:
            return None
    return None


def extract_text_from_bytes(data: bytes, file_name: str, mime_type: str = "") -> str:
    """Offline-first text extraction for PDF, DOCX, XLSX, and plain text."""
    ext = (os.path.splitext(file_name or "")[1] or "").lower()
    if ext == ".txt" or mime_type.startswith("text/"):
        return data.decode("utf-8", errors="ignore")[:30000]

    if ext == ".pdf" or mime_type == "application/pdf":
        try:
            import pypdf
            reader = pypdf.PdfReader(io.BytesIO(data))
            chunks = [(pg.extract_text() or "") for pg in reader.pages[:15]]
            text = "\n".join(chunks).strip()
            if text:
                return text[:30000]
        except Exception:
            pass
        try:
            import pdfplumber
            with pdfplumber.open(io.BytesIO(data)) as pdf:
                chunks = [(pg.extract_text() or "") for pg in pdf.pages[:15]]
                return "\n".join(chunks).strip()[:30000]
        except Exception:
            pass
        return ""

    if ext == ".docx":
        try:
            from docx import Document
            doc = Document(io.BytesIO(data))
            lines = [p.text for p in doc.paragraphs if p.text.strip()]
            for tbl in doc.tables[:5]:
                for row in tbl.rows[:30]:
                    lines.append(" | ".join(c.text.strip() for c in row.cells))
            return "\n".join(lines)[:30000]
        except Exception:
            return ""

    return ""


def extract_metadata_heuristic(text: str, file_name: str = "") -> Dict[str, Any]:
    """Deterministic extraction of likely document type, explicit dates, certificate number, and review flags."""
    corpus = f"{file_name}\n{text or ''}"
    doc_type = "other"
    confidence = 0.25
    for code, pat in _DOC_CLASSIFY_PATTERNS:
        if pat.search(corpus):
            doc_type = code
            confidence = 0.72
            break

    issue_date: Optional[str] = None
    expiry_date: Optional[str] = None
    m_issue = _ISSUE_HINT_RE.search(text or "")
    if m_issue:
        issue_date = _parse_date_token(m_issue.group(1))
    m_exp = _EXPIRY_HINT_RE.search(text or "")
    if m_exp:
        expiry_date = _parse_date_token(m_exp.group(1))

    cert_number = ""
    m_num = _CERT_NUM_RE.search(text or "")
    if m_num:
        cert_number = m_num.group(1).strip()

    has_signature_hint = bool(_SIGNATURE_RE.search(text or ""))
    suggested_folder = get_folder_code_for_doc_type(doc_type) if doc_type in DOC_TYPE_META else "tender_working_docs"

    return {
        "document_type_code": doc_type,
        "suggested_folder_code": suggested_folder,
        "certificate_number": cert_number,
        "issuing_authority": "",
        "holder_name": "",
        "issue_date": issue_date,
        "expiry_date": expiry_date,  # NEVER inferred if absent!
        "has_signature_hint": has_signature_hint,
        "confidence": confidence,
        "needs_confirmation": True,  # Always reviewable before marking confirmed
        "extraction_method": "heuristic",
        "warnings": (
            ["Aucune date d'expiration lisible — vérification manuelle requise (jamais déduite automatiquement)."]
            if expiry_date is None
            else []
        ),
    }


async def extract_document_metadata(
    data: bytes,
    file_name: str,
    mime_type: str = "",
    *,
    allow_llm: bool = False,
) -> Tuple[str, Dict[str, Any]]:
    """Extracts text and structured metadata (offline heuristic first; optional Gemini enhancement)."""
    text = extract_text_from_bytes(data, file_name, mime_type)
    meta = extract_metadata_heuristic(text, file_name)

    if allow_llm and os.getenv("GEMINI_API_KEY") and (len(text) < 80 or meta["document_type_code"] == "other"):
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
            allowed_codes = sorted(DOC_TYPE_META.keys()) + ["other"]
            prompt = (
                "Analyze this Moroccan public procurement company document and return STRICT JSON:\n"
                '{"document_type_code": "...", "issuing_authority": "...", "holder_name": "...", '
                '"certificate_number": "...", "issue_date": "YYYY-MM-DD or null", '
                '"expiry_date": "YYYY-MM-DD or null", "activity_covered": "...", "confidence": 0.0}\n'
                f"Allowed document_type_code: {allowed_codes}.\n"
                "CRITICAL: Copy dates ONLY if explicitly printed. NEVER infer or compute an expiry date. Return null if absent or illegible."
            )
            contents: List[Any] = [prompt]
            if mime_type == "application/pdf" or mime_type.startswith("image/"):
                if len(data) <= 4_000_000:
                    contents.insert(0, types.Part.from_bytes(data=data, mime_type=mime_type or "application/pdf"))
            else:
                contents.append(text[:6000])

            resp = await client.aio.models.generate_content(
                model="gemini-2.5-flash-lite",
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.0,
                    max_output_tokens=512,
                ),
            )
            parsed = json.loads((getattr(resp, "text", "") or "{}").strip())
            if isinstance(parsed, dict):
                code = str(parsed.get("document_type_code") or "other")
                if code in DOC_TYPE_META:
                    meta["document_type_code"] = code
                    meta["suggested_folder_code"] = get_folder_code_for_doc_type(code)
                for f in ("issuing_authority", "holder_name", "certificate_number", "activity_covered"):
                    if parsed.get(f):
                        meta[f] = str(parsed[f]).strip()[:200]
                if parsed.get("issue_date") and not meta.get("issue_date"):
                    meta["issue_date"] = _parse_date_token(str(parsed["issue_date"]))
                if parsed.get("expiry_date") and not meta.get("expiry_date"):
                    meta["expiry_date"] = _parse_date_token(str(parsed["expiry_date"]))
                meta["confidence"] = float(parsed.get("confidence") or meta["confidence"])
                meta["extraction_method"] = "gemini_vision"
                meta["needs_confirmation"] = True
        except Exception as exc:
            logger.debug(f"Optional LLM metadata extraction skipped for {file_name}: {exc}")

    return text, meta
