import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

ATTACHMENTS_DIR = Path("data/attachments")
EXTRACTED_CACHE_DIR = ATTACHMENTS_DIR / "extracted"


class CPSFindings(BaseModel):
    has_attachment_text: bool = False
    caution_provisoire: Optional[str] = None
    execution_delay: Optional[str] = None
    warranty_period: Optional[str] = None
    site_visit_required: bool = False
    certifications_required: List[str] = Field(default_factory=list)
    deliverables: List[str] = Field(default_factory=list)
    penalties_mentioned: bool = False
    cps_excerpt: str = ""
    files_analyzed: List[str] = Field(default_factory=list)
    unreadable_files: List[str] = Field(default_factory=list)
    has_additif: bool = False
    blocking_alerts: List[str] = Field(default_factory=list)
    ao_classification: Optional[Dict[str, Any]] = None


class CPSDeterministicExtractor:
    """
    Zero-cost local deterministic extractor for Moroccan public procurement
    multi-file dossiers: Additif, RC, CPS, CCTP, BPDE, Acte d'Engagement (PDF, DOCX, DOC, XLSX, OCR).
    """

    @staticmethod
    def _detect_file_role(filename: str) -> str:
        name = (filename or "").lower()
        if re.search(r"(?:^|[^a-z0-9])(additif|rectificatif|modificatif|erratum)(?:$|[^a-z0-9])", name):
            return "Additif"
        if re.search(r"(?:^|[^a-z0-9])(rc|reglement|règlement|avis)(?:$|[^a-z0-9])", name):
            return "RC/Avis"
        if re.search(r"(?:^|[^a-z0-9])(bpde|bpu|dqe|bordereau|detail[\s_-]*estimatif|prix)(?:$|[^a-z0-9])", name):
            return "BPDE"
        if re.search(r"(?:^|[^a-z0-9])(cps|cctp|tdr|cahier|prescription|technique|specification|fiche)(?:$|[^a-z0-9])", name):
            return "CPS"
        return "Annexe"

    @classmethod
    def extract_multi_file_findings(
        cls,
        tender_data: Dict[str, Any],
        zip_path: Optional[Path] = None,
    ) -> CPSFindings:
        """
        Inspects every file inside the tender's cached .zip individually (RC, CPS, BPDE, Additif, Annexes)
        to extract blocking clauses, certifications, and flag scanned/unreadable documents.
        """
        portal_id = tender_data.get("portal_id")
        target_zip = zip_path or (ATTACHMENTS_DIR / f"tender_{portal_id}.zip" if portal_id else None)
        if not target_zip or not target_zip.exists() or target_zip.stat().st_size == 0:
            return cls.extract(tender_data)

        try:
            from src.scraper.attachment_worker import AttachmentWorker
            worker = AttachmentWorker()
            res = worker.extract_from_zip_bytes(target_zip.read_bytes(), archive_name=target_zip.name)
        except Exception as e:
            logger.debug(f"Multi-file ZIP inspection fallback for #{portal_id}: {e}")
            return cls.extract(tender_data)

        files_analyzed: List[str] = []
        unreadable_files: List[str] = []
        per_file_sections: List[str] = []
        has_additif = False

        for ef in res.files:
            role = cls._detect_file_role(ef.filename)
            if role == "Additif":
                has_additif = True
            txt = (ef.text or "").strip()
            if not txt:
                unreadable_files.append(f"{ef.filename} [{role}]")
            else:
                files_analyzed.append(f"{ef.filename} [{role}]")
                per_file_sections.append(f"[{role}: {ef.filename}]\n{txt}")

        combined = "\n\n".join(per_file_sections)
        findings = cls.extract(tender_data, attachment_text=combined, dce_sources=files_analyzed)
        findings.files_analyzed = files_analyzed[:25]
        findings.unreadable_files = unreadable_files[:15]
        findings.has_additif = has_additif
        if has_additif and "Additif / Rectificatif présent dans le dossier" not in findings.blocking_alerts:
            findings.blocking_alerts.insert(0, "Additif / Rectificatif détecté — vérifier modifications de délai/clauses")
        return findings

    @staticmethod
    def get_cached_attachment_text(portal_id: int) -> str:
        """
        Returns cached extracted text for a tender's .zip archive if present on disk.
        Extracts and caches on first hit if tender_{portal_id}.zip already exists.
        """
        if not portal_id:
            return ""
        txt_path = EXTRACTED_CACHE_DIR / f"{portal_id}.txt"
        if txt_path.exists():
            try:
                return txt_path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                return ""

        zip_path = ATTACHMENTS_DIR / f"tender_{portal_id}.zip"
        if zip_path.exists() and zip_path.stat().st_size > 0:
            try:
                from src.scraper.attachment_worker import AttachmentWorker

                worker = AttachmentWorker()
                res = worker.extract_from_zip_bytes(zip_path.read_bytes(), archive_name=zip_path.name)
                text = (res.combined_text or "").strip()
                if text:
                    EXTRACTED_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                    txt_path.write_text(text, encoding="utf-8")
                return text
            except Exception as e:
                logger.debug(f"Failed local ZIP extraction for #{portal_id}: {e}")
        return ""

    @classmethod
    def extract(
        cls,
        tender_data: Dict[str, Any],
        attachment_text: Optional[str] = None,
        dce_sources: Optional[List[str]] = None,
    ) -> CPSFindings:
        portal_id = tender_data.get("portal_id")
        raw_att = attachment_text if attachment_text is not None else (
            cls.get_cached_attachment_text(int(portal_id)) if portal_id else ""
        )

        # Combine tender metadata + line items + attachment text
        parts = [
            tender_data.get("title") or "",
            tender_data.get("prestation_type") or "",
        ]
        for item in tender_data.get("line_items", []):
            parts.append(item.get("designation") or "")
            parts.append(item.get("technical_specs") or "")
            if item.get("warranty_required"):
                parts.append(f"Garantie {item['warranty_required']}")

        if raw_att:
            parts.append(raw_att)

        corpus = "\n".join(p for p in parts if p)
        if not corpus.strip():
            return CPSFindings(has_attachment_text=bool(raw_att))

        # 1. Caution provisoire
        caution = None
        m_caut = re.search(
            r"caution(?:nement)?\s+provisoire\s*[:\-]?\s*([^\n.;]{3,55})",
            corpus,
            re.IGNORECASE,
        )
        if m_caut:
            caution = " ".join(m_caut.group(1).split())[:60]

        # 2. Execution delay
        delay = None
        m_delay = re.search(
            r"d[ée]lai\s+d['’]ex[ée]cution\s*[:\-]?\s*(\d+\s*(?:jours?|mois|semaines?|ans?))",
            corpus,
            re.IGNORECASE,
        )
        if m_delay:
            delay = m_delay.group(1).strip()

        # 3. Warranty period
        warranty = None
        m_war = re.search(
            r"(?:d[ée]lai\s+de\s+)?garantie\s*[:\-]?\s*(\d+\s*(?:mois|ans?|ann[ée]es?))",
            corpus,
            re.IGNORECASE,
        )
        if m_war:
            warranty = m_war.group(1).strip()

        # 4. Site visit requirement
        site_visit = bool(
            re.search(r"\bvisite\s+(?:des\s+lieux|obligatoire)\b", corpus, re.IGNORECASE)
        )

        # 5. Certifications / Agréments / Qualifications
        cert_patterns = [
            (r"\biso\s*27001\b", "ISO 27001"),
            (r"\biso\s*9001\b", "ISO 9001"),
            (r"\bcndp\b", "Conformité CNDP (Loi 09-08)"),
            (r"\bdgssi\b", "Référentiel DGSSI"),
            (r"\banrt\b", "Agrément ANRT"),
            (r"\bagr[ée]ment\b", "Agrément requis"),
            (r"\bclassification\s+et\s+qualification|certificat\s+de\s+qualification\b", "Qualification & Classification"),
            (r"\battestation\s+de\s+r[ée]f[ée]rence|références?\s+similaires?\b", "Attestations de référence"),
        ]
        certs = [label for pat, label in cert_patterns if re.search(pat, corpus, re.IGNORECASE)]

        # 6. Eliminatory & Contractual Blockers across RC / CPS / BPDE / Additifs
        blocking_alerts: List[str] = []
        if site_visit:
            blocking_alerts.append("Visite des lieux obligatoire mentionnée dans les pièces")
        if caution:
            blocking_alerts.append(f"Caution provisoire exigée : {caution}")
        blocker_rules = [
            (r"\b[ée]chantillon(?:s)?\s+(?:obligatoire|exig[ée]|à\s+d[ée]poser|avant)|d[ée]monstration\s+obligatoire\b", "Échantillon / Démonstration obligatoire avant dépôt"),
            (r"\bchiffre\s+d['’]affaires?\s+(?:annuel\s+)?min(?:imal|imum)|capacit[ée]\s+financi[èe]re\b", "Exigence de Chiffre d'Affaires / Capacité financière minimale"),
            (r"\bretenue\s+de\s+garantie\b", "Retenue de garantie prévue (impact trésorerie)"),
            (r"\bsous[\s\-]?traitance\s+(?:est\s+)?(?:interdite|prohib[ée]e|limit[ée]e)\b", "Sous-traitance interdite ou plafonnée"),
            (r"\bprix\s+(?:sont\s+)?fermes?\s+et\s+non\s+r[ée]visables\b", "Prix fermes et non révisables"),
            (r"\bmieux[\s\-]?disant|note\s+technique\s+(?:min(?:imale|imum)|[ée]liminatoire)\b", "Évaluation Mieux-Disant / Note technique éliminatoire"),
            (r"\b(?:ing[ée]nieur|technicien|chef\s+de\s+projet).{0,40}(?:cv|dipl[ôo]me|ans?\s+d['’]exp[ée]rience)\b", "Profils & CVs qualifiés exigés au dossier technique"),
            (r"\badditif|rectificatif\b", "Mention d'Additif / Rectificatif à vérifier"),
        ]
        for pat, label in blocker_rules:
            if re.search(pat, corpus, re.IGNORECASE) and label not in blocking_alerts:
                blocking_alerts.append(label)
        for c_lbl in certs[:3]:
            msg = f"Exigence document : {c_lbl}"
            if msg not in blocking_alerts:
                blocking_alerts.append(msg)

        # 7. Key deliverables
        deliverable_patterns = [
            (r"\bcode\s+source\b", "Code source"),
            (r"\bdocumentation\s+technique\b", "Documentation technique"),
            (r"\bformation\s+(?:des\s+)?utilisateurs?\b", "Formation utilisateurs"),
            (r"\bmaintenance\s+(?:corrective|pr[ée]ventive|[ée]volutive|applicative)\b", "Maintenance / TMA"),
            (r"\bformation\b", "Formation"),
            (r"\bh[ée]bergement\b", "Hébergement"),
            (r"\bmigration\s+de\s+donn[ée]es\b", "Migration de données"),
        ]
        deliverables = []
        for pat, label in deliverable_patterns:
            if re.search(pat, corpus, re.IGNORECASE) and label not in deliverables:
                deliverables.append(label)

        penalties = bool(re.search(r"\bp[ée]nalit[ée]s?\s+de\s+retard\b", corpus, re.IGNORECASE))

        excerpt = ""
        if raw_att:
            excerpt = " ".join(raw_att.split())[:1500]

        ao_cls = None
        if (tender_data.get("source_type") or "").lower() == "ao" or tender_data.get("ao_detail"):
            from src.engine.ao_classifier import classify_ao_contract

            ao_det = tender_data.get("ao_detail") or {}
            ao_cls = classify_ao_contract(
                title=tender_data.get("title") or "",
                procedure_raw=ao_det.get("procedure_label"),
                mode_passation_raw=ao_det.get("mode_passation_raw"),
                procedure_type_hint=ao_det.get("procedure_type"),
                lots=ao_det.get("lots") or [],
                dce_text=raw_att or "",
                dce_sources=dce_sources,
            )

        return CPSFindings(
            has_attachment_text=bool(raw_att),
            caution_provisoire=caution,
            execution_delay=delay,
            warranty_period=warranty,
            site_visit_required=site_visit,
            certifications_required=certs,
            deliverables=deliverables[:6],
            penalties_mentioned=penalties,
            cps_excerpt=excerpt,
            blocking_alerts=blocking_alerts[:10],
            ao_classification=ao_cls,
        )
