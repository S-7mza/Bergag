import asyncio
import hashlib
import logging
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from src.engine.ao_classifier import classify_ao_contract, normalize_procedure_type
from src.ingestion.utils import is_non_company_winner
from src.scraper.client import PortalHttpClient
from src.scraper.parser import clean_text, parse_date

logger = logging.getLogger(__name__)

AO_PORTAL_ID_OFFSET = 10_000_000_000


_FRENCH_MONTHS = {
    "jan": 1, "janv": 1, "fév": 2, "fev": 2, "févr": 2, "fevr": 2,
    "mar": 3, "mars": 3, "avr": 4, "avril": 4, "mai": 5, "juin": 6,
    "juil": 7, "juill": 7, "aoû": 8, "aou": 8, "août": 8, "aout": 8,
    "sep": 9, "sept": 9, "oct": 10, "nov": 11, "déc": 12, "dec": 12,
}


def _parse_ao_deadline(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    m = re.search(r"(\d{1,2})\s+([A-Za-zÀ-ÿ]+)\s+(\d{4})(?:\s+(\d{1,2})[:h](\d{2}))?", raw.strip())
    if m:
        day = int(m.group(1))
        mon_key = m.group(2).lower().rstrip(".")
        year = int(m.group(3))
        hour = int(m.group(4)) if m.group(4) else 10
        minute = int(m.group(5)) if m.group(5) else 0
        month = _FRENCH_MONTHS.get(mon_key) or _FRENCH_MONTHS.get(mon_key[:3])
        if month:
            try:
                return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("Africa/Casablanca"))
            except ValueError:
                pass
    iso = parse_date(raw)
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=ZoneInfo("Africa/Casablanca"))
    except ValueError:
        return None


def _parse_mad_amount(text: str) -> Optional[float]:
    if not text:
        return None
    cleaned = text.replace("\xa0", "").replace(" ", "")
    m = re.search(r"(\d[\d.,]*)", cleaned)
    if not m:
        return None
    num = m.group(1).strip(".,")
    if not num:
        return None
    if "," in num and "." in num:
        last_comma = num.rfind(",")
        last_dot = num.rfind(".")
        if last_comma > last_dot:
            num = num.replace(".", "").replace(",", ".")
        else:
            num = num.replace(",", "")
    elif "," in num:
        if re.search(r",\d{3}$", num) and num.count(",") >= 1 and not re.search(r",\d{1,2}$", num):
            num = num.replace(",", "")
        else:
            num = num.replace(",", ".")
    elif "." in num:
        if re.search(r"\.\d{3}(?:\.\d{3})*$", num):
            num = num.replace(".", "")
    try:
        return float(num)
    except ValueError:
        return None


_RESULT_BOILERPLATE_RE = re.compile(
    r"^(?:concurrent\s+retenu|entreprise\s+(?:attributaire|retenue)|soci[ée]t[ée]\s+retenue|"
    r"titulaire(?:\s+du\s+march[ée])?|attributaire|montant\s+de\s+l['’]offre\s+retenue|"
    r"date\s+(?:d['’]ouverture|d['’]ach[èe]vement)|objet|r[ée]f[ée]rence|observations?|"
    r"dhs?[/\s]*(?:ttc|ht)?|mad[/\s]*(?:ttc|ht)?|ttc|ht|total(?:\s+(?:g[ée]n[ée]ral|global|ttc|ht|des\s+lots))?|cs\s+pus\s+la\s+commission|.*?\bla\s+commission\b)$",
    re.IGNORECASE,
)


