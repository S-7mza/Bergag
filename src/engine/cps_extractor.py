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
    caution_physical_deposit: bool = False
    caution_amount_on_portal_only: bool = False
    execution_delay: Optional[str] = None
    warranty_period: Optional[str] = None
    site_visit_required: bool = False
    certifications_required: List[str] = Field(default_factory=list)
    deliverables: List[str] = Field(default_factory=list)
    team_requirements: List[str] = Field(default_factory=list)
    off_portal_contacts: List[str] = Field(default_factory=list)
    submission_channels: List[str] = Field(default_factory=list)
    penalties_mentioned: bool = False
    cps_excerpt: str = ""
    files_analyzed: List[str] = Field(default_factory=list)
    unreadable_files: List[str] = Field(default_factory=list)
    has_additif: bool = False
    blocking_alerts: List[str] = Field(default_factory=list)
    required_docs: List[str] = Field(default_factory=list)
    commercial_terms: List[str] = Field(default_factory=list)
    ao_classification: Optional[Dict[str, Any]] = None


_FR_WORD_NUMS = (
    ("quatre[\\s\\-]+vingt[\\s\\-]+dix", "90"),
    ("soixante", "60"),
    ("quarante[\\s\\-]+cinq", "45"),
    ("trente", "30"),
    ("vingt", "20"),
    ("quinze", "15"),
    ("quatorze", "14"),
    ("douze", "12"),
    ("dix", "10"),
    ("neuf", "9"),
    ("huit", "8"),
    ("sept", "7"),
    ("six", "6"),
    ("cinq", "5"),
    ("quatre", "4"),
    ("trois", "3"),
    ("deux", "2"),
    ("une?", "1"),
)
_UNIT_LOOKAHEAD = r"(?=\s*(?:\(\s*\d+\s*\)\s*)?(?:jours?|mois|semaines?|ans?|ann[ée]es?|attestations?)\b)"