def _clean_award_winner_text(raw: str) -> str:
    if not raw:
        return ""
    s = clean_text(raw.replace("|", " "))
    # Strip trailing boilerplate / dates / labels captured from adjacent table columns
    s = re.sub(r"\bacheteur\s+public\b.*$", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"\b(?:dh|dhs|mad)[/\s]*(?:ttc|ht)?$", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(
        r"^(?:la\s+)?(?:soci[ée]t[ée]|entreprise|attributaire|concurrent\s+retenu|titulaire)\s*(?:[:\-]\s*)?",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip()
    # Remove embedded dates / times / commission boilerplate (including OCR'd dates like "14fi2/2026" & "09h00")
    s = re.sub(r"^.*?(?:\d{2}/\d{2}/\d{4}|\d{4}\s+à\s+\d{1,2}h\d{2}|Dix\s+Heures)(?:\s+à\b)?\s*", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"^(?:\d{1,2}\s*[hH]\s*\d{0,2}\s+)+", "", s).strip()
    s = re.sub(r"^(?:et|du|au|à|pour\s+le\s+compte\s+de|lot\s+unique\)|unique\))\s+", "", s, flags=re.IGNORECASE).strip(" |-:;.")
    s = re.sub(r"\s+(?:à|au|et|du|le|la|en)$", "", s, flags=re.IGNORECASE).strip(" |-:;.")
    if not s or len(s) < 2 or _RESULT_BOILERPLATE_RE.match(s) or is_non_company_winner(s):
        return ""
    if re.fullmatch(r"[\d\s.,/:-]+", s) or re.fullmatch(r"[àa\s\d/:-]+", s, re.IGNORECASE):
        return ""
    # Reject OCR-corrupted dates like "14fi2/2026", "1 commission", "1134 Kasba Tadla" (digits + non-company phrase), or wrapped month+year date strings without legal suffix
    if re.fullmatch(r"\d{1,2}[A-Za-z0-9/]{1,4}/\d{4}", s) or re.fullmatch(r"\d+\s+commission", s, re.IGNORECASE):
        return ""
    if re.fullmatch(r"(?:lot|tot|total|n°?\s*\d+|groupemen[tl])", s, re.IGNORECASE):
        return ""
    _has_legal = bool(re.search(r"\b(?:SARL|SA|SUARL|EURL|SNC|STE|STÉ|SOCIETE|SOCIÉTÉ)\b", s, re.IGNORECASE))
    if not _has_legal:
        # Reject leading 3–4 digit code/OCR-time + city/label (e.g. "1134 Kasba Tadla")
        if re.match(r"^\d{3,4}\s+[A-Za-zÀ-ÿ]", s):
            return ""
        # Reject wrapped month+year date strings without legal suffix
        if re.search(r"\b(?:janvier|f[ée]vrier|mars|avril|mai|juin|juillet|ao[ûu]t|septembre|octobre|novembre|d[ée]cembre)\s+\d{4}\b", s, re.IGNORECASE):
            return ""
    # Reject lines ending with a lone dangling "SOCIETE" / "STE" (e.g. "101 N°2 KENITRA - TRANCHE 2 EN SOCIETE")
    if re.search(r"\b(?:en\s+)?(?:soci[ée]t[ée]|st[ée]\.?)$", s, re.IGNORECASE):
        return ""
    if any(bad in s.lower() for bad in (
        "travaux de la commission", "ouverture des plis", "d'achèvement",
        "achevement des travaux", "travaux de retenu", "offre retenue",
        "montant de l'offre", "date d'ouverture", "concurrent montant",
        "retenu montant", "maitre d'ouvrage", "maître d'ouvrage",
        "tranche ", "n°2 ",
        "retenue en", "dh/ttc", "dh/ht", "dhs/ttc", "dhs/ht",
        "appel d'offres", "résultats définitifs", "resultats definitifs",
        "boite de ", "boîte de ", "boite chirurgie", "boîte chirurgie",
        "fourniture de ", "fourniture des ", "des travaux", "plis des",
        "travaux de ", "acquisition de ", "acquisition des ",
        "la commission", "1 commission", "montant de",
    )):
        return ""
    # If OCR concatenated title words before a legal suffix (e.g. "PLACE D'UN PROGICIEL ... AGIRH SARL"),
    # keep the concise trailing company phrase around the legal suffix.
    m_suffix = re.search(
        r"(?:.*\b(?:ET|DU|DE|DES|D['’]UN|D['’]UNE|AU|PAIE|SIRH|ERP|PROGICIEL|PLACE|MISE|GESTION|LOGICIELS?|LICENCES?)\b\s+)?"
        r"((?:[A-Z0-9&.'’\-]{2,}\s+){0,2}[A-Z0-9&.'’\-]{2,}\s+(?:SARL(?:\s+AU)?|SUARL|EURL|SNC|S\.?A\.?))\s*$",
        s,
    )
    if m_suffix and len(s) > len(m_suffix.group(1)) + 8:
        s = m_suffix.group(1).strip()
    return s[:180]


JAL_PARSER_VERSION = "jal_v3"

_BIDI_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_ARABIC_WORD_RE = re.compile(r"[\u0600-\u06FF]{2,}")
_WINNER_TEXT_RE = re.compile(r"[A-Za-zÀ-ÿ\u0600-\u06FF]{2,}")
_TOTAL_ROW_RE = re.compile(r"\b(?:total\s+(?:g[ée]n[ée]ral|global|ttc|ht|des\s+lots)|montant\s+total)\b", re.IGNORECASE)
_INFRUCTUEUX_RE = re.compile(r"\b(?:infructueux|infructueuse|sans\s+suite|annul[ée]e?|غير\s+مثمر(?:ة)?|ملغ[ىا])\b", re.IGNORECASE)
_PARTIAL_INFRUCTUEUX_RE = re.compile(r"\blots?\s+infructueux\b", re.IGNORECASE)
_LOT_MARKER_RE = re.compile(r"\b(?:lot\s*(?:n[°o.]?\s*)?(\d+)|الحصة\s*(?:رقم\s*)?(\d+))\b", re.IGNORECASE)
_WINNER_HDR_RE = re.compile(
    r"\b(?:concurrent\s*retenu|entreprise\s+attributaire|soci[ée]t[ée]\s+retenue|attributaire)\b"
    r"|(?:المتنافس\s+الفائز|الشركة\s+الفائزة|صاحب\s+الصفقة|نال\s+الصفقة|الفائز\s+بالصفقة)",
    re.IGNORECASE,
)
_DOC_HDR_TTC_RE = re.compile(r"\b(?:en\s+dhs?[/\s]+ttc|dh[/\s]+ttc|dhs?[/\s]+ttc|montant\s+ttc|offre\s+retenue[^\n]{0,30}ttc)\b", re.IGNORECASE)
_DOC_HDR_HT_RE = re.compile(r"\b(?:en\s+dhs?[/\s]+ht|dh[/\s]+ht|dhs?[/\s]+ht|montant\s+ht|offre\s+retenue[^\n]{0,30}ht)\b", re.IGNORECASE)
_RESULT_AMT_HDR_RE = re.compile(r"mont[aâ]nt\s+de\s+l['’]?offre\s+retenue|offre\s+retenue\s+en\s+dh|retenue\s+en\s+dhs?", re.IGNORECASE)
_BARE_RESULT_AMT_RE = re.compile(r"(?<![/\d])(\d{1,3}(?:[\s.]\d{3})+[.,]\d{2}|\d{4,9}[.,]\d{2})(?!\s*%|\d)")


def extract_ao_award_result_from_text(text: str) -> Dict[str, Any]:
    """
    Extracts winning company (`winner_name`), awarded amount (`awarded_amount_mad`),
    explicit `tax_basis` (`'ttc' | 'ht' | 'unknown'`), structured per-lot rows (`lots`),
    `doc_type`, and `parser_version` from an Atexo AO 'Résultat définitif' PDF
    (native or Arabic/French Tesseract-OCR text).
    """
    if not text:
        return {}

    norm = _BIDI_ZERO_WIDTH_RE.sub("", text).replace("\xa0", " ")
    raw_lines = norm.splitlines()
    norm_low = norm.lower()
    norm_compact = re.sub(r"\s+", " ", norm_low)

    doc_type = "unknown"
    if re.search(r"r[ée]sultats?\s+d[ée]finitifs?|avis\s+d['’]attribution|النتائج\s+النهائية", norm_compact):
        doc_type = "resultat_definitif"
    elif re.search(r"extrait\s+du\s+pv|proc[èe]s[- ]verbal|محضر", norm_compact):
        doc_type = "extrait_pv"

    # Only flag whole-AO infructueux if there are no awarded-style result clauses (avoid partial lot lists)
    has_partial_infructueux = bool(_PARTIAL_INFRUCTUEUX_RE.search(norm_compact))
    infructueux_detected = bool(_INFRUCTUEUX_RE.search(norm_compact)) and not has_partial_infructueux

    # Infer default table tax basis ONLY if explicitly stated in the table header
    doc_tax_basis = "unknown"
    if _DOC_HDR_TTC_RE.search(norm_compact):
        doc_tax_basis = "ttc"
    elif _DOC_HDR_HT_RE.search(norm_compact):
        doc_tax_basis = "ht"
    has_result_amount_header = bool(_RESULT_AMT_HDR_RE.search(norm_compact))

    # Detect header-aligned "Concurrent retenu" column (common in space-aligned Tesseract table OCR)
    winner_col_start: Optional[int] = None
    winner_col_end: Optional[int] = None
    for ln in raw_lines:
        if "|" in ln:
            continue
        m_hdr = _WINNER_HDR_RE.search(ln)
        if m_hdr:
            winner_col_start = max(0, m_hdr.start() - 4)
            m_next = re.search(r"\b(?:mont[aâ]nt|offre\s+retenue|observations?)\b|المبلغ", ln[m_hdr.end():], re.IGNORECASE)
            if m_next:
                winner_col_end = m_hdr.end() + m_next.start() - 1
            break

    # Extract declared "Objet : ..." text so multi-line Objet wraps aren't mistaken for winner names
    objet_norm = ""
    m_obj = re.search(r"\bObjet\s*:\s*([^\n]+)", norm, re.IGNORECASE)
    if m_obj:
        objet_norm = re.sub(r"\s+", " ", m_obj.group(1)).strip().lower()

    # Match MAD/TTC/HT monetary amounts and capture tax suffix explicitly
    amt_pattern = re.compile(
        r"(\d[\d\s.]{1,16}[.,]\d{2})\s*(?:dh|dhs|mad|dirhams?|\d{3,4})?[/\s]*(ttc|ht)\b"
        r"|(\d[\d\s.]{1,16}[.,]\d{2})\s*(?:dh|dhs|mad|dirhams?)\b",
        re.IGNORECASE,
    )

    entries: List[Dict[str, Any]] = []
    winners: List[str] = []
    winner_sources: List[str] = []

    def _process_amount_match(m_start: int, m_end: int, raw_num: str, row_tax: str) -> None:
        m_glued_year = re.match(r"^(202\d)\s+(\d[\d\s.]{2,}[.,]\d{2})$", raw_num)
        if m_glued_year:
            raw_num = m_glued_year.group(2)
        val = _parse_mad_amount(raw_num)
        if not val or val < 1000.0 or val > 500_000_000.0:
            return
        ctx_before = norm[max(0, m_start - 60) : m_start].lower()
        if "estimation" in ctx_before and "montant" not in ctx_before and "offre retenue" not in ctx_before:
            return

        line_idx = norm[:m_start].count("\n")
        current_line = raw_lines[line_idx] if 0 <= line_idx < len(raw_lines) else ""
        is_total_row = bool(_TOTAL_ROW_RE.search(current_line))
        m_lot = _LOT_MARKER_RE.search(current_line)
        lot_no = int(m_lot.group(1) or m_lot.group(2)) if m_lot else None

        cand_raw = ""
        cand_src = ""
        # 1) Prefer column-aligned multi-line winner when table uses space-aligned OCR columns
        if winner_col_start is not None:
            col_slices: List[str] = []
            for li in range(max(0, line_idx - 2), min(len(raw_lines), line_idx + 3)):
                ln = raw_lines[li]
                if re.search(r"\b(?:concurrent\s*retenu|mont[aâ]nt|ouverture\s+des\s+plis|travaux\s+de\s+la\s+commission|l['’]offre\s+retenue|fait\s+[àa]\b|signature\s+et\s+cachet)\b", ln, re.IGNORECASE):
                    continue
                end_pos = winner_col_end if (winner_col_end and winner_col_end > winner_col_start + 8) else len(ln)
                seg = ln[winner_col_start:end_pos]
                seg = amt_pattern.sub("", seg)
                seg = _BARE_RESULT_AMT_RE.sub("", seg).strip()
                seg = re.sub(
                    r"^.*?\b(?:janvier|f[ée]vrier|mars|avril|mai|juin|juillet|ao[ûu]t|septembre|octobre|novembre|d[ée]cembre)(?:\s+\d{4})?\s+",
                    "",
                    seg,
                    flags=re.IGNORECASE,
                ).strip()
                seg = re.sub(r"^(?:[A-Za-zÀ-ÿ]{1,3}\s+)?\d{4}\b\s*", "", seg).strip()
                if seg:
                    col_slices.append(seg)
            if col_slices:
                cand_raw = _clean_award_winner_text(" ".join(col_slices))
                if cand_raw:
                    cand_src = "column_slice"

        # 2) Fallback: explicit "Société <NAME>" directly preceding amount on the same line (e.g. "25/11/2026 Société CK2L 913 548,48")
        if not cand_raw:
            line_before = norm[max(0, m_start - 180) : m_start]
            m_soc = re.search(r"\b(?:soci[ée]t[ée]|st[ée]\.?|entreprise)\s+([A-Za-zÀ-ÿ0-9&.'’\-\s]{2,80}?)\s*$", line_before, re.IGNORECASE)
            if m_soc:
                cleaned_soc = _clean_award_winner_text(m_soc.group(1))
                if cleaned_soc and _WINNER_TEXT_RE.search(cleaned_soc):
                    if not (objet_norm and len(cleaned_soc) >= 8 and cleaned_soc.lower() in objet_norm):
                        cand_raw = cleaned_soc
                        cand_src = "inline_societe"

        # 3) Fallback: look immediately before the amount on the same line/row/column (French or Arabic)
        if not cand_raw:
            line_chunk = norm[max(0, m_start - 180) : m_start]
            parts = [p.strip() for p in re.split(r"[\n|]+|\s{2,}", line_chunk) if p.strip()]
            for p in reversed(parts):
                cleaned_p = _clean_award_winner_text(p)
                if not cleaned_p or not _WINNER_TEXT_RE.search(cleaned_p):
                    continue
                if objet_norm and len(cleaned_p) >= 8 and cleaned_p.lower() in objet_norm:
                    continue
                cand_raw = cleaned_p
                cand_src = "fallback"
                break

        # 4) Fallback for wrapped Tesseract cells directly below a bare amount line (e.g. 10001075590: "1 693 609,34\nMYZ (avec une\nGARDIENNAGE majoration de\n0,01%)")
        if not cand_raw and line_idx + 1 < len(raw_lines):
            below_tokens: List[str] = []
            for li in range(line_idx + 1, min(len(raw_lines), line_idx + 4)):
                bl = raw_lines[li].strip()
                if not bl or re.search(r"\b(?:fait\s+[àa]|signature|cachet|page\s+\d+|lots?\s+infructueux|commission)\b", bl, re.IGNORECASE):
                    break
                # Strip parenthetical notes like "(avec une majoration de 0,01%)"
                bl_clean = re.sub(r"\(avec\s+une.*$", "", bl, flags=re.IGNORECASE).strip()
                bl_clean = re.sub(r"\b(?:majoration|rabais|de\s+\d+[.,]\d+\s*%|0[.,]\d+\s*%)\b.*$", "", bl_clean, flags=re.IGNORECASE).strip(" (),;:")
                if re.fullmatch(r"[\d\s.,/%()\-]+", bl_clean):
                    continue
                if bl_clean and _WINNER_TEXT_RE.search(bl_clean):
                    below_tokens.append(bl_clean)
            if below_tokens:
                cand_below = _clean_award_winner_text(" ".join(below_tokens))
                if cand_below and not (objet_norm and len(cand_below) >= 8 and cand_below.lower() in objet_norm):
                    cand_raw = cand_below
                    cand_src = "below_amount"

        if not is_total_row and cand_raw and cand_raw.lower() not in {w.lower() for w in winners}:
            winners.append(cand_raw)
            if cand_src:
                winner_sources.append(cand_src)

        entries.append({
            "lot_no": lot_no,
            "winner_name": cand_raw or None,
            "amount": round(val, 2),
            "tax_basis": row_tax,
            "is_total_row": is_total_row,
            "status": "infructueux" if _INFRUCTUEUX_RE.search(current_line) else "attribue",
        })

    for m in amt_pattern.finditer(norm):
        raw_num = (m.group(1) or m.group(3) or "").strip()
        tax_tok = (m.group(2) or "").strip().lower()
        row_tax = tax_tok if tax_tok in ("ttc", "ht") else doc_tax_basis
        _process_amount_match(m.start(), m.end(), raw_num, row_tax)

    # Second pass: when no currency-suffixed amount matched, accept bare amounts in Résultat Définitif tables
    if not entries and (has_result_amount_header or doc_type == "resultat_definitif"):
        # Start scanning only after the result table header (if present) to avoid dates/refs in letterhead
        scan_start = 0
        m_tbl = re.search(r"concurrent\s*\n?\s*retenu|mont[aâ]nt\s+de\s*\n?\s*l['’]?offre", norm, re.IGNORECASE)
        if m_tbl:
            scan_start = m_tbl.end()
        tail_slice = norm[scan_start:]
        for bm in _BARE_RESULT_AMT_RE.finditer(tail_slice):
            abs_start = scan_start + bm.start()
            abs_end = scan_start + bm.end()
            _process_amount_match(abs_start, abs_end, bm.group(1).strip(), doc_tax_basis)

    # Explicit fallback if PDF has named winner without currency/TTC suffix (French or Arabic)
    if not winners:
        m_win = re.search(
            r"(?:concurrent\s+retenu|entreprise\s+attributaire|soci[ée]t[ée]\s+retenue|attributaire|titulaire\s+du\s+march[ée]"
            r"|المتنافس\s+الفائز|الشركة\s+الفائزة|صاحب\s+الصفقة|نال\s+الصفقة|الفائز\s+بالصفقة)\s*[:|\-]\s*([^\n|]{3,140})",
            norm,
            re.IGNORECASE,
        )
        if m_win:
            w = _clean_award_winner_text(m_win.group(1))
            if w:
                winners.append(w)
                winner_sources.append("explicit_label")

    # Filter out redundant Total rows when individual lot/item rows exist
    non_total_entries = [e for e in entries if not e["is_total_row"]]
    effective_entries = non_total_entries if non_total_entries else entries

    # Separate HT and TTC cleanly so we never mix VAT bases in sum()
    ttc_entries = [e for e in effective_entries if e["tax_basis"] == "ttc"]
    unk_entries = [e for e in effective_entries if e["tax_basis"] == "unknown"]
    ht_entries = [e for e in effective_entries if e["tax_basis"] == "ht"]

    resolved_tax_basis = "unknown"
    selected_entries: List[Dict[str, Any]] = []
    if ttc_entries:
        resolved_tax_basis = "ttc"
        selected_entries = ttc_entries
    elif unk_entries:
        resolved_tax_basis = "unknown"
        selected_entries = unk_entries
    elif ht_entries:
        resolved_tax_basis = "ht"
        selected_entries = ht_entries

    lots = [
        {
            "lot_no": e["lot_no"],
            "winner_name": e["winner_name"],
            "amount": e["amount"],
            "tax_basis": e["tax_basis"],
            "status": e["status"],
        }
        for e in (selected_entries if selected_entries else effective_entries)
    ]

    out: Dict[str, Any] = {}
    if winners:
        out["winner_name"] = " / ".join(winners)[:255]
        out["winner_names"] = winners
        out["is_multi_winner"] = len(winners) > 1
        out["winner_source"] = (
            "fallback" if ("fallback" in winner_sources or "below_amount" in winner_sources)
            else (winner_sources[0] if winner_sources else "fallback")
        )
    if selected_entries:
        total_amt = round(sum(e["amount"] for e in selected_entries), 2)
        if total_amt > 0:
            if resolved_tax_basis == "ht":
                out["awarded_amount_ht_mad"] = total_amt
            else:
                out["awarded_amount_mad"] = total_amt
    out["tax_basis"] = resolved_tax_basis
    if lots:
        out["lots"] = lots
    if doc_type != "unknown":
        out["doc_type"] = doc_type
    if infructueux_detected and not winners:
        out["infructueux_detected"] = True
    out["parser_version"] = JAL_PARSER_VERSION
    return out


_JAL_RESULT_LINK_RE = re.compile(
    r"r[ée]sultat|attribution|extrait|pv\b|proc[èe]s[- ]verbal|d[ée]finitif|النتائج|محضر|إسناد",
    re.IGNORECASE,
)


def extract_jal_pdf_links(html: str, base_url: str = "https://www.marchespublics.gov.ma") -> List[str]:
    """Extracts valid EntrepriseDownloadAvisJAL PDF links (with numeric idAvis), prioritizing result/attribution docs."""
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    prioritized: List[tuple[int, int, str]] = []
    seen = set()
    idx = 0
    for a in soup.select("a[href*='EntrepriseDownloadAvisJAL']"):
        href = (a.get("href") or "").strip()
        if not re.search(r"idAvis=\d+", href):
            continue
        full = href if href.startswith("http") else f"{base_url.rstrip('/')}/{href.lstrip('./')}"
        if full in seen:
            continue
        seen.add(full)
        label = clean_text(a.get_text(" ", strip=True) or "")
        parent_txt = clean_text(a.parent.get_text(" ", strip=True) or "") if a.parent else ""
        prio = 0 if _JAL_RESULT_LINK_RE.search(f"{label} {parent_txt}") else 1
        prioritized.append((prio, idx, full))
        idx += 1
    prioritized.sort(key=lambda t: (t[0], t[1]))
    return [u for _, _, u in prioritized]


class AoIngestionSpider:
    """
    Parses and fetches formal Appels d'Offres (AOO / AOR) from the Atexo portal
    (/index.php?page=entreprise.EntrepriseAdvancedSearch&AllCons).
    """

    def __init__(self, client: PortalHttpClient):
        self.client = client
        self.search_url = "/index.php?page=entreprise.EntrepriseAdvancedSearch&AllCons&EnCours&searchAnnCons"
        self.last_prado_stats: Dict[str, Any] = {}
        self.last_active_stats: Dict[str, Any] = {}
        self.last_awards_stats: Dict[str, Any] = {}

    def parse_ao_listing(self, html: str) -> List[Dict[str, Any]]:
        soup = BeautifulSoup(html, "html.parser")
        results: List[Dict[str, Any]] = []

        # 1. Primary Atexo card layout (.generalBox)
        boxes = soup.select(".generalBox")
        if boxes:
            seen_refs = set()
            for idx, box in enumerate(boxes, start=1):
                link_el = box.select_one(
                    "a[href*='EntrepriseDetailsConsultation'], "
                    "a[href*='EntrepriseDetailConsultation'], "
                    "a[href*='EntrepriseAvisAttribution'], "
                    "a[href*='AvisAttribution'], "
                    "a[href*='refConsultation='], "
                    "a[href*='idLigne=']"
                )
                href = link_el.get("href", "") if link_el else ""
                if not href:
                    continue

                parsed = urlparse(href)
                qs = parse_qs(parsed.query)
                raw_id = (qs.get("refConsultation") or qs.get("idLigne") or qs.get("consultationId") or [None])[0]
                if not raw_id or not str(raw_id).isdigit():
                    continue
                ref_consultation = int(raw_id)
                if ref_consultation in seen_refs:
                    continue
                seen_refs.add(ref_consultation)
                org_acronyme = (qs.get("orgAcronyme") or [""])[0]

                ref_el = box.select_one(".status.p-card")
                ref_raw = clean_text(ref_el.get_text(" ", strip=True)) if ref_el else f"AO-{ref_consultation}"
                ref = re.sub(r"^r[ée]f[ée]rence\s*:\s*", "", ref_raw, flags=re.IGNORECASE).split("...")[0].strip()

                obj_el = box.select_one(".p-objet")
                title_raw = clean_text(obj_el.get_text(" ", strip=True)) if obj_el else ""
                title = re.sub(r"^objet\s*:\s*", "", title_raw, flags=re.IGNORECASE).strip() or f"Appel d'Offres #{ref_consultation}"

                buyer_el = box.select_one(".a-card")
                buyer_raw = clean_text(buyer_el.get_text(" ", strip=True)) if buyer_el else "Organisme Public"
                buyer_name = re.sub(r"^acheteur\s+public\s*:\s*", "", buyer_raw, flags=re.IGNORECASE).strip()

                proc_el = box.select_one(".verticalText, .rightColumn")
                proc_txt = clean_text(proc_el.get_text(" ", strip=True)) if proc_el else "AOO"
                proc_type = normalize_procedure_type(raw_procedure=proc_txt, title=title)

                est_el = box.select_one(".num.p-card:not(.caution-provisoire) .estim-mad")
                caut_el = box.select_one(".caution-provisoire .estim-mad")
                estimation_mad = _parse_mad_amount(est_el.get_text()) if est_el else None
                caution_mad = _parse_mad_amount(caut_el.get_text()) if caut_el else None

                lim_els = box.select(".leftColumn .limita.p-card")
                deadline_raw = clean_text(lim_els[1].get_text(" ", strip=True)) if len(lim_els) >= 2 else (clean_text(lim_els[0].get_text(" ", strip=True)) if lim_els else None)
                parsed_card_dl = _parse_ao_deadline(deadline_raw)
                if parsed_card_dl is None:
                    left_col = box.select_one(".leftColumn")
                    if left_col:
                        dl_m = re.search(r"(\d{2}/\d{2}/\d{4}\s+\d{1,2}[:h]\d{2})", clean_text(left_col.get_text(" ", strip=True)))
                        if dl_m:
                            parsed_card_dl = _parse_ao_deadline(dl_m.group(1))
                loc_el = box.select_one(".leftColumn .info-bulle")
                exec_loc = clean_text(loc_el.get_text(" ", strip=True)) if loc_el else "Maroc"

                portal_id = AO_PORTAL_ID_OFFSET + ref_consultation
                detail_url = (
                    f"https://www.marchespublics.gov.ma{href}"
                    if href.startswith("/")
                    else (
                        href
                        if href.startswith("http")
                        else f"https://www.marchespublics.gov.ma/?page=entreprise.EntrepriseDetailsConsultation&refConsultation={ref_consultation}&orgAcronyme={org_acronyme}"
                    )
                )

                low_title = title.lower()
                if any(w in low_title for w in ("travaux", "construction", "aménagement", "voirie", "route")):
                    cat = "Travaux"
                elif any(w in low_title for w in ("étude", "etude", "développement", "maintenance", "prestation", "logiciel", "portail", "assistance")):
                    cat = "Services"
                else:
                    cat = "Fournitures"

                card_text = clean_text(box.get_text(" ", strip=True))
                inline_winner = None
                m_box_win = re.search(
                    r"(?:entreprise\s+attributaire|soci[ée]t[ée]\s+retenue|titulaire(?:\s+du\s+march[ée])?|\battributaire\b)\s*[:\-]\s*([^|\n\r;]{3,140}?)(?=\s*(?:\||$|;|\bmontant\b|\bestimation\b|\bdate\b|\br[ée]f))",
                    card_text,
                    re.IGNORECASE,
                )
                if m_box_win:
                    cand_w = _clean_award_winner_text(m_box_win.group(1))
                    if cand_w and not is_non_company_winner(cand_w):
                        inline_winner = cand_w[:255]

                inline_award_amt = None
                m_box_amt = re.search(
                    r"(?:montant\s+(?:d['’]attribution|attribu[ée]|retenu|du\s+march[ée]|ttc))\s*[:\-]?\s*([\d\s.,]+)\s*(?:dh|mad)?",
                    card_text,
                    re.IGNORECASE,
                )
                if m_box_amt:
                    inline_award_amt = _parse_mad_amount(m_box_amt.group(1))

                m_pub = re.search(
                    r"(?:Date\s+de\s+(?:mise\s+en\s+ligne|publication)|Publi[eé]\s+le)\s*[:\-]?\s*(\d{1,2}/\d{1,2}/\d{4}(?:\s*(?:à|a)?\s*\d{1,2}[:h]\d{2})?)",
                    card_text,
                    re.IGNORECASE,
                )
                from zoneinfo import ZoneInfo
                morocco_tz = ZoneInfo("Africa/Casablanca")
                parsed_pub = parse_date(m_pub.group(1)) if m_pub else None
                if isinstance(parsed_pub, str):
                    try:
                        parsed_pub = datetime.fromisoformat(parsed_pub.replace("Z", "+00:00"))
                    except Exception:
                        parsed_pub = None
                if parsed_pub and getattr(parsed_pub, "tzinfo", None) is None:
                    parsed_pub = parsed_pub.replace(tzinfo=morocco_tz)

                results.append({
                    "portal_id": portal_id,
                    "ref_consultation": ref_consultation,
                    "org_acronyme": org_acronyme,
                    "source_type": "ao",
                    "reference": ref[:64],
                    "title": title,
                    "buyer_name": buyer_name,
                    "execution_location": exec_loc[:255] if exec_loc else "Maroc",
                    "main_category": cat,
                    "procedure_type": proc_type,
                    "procedure_label": proc_txt if proc_txt and proc_txt.upper() not in ("AOO", "AOR") else None,
                    "estimation_mad": estimation_mad,
                    "caution_provisoire_mad": caution_mad,
                    "winner_name": inline_winner,
                    "awarded_amount_mad": inline_award_amt,
                    "deadline_at": parsed_card_dl,
                    "published_at": parsed_pub or datetime.now(morocco_tz),
                    "published_at_verified": bool(parsed_pub),
                    "portal_detail_url": detail_url,
                    "status": "active",
                })
            return results

        # 2. Fallback table layout (.table-results tbody tr)
        rows = soup.select(".table-results tbody tr, .search-results-item, tr[id*='ligne']")

        for idx, row in enumerate(rows, start=1):
            ref_el = row.select_one(".reference, td:nth-child(2)")
            title_el = row.select_one(".objet, td:nth-child(3)")
            buyer_el = row.select_one(".organisme, td:nth-child(4)")
            deadline_el = row.select_one(".date-limite, td:nth-child(5)")
            link_el = row.select_one("a[href*='EntrepriseDetailConsultation']")

            if not title_el:
                continue

            ref = clean_text(ref_el.get_text()) if ref_el else f"AO-{idx}"
            title = clean_text(title_el.get_text())
            buyer_name = clean_text(buyer_el.get_text()) if buyer_el else "Organisme Public"
            deadline_raw = clean_text(deadline_el.get_text()) if deadline_el else None

            href = link_el.get("href", "") if link_el else ""
            ref_consultation = None
            org_acronyme = ""
            if href:
                parsed = urlparse(href)
                qs = parse_qs(parsed.query)
                raw_id = (qs.get("refConsultation") or qs.get("idLigne") or qs.get("consultationId") or [None])[0]
                if raw_id and str(raw_id).isdigit():
                    ref_consultation = int(raw_id)
                org_acronyme = (qs.get("orgAcronyme") or [""])[0]

            if ref_consultation is None:
                m_id = re.search(r"(?:refConsultation|idLigne|consultationId)=(\d+)", href or "")
                ref_consultation = int(m_id.group(1)) if m_id else (900000 + idx)

            portal_id = AO_PORTAL_ID_OFFSET + ref_consultation
            detail_url = (
                f"https://www.marchespublics.gov.ma{href}"
                if href.startswith("/")
                else (
                    href
                    if href.startswith("http")
                    else f"https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDetailConsultation&refConsultation={ref_consultation}&orgAcronyme={org_acronyme}"
                )
            )

            low_title = title.lower()
            if "travaux" in low_title or "construction" in low_title or "aménagement" in low_title:
                cat = "Travaux"
            elif "étude" in low_title or "etude" in low_title or "développement" in low_title or "maintenance" in low_title or "prestation" in low_title:
                cat = "Services"
            else:
                cat = "Fournitures"

            proc_type = normalize_procedure_type(raw_procedure=row.get_text(" ", strip=True), title=title)

            results.append({
                "portal_id": portal_id,
                "ref_consultation": ref_consultation,
                "org_acronyme": org_acronyme,
                "source_type": "ao",
                "reference": ref[:64],
                "title": title,
                "buyer_name": buyer_name,
                "main_category": cat,
                "procedure_type": proc_type,
                "deadline_at": _parse_ao_deadline(deadline_raw),
                "published_at": datetime.now(timezone.utc),
                "published_at_verified": False,
                "portal_detail_url": detail_url,
                "status": "active",
            })

        return results

    def parse_ao_detail(
        self,
        html: str,
        ref_consultation: int,
        org_acronyme: str = "",
        base_card: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        soup = BeautifulSoup(html, "html.parser")
        full_text = soup.get_text(" ", strip=True)
        low = full_text.lower()

        data = dict(base_card or {})
        data.setdefault("portal_id", AO_PORTAL_ID_OFFSET + ref_consultation)
        data.setdefault("ref_consultation", ref_consultation)
        data.setdefault("org_acronyme", org_acronyme)
        data.setdefault("source_type", "ao")

        def _summary_val(suffix: str) -> str:
            el = soup.select_one(f"#ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_{suffix}")
            return clean_text(el.get_text(" ", strip=True)) if el else ""

        if not data.get("deadline_at"):
            dl_span = (
                _summary_val("dateHeureLimiteRemisePlis")
                or _summary_val("dateLimiteRemisePlis")
                or _summary_val("dateLimite")
            )
            parsed_det_dl = _parse_ao_deadline(dl_span) if dl_span else None
            if parsed_det_dl is None:
                m_det_dl = re.search(
                    r"(?:date\s+(?:et\s+heure\s+)?limite\s+de\s+remise\s+des\s+plis|date\s+limite)\s*[:\-]?\s*(\d{1,2}[/\s][^\n]{4,30}?\d{4}(?:\s+\d{1,2}[:h]\d{2})?)",
                    full_text,
                    re.IGNORECASE,
                )
                if m_det_dl:
                    parsed_det_dl = _parse_ao_deadline(m_det_dl.group(1))
            if parsed_det_dl is not None:
                data["deadline_at"] = parsed_det_dl

        # Estimation & Caution provisoire (prefer exact Atexo summary spans, fallback to regex)
        est_span = _summary_val("idReferentielZoneText_RepeaterReferentielZoneText_ctl0_labelReferentielZoneText")
        caut_span = _summary_val("cautionProvisoire")
        est_match = re.search(r"estimation[^:\d]{0,30}[:\s]+([\d\s.,]+)\s*(?:dh|mad)", low)
        caution_match = re.search(r"caution\s+provisoire[^:\d]{0,30}[:\s]+([\d\s.,]+)\s*(?:dh|mad)", low)
        if est_span and _parse_mad_amount(est_span) is not None:
            data["estimation_mad"] = _parse_mad_amount(est_span)
        elif est_match:
            data["estimation_mad"] = _parse_mad_amount(est_match.group(1))
        else:
            data.setdefault("estimation_mad", None)

        if caut_span and _parse_mad_amount(caut_span) is not None:
            data["caution_provisoire_mad"] = _parse_mad_amount(caut_span)
        elif caution_match:
            data["caution_provisoire_mad"] = _parse_mad_amount(caution_match.group(1))
        else:
            data.setdefault("caution_provisoire_mad", None)

        # Attribution mode & Procedure
        mode_span = _summary_val("modePassation")
        proc_span = _summary_val("typeProcedure")
        if proc_span:
            data["procedure_label"] = proc_span
        if mode_span:
            data["mode_passation_raw"] = mode_span
        if not data.get("title"):
            obj_span = _summary_val("objet")
            if obj_span:
                data["title"] = obj_span
        # Only read structured mode_passation/procedure spans — NEVER scan whole HTML `low`
        # (boilerplates/help menus on TGR mention "moins-disant" unrelated to the consultation).
        _mode_proc_low = f"{mode_span or ''} {proc_span or ''}".lower()
        _proc_code = str(data.get("procedure_type") or "").upper()
        if "moins-disant" in _mode_proc_low or "moins disant" in _mode_proc_low:
            data["attribution_mode"] = "Moins-disant"
        elif (
            "mieux-disant" in _mode_proc_low
            or "mieux disant" in _mode_proc_low
            or "offre économiquement la plus avantageuse" in _mode_proc_low
        ):
            data["attribution_mode"] = "Mieux-disant"
        elif _proc_code in ("CONCOURS", "NEGOCIE", "AOR", "AUTRE"):
            data["attribution_mode"] = "À vérifier (RC)"
        else:
            data["attribution_mode"] = "Mieux-disante (Art. 43–44)"

        # Structured AO summary metadata directly from Atexo EntrepriseDetailConsultation
        lieu_exec = _summary_val("lieuxExecutions") or _summary_val("lieuxExecutionSuite")
        if lieu_exec and lieu_exec != "-":
            data["execution_location"] = lieu_exec

        domaines = _summary_val("domainesActiviteComplet") or _summary_val("domainesActivite")
        data["domaines_activite"] = domaines if domaines and domaines != "-" else None
        data["modalites_reponse"] = _summary_val("modalitesReponse") or None
        data["lieu_ouverture_plis"] = _summary_val("lieuOuverturePlis") or None
        data["adresse_retrait"] = _summary_val("adresseRetraitDossiers") or None
        data["adresse_depot"] = _summary_val("adresseDepotOffres") or None
        data["tpe_pme_reserved"] = _summary_val("idRefRadio_RepeaterReferentielRadio_ctl0_labelReferentielRadio") or None
        data["considerations_env"] = _summary_val("idRefRadio_RepeaterReferentielRadio_ctl1_labelReferentielRadio") or None

        qual_val = _summary_val("qualification")
        agr_val = _summary_val("agrements")
        ech_val = _summary_val("dateEchantillons")
        reu_val = _summary_val("dateReunion")
        var_val = _summary_val("varianteValeur")

        data["qualifications"] = qual_val if qual_val and qual_val != "-" else None
        data["agrements"] = agr_val if agr_val and agr_val != "-" else None
        data["echantillons_prospectus"] = ech_val if ech_val and ech_val != "-" else None
        data["reunion_info"] = reu_val if reu_val and reu_val != "-" else None
        data["variante_autorisee"] = var_val if var_val and var_val != "-" else None

        contact_name = _summary_val("contactAdministratif")
        contact_email = _summary_val("email")
        contact_tel = _summary_val("telephone")
        contact_fax = _summary_val("telecopieur")
        if any([contact_name, contact_email, contact_tel, contact_fax]):
            data["contact_administratif"] = {
                "name": contact_name or None,
                "email": contact_email or None,
                "phone": contact_tel or None,
                "fax": contact_fax or None,
            }
        else:
            data["contact_administratif"] = None

        # Visite des lieux (avoid false positive on "Visites des lieux : -", preserve fallback for plain HTML)
        pas_visite = _summary_val("panelPasVisitelieu")
        visite_panel = _summary_val("panelVisitesLieux")
        if pas_visite == "-":
            data["visite_obligatoire"] = False
            data["visite_date"] = None
        elif visite_panel:
            visite_text = visite_panel.lower()
            visite_obligatoire = bool(
                ("obligatoire" in visite_text)
                or (":" in visite_panel and visite_panel.split(":", 1)[1].strip().lower() not in ("", "-", "non"))
            )
            data["visite_obligatoire"] = visite_obligatoire
            visite_date_m = re.search(r"(\d{2}/\d{2}/\d{4}(?:\s+\d{2}[:h]\d{2})?)", visite_panel)
            if not visite_date_m and visite_obligatoire:
                visite_date_m = re.search(r"visite[^.\n]{0,60}?(\d{2}/\d{2}/\d{4}(?:\s+\d{2}[:h]\d{2})?)", low)
            data["visite_date"] = visite_date_m.group(1) if visite_date_m else None
        else:
            visite_obligatoire = bool(re.search(r"visite\s+(?:des\s+lieux|obligatoire)", low))
            data["visite_obligatoire"] = visite_obligatoire
            visite_date_m = re.search(r"visite[^.\n]{0,60}?(\d{2}/\d{2}/\d{4}(?:\s+\d{2}[:h]\d{2})?)", low)
            data["visite_date"] = visite_date_m.group(1) if visite_date_m else None

        # DCE link + file size label (Atexo uses EntrepriseDemandeTelechargementDce / linkDownloadDce)
        dce_el = soup.select_one(
            "#ctl0_CONTENU_PAGE_linkDownloadDce, a[href*='EntrepriseDemandeTelechargementDce'], "
            "a[href*='TelechargerDce'], a[href*='EntrepriseDownloadDce']"
        )
        if dce_el:
            dce_txt = clean_text(dce_el.get_text(" ", strip=True))
            m_size = re.search(r"(\d+[\d\s,.]*\s*(?:Mo|Ko|Go|MB|KB))", dce_txt, re.IGNORECASE)
            data["dce_size_label"] = m_size.group(1).strip() if m_size else None
        else:
            data["dce_size_label"] = None

        if dce_el and dce_el.get("href"):
            dce_href = dce_el["href"].strip()
            if dce_href.startswith("http"):
                data["dce_url"] = dce_href
            elif dce_href.startswith("/"):
                data["dce_url"] = f"https://www.marchespublics.gov.ma{dce_href}"
            else:
                data["dce_url"] = f"https://www.marchespublics.gov.ma/{dce_href.lstrip('./')}"
        elif ref_consultation:
            data["dce_url"] = (
                f"https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDemandeTelechargementDce"
                f"&refConsultation={ref_consultation}&orgAcronyme={org_acronyme}"
            )
        else:
            data["dce_url"] = None

        # Lots extraction
        lots: List[Dict[str, Any]] = []
        lot_blocks = soup.select(".lot-item, tr[class*='lot'], .panel-lot")
        if lot_blocks:
            for idx, lb in enumerate(lot_blocks, start=1):
                l_txt = clean_text(lb.get_text(" "))
                l_est_m = re.search(r"estimation[^:\d]{0,20}[:\s]+([\d\s.,]+)", l_txt.lower())
                l_caut_m = re.search(r"caution[^:\d]{0,20}[:\s]+([\d\s.,]+)", l_txt.lower())
                lots.append({
                    "lot_num": idx,
                    "title": l_txt[:300],
                    "estimation_mad": _parse_mad_amount(l_est_m.group(1)) if l_est_m else None,
                    "caution_mad": _parse_mad_amount(l_caut_m.group(1)) if l_caut_m else None,
                })
        else:
            # Regex fallback for "Lot n° 1 : ..."
            for m_lot in re.finditer(r"lot\s*(?:n[°o]?\s*)?(\d+)\s*[:\-–]\s*([^\n.;]{8,220})", full_text, re.IGNORECASE):
                lots.append({
                    "lot_num": int(m_lot.group(1)),
                    "title": clean_text(m_lot.group(2)),
                    "estimation_mad": None,
                    "caution_mad": None,
                })

        data["lots"] = lots
        refs: List[str] = []
        if data.get("qualifications"):
            refs.append(f"Qualifications : {data['qualifications']}")
        if data.get("agrements"):
            refs.append(f"Agréments : {data['agrements']}")
        if not refs and re.search(
            r"\battestations?\s+de\s+r[ée]f[ée]rence|\br[ée]f[ée]rences?\s+(?:similaires?|techniques?|professionnelles?)\b",
            low,
        ):
            refs.append("Attestations de référence similaires exigées")
        data["references_requises"] = refs

        # Award attribution fields (for AvisAttribution detail pages)
        winner_el = soup.select_one(
            "#ctl0_CONTENU_PAGE_panelAttributaire, "
            "[id*='Attributaire'], [id*='Titulaire'], "
            "[id*='EntrepriseRetenue'], .attributaire-name"
        )
        winner_name = ""
        if winner_el:
            raw_w = clean_text(winner_el.get_text(" ", strip=True))
            raw_w = re.sub(
                r"^(?:entreprise\s+attributaire|soci[ée]t[ée]\s+retenue|\battributaire\b|titulaire(?:\s+du\s+march[ée])?|entreprise\s+retenue)\s*[:\-]\s*",
                "",
                raw_w,
                flags=re.IGNORECASE,
            ).strip()
            cleaned_w = _clean_award_winner_text(raw_w)
            if cleaned_w and not is_non_company_winner(cleaned_w):
                winner_name = cleaned_w[:255]
        if not winner_name:
            m_win = re.search(
                r"(?:entreprise\s+attributaire|soci[ée]t[ée]\s+retenue|\battributaire\b|titulaire\s+du\s+march[ée]|entreprise\s+retenue)\s*[:\-]\s*([^|\n\r;]{3,140}?)(?=\s*(?:\||$|;|\bmontant\b|\bestimation\b|\bdate\b|\br[ée]f))",
                full_text,
                re.IGNORECASE,
            )
            if m_win:
                cand = _clean_award_winner_text(m_win.group(1))
                if cand and not is_non_company_winner(cand):
                    winner_name = cand[:255]
        if winner_name:
            data["winner_name"] = winner_name

        m_award_amt = re.search(
            r"(?:montant\s+(?:d['’]attribution|attribu[ée]|de\s+l['’]offre\s+retenue|du\s+march[ée]|retenu|ttc)(?:\s+(?:ttc|ht))?)\s*[:\-]?\s*([\d\s.,]+)\s*(?:dh|mad)?",
            full_text,
            re.IGNORECASE,
        )
        if m_award_amt:
            parsed_amt = _parse_mad_amount(m_award_amt.group(1))
            if parsed_amt and parsed_amt > 0:
                data["awarded_amount_mad"] = parsed_amt

        classification = classify_ao_contract(
            title=data.get("title") or "",
            procedure_raw=proc_span or data.get("procedure_label"),
            mode_passation_raw=mode_span or data.get("mode_passation_raw"),
            procedure_type_hint=data.get("procedure_type"),
            lots=data.get("lots") or [],
            html_text=full_text,
        )
        data.update(classification)

        return data

    def _extract_prado_form(self, html: str) -> Dict[str, str]:
        soup = BeautifulSoup(html, "html.parser")
        form = soup.find("form")
        if not form:
            return {}
        data: Dict[str, str] = {}
        for inp in form.select("input[name]"):
            if inp.get("type") in ("submit", "button", "image"):
                continue
            data[inp["name"]] = inp.get("value", "")
        for sel in form.select("select[name]"):
            opt = sel.select_one("option[selected]") or sel.select_one("option")
            data[sel["name"]] = opt.get("value", "") if opt else ""
        return data

    async def _fetch_prado_pages(
        self,
        search_url: str,
        max_pages: int = 5,
        page_size: int = 50,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        abort_check: Optional[Callable[[], bool]] = None,
        known_ids: Optional[set[int]] = None,
        early_stop_pages: int = 0,
        initial_post_fields: Optional[Dict[str, str]] = None,
    ) -> List[Dict[str, Any]]:
        all_cards: List[Dict[str, Any]] = []
        seen_ids = set()
        pages_fetched = 0
        page_size_active = 10
        consecutive_known_pages = 0
        portal_total = 0
        raw_page_logs: List[Dict[str, Any]] = []
        failed_pages: List[int] = []
        stop_reason = "completed"
        stop_detail = ""
        self.last_prado_stats = {
            "pages_requested": max_pages,
            "pages_fetched": 0,
            "cards_found": 0,
            "portal_total": 0,
            "page_size_active": page_size_active,
            "failed_pages": [],
            "raw_logs": [],
            "stop_reason": "in_progress",
            "detail": "",
        }
        try:
            html = await self.client.get(search_url)
        except Exception as e:
            logger.warning(f"AoIngestionSpider initial GET {search_url} failed: {e}")
            self.last_prado_stats.update({
                "stop_reason": "initial_get_failed",
                "detail": str(e)[:120],
            })
            return []

        hc = await self.client._get_client()
        full_url = f"{self.client.base_url}{search_url}"
        post_headers = {"Referer": full_url, "Origin": self.client.base_url}

        if initial_post_fields:
            form_init = self._extract_prado_form(html)
            if form_init:
                form_init.update(initial_post_fields)
                try:
                    resp = await hc.post(full_url, data=form_init, headers=post_headers, timeout=90.0)
                    if resp.status_code == 200 and (
                        len(resp.text) > 5000
                        or "table-results" in resp.text
                        or "nombreElement" in resp.text
                    ):
                        html = resp.text
                except Exception as e_init_post:
                    logger.warning(f"AoIngestionSpider initial POST search failed: {e_init_post}")
                    self.last_prado_stats.update({
                        "stop_reason": "initial_post_failed",
                        "detail": str(e_init_post)[:120],
                    })
                    return []

        # Switch PRADO pageSize to 50 on page 1 (1.2MB response needs extended read timeout)
        form_data = self._extract_prado_form(html)
        if form_data and "ctl0$CONTENU_PAGE$resultSearch$listePageSizeTop" in form_data:
            try:
                form_data["PRADO_POSTBACK_TARGET"] = "ctl0$CONTENU_PAGE$resultSearch$listePageSizeTop"
                form_data["PRADO_POSTBACK_PARAMETER"] = ""
                form_data["ctl0$CONTENU_PAGE$resultSearch$listePageSizeTop"] = str(page_size)
                resp = await hc.post(full_url, data=form_data, headers=post_headers, timeout=90.0)
                if resp.status_code == 200 and len(resp.text) > 10000:
                    html = resp.text
                    page_size_active = page_size
                else:
                    logger.warning(
                        f"AoIngestionSpider pageSize={page_size} switch ignored "
                        f"(HTTP {resp.status_code}, len={len(resp.text)})"
                    )
            except Exception as e:
                logger.warning(f"AoIngestionSpider pageSize={page_size} switch failed: {e}")

        # Parse portal reported total from #ctl0_CONTENU_PAGE_resultSearch_nombreElement
        try:
            cnt_el = BeautifulSoup(html, "html.parser").select_one("#ctl0_CONTENU_PAGE_resultSearch_nombreElement")
            if cnt_el and cnt_el.get_text(strip=True).isdigit():
                portal_total = int(cnt_el.get_text(strip=True))
        except Exception:
            pass

        if page_size_active < page_size and portal_total > page_size_active:
            # If PRADO ignored switching pageSize to 50 and stayed on 10/page, expand page budget cleanly
            effective_max_pages = max(max_pages, min(max_pages * (page_size // max(1, page_size_active)), 120))
        else:
            effective_max_pages = max_pages

        for page in range(1, effective_max_pages + 1):
            if abort_check and abort_check():
                stop_reason = "aborted"
                break
            if len(raw_page_logs) < 12:
                raw_page_logs.append({
                    "source_url": f"{search_url}&page={page}",
                    "page_type": "ao_listing",
                    "html_content": html,
                    "content_hash": hashlib.sha256(html.encode("utf-8", errors="ignore")).hexdigest(),
                })
            cards = self.parse_ao_listing(html)
            if not cards:
                stop_reason = "empty_page"
                break
            pages_fetched = page
            new_on_page = 0
            for c in cards:
                if c["ref_consultation"] not in seen_ids:
                    seen_ids.add(c["ref_consultation"])
                    all_cards.append(c)
                    new_on_page += 1
            if progress_cb:
                try:
                    last_c = cards[-1]
                    progress_cb({
                        "page": page,
                        "total_pages": effective_max_pages,
                        "cards_found": len(all_cards),
                        "current_item": f"{last_c.get('reference', '')} — {str(last_c.get('title', ''))[:70]}",
                    })
                except Exception:
                    pass
            if new_on_page == 0:
                stop_reason = "duplicate_page"
                stop_detail = f"0 nouveau dossier sur la page {page} (retour boucle PRADO)"
                logger.warning(f"AoIngestionSpider stopping at page {page}/{effective_max_pages}: duplicate page returned by PRADO")
                break
            if known_ids is not None:
                new_vs_db = sum(1 for c in cards if int(c.get("portal_id", 0)) not in known_ids)
                if new_vs_db == 0:
                    consecutive_known_pages += 1
                else:
                    consecutive_known_pages = 0
                if early_stop_pages > 0 and consecutive_known_pages >= early_stop_pages:
                    stop_reason = "caught_up"
                    stop_detail = f"{early_stop_pages} pages consécutives déjà en base (arrêt anticipé à p.{page})"
                    logger.info(f"AoIngestionSpider early-stop at page {page}/{effective_max_pages}: {stop_detail}")
                    break
            if page >= effective_max_pages:
                stop_reason = "reached_max_pages"
                break
            if portal_total > 0 and len(all_cards) >= portal_total:
                stop_reason = "completed"
                break

            # Advance to next page via PRADO postback (with 3-attempt backoff for 50-row pages)
            form_data = self._extract_prado_form(html)
            if not form_data:
                stop_reason = "missing_form"
                stop_detail = f"Formulaire PRADO absent à la page {page}"
                failed_pages.append(page + 1)
                break
            form_data["PRADO_POSTBACK_TARGET"] = "ctl0$CONTENU_PAGE$resultSearch$PagerTop$ctl2"
            form_data["PRADO_POSTBACK_PARAMETER"] = ""
            next_html = None
            last_err = ""
            for attempt in range(1, 4):
                try:
                    await asyncio.sleep(self.client.rate_limit_seconds * attempt)
                    resp = await hc.post(full_url, data=form_data, headers=post_headers, timeout=90.0)
                    if resp.status_code == 200 and len(resp.text) > 5000:
                        next_html = resp.text
                        break
                    last_err = f"HTTP {resp.status_code} ({len(resp.text)} octets)"
                    logger.warning(f"AoIngestionSpider PRADO page {page + 1} HTTP {resp.status_code} (attempt {attempt})")
                except Exception as e:
                    last_err = repr(e)
                    logger.warning(f"AoIngestionSpider PRADO page {page + 1} failed (attempt {attempt}): {e!r}")
            if not next_html:
                stop_reason = "postback_failed"
                stop_detail = last_err or f"Echec transition vers page {page + 1}"
                failed_pages.append(page + 1)
                break
            html = next_html

        import math
        expected_pages = (
            min(max_pages, math.ceil(portal_total / max(1, page_size_active)))
            if portal_total > 0
            else (pages_fetched if (stop_reason == "completed" and not failed_pages and pages_fetched > 0) else max_pages)
        )
        self.last_prado_stats = {
            "pages_requested": max(pages_fetched, expected_pages) if (stop_reason == "completed" and not failed_pages) else max_pages,
            "pages_fetched": pages_fetched,
            "cards_found": len(all_cards),
            "portal_total": portal_total,
            "page_size_active": page_size_active,
            "failed_pages": failed_pages,
            "raw_logs": raw_page_logs,
            "stop_reason": stop_reason,
            "detail": stop_detail,
        }
        return all_cards

    async def fetch_ao_card_detail(self, card: Dict[str, Any]) -> Dict[str, Any]:
        """Fetches and parses the detail page for a single discovered AO card."""
        try:
            detail_html = await self.client.get(card["portal_detail_url"])
            res = self.parse_ao_detail(
                detail_html,
                ref_consultation=card["ref_consultation"],
                org_acronyme=card.get("org_acronyme", ""),
                base_card=card,
            )
            res["_raw_html"] = detail_html
            res["_raw_url"] = card["portal_detail_url"]
            return res
        except Exception as e:
            logger.debug(f"AO detail fetch failed for #{card.get('ref_consultation')}: {e}")
            return card

    async def discover_active_ao_cards(
        self,
        max_pages: int = 5,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        known_ids: Optional[set[int]] = None,
        abort_check: Optional[Callable[[], bool]] = None,
        early_stop_pages: int = 0,
        pub_window_days: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Runs listing discovery only (either full PRADO AllCons or AdvancedSearch pub-window) without fetching detail pages."""
        if pub_window_days is not None:
            now_ma = datetime.now(ZoneInfo("Africa/Casablanca"))
            pub_start = (now_ma - timedelta(days=max(1, pub_window_days))).strftime("%d/%m/%Y")
            pub_end = now_ma.strftime("%d/%m/%Y")
            dl_start = now_ma.strftime("%d/%m/%Y")
            dl_end = (now_ma + timedelta(days=365)).strftime("%d/%m/%Y")
            target_url = "/index.php?page=entreprise.EntrepriseAdvancedSearch&searchAnnCons"
            post_fields: Optional[Dict[str, str]] = {
                "PRADO_POSTBACK_TARGET": "ctl0$CONTENU_PAGE$AdvancedSearch$lancerRecherche",
                "PRADO_POSTBACK_PARAMETER": "",
                "ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneStart": dl_start,
                "ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneEnd": dl_end,
                "ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneCalculeStart": pub_start,
                "ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneCalculeEnd": pub_end,
            }
            eff_early_stop = 0
        else:
            target_url = self.search_url
            post_fields = None
            eff_early_stop = early_stop_pages

        all_cards = await self._fetch_prado_pages(
            target_url,
            max_pages=max_pages,
            page_size=50,
            progress_cb=(
                (lambda info: progress_cb({"stage": "listing_ao", **info}))
                if progress_cb
                else None
            ),
            abort_check=abort_check,
            known_ids=known_ids,
            early_stop_pages=eff_early_stop,
            initial_post_fields=post_fields,
        )
        self.last_active_stats = dict(self.last_prado_stats)
        return all_cards

    @staticmethod
    def build_window_post_fields(
        start_date: date,
        end_date: date,
        mode: str = "deadline",
    ) -> Dict[str, str]:
        """
        Builds Atexo EntrepriseAdvancedSearch PRADO POST parameters for either
        deadline bounds (`mode='deadline'`) or publication bounds (`mode='pub'`).
        """
        fields: Dict[str, str] = {
            "PRADO_POSTBACK_TARGET": "ctl0$CONTENU_PAGE$AdvancedSearch$lancerRecherche",
            "PRADO_POSTBACK_PARAMETER": "",
        }
        s_str = start_date.strftime("%d/%m/%Y")
        e_str = end_date.strftime("%d/%m/%Y")
        if mode == "pub":
            now_ma = datetime.now(ZoneInfo("Africa/Casablanca")).date()
            fields["ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneStart"] = now_ma.strftime("%d/%m/%Y")
            fields["ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneEnd"] = (now_ma + timedelta(days=365)).strftime("%d/%m/%Y")
            fields["ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneCalculeStart"] = s_str
            fields["ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneCalculeEnd"] = e_str
        else:
            fields["ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneStart"] = s_str
            fields["ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneEnd"] = e_str
        return fields

    async def probe_portal_total_active(self) -> Optional[int]:
        """Fetches the live count of open consultations from Atexo AllCons&EnCours."""
        try:
            html = await self.client.get(self.search_url)
            el = BeautifulSoup(html or "", "html.parser").select_one("#ctl0_CONTENU_PAGE_resultSearch_nombreElement")
            if el and el.get_text(strip=True).isdigit():
                return int(el.get_text(strip=True))
        except Exception as e:
            logger.debug(f"AoIngestionSpider probe_portal_total_active failed: {e}")
        return None

    async def probe_ao_window_with_ids(
        self,
        start_date: date,
        end_date: date,
        mode: str = "deadline",
    ) -> tuple[int, List[int]]:
        """
        Single-request Atexo probe returning `(portal_total_count, page1_portal_ids)`.
        Allows binary interval search to verify both count AND ID membership with zero extra calls.
        """
        search_path = "/index.php?page=entreprise.EntrepriseAdvancedSearch&searchAnnCons"
        html = await self.client.get(search_path)
        hc = await self.client._get_client()
        full_url = f"{self.client.base_url}{search_path}"
        post_headers = {"Referer": full_url, "Origin": self.client.base_url}
        form_init = self._extract_prado_form(html)
        if not form_init:
            return 0, []
        form_init.update(self.build_window_post_fields(start_date, end_date, mode=mode))
        await asyncio.sleep(min(0.4, float(getattr(self.client, "rate_limit_seconds", 0.5) or 0.3)))
        resp = await hc.post(full_url, data=form_init, headers=post_headers, timeout=45.0)
        if resp.status_code != 200:
            raise RuntimeError(f"Atexo probe HTTP {resp.status_code} for {start_date}..{end_date}")
        cards = self.parse_ao_listing(resp.text)
        p1_ids = [int(c["portal_id"]) for c in cards if c.get("portal_id")]
        cnt_el = BeautifulSoup(resp.text, "html.parser").select_one("#ctl0_CONTENU_PAGE_resultSearch_nombreElement")
        if cnt_el and cnt_el.get_text(strip=True).isdigit():
            return int(cnt_el.get_text(strip=True)), p1_ids
        return len(cards), p1_ids

    async def probe_ao_window_count(
        self,
        start_date: date,
        end_date: date,
        mode: str = "deadline",
    ) -> int:
        """
        Lightweight 1-probe count of active AOs on Atexo within `[start_date, end_date]`
        without switching pageSize or paginating.
        """
        cnt, _ = await self.probe_ao_window_with_ids(start_date, end_date, mode=mode)
        return cnt

    async def fetch_ao_window_cards(
        self,
        start_date: date,
        end_date: date,
        *,
        mode: str = "deadline",
        max_pages: int = 10,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        known_ids: Optional[set[int]] = None,
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> List[Dict[str, Any]]:
        """Discovers active AO cards strictly within a bounded `[start_date, end_date]` window."""
        search_path = "/index.php?page=entreprise.EntrepriseAdvancedSearch&searchAnnCons"
        post_fields = self.build_window_post_fields(start_date, end_date, mode=mode)
        cards = await self._fetch_prado_pages(
            search_path,
            max_pages=max_pages,
            page_size=50,
            progress_cb=(
                (lambda info: progress_cb({"stage": "listing_ao", **info}))
                if progress_cb
                else None
            ),
            abort_check=abort_check,
            known_ids=known_ids,
            early_stop_pages=0,
            initial_post_fields=post_fields,
        )
        return cards

    async def _enrich_cards_concurrently(
        self,
        all_cards: List[Dict[str, Any]],
        *,
        skip_detail_ids: Optional[set[int]] = None,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> List[Dict[str, Any]]:
        if not all_cards:
            return []
        skip_set = skip_detail_ids or set()
        cards_to_enrich = [c for c in all_cards if int(c.get("portal_id", 0)) not in skip_set]
        if not cards_to_enrich:
            return all_cards

        sem = asyncio.Semaphore(2)
        enriched_count = 0
        total_cards = len(cards_to_enrich)

        async def _enrich(card: Dict[str, Any]) -> Dict[str, Any]:
            nonlocal enriched_count
            if abort_check and abort_check():
                return card
            async with sem:
                if abort_check and abort_check():
                    return card
                res = await self.fetch_ao_card_detail(card)
                enriched_count += 1
                if progress_cb:
                    try:
                        progress_cb({
                            "stage": "enrich_details",
                            "processed": enriched_count,
                            "total": total_cards,
                            "current_item": f"{res.get('reference', '')} — {str(res.get('title', ''))[:70]}",
                        })
                    except Exception:
                        pass
                return res

        enriched_list = list(await asyncio.gather(*[_enrich(c) for c in cards_to_enrich]))
        enriched_by_id = {int(c["portal_id"]): c for c in enriched_list}
        return [enriched_by_id.get(int(c["portal_id"]), c) for c in all_cards]

    async def fetch_ao_by_pub_window(
        self,
        days_back: int = 2,
        max_pages: int = 10,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        skip_detail_ids: Optional[set[int]] = None,
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Fast drift-resistant AO delta query filtered by Atexo publication date window
        (`dateMiseEnLigneCalculeStart..End`) so newly published urgent AOs are never buried
        on page 50+ behind distant deadlines.
        """
        all_cards = await self.discover_active_ao_cards(
            max_pages=max_pages,
            progress_cb=progress_cb,
            known_ids=None,
            abort_check=abort_check,
            early_stop_pages=0,
            pub_window_days=days_back,
        )
        return await self._enrich_cards_concurrently(
            all_cards,
            skip_detail_ids=skip_detail_ids,
            progress_cb=progress_cb,
            abort_check=abort_check,
        )

    async def fetch_active_ao(
        self,
        max_pages: int = 5,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        skip_detail_ids: Optional[set[int]] = None,
        abort_check: Optional[Callable[[], bool]] = None,
        early_stop_pages: int = 0,
    ) -> List[Dict[str, Any]]:
        """Fetches active AO cards (50/page via PRADO) and enriches new/missing cards with detail page metadata."""
        all_cards = await self.discover_active_ao_cards(
            max_pages=max_pages,
            progress_cb=progress_cb,
            known_ids=skip_detail_ids,
            abort_check=abort_check,
            early_stop_pages=early_stop_pages,
            pub_window_days=None,
        )
        return await self._enrich_cards_concurrently(
            all_cards,
            skip_detail_ids=skip_detail_ids,
            progress_cb=progress_cb,
            abort_check=abort_check,
        )

    async def fetch_ao_awards(
        self,
        max_pages: int = 5,
        year: int = 2026,
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        skip_award_ids: Optional[set[int]] = None,
        abort_check: Optional[Callable[[], bool]] = None,
        enrich_details: bool = True,
        early_stop_pages: int = 0,
    ) -> List[Dict[str, Any]]:
        """Fetches AO definitive awards (AvisAttribution, 50/page via PRADO) filtered to `year`."""
        awards_url = "/index.php?page=entreprise.EntrepriseAdvancedSearch&AvisAttribution"
        cards = await self._fetch_prado_pages(
            awards_url,
            max_pages=max_pages,
            page_size=50,
            progress_cb=(
                (lambda info: progress_cb({"stage": "listing_awards", **info}))
                if progress_cb
                else None
            ),
            abort_check=abort_check,
            known_ids=skip_award_ids,
            early_stop_pages=early_stop_pages,
        )
        self.last_awards_stats = dict(self.last_prado_stats)
        year_str = str(year)
        filtered = []
        skip_set = skip_award_ids or set()
        for c in cards:
            ref = c.get("reference") or ""
            dl = c.get("deadline_at")
            if year_str in ref or (dl and dl.year >= year):
                c["status"] = "awarded"
                if int(c.get("portal_id", 0)) not in skip_set:
                    filtered.append(c)

        if not filtered or not enrich_details:
            return filtered

        sem = asyncio.Semaphore(2)
        enriched_count = 0
        total_cards = len(filtered)

        async def _enrich_award(card: Dict[str, Any]) -> Dict[str, Any]:
            nonlocal enriched_count
            if (abort_check and abort_check()) or (card.get("winner_name") and card.get("awarded_amount_mad")):
                return card
            async with sem:
                if abort_check and abort_check():
                    return card
                res = await self.enrich_award_from_url(
                    portal_detail_url=card["portal_detail_url"],
                    ref_consultation=card["ref_consultation"],
                    org_acronyme=card.get("org_acronyme", ""),
                    base_card=card,
                )
                enriched_count += 1
                if progress_cb:
                    try:
                        progress_cb({
                            "stage": "enrich_ao_awards",
                            "processed": enriched_count,
                            "total": total_cards,
                            "current_item": f"{res.get('reference', '')} — {str(res.get('title', ''))[:70]}",
                        })
                    except Exception:
                        pass
                return res

        enriched = list(await asyncio.gather(*[_enrich_award(c) for c in filtered]))
        return enriched

    async def enrich_award_from_url(
        self,
        portal_detail_url: str,
        ref_consultation: int,
        org_acronyme: str = "",
        base_card: Optional[Dict[str, Any]] = None,
        *,
        return_raw_ocr: bool = False,
    ) -> Dict[str, Any]:
        """Fetches AO detail HTML and, if winner/amount are in JAL PDFs, downloads and OCR-parses them."""
        res = dict(base_card or {})
        detail_html = ""
        try:
            detail_html = await self.client.get(portal_detail_url)
            res = self.parse_ao_detail(
                detail_html,
                ref_consultation=ref_consultation,
                org_acronyme=org_acronyme,
                base_card=res,
            )
        except Exception as e:
            logger.debug(f"AO award detail fetch failed for #{ref_consultation}: {e}")
            res["jal_status"] = "fetch_error"
            return res

        if res.get("winner_name") and res.get("awarded_amount_mad"):
            res["jal_status"] = "extracted"
            return res

        jal_links = extract_jal_pdf_links(detail_html, base_url=self.client.base_url)
        if not jal_links:
            res["jal_status"] = "no_jal_link"
            res["jal_urls_checked"] = 0
            res["jal_pdf_count"] = 0
            res["parser_version"] = JAL_PARSER_VERSION
            return res

        import hashlib

        had_pdf = False
        jal_urls_checked = 0
        jal_pdf_count = 0
        jal_ocr_applied = False
        jal_text_chars = 0
        jal_text_hashes: List[str] = []
        collected_lots: List[Dict[str, Any]] = []
        collected_winners: List[str] = []
        raw_ocr_chunks: List[str] = []
        first_pdf_bytes: Optional[bytes] = None
        try:
            from src.scraper.attachment_worker import AttachmentWorker

            hc = await self.client._get_client()
            worker = AttachmentWorker()
            for jal_url in jal_links[:6]:
                jal_urls_checked += 1
                try:
                    rj = await hc.get(jal_url, timeout=30.0)
                    if rj.status_code == 200 and rj.content[:4] == b"%PDF":
                        had_pdf = True
                        jal_pdf_count += 1
                        if return_raw_ocr and first_pdf_bytes is None:
                            first_pdf_bytes = rj.content
                        ef = await asyncio.to_thread(worker._extract_pdf, rj.content, f"ao_rd_{ref_consultation}_{jal_pdf_count}.pdf")
                        pdf_text = ef.text or ""
                        if return_raw_ocr and pdf_text:
                            raw_ocr_chunks.append(pdf_text)
                        jal_ocr_applied = jal_ocr_applied or bool(getattr(ef, "ocr_applied", False))
                        jal_text_chars += len(pdf_text)
                        if rj.content:
                            jal_text_hashes.append(hashlib.sha256(rj.content).hexdigest()[:16])
                        parsed_pdf = extract_ao_award_result_from_text(pdf_text)
                        if parsed_pdf.get("winner_source") and not res.get("winner_source"):
                            res["winner_source"] = parsed_pdf["winner_source"]
                        if parsed_pdf.get("doc_type") and not res.get("doc_type"):
                            res["doc_type"] = parsed_pdf["doc_type"]
                        if parsed_pdf.get("lots"):
                            collected_lots.extend(parsed_pdf["lots"])
                        for w_item in (parsed_pdf.get("winner_names") or []):
                            if w_item and w_item.lower() not in {x.lower() for x in collected_winners}:
                                collected_winners.append(w_item)
                        if parsed_pdf.get("winner_name") and not res.get("winner_name"):
                            res["winner_name"] = parsed_pdf["winner_name"]
                        if parsed_pdf.get("awarded_amount_mad") and not res.get("awarded_amount_mad"):
                            res["awarded_amount_mad"] = parsed_pdf["awarded_amount_mad"]
                            res["tax_basis"] = parsed_pdf.get("tax_basis") or "unknown"
                        elif parsed_pdf.get("awarded_amount_ht_mad") and not res.get("awarded_amount_mad") and not res.get("awarded_amount_ht_mad"):
                            res["awarded_amount_ht_mad"] = parsed_pdf["awarded_amount_ht_mad"]
                            res["tax_basis"] = "ht"
                        if parsed_pdf.get("infructueux_detected"):
                            res["infructueux_detected"] = True
                        if res.get("winner_name") and res.get("awarded_amount_mad") and (res.get("tax_basis") == "ttc"):
                            break
                except Exception as pdf_err:
                    logger.debug(f"AO JAL PDF extraction failed for #{ref_consultation}: {pdf_err}")
        except Exception as e_outer:
            logger.debug(f"AO JAL pipeline skipped for #{ref_consultation}: {e_outer}")

        res["jal_urls_checked"] = jal_urls_checked
        res["jal_pdf_count"] = jal_pdf_count
        res["jal_ocr_applied"] = jal_ocr_applied
        res["jal_text_chars"] = jal_text_chars
        res["jal_pdf_hashes"] = jal_text_hashes
        res["parser_version"] = JAL_PARSER_VERSION
        if collected_lots:
            res["lots"] = collected_lots
        if collected_winners:
            res["winner_names"] = collected_winners
            res["is_multi_winner"] = len(collected_winners) > 1
            if not res.get("winner_name"):
                res["winner_name"] = " / ".join(collected_winners)[:255]

        if res.get("winner_name") or res.get("awarded_amount_mad") or res.get("awarded_amount_ht_mad"):
            res["jal_status"] = "extracted"
        elif res.get("infructueux_detected"):
            res["jal_status"] = "infructueux"
        elif had_pdf:
            res["jal_status"] = "pdf_unparsed"
        else:
            res["jal_status"] = "no_jal_link"

        if return_raw_ocr:
            res["_raw_ocr_text"] = "\n\n".join(raw_ocr_chunks)
            res["_raw_pdf_bytes"] = first_pdf_bytes

        return res