def _normalize_ocr_and_fr_numbers(text: str) -> str:
    """Fix common Moroccan OCR glitches and normalize French word-numbers before units."""
    s = str(text or "")
    s = s.replace("!a ", "la ").replace("vigucur", "vigueur")
    s = re.sub(r"\belti\s*/\s*7\b", "et 7j/7", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+,", ",", s)
    # Collapse e.g. "trois (3) mois" -> "3 mois" and "Un mois" -> "1 mois"
    for pat, digit in _FR_WORD_NUMS:
        s = re.sub(rf"\b{pat}\s*\(\s*(\d+)\s*\){_UNIT_LOOKAHEAD}", r"\1", s, flags=re.IGNORECASE)
        s = re.sub(rf"\b{pat}{_UNIT_LOOKAHEAD}", digit, s, flags=re.IGNORECASE)
    return s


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
        *,
        allow_ocr: bool = False,
    ) -> CPSFindings:
        """
        Inspects every file inside the tender's cached .zip individually (RC, CPS, BPDE, Additif, Annexes)
        to extract blocking clauses, certifications, and flag scanned/unreadable documents.
        Defaults to `allow_ocr=False` so HTTP API requests never block or SIGABRT Gunicorn workers on
        multi-page scanned PDFs; pass `allow_ocr=True` only from background workers / CLI scripts.
        """
        portal_id = tender_data.get("portal_id")
        target_zip = zip_path or (ATTACHMENTS_DIR / f"tender_{portal_id}.zip" if portal_id else None)
        if not target_zip or not target_zip.exists() or target_zip.stat().st_size == 0:
            return cls.extract(tender_data)

        try:
            from src.scraper.attachment_worker import AttachmentWorker
            worker = AttachmentWorker()
            res = worker.extract_from_zip_bytes(
                target_zip.read_bytes(),
                archive_name=target_zip.name,
                allow_ocr=allow_ocr,
            )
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
    def get_cached_attachment_text(portal_id: int, *, allow_ocr: bool = False) -> str:
        """
        Returns cached extracted text for a tender's .zip archive if present on disk.
        Extracts digital text (never blocking OCR unless `allow_ocr=True`) and caches on first hit.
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
                res = worker.extract_from_zip_bytes(
                    zip_path.read_bytes(),
                    archive_name=zip_path.name,
                    allow_ocr=allow_ocr,
                )
                text = (res.combined_text or "").strip()
                if text and allow_ocr:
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
        portal_guarantees: List[str] = []
        for item in tender_data.get("line_items", []):
            parts.append(item.get("designation") or "")
            parts.append(item.get("technical_specs") or "")
            w_req = (item.get("warranty_required") or "").strip()
            if w_req:
                if w_req not in portal_guarantees:
                    portal_guarantees.append(w_req)
                # Preserve non-caution warranty statements in corpus; caution statements are parsed directly below
                if re.search(r"\bcaution(?:nement)?\b", w_req, re.IGNORECASE):
                    parts.append(w_req)
                else:
                    parts.append(f"Garantie {w_req}")

        if raw_att:
            parts.append(raw_att)

        corpus = "\n".join(p for p in parts if p)
        if not corpus.strip():
            return CPSFindings(has_attachment_text=bool(raw_att))

        # Preserve original `corpus` for case-sensitive codes/emails, use `norm_corpus` for OCR & word-number rules
        norm_corpus = _normalize_ocr_and_fr_numbers(corpus)

        # 1. Caution provisoire (prefer explicit amount from portal "Garanties exigées" field, else Avis/CPS text)
        caution = None
        caution_physical_deposit = False
        caution_amount_on_portal_only = False
        caution_from_portal = False
        for g_txt in portal_guarantees:
            m_g_amt = re.search(
                r"caution(?:nement)?(?:\s+bancaire|\s+provisoire)?\s*(?:de\s+|[:\-]\s*)?(\d[\d\s.,]*\s*(?:dhs?|mad|dirhams?))",
                g_txt,
                re.IGNORECASE,
            )
            if m_g_amt:
                amt_clean = " ".join(m_g_amt.group(1).split())
                caution = f"{amt_clean} (rubrique Garanties exigées du portail)"
                caution_from_portal = True
                break
        if not caution:
            m_caut = re.search(
                r"caution(?:nement)?\s+provisoire\s*[:\-]?\s*([^\n;]{3,220})",
                corpus,
                re.IGNORECASE,
            )
            if m_caut:
                raw_caut = " ".join(m_caut.group(1).split())
                # Cut cleanly at sentence boundary rather than mid-word
                sent_end = re.search(r"\.\s+(?=[A-ZÀ-Ÿ])|\.$", raw_caut)
                if sent_end:
                    raw_caut = raw_caut[: sent_end.start()].strip()
                caution = raw_caut[:180].rstrip(" ,;:-")
                if re.search(r"rubrique\s*[«\"']?\s*garanties?\s+exig[ée]es?|voir\s+rc|portail", raw_caut, re.IGNORECASE):
                    caution_amount_on_portal_only = True
        caut_ctx_match = re.search(
            r"d[ée]poser\s+(?:obligatoirement\s+)?le\s+caution(?:nement)?\s+provisoire.{0,220}?aupr[èe]s\s+(?:du|de\s+la|de\s+l['’])\s*([^\n.;,]{4,90})",
            corpus,
            re.IGNORECASE | re.DOTALL,
        )
        caution_deposit_office = " ".join(caut_ctx_match.group(1).split()).strip() if caut_ctx_match else None
        if caution_deposit_office or re.search(r"d[ée]p[ôo]t\s+physique.{0,40}caution|caution.{0,120}service\s+de\s+la\s+comptabilit[ée]", corpus, re.IGNORECASE | re.DOTALL):
            caution_physical_deposit = True

        # 2. Execution / delivery delay (handles "ou date de livraison (de la prestation)" + French word-numbers)
        delay = None
        delay_days: Optional[int] = None
        m_delay = re.search(
            r"d[ée]lai\s+(?:d['’]ex[ée]cution|de\s+livraison)(?:\s+ou\s+date\s+de\s+livraison(?:\s+de\s+la\s+prestation)?)?\s*[:\-–]?\s*0*(\d+\s*(?:jours?|mois|semaines?|ans?))",
            norm_corpus,
            re.IGNORECASE,
        )
        if m_delay:
            delay = re.sub(r"\s+", " ", m_delay.group(1).strip())
            m_num = re.search(r"(\d+)\s*(jour|semaine|mois|an)", delay, re.IGNORECASE)
            if m_num:
                n_val = int(m_num.group(1))
                u_val = m_num.group(2).lower()
                delay_days = n_val if u_val == "jour" else (n_val * 7 if u_val == "semaine" else (n_val * 30 if u_val == "mois" else n_val * 365))

        # 3. Warranty period (handles "Garantie exigée : 1 an minimum" without matching bare headings)
        warranty = None
        m_war = re.search(
            r"(?:d[ée]lai\s+de\s+)?garantie(?:\s+(?:exig[ée]e|minimale?|constructeur|totale|pi[èe]ces(?:\s+et\s+main\s+d['’]œuvre)?))?\s*(?:est\s+(?:de|d['’])|de|d['’]|[:\-–])?\s*0*(\d+\s*(?:mois|ans?|ann[ée]es?))",
            norm_corpus,
            re.IGNORECASE,
        )
        if m_war:
            warranty = re.sub(r"\s+", " ", m_war.group(1).strip())

        # 4. Site visit requirement
        site_visit = bool(
            re.search(r"\bvisite\s+(?:des\s+lieux|obligatoire|du\s+site|technique\s+obligatoire)\b", norm_corpus, re.IGNORECASE)
        )

        # 5. Certifications / Agréments / Qualifications / Professional Orders (never bare \bce\b!)
        cert_patterns = [
            (r"\biso\s*27001\b", "ISO 27001"),
            (r"\biso\s*13485\b", "ISO 13485 (Médical)"),
            (r"\biso\s*9001\b", "ISO 9001"),
            (r"\biso\s*14001\b", "ISO 14001"),
            (r"\biso\s*45001\b", "ISO 45001"),
            (r"\bmarquage\s+ce\b|\bnorme(?:s)?\s+ce\b", "Marquage / Norme CE"),
            (r"\bcndp\b", "Conformité CNDP (Loi 09-08)"),
            (r"\bdgssi\b", "Référentiel DGSSI"),
            (r"\banrt\b", "Agrément ANRT"),
            (r"\bammps\b|\bdmp\b", "Enregistrement AMMPS / DMP"),
            (r"\bonssa\b", "Agrément ONSSA"),
            (r"\bordre\s+des\s+experts[\s\-]comptables\b|\boec\b", "Ordre des Experts Comptables (OEC)"),
            (r"\bing[ée]nieur\s+g[ée]om[èe]tre[\s\-]topographe\b|\bigt\b", "Inscription IGT (Topographe)"),
            (r"\bclassification\s+et\s+qualification|certificat\s+de\s+qualification\b", "Qualification & Classification"),
            (r"\battestation(?:s)?\s+de\s+(?:r[ée]f[ée]rence|bonne\s+ex[ée]cution)|r[ée]f[ée]rences?\s+similaires?\b", "Attestations de référence"),
        ]
        certs = [label for pat, label in cert_patterns if re.search(pat, norm_corpus, re.IGNORECASE)]

        # 5a. Named partner/editor authorizations (e.g. "Partenaire Agréé GENERAFI", "Partenaire Agréé Sage")
        partner_brands: List[str] = []
        for mp in re.finditer(
            r"\b(?:partenaire|revendeur|distributeur)\s+(?:agr[ée][ée]|certifi[ée]|officiel)\s+([A-Z0-9][A-Za-z0-9&\-]{1,24})",
            norm_corpus,
            re.IGNORECASE,
        ):
            brand = mp.group(1).strip(" ,.;:")
            if brand.lower() in {"du", "de", "la", "le", "en", "et", "au", "par", "délivrée", "delivree", "pour", "des"}:
                continue
            if brand and brand.lower() not in {b.lower() for b in partner_brands}:
                partner_brands.append(brand)
        if not partner_brands and re.search(r"\bagr[ée]ment\b", norm_corpus, re.IGNORECASE):
            if "Agrément requis" not in certs:
                certs.append("Agrément requis")

        # 5a2. Explicit uppercase BTP/work qualification class codes (e.g. "qualification LA")
        qual_codes: List[str] = []
        for mq in re.finditer(r"\bqualification\s+([A-Z]{1,4}\d*(?:\s*[/\-]\s*[A-Z0-9]{1,4})?)(?=\s|[.,;:)]|$)", norm_corpus):
            code = mq.group(1).strip()
            if code in {"DE", "DU", "ET", "OU", "EN", "AU", "NE", "SE"}:
                continue
            if code not in qual_codes:
                qual_codes.append(code)

        # 5b. Team composition, CVs, diplomas & dual signatures (from Avis AND line_items.technical_specs)
        team_requirements: List[str] = []
        m_team = re.search(
            r"compos[ée]e?\s+de\s+([a-zà-ÿ]+\s*\(\d+\)|\d+)\s*(intervenants?|experts?|consultants?|formateurs?|profils?)",
            corpus,
            re.IGNORECASE,
        )
        if m_team:
            team_requirements.append(f"Équipe exigée : {m_team.group(1).strip()} {m_team.group(2).strip()}")
        if re.search(r"\bdoctorat\b|\bph\.?d\b", corpus, re.IGNORECASE):
            team_requirements.append("Doctorat exigé (au moins 1 intervenant)")
        m_bac = re.search(r"(\w+\s*\(\d+\)|\d+)\s*(?:intervenants?|experts?|profils?).{0,55}?bac\s*\+\s*(\d+)", corpus, re.IGNORECASE | re.DOTALL)
        if m_bac:
            team_requirements.append(f"{m_bac.group(1).strip()} intervenant(s) Bac+{m_bac.group(2)} min")
        elif re.search(r"\bbac\s*\+\s*5\b", corpus, re.IGNORECASE):
            team_requirements.append("Diplôme Bac+5 minimum exigé")
        m_exp = re.search(r"exp[ée]rience\s+(?:professionnelle\s+)?min(?:imale|imum)\s+de\s+([a-zà-ÿ]+\s*\(\d+\)|\d+)\s*ans?", corpus, re.IGNORECASE)
        if m_exp:
            team_requirements.append(f"Expérience minimale : {m_exp.group(1).strip()} ans")
        has_dual_signed_cv = bool(
            re.search(r"cv.{0,120}sign[ée].{0,90}contresign[ée]\s+par\s+le\s+g[ée]rant", corpus, re.IGNORECASE | re.DOTALL)
        )
        has_cv_diploma = bool(
            re.search(
                r"\b(?:cv\s+d[ée]taill[ée]s?|curriculum\s+vitae|copies?\s+des\s+dipl[ôo]mes?|expert[\s\-]formateur|dipl[ôo]me\s+bac\s*\+\s*\d)\b",
                norm_corpus,
                re.IGNORECASE,
            )
        )
        if has_dual_signed_cv:
            team_requirements.append("CVs détaillés signés par l'intervenant ET contresignés par le gérant + copies des diplômes")
        elif has_cv_diploma:
            team_requirements.append("CVs détaillés et/ou copies des diplômes exigés")
        if re.search(r"liste\s+nominative\s+des\s+intervenants?", corpus, re.IGNORECASE):
            team_requirements.append("Liste nominative des intervenants (profil, qualifications, expérience)")

        # 5c. Off-portal submission channels (email / physical deposit outside marchespublics.gov.ma)
        off_portal_contacts: List[str] = []
        submission_channels: List[str] = []
        _PERSONAL_DOMAINS = {"gmail.com", "yahoo.fr", "yahoo.com", "hotmail.com", "hotmail.fr", "outlook.com", "live.com", "live.fr"}
        has_personal_email = False
        for em in re.findall(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}", corpus):
            em_l = em.lower()
            if em_l not in off_portal_contacts:
                off_portal_contacts.append(em_l)
                if em_l.split("@")[-1] in _PERSONAL_DOMAINS:
                    has_personal_email = True
        if off_portal_contacts:
            submission_channels.append("Email hors portail : " + ", ".join(off_portal_contacts[:2]))
        m_phys_doc = re.search(
            r"d[ée]poser\s+directement\s+aupr[èe]s\s+(?:du|de\s+la|de\s+l['’])\s*([^\n.;,]{4,90})",
            corpus,
            re.IGNORECASE,
        )
        if m_phys_doc:
            submission_channels.append("Dépôt physique possible/requis : " + " ".join(m_phys_doc.group(1).split()))
        if re.search(r"portail\s+des\s+march[ée]s\s+publics|marchespublics\.gov", corpus, re.IGNORECASE):
            submission_channels.append("Dépôt électronique portail (marchespublics.gov.ma)")

        # 6. Eliminatory & Contractual Blockers (ranked: legal/physical blockers FIRST!)
        blocking_alerts: List[str] = []

        def _add_alert(msg: str) -> None:
            if msg and msg not in blocking_alerts:
                blocking_alerts.append(msg)

        if site_visit:
            _add_alert("Visite des lieux obligatoire mentionnée dans les pièces")
        if caution:
            if caution_from_portal and caution_physical_deposit and caution_deposit_office:
                _add_alert(
                    f"Caution provisoire OBLIGATOIRE : {caution} — dépôt physique auprès du {caution_deposit_office} avant clôture"
                )
            elif caution_from_portal:
                _add_alert(f"Caution provisoire OBLIGATOIRE : {caution}")
            elif caution_amount_on_portal_only and caution_deposit_office:
                _add_alert(
                    f"Caution provisoire OBLIGATOIRE à déposer physiquement auprès du {caution_deposit_office} "
                    "(montant absent du PDF — vérifier la rubrique « Garanties exigées » sur le portail)"
                )
            elif caution_amount_on_portal_only:
                _add_alert(
                    "Caution provisoire exigée — montant absent du PDF (vérifier la rubrique « Garanties exigées » sur le portail)"
                )
            elif caution_physical_deposit and caution_deposit_office:
                _add_alert(f"Caution provisoire exigée ({caution}) — dépôt physique auprès du {caution_deposit_office}")
            else:
                _add_alert(f"Caution provisoire exigée : {caution}")
        if has_dual_signed_cv:
            _add_alert("ÉLIMINATOIRE : CVs signés par chaque intervenant ET contresignés par le gérant + copies des diplômes")
        elif has_cv_diploma:
            _add_alert("CVs détaillés et copies des diplômes exigés avant date limite")
        if team_requirements:
            compact_team = [t for t in team_requirements if "contresignés" not in t and "diplômes exigés" not in t]
            if compact_team:
                _add_alert("Composition équipe imposée : " + " · ".join(compact_team[:3]))
        if re.search(r"note\s+m[ée]thodologique", corpus, re.IGNORECASE):
            _add_alert("Pièce technique obligatoire : Note méthodologique")
        if re.search(r"planning\s+pr[ée]visionnel", corpus, re.IGNORECASE):
            _add_alert(f"Pièce technique obligatoire : Planning prévisionnel" + (f" ({delay})" if delay else ""))
        if off_portal_contacts:
            tag_gmail = " (adresse personnelle webmail — à vérifier)" if has_personal_email else ""
            _add_alert(
                f"Double dépôt avant clôture : pièces à envoyer aussi à {', '.join(off_portal_contacts[:2])}"
                + (f" ou déposer au {m_phys_doc.group(1).strip()}" if m_phys_doc else "")
                + tag_gmail
            )
        elif m_phys_doc:
            _add_alert(f"Dépôt physique des pièces auprès du {m_phys_doc.group(1).strip()} avant clôture")
        if delay_days is not None and delay_days <= 15:
            _add_alert(f"Délai d'exécution très court : {delay}")

        if partner_brands:
            _add_alert(f"Partenaire agréé requis : {', '.join(partner_brands[:3])}")
        if qual_codes:
            _add_alert(f"Qualification requise : {', '.join(qual_codes[:3])}")
        if re.search(
            r"\b(?:[ée]liminatoire|sous\s+peine\s+de\s+rejet|sera\s+(?:[ée]cart[ée]e?|rejet[ée]e?|d[ée]clar[ée]e?\s+irrecevable)|irrecevable|ne\s+sera\s+pas\s+(?:retenu|accept[ée]|pris\s+en\s+consid[ée]ration)|tout\s+devis\s+incomplet)\b",
            norm_corpus,
            re.IGNORECASE,
        ):
            _add_alert("ÉLIMINATOIRE : offre incomplète ou non conforme écartée")

        blocker_rules = [
            (r"\b(?:[ée]chantillon(?:s)?|prototype(?:s)?|maquette(?:s)?|d[ée]monstration\s+(?:obligatoire|sur\s+site))\b", "Échantillon / Maquette / Démonstration exigé"),
            (r"\bchiffre\s+d['’]affaires?\s+(?:annuel\s+)?min(?:imal|imum)|capacit[ée]\s+financi[èe]re\b", "Exigence de Chiffre d'Affaires / Capacité financière minimale"),
            (r"\bretenue\s+de\s+garantie\b", "Retenue de garantie prévue (impact trésorerie)"),
            (r"\bsous[\s\-]?traitance\s+(?:est\s+)?(?:interdite|prohib[ée]e|limit[ée]e)\b", "Sous-traitance interdite ou plafonnée"),
            (r"\bprix\s+(?:sont\s+)?fermes?\s+et\s+non\s+r[ée]visables\b", "Prix fermes et non révisables"),
            (r"\bmieux[\s\-]?disant|note\s+technique\s+(?:min(?:imale|imum)|[ée]liminatoire)\b", "Évaluation Mieux-Disant / Note technique éliminatoire"),
            (r"\b(?:ing[ée]nieur|technicien|chef\s+de\s+(?:projet|mission)|auditeur|consultant|expert[\s\-]formateur).{0,45}(?:cv|dipl[ôo]me|ans?\s+d['’]exp[ée]rience)\b", "Profils & CVs qualifiés exigés au dossier technique"),
            (r"[ée]talonnage.{0,90}organisme\s+agr[ée][ée]", "Étalonnage par organisme agréé exigé (métrologie)"),
            (r"\b(?:rectificatif|modificatif|erratum|additif\s+(?:n[°o\s]*\d|au\s+(?:cps|rc|dao)))\b", "Mention d'Additif / Rectificatif à vérifier"),
        ]
        for pat, label in blocker_rules:
            if re.search(pat, norm_corpus, re.IGNORECASE):
                _add_alert(label)

        # Tier 2: Required submission docs (datasheets, reference counts, medical grade, orders/certs)
        required_docs: List[str] = []

        def _add_doc(msg: str) -> None:
            if msg and msg not in required_docs:
                required_docs.append(msg)

        if re.search(r"\b(?:fiche(?:s)?\s+technique(?:s)?|prospectus|catalogue(?:s)?|brochure(?:s)?|notice(?:s)?\s+technique(?:s)?)\b", norm_corpus, re.IGNORECASE):
            _add_doc("Fiches techniques / Prospectus / Catalogues")
        m_ref = re.search(
            r"(?:(\d+)\s+)?attestation(?:s)?\s+de\s+(?:r[ée]f[ée]rence|bonne\s+ex[ée]cution)(?:\s+(?:de|pour)\s+prestations?\s+similaires?)?",
            norm_corpus,
            re.IGNORECASE,
        )
        if m_ref:
            ref_cnt = m_ref.group(1)
            _add_doc(f"{ref_cnt} attestation(s) de référence similaire" if ref_cnt else "Attestations de référence similaire")
        if re.search(r"\b(?:st[ée]rile(?:s)?|usage\s+unique|date\s+de\s+p[ée]remption|dur[ée]e\s+de\s+conservation)\b", norm_corpus, re.IGNORECASE):
            _add_doc("Exigence sanitaire : stérile / usage unique / péremption")
        for c_lbl in certs:
            if c_lbl == "Attestations de référence":
                continue
            _add_doc(c_lbl)
            if any(k in c_lbl for k in ("Ordre des Experts", "IGT", "AMMPS", "ONSSA", "ISO", "CNDP", "DGSSI", "ANRT", "Marquage")):
                _add_alert(f"Ordre / Certification requis : {c_lbl}")
            else:
                _add_alert(f"Exigence document : {c_lbl}")
        for d_lbl in required_docs[:3]:
            if not any(d_lbl in a for a in blocking_alerts):
                _add_alert(f"Pièce exigée : {d_lbl}")

        # Tier 3: Commercial / execution facts
        commercial_terms: List[str] = []
        if delay:
            commercial_terms.append(f"Délai : {delay}")
        if warranty:
            commercial_terms.append(f"Garantie : {warranty}")
        if re.search(r"(?:d[ée]lai\s+d['’]intervention|intervention\s+sur\s+site|24\s*h?\s*/\s*24|7\s*j?\s*/\s*7|t[ée]l[ée]maintenance|support\s+technique)", norm_corpus, re.IGNORECASE):
            commercial_terms.append("SAV / Support ou intervention sur site")
        if re.search(r"tous\s+les\s+(?:six|6)\s+mois", norm_corpus, re.IGNORECASE):
            commercial_terms.append("Paiement semestriel (impact BFR)")
        elif re.search(r"tous\s+les\s+(?:trois|3)\s+mois|trimestriel", norm_corpus, re.IGNORECASE):
            commercial_terms.append("Paiement trimestriel")
        m_pen_amt = re.search(
            r"p[ée]nalit[ée].{0,160}?(\d[\d\s.,]*\s*(?:dhs?|mad|dirhams?))",
            norm_corpus,
            re.IGNORECASE | re.DOTALL,
        )
        if m_pen_amt:
            commercial_terms.append(f"Pénalité retard : {' '.join(m_pen_amt.group(1).split())}/jour")
        if re.search(r"garantie\s+minimale.{0,120}\b3\s*ans?\b", norm_corpus, re.IGNORECASE | re.DOTALL):
            commercial_terms.append("Garantie minimale 3 ans (pièces/MO/déplacement)")
        if re.search(r"reconductible.{0,140}\b(?:trois|3)\s+ann[ée]es?", norm_corpus, re.IGNORECASE | re.DOTALL):
            commercial_terms.append("Marché reconductible (max 3 ans)")

        # 7. Key deliverables (consulting & IT)
        deliverable_patterns = [
            (r"\bnote\s+m[ée]thodologique\b", "Note méthodologique"),
            (r"\bplanning\s+pr[ée]visionnel\b", "Planning prévisionnel"),
            (r"\bmod[èe]le\s+structur[ée]\s+de\s+planning\s+p[ée]dagogique\b", "Modèle de planning pédagogique"),
            (r"\btableau\s+de\s+suivi\s+des\s+heures\b", "Tableau de suivi des heures"),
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
            caution_physical_deposit=caution_physical_deposit,
            caution_amount_on_portal_only=caution_amount_on_portal_only,
            execution_delay=delay,
            warranty_period=warranty,
            site_visit_required=site_visit,
            certifications_required=certs,
            deliverables=deliverables[:8],
            team_requirements=team_requirements,
            off_portal_contacts=off_portal_contacts,
            submission_channels=submission_channels,
            penalties_mentioned=penalties,
            cps_excerpt=excerpt,
            blocking_alerts=blocking_alerts[:16],
            required_docs=required_docs[:10],
            commercial_terms=commercial_terms[:8],
            ao_classification=ao_cls,
        )
