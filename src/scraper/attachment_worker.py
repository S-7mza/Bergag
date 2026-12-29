import hashlib
import io
import json
import os
import re
import shutil
import zipfile
import logging
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
import pypdf
from src.scraper.client import PortalHttpClient

logger = logging.getLogger(__name__)
PDF_TEXT_CACHE_DIR = Path("data/attachments/text_cache")

# In-process single-flight locks keyed by PDF SHA-256 prefix so concurrent callers never double-OCR.
_DIGEST_LOCKS_GUARD = threading.Lock()
_DIGEST_LOCKS: Dict[str, threading.Lock] = {}


def _get_digest_lock(digest: str) -> threading.Lock:
    with _DIGEST_LOCKS_GUARD:
        lock = _DIGEST_LOCKS.get(digest)
        if lock is None:
            lock = threading.Lock()
            _DIGEST_LOCKS[digest] = lock
        return lock

# Check if external binaries are available in system environment
HAS_TESSERACT = shutil.which("tesseract") is not None
HAS_ANTIWORD = shutil.which("antiword") is not None
HAS_PDFTOPPM = shutil.which("pdftoppm") is not None

HAS_PIL = False
Image = None
ImageOps = None
if HAS_TESSERACT:
    try:
        import pytesseract
        from PIL import Image, ImageOps
        HAS_PIL = True
    except ImportError:
        HAS_TESSERACT = False
        HAS_PIL = False

try:
    from docx import Document
    HAS_PYTHON_DOCX = True
except ImportError:
    HAS_PYTHON_DOCX = False

try:
    import fitz  # PyMuPDF
    HAS_FITZ = True
except ImportError:
    HAS_FITZ = False

try:
    import pdfplumber
    HAS_PDFPLUMBER = True
except ImportError:
    HAS_PDFPLUMBER = False

_CID_GARBAGE_RE = re.compile(r"\(cid:\d+\)")
_VALID_WORD_RE = re.compile(r"[A-Za-zÀ-ÿ0-9\u0600-\u06FF]{2,}")
_VALID_CHAR_RE = re.compile(r"[A-Za-zÀ-ÿ0-9\u0600-\u06FF]")
_OCR_NOISE_CHAR_RE = re.compile(r"[;*_=\[\]^\\<>~`|{}»«£§°¦¤¨¶†‡•„]")


def _is_usable_native_text(text: str) -> bool:
    """Validates that extracted PDF native text is real French/Arabic content rather than broken font/OCR encoding."""
    cleaned = (text or "").strip()
    if len(cleaned) < 25:
        return False

    # Reject heavy CID or Unicode replacement-character corruption
    cid_matches = len(_CID_GARBAGE_RE.findall(cleaned))
    if cid_matches >= 3:
        return False

    non_ws = [c for c in cleaned if not c.isspace()]
    if not non_ws:
        return False

    replacement_ratio = cleaned.count("\ufffd") / len(non_ws)
    if replacement_ratio > 0.03:
        return False

    valid_chars = len(_VALID_CHAR_RE.findall(cleaned))
    valid_ratio = valid_chars / len(non_ws)
    if valid_ratio < 0.35:
        return False

    # Reject broken embedded scanner OCR layers (lots of symbol noise / mojibake)
    noise_chars = len(_OCR_NOISE_CHAR_RE.findall(cleaned))
    noise_ratio = noise_chars / len(non_ws)
    if len(cleaned) >= 100 and (noise_ratio > 0.04 or (valid_ratio < 0.65 and noise_ratio > 0.02)):
        return False

    # Reject heavily space-padded garbage OCR layers (e.g. legacy Acrobat scans)
    if len(text or "") >= 500 and (len(non_ws) / len(text)) < 0.25 and noise_ratio > 0.015:
        return False

    words = _VALID_WORD_RE.findall(cleaned)
    if len(cleaned) < 50:
        return len(words) >= 3 and "\ufffd" not in cleaned

    return len(words) >= 5


def _rotate_clockwise_pil(pil_img: "Image.Image", clockwise_deg: int) -> "Image.Image":
    """Rotates a PIL image clockwise by 90, 180, or 270 degrees."""
    deg = clockwise_deg % 360
    if deg == 90:
        return pil_img.transpose(Image.Transpose.ROTATE_270)
    if deg == 180:
        return pil_img.transpose(Image.Transpose.ROTATE_180)
    if deg == 270:
        return pil_img.transpose(Image.Transpose.ROTATE_90)
    return pil_img


def _score_ocr_readability(pil_img: "Image.Image") -> Tuple[float, str]:
    """Runs fast OCR and returns (readability_score, text) to disambiguate upside-down/rotated pages."""
    data = pytesseract.image_to_data(
        pil_img, lang="fra+ara", config="--psm 3", output_type=pytesseract.Output.DICT
    )
    confs = [float(c) for c in data.get("conf", []) if str(c).lstrip("-").isdigit() and float(c) >= 0]
    words = [str(w).strip() for w in data.get("text", []) if str(w).strip()]
    valid_words = [w for w in words if _VALID_WORD_RE.search(w)]
    mean_conf = (sum(confs) / len(confs)) if confs else 0.0
    score = mean_conf + min(40.0, len(valid_words) * 1.5)
    return score, " ".join(words)


def _correct_orientation_and_ocr(pil_img: "Image.Image") -> Tuple[str, int]:
    """Detects page orientation via Tesseract OSD (with 0/180 fallback) and runs OCR upright."""
    img = ImageOps.exif_transpose(pil_img)
    gray = ImageOps.autocontrast(ImageOps.grayscale(img), cutoff=1)

    applied_rotation = 0
    osd_conf = 0.0
    try:
        osd = pytesseract.image_to_osd(gray, output_type=pytesseract.Output.DICT)
        applied_rotation = int(osd.get("rotate", 0) or 0)
        osd_conf = float(osd.get("orientation_conf", 0.0) or 0.0)
    except Exception:
        applied_rotation = 0
        osd_conf = 0.0

    if applied_rotation in (90, 180, 270) and osd_conf >= 1.5:
        upright = _rotate_clockwise_pil(gray, applied_rotation)
        text = pytesseract.image_to_string(upright, lang="fra+ara", config="--psm 3").strip()
        return text, applied_rotation

    # Fallback when OSD is unavailable or low-confidence (e.g. short upside-down Avis).
    # Reuse extracted text directly (avoid redundant final image_to_string pass) and
    # short-circuit 180° when 0° is already clearly readable (CamScanner/normal scans).
    best_deg = 0
    best_score = -1.0
    best_text = ""
    for deg in (0, 180):
        candidate = _rotate_clockwise_pil(gray, deg)
        try:
            score, cand_text = _score_ocr_readability(candidate)
        except Exception:
            score, cand_text = -1.0, ""
        if score > best_score:
            best_score = score
            best_deg = deg
            best_text = cand_text
        if deg == 0 and best_score >= 65.0 and len(best_text.strip()) >= 40:
            return best_text.strip(), 0

    # If both 0 and 180 produced weak readability, also check 90 and 270
    if best_score < 35.0:
        for deg in (90, 270):
            candidate = _rotate_clockwise_pil(gray, deg)
            try:
                score, cand_text = _score_ocr_readability(candidate)
            except Exception:
                score, cand_text = -1.0, ""
            if score > best_score:
                best_score = score
                best_deg = deg
                best_text = cand_text

    if best_text.strip():
        return best_text.strip(), best_deg
    upright = _rotate_clockwise_pil(gray, best_deg)
    text = pytesseract.image_to_string(upright, lang="fra+ara", config="--psm 3").strip()
    return text, best_deg

@dataclass
class ExtractedFile:
    filename: str
    extension: str
    text: str
    tables: List[List[List[str]]] = field(default_factory=list) # List of tables, each table is rows of cells
    is_scanned: bool = False
    ocr_applied: bool = False
    pages_total: int = 0
    pages_read: int = 0
    parse_status: str = "PARSED"  # PARSED | PARTIALLY_PARSED | OCR_REQUIRED | UNSUPPORTED | PARSE_FAILED | CORRUPT | ENCRYPTED
    warnings: List[str] = field(default_factory=list)
    sheet_names: List[str] = field(default_factory=list)
    doc_type: Optional[str] = None
    reader: Optional[str] = None  # native | tesseract | gemini_pdf | gemini_pdf+tesseract_fallback

@dataclass
class ArchiveExtractionResult:
    archive_name: str
    file_count: int
    files: List[ExtractedFile]
    combined_text: str
    combined_tables: List[List[List[str]]]
    manifest: List[Dict[str, Any]] = field(default_factory=list)

_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp")
_ARCHIVE_EXTS = (".zip", ".rar")
_TEXT_EXTS = (".txt", ".csv", ".json")
_DEFAULT_MAX_OCR_PAGES = int(os.getenv("MAX_OCR_PAGES", "35"))
_MAX_ARCHIVE_DEPTH = 2
_MAX_ARCHIVE_FILES = 80
_MAX_ARCHIVE_BYTES = 120_000_000


def wrap_as_tender_zip(raw_bytes: bytes, fallback_stem: str = "document") -> Optional[bytes]:
    """Normalizes any downloaded TGR attachment (ZIP, RAR, PDF, DOC, DOCX, image) into a valid ZIP.

    Returns None when bytes are empty or look like an HTML error/WAF shell instead of a document.
    """
    if not raw_bytes:
        return None
    if zipfile.is_zipfile(io.BytesIO(raw_bytes)):
        return raw_bytes
    try:
        from src.ingestion.ao.jal_media import extract_rar_all_files, sniff_jal_attachment

        info = sniff_jal_attachment(raw_bytes)
        kind = info.get("kind")
        if kind == "html":
            return None
        if kind == "rar":
            members = extract_rar_all_files(raw_bytes)
            if not members:
                return None
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for m_bytes, m_name in members:
                    zf.writestr(m_name, m_bytes)
            return buf.getvalue()
        if kind in ("pdf", "doc", "docx", "image"):
            ext = info.get("ext") or (".pdf" if kind == "pdf" else f".{kind}")
            fname = info.get("filename") or f"{fallback_stem}{ext}"
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(fname, raw_bytes)
            return buf.getvalue()
    except Exception as exc:
        logger.warning(f"wrap_as_tender_zip failed for '{fallback_stem}': {exc}")
    return None


class AttachmentWorker:
    """
    Downloads tender archives (.zip/.rar) or direct documents (.pdf/.docx/.doc/images)
    from /download/{portal_id}/{file_id} and recursively extracts text and tabular
    specifications with dual-pass PDF reading and multilingual Arabic/French OCR fallback.
    """
    def __init__(self, client: Optional[PortalHttpClient] = None):
        self.client = client

    def extract_single_bytes(self, raw_bytes: bytes, filename: str, *, allow_ocr: bool = True) -> Optional[ExtractedFile]:
        """Extracts text/tables from a single file payload (PDF, Word, image, text, nested ZIP/RAR)."""
        lower_name = (filename or "").lower()
        if lower_name.endswith(".pdf"):
            return self._extract_pdf(raw_bytes, filename, allow_ocr=allow_ocr)
        if lower_name.endswith(".xlsx"):
            return self._extract_xlsx(raw_bytes, filename)
        if lower_name.endswith(".xls"):
            return self._extract_xls(raw_bytes, filename)
        if lower_name.endswith(".docx"):
            return self._extract_docx(raw_bytes, filename)
        if lower_name.endswith(".doc"):
            return self._extract_doc(raw_bytes, filename)
        if lower_name.endswith(_IMAGE_EXTS):
            return self._extract_image(raw_bytes, filename, allow_ocr=allow_ocr)
        if lower_name.endswith(_TEXT_EXTS):
            ext = lower_name.rsplit(".", 1)[-1]
            return ExtractedFile(
                filename=filename,
                extension=ext,
                text=raw_bytes.decode("utf-8", errors="ignore").strip(),
            )
        if lower_name.endswith(_ARCHIVE_EXTS):
            nested = (
                self.extract_from_zip_bytes(raw_bytes, archive_name=filename, allow_ocr=allow_ocr)
                if lower_name.endswith(".zip")
                else self.extract_from_rar_bytes(raw_bytes, archive_name=filename, allow_ocr=allow_ocr)
            )
            return ExtractedFile(
                filename=filename,
                extension=lower_name.rsplit(".", 1)[-1],
                text=nested.combined_text,
                tables=nested.combined_tables,
                is_scanned=any(f.is_scanned for f in nested.files),
                ocr_applied=any(f.ocr_applied for f in nested.files),
                pages_total=sum(f.pages_total for f in nested.files),
                pages_read=sum(f.pages_read for f in nested.files),
            )
        return None

    def _extract_image(self, image_bytes: bytes, filename: str, *, allow_ocr: bool = True) -> ExtractedFile:
        """Runs orientation-corrected Arabic/French OCR on standalone or zipped image documents."""
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "img"
        if not (allow_ocr and HAS_TESSERACT and HAS_PIL):
            return ExtractedFile(filename=filename, extension=ext, text="", is_scanned=True, ocr_applied=False, pages_total=1, pages_read=0)
        try:
            pil_img = Image.open(io.BytesIO(image_bytes))
            ocr_text, rot_deg = _correct_orientation_and_ocr(pil_img)
            if rot_deg:
                logger.info(f"Applied {rot_deg}° orientation correction on image '{filename}'")
            return ExtractedFile(
                filename=filename,
                extension=ext,
                text=(ocr_text or "").strip(),
                is_scanned=True,
                ocr_applied=bool((ocr_text or "").strip()),
                pages_total=1,
                pages_read=1,
            )
        except Exception as exc:
            logger.warning(f"Image OCR failed on '{filename}': {exc}")
            return ExtractedFile(filename=filename, extension=ext, text="", is_scanned=True, ocr_applied=False, pages_total=1, pages_read=0)

    def extract_from_rar_bytes(
        self,
        rar_bytes: bytes,
        archive_name: str = "dossier.rar",
        *,
        allow_ocr: bool = True,
        _depth: int = 0,
        _budget: Optional[Dict[str, int]] = None,
    ) -> ArchiveExtractionResult:
        """Extracts and parses all supported documents inside a RAR archive recursively."""
        budget = _budget if _budget is not None else {"files": 0, "bytes": 0}
        extracted_files: List[ExtractedFile] = []
        all_text_chunks: List[str] = []
        all_tables: List[List[List[str]]] = []
        if _depth > _MAX_ARCHIVE_DEPTH:
            return ArchiveExtractionResult(archive_name=archive_name, file_count=0, files=[], combined_text="", combined_tables=[])
        from src.ingestion.ao.jal_media import extract_rar_all_files

        for data, member_name in extract_rar_all_files(rar_bytes, max_files=_MAX_ARCHIVE_FILES, max_total_bytes=_MAX_ARCHIVE_BYTES):
            self._process_member(
                data=data,
                member_name=member_name,
                archive_prefix=archive_name,
                allow_ocr=allow_ocr,
                depth=_depth,
                budget=budget,
                extracted_files=extracted_files,
                all_text_chunks=all_text_chunks,
                all_tables=all_tables,
            )
        manifest = [
            {
                "filename": f.filename,
                "extension": f.extension,
                "parse_status": f.parse_status,
                "pages_total": f.pages_total,
                "pages_read": f.pages_read,
                "sheet_names": f.sheet_names,
                "chars": len(f.text or ""),
                "table_count": len(f.tables or []),
                "is_scanned": f.is_scanned,
                "ocr_applied": f.ocr_applied,
                "warnings": f.warnings,
            }
            for f in extracted_files
        ]
        return ArchiveExtractionResult(
            archive_name=archive_name,
            file_count=len(extracted_files),
            files=extracted_files,
            combined_text="\n\n".join(all_text_chunks),
            combined_tables=all_tables,
            manifest=manifest,
        )

    def _process_member(
        self,
        *,
        data: bytes,
        member_name: str,
        archive_prefix: str,
        allow_ocr: bool,
        depth: int,
        budget: Dict[str, int],
        extracted_files: List[ExtractedFile],
        all_text_chunks: List[str],
        all_tables: List[List[List[str]]],
    ) -> None:
        if member_name.startswith("__MACOSX") or member_name.endswith(".DS_Store") or member_name.endswith("/"):
            return
        if budget["files"] >= _MAX_ARCHIVE_FILES or budget["bytes"] + len(data) > _MAX_ARCHIVE_BYTES:
            return
        lower_name = member_name.lower()
        if lower_name.endswith(_ARCHIVE_EXTS) and depth >= _MAX_ARCHIVE_DEPTH:
            logger.debug(f"Skipping nested archive beyond max depth {_MAX_ARCHIVE_DEPTH}: {member_name}")
            return
        if lower_name.endswith(".zip") and depth < _MAX_ARCHIVE_DEPTH:
            nested = self.extract_from_zip_bytes(
                data,
                archive_name=f"{archive_prefix}::{member_name}",
                allow_ocr=allow_ocr,
                _depth=depth + 1,
                _budget=budget,
            )
            for ef in nested.files:
                extracted_files.append(ef)
                if ef.text:
                    all_text_chunks.append(f"--- File: {ef.filename} ---\n{ef.text}")
                if ef.tables:
                    all_tables.extend(ef.tables)
            return
        if lower_name.endswith(".rar") and depth < _MAX_ARCHIVE_DEPTH:
            nested = self.extract_from_rar_bytes(
                data,
                archive_name=f"{archive_prefix}::{member_name}",
                allow_ocr=allow_ocr,
                _depth=depth + 1,
                _budget=budget,
            )
            for ef in nested.files:
                extracted_files.append(ef)
                if ef.text:
                    all_text_chunks.append(f"--- File: {ef.filename} ---\n{ef.text}")
                if ef.tables:
                    all_tables.extend(ef.tables)
            return

        display_name = member_name if depth == 0 else f"{archive_prefix}::{member_name}"
        ef = self.extract_single_bytes(data, display_name, allow_ocr=allow_ocr)
        if ef is None:
            ext = member_name.rsplit(".", 1)[-1].lower() if "." in member_name else "unknown"
            logger.warning(f"Unsupported file extension retained in manifest: {member_name}")
            ef = ExtractedFile(
                filename=display_name,
                extension=ext,
                text="",
                parse_status="UNSUPPORTED",
                warnings=[f"Extension non prise en charge : .{ext}"],
            )
            extracted_files.append(ef)
            return
        budget["files"] += 1
        budget["bytes"] += len(data)
        extracted_files.append(ef)
        if ef.text:
            all_text_chunks.append(f"--- File: {ef.filename} ---\n{ef.text}")
        if ef.tables:
            all_tables.extend(ef.tables)

    def extract_from_zip_bytes(
        self,
        zip_bytes: bytes,
        archive_name: str = "dossier.zip",
        *,
        allow_ocr: bool = True,
        _depth: int = 0,
        _budget: Optional[Dict[str, int]] = None,
    ) -> ArchiveExtractionResult:
        """Extracts and parses all supported documents inside a ZIP archive (including nested ZIP/RAR/DOC/images)."""
        budget = _budget if _budget is not None else {"files": 0, "bytes": 0}
        extracted_files: List[ExtractedFile] = []
        all_text_chunks: List[str] = []
        all_tables: List[List[List[str]]] = []

        if _depth > _MAX_ARCHIVE_DEPTH:
            return ArchiveExtractionResult(archive_name=archive_name, file_count=0, files=[], combined_text="", combined_tables=[])

        try:
            with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                for member_name in zf.namelist():
                    if member_name.startswith("__MACOSX") or member_name.endswith(".DS_Store") or member_name.endswith("/"):
                        continue
                    data = zf.read(member_name)
                    self._process_member(
                        data=data,
                        member_name=member_name,
                        archive_prefix=archive_name,
                        allow_ocr=allow_ocr,
                        depth=_depth,
                        budget=budget,
                        extracted_files=extracted_files,
                        all_text_chunks=all_text_chunks,
                        all_tables=all_tables,
                    )
        except zipfile.BadZipFile as e:
            logger.error(f"Corrupt or invalid ZIP archive '{archive_name}': {e}")

        manifest = [
            {
                "filename": f.filename,
                "extension": f.extension,
                "parse_status": f.parse_status,
                "pages_total": f.pages_total,
                "pages_read": f.pages_read,
                "sheet_names": f.sheet_names,
                "chars": len(f.text or ""),
                "table_count": len(f.tables or []),
                "is_scanned": f.is_scanned,
                "ocr_applied": f.ocr_applied,
                "warnings": f.warnings,
            }
            for f in extracted_files
        ]
        return ArchiveExtractionResult(
            archive_name=archive_name,
            file_count=len(extracted_files),
            files=extracted_files,
            combined_text="\n\n".join(all_text_chunks),
            combined_tables=all_tables,
            manifest=manifest,
        )

    def _render_pdf_page_image(
        self,
        pdf_bytes: bytes,
        page_idx: int,
        fitz_doc: Optional[Any],
        pypdf_reader: Optional[Any],
        ppm_dir: Optional[Path],
    ) -> List["Image.Image"]:
        """Renders a single PDF page to PIL image(s) for OCR (PyMuPDF -> pdftoppm -> pypdf images)."""
        if fitz_doc is not None and page_idx < len(fitz_doc):
            try:
                pix = fitz_doc[page_idx].get_pixmap(dpi=250)
                return [Image.open(io.BytesIO(pix.tobytes("png")))]
            except Exception as err:
                logger.warning(f"PyMuPDF rasterization failed on page {page_idx + 1}: {err}")

        if HAS_PDFTOPPM and ppm_dir is not None:
            try:
                pdf_tmp = ppm_dir / "source.pdf"
                if not pdf_tmp.exists():
                    pdf_tmp.write_bytes(pdf_bytes)
                prefix = ppm_dir / f"p{page_idx + 1}"
                subprocess.run(
                    [
                        "pdftoppm", "-png", "-r", "250",
                        "-f", str(page_idx + 1), "-l", str(page_idx + 1),
                        str(pdf_tmp), str(prefix),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=25,
                )
                rendered = sorted(ppm_dir.glob(f"p{page_idx + 1}*.png"))
                if rendered:
                    return [Image.open(p) for p in rendered]
            except Exception as ppm_err:
                logger.warning(f"pdftoppm rasterization failed on page {page_idx + 1}: {ppm_err}")

        if pypdf_reader is not None and page_idx < len(pypdf_reader.pages):
            imgs: List["Image.Image"] = []
            for img in pypdf_reader.pages[page_idx].images:
                try:
                    imgs.append(Image.open(io.BytesIO(img.data)))
                except Exception:
                    continue
            return imgs

        return []

    def _read_pdf_cache(self, pdf_bytes: bytes, filename: str) -> Optional[ExtractedFile]:
        """Reads cached extracted text/tables for a PDF by SHA-256 content hash."""
        try:
            digest = hashlib.sha256(pdf_bytes).hexdigest()[:24]
            cache_file = PDF_TEXT_CACHE_DIR / f"{digest}.json"
            if not cache_file.exists():
                return None
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
            if not (payload.get("text") or "").strip():
                return None
            return ExtractedFile(
                filename=filename,
                extension="pdf",
                text=payload.get("text", ""),
                tables=payload.get("tables") or [],
                is_scanned=bool(payload.get("is_scanned", False)),
                ocr_applied=bool(payload.get("ocr_applied", False)),
                pages_total=int(payload.get("pages_total", 0) or 0),
                pages_read=int(payload.get("pages_read", 0) or 0),
                doc_type=payload.get("doc_type") or None,
                reader=payload.get("reader") or None,
            )
        except Exception:
            return None

    def _write_pdf_cache(self, pdf_bytes: bytes, ef: ExtractedFile) -> None:
        """Atomically caches non-empty extracted PDF text/tables by SHA-256 content hash."""
        if not (ef.text or "").strip():
            return
        try:
            PDF_TEXT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(pdf_bytes).hexdigest()[:24]
            cache_file = PDF_TEXT_CACHE_DIR / f"{digest}.json"
            tmp_file = cache_file.with_name(f"{digest}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp_file.write_text(
                json.dumps(
                    {
                        "text": ef.text,
                        "tables": ef.tables,
                        "is_scanned": ef.is_scanned,
                        "ocr_applied": ef.ocr_applied,
                        "pages_total": ef.pages_total,
                        "pages_read": ef.pages_read,
                        "doc_type": ef.doc_type,
                        "reader": ef.reader,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            tmp_file.replace(cache_file)
        except Exception as err:
            logger.debug(f"Could not write PDF text cache for '{ef.filename}': {err}")

    def _extract_pdf(
        self,
        pdf_bytes: bytes,
        filename: str,
        use_cache: bool = True,
        allow_ocr: bool = True,
    ) -> ExtractedFile:
        """2-tier per-page PDF extraction with single-flight SHA-256 cache locking."""
        digest = hashlib.sha256(pdf_bytes).hexdigest()[:24]
        if use_cache:
            cached = self._read_pdf_cache(pdf_bytes, filename)
            if cached is not None:
                return cached
        lock = _get_digest_lock(digest)
        if not allow_ocr:
            # Never block status/native-only checks behind a long-running Tesseract OCR pass
            acquired = lock.acquire(blocking=False)
            if not acquired:
                return ExtractedFile(
                    filename=filename,
                    extension=".pdf",
                    text="",
                    is_scanned=True,
                    ocr_applied=False,
                    parse_status="OCR_REQUIRED",
                )
            try:
                if use_cache:
                    cached = self._read_pdf_cache(pdf_bytes, filename)
                    if cached is not None:
                        return cached
                return self._extract_pdf_unlocked(pdf_bytes, filename, use_cache=use_cache, allow_ocr=False)
            finally:
                lock.release()
        with lock:
            if use_cache:
                cached = self._read_pdf_cache(pdf_bytes, filename)
                if cached is not None:
                    return cached
            return self._extract_pdf_unlocked(pdf_bytes, filename, use_cache=use_cache, allow_ocr=allow_ocr)

    def _extract_pdf_unlocked(
        self,
        pdf_bytes: bytes,
        filename: str,
        use_cache: bool = True,
        allow_ocr: bool = True,
    ) -> ExtractedFile:
        """Actual PDF extraction (called under per-digest lock)."""

        text_pages: List[str] = []
        extracted_tables: List[List[List[str]]] = []
        is_scanned = False
        ocr_applied = False

        fitz_doc = None
        plumber_doc = None
        pypdf_reader = None
        num_pages = 0

        try:
            if HAS_FITZ:
                try:
                    fitz_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
                    num_pages = max(num_pages, len(fitz_doc))
                except Exception as err:
                    logger.warning(f"PyMuPDF open failed for '{filename}': {err}")

            if HAS_PDFPLUMBER:
                try:
                    plumber_doc = pdfplumber.open(io.BytesIO(pdf_bytes))
                    num_pages = max(num_pages, len(plumber_doc.pages))
                except Exception as err:
                    logger.warning(f"pdfplumber open failed for '{filename}': {err}")

            try:
                pypdf_reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
                num_pages = max(num_pages, len(pypdf_reader.pages))
            except Exception as err:
                logger.warning(f"pypdf open failed for '{filename}': {err}")

            max_native_pages = min(num_pages, max(40, _DEFAULT_MAX_OCR_PAGES))
            ocr_pages_done = 0
            max_ocr_pages = _DEFAULT_MAX_OCR_PAGES

            with tempfile.TemporaryDirectory() as tmpdir_str:
                ppm_dir = Path(tmpdir_str)
                for page_idx in range(max_native_pages):
                    native_text = ""

                    # Tier 1a: Extract structured tables & layout text via pdfplumber when available
                    if plumber_doc is not None and page_idx < len(plumber_doc.pages):
                        try:
                            pl_page = plumber_doc.pages[page_idx]
                            page_tables = pl_page.extract_tables() or []
                            for tbl in page_tables:
                                clean_rows = [
                                    [(cell or "").strip() for cell in row]
                                    for row in tbl
                                    if row and any((cell or "").strip() for cell in row)
                                ]
                                if clean_rows:
                                    extracted_tables.append(clean_rows)
                            native_text = (pl_page.extract_text(layout=True) or "").strip()
                        except Exception:
                            native_text = ""

                    # Tier 1b: PyMuPDF native text check
                    if not _is_usable_native_text(native_text) and fitz_doc is not None and page_idx < len(fitz_doc):
                        try:
                            native_text = (fitz_doc[page_idx].get_text("text") or "").strip()
                        except Exception:
                            native_text = ""

                    # Tier 1c: pypdf native text check
                    if not _is_usable_native_text(native_text) and pypdf_reader is not None and page_idx < len(pypdf_reader.pages):
                        try:
                            native_text = (pypdf_reader.pages[page_idx].extract_text() or "").strip()
                        except Exception:
                            native_text = ""

                    if _is_usable_native_text(native_text):
                        text_pages.append(f"--- Page {page_idx + 1} ---\n{native_text}")
                        continue

                    # Tier 2: Page lacks usable native text -> mark scanned & run OSD-corrected OCR
                    is_scanned = True
                    if allow_ocr and HAS_TESSERACT and ocr_pages_done < max_ocr_pages:
                        ocr_pages_done += 1
                        page_images = self._render_pdf_page_image(
                            pdf_bytes, page_idx, fitz_doc, pypdf_reader, ppm_dir
                        )
                        page_ocr_chunks: List[str] = []
                        for pil_img in page_images:
                            try:
                                ocr_text, rot_deg = _correct_orientation_and_ocr(pil_img)
                                if rot_deg:
                                    logger.info(
                                        f"Applied {rot_deg}° orientation correction on '{filename}' page {page_idx + 1}"
                                    )
                                if ocr_text:
                                    page_ocr_chunks.append(ocr_text)
                                    ocr_applied = True
                            except Exception as ocr_err:
                                logger.warning(f"OCR failed on '{filename}' page {page_idx + 1}: {ocr_err}")
                        if page_ocr_chunks:
                            text_pages.append(f"--- Page {page_idx + 1} ---\n" + "\n".join(page_ocr_chunks))
        finally:
            if fitz_doc is not None:
                try:
                    fitz_doc.close()
                except Exception:
                    pass
            if plumber_doc is not None:
                try:
                    plumber_doc.close()
                except Exception:
                    pass

        ef = ExtractedFile(
            filename=filename,
            extension="pdf",
            text="\n".join(text_pages),
            tables=extracted_tables,
            is_scanned=is_scanned,
            ocr_applied=ocr_applied,
            pages_total=num_pages,
            pages_read=len(text_pages),
            reader="tesseract" if ocr_applied else "native",
        )
        if use_cache and (allow_ocr or not is_scanned):
            self._write_pdf_cache(pdf_bytes, ef)
        return ef

    def _extract_xlsx(self, xlsx_bytes: bytes, filename: str) -> ExtractedFile:
        """Extracts sheets, rows, cell provenance, formulas and hidden-sheet flags from `.xlsx` via openpyxl."""
        warnings: List[str] = []
        sheet_names: List[str] = []
        tables: List[List[List[str]]] = []
        text_parts: List[str] = []
        try:
            import openpyxl

            wb_val = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True, read_only=True)
            wb_fml = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False, read_only=True)
            try:
                for sname in wb_val.sheetnames:
                    sheet_names.append(sname)
                    ws_val = wb_val[sname]
                    ws_fml = wb_fml[sname] if sname in wb_fml.sheetnames else None
                    is_hidden = getattr(ws_val, "sheet_state", "visible") != "visible"
                    if is_hidden:
                        warnings.append(f"Feuille masquée détectée : {sname}")
                    text_parts.append(f"--- Sheet: {sname}{' (masquée)' if is_hidden else ''} ---")
                    sheet_rows: List[List[str]] = []
                    formula_no_cache = 0
                    for r_idx, row_vals in enumerate(ws_val.iter_rows(values_only=True), start=1):
                        fml_row = None
                        if ws_fml is not None:
                            try:
                                fml_row = next(ws_fml.iter_rows(min_row=r_idx, max_row=r_idx, values_only=True), None)
                            except Exception:
                                fml_row = None
                        cells_out: List[str] = []
                        has_any = False
                        for c_idx, val in enumerate(row_vals):
                            if val is None and fml_row and c_idx < len(fml_row) and isinstance(fml_row[c_idx], str) and fml_row[c_idx].startswith("="):
                                formula_no_cache += 1
                                cell_s = f"[FORMULA:{fml_row[c_idx]}]"
                                has_any = True
                            elif val is None:
                                cell_s = ""
                            else:
                                cell_s = str(val).strip()
                                if cell_s:
                                    has_any = True
                            cells_out.append(cell_s)
                        if has_any:
                            # Trim trailing empty cells for compact markdown readability
                            while cells_out and cells_out[-1] == "":
                                cells_out.pop()
                            sheet_rows.append(cells_out)
                            text_parts.append(f"R{r_idx}: " + " | ".join(cells_out))
                    if formula_no_cache:
                        warnings.append(f"{formula_no_cache} formule(s) sans valeur en cache dans '{sname}'")
                    if sheet_rows:
                        tables.append(sheet_rows)
            finally:
                wb_val.close()
                wb_fml.close()
            txt = "\n".join(text_parts).strip()
            status = "PARSED" if txt else "PARTIALLY_PARSED"
            if not txt:
                warnings.append("Classeur XLSX vide ou sans cellule lisible.")
            return ExtractedFile(
                filename=filename,
                extension="xlsx",
                text=txt,
                tables=tables,
                pages_total=len(sheet_names),
                pages_read=len(sheet_names) if txt else 0,
                parse_status=status,
                warnings=warnings,
                sheet_names=sheet_names,
            )
        except Exception as exc:
            logger.error(f"Error reading .xlsx file '{filename}': {exc}")
            return ExtractedFile(
                filename=filename,
                extension="xlsx",
                text="",
                parse_status="PARSE_FAILED",
                warnings=[f"Erreur lecture XLSX : {exc}"],
            )

    def _extract_xls(self, xls_bytes: bytes, filename: str) -> ExtractedFile:
        """Extracts legacy binary `.xls` using `xlrd` when installed; never routes `.xls` through openpyxl."""
        try:
            import xlrd  # type: ignore
        except ImportError:
            return ExtractedFile(
                filename=filename,
                extension="xls",
                text="",
                parse_status="UNSUPPORTED",
                warnings=["Parseur .xls (xlrd) non installé — fichier conservé comme non lu."],
            )
        try:
            book = xlrd.open_workbook(file_contents=xls_bytes)
            sheet_names = list(book.sheet_names())
            tables: List[List[List[str]]] = []
            text_parts: List[str] = []
            for sname in sheet_names:
                sh = book.sheet_by_name(sname)
                text_parts.append(f"--- Sheet: {sname} ---")
                srows: List[List[str]] = []
                for r in range(sh.nrows):
                    vals = [str(sh.cell_value(r, c)).strip() for c in range(sh.ncols)]
                    if any(vals):
                        while vals and vals[-1] == "":
                            vals.pop()
                        srows.append(vals)
                        text_parts.append(f"R{r + 1}: " + " | ".join(vals))
                if srows:
                    tables.append(srows)
            txt = "\n".join(text_parts).strip()
            return ExtractedFile(
                filename=filename,
                extension="xls",
                text=txt,
                tables=tables,
                pages_total=len(sheet_names),
                pages_read=len(sheet_names) if txt else 0,
                parse_status="PARSED" if txt else "PARTIALLY_PARSED",
                sheet_names=sheet_names,
            )
        except Exception as exc:
            logger.error(f"Error reading .xls file '{filename}': {exc}")
            return ExtractedFile(
                filename=filename,
                extension="xls",
                text="",
                parse_status="PARSE_FAILED",
                warnings=[f"Erreur lecture XLS : {exc}"],
            )

    def _extract_docx(self, docx_bytes: bytes, filename: str) -> ExtractedFile:
        """Extracts narrative paragraphs and structured tables from modern .docx files"""
        if not HAS_PYTHON_DOCX:
            from src.ingestion.ao.jal_media import extract_docx_text
            fallback_txt = extract_docx_text(docx_bytes)
            return ExtractedFile(filename=filename, extension="docx", text=fallback_txt)

        paragraphs: List[str] = []
        tables: List[List[List[str]]] = []

        try:
            doc = Document(io.BytesIO(docx_bytes))
            for p in doc.paragraphs:
                clean = p.text.strip()
                if clean:
                    paragraphs.append(clean)

            # Extract tables (Bordereau des prix / DQE) and serialize them into text so v3/LLM always sees them
            for t_idx, tbl in enumerate(doc.tables, start=1):
                table_grid = []
                for row in tbl.rows:
                    row_cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
                    if any(row_cells):
                        table_grid.append(row_cells)
                if table_grid:
                    tables.append(table_grid)
                    paragraphs.append(f"--- Table {t_idx} ---")
                    for r_idx, r_cells in enumerate(table_grid, start=1):
                        paragraphs.append(f"R{r_idx}: " + " | ".join(r_cells))

        except Exception as e:
            logger.error(f"Error reading .docx file '{filename}': {e}")
            try:
                from src.ingestion.ao.jal_media import extract_docx_text
                fallback_txt = extract_docx_text(docx_bytes)
                if fallback_txt:
                    return ExtractedFile(filename=filename, extension="docx", text=fallback_txt)
            except Exception:
                pass

        return ExtractedFile(
            filename=filename,
            extension="docx",
            text="\n".join(paragraphs),
            tables=tables
        )

    def _extract_doc(self, doc_bytes: bytes, filename: str) -> ExtractedFile:
        """Extracts text from legacy Microsoft Word 97-2003 binary format (antiword -> pure-Python OLE2 fallback)."""
        if HAS_ANTIWORD:
            try:
                process = subprocess.run(
                    ["antiword", "-m", "UTF-8.txt", "-"],
                    input=doc_bytes,
                    capture_output=True,
                    check=False,
                )
                raw_text = process.stdout.decode("utf-8", errors="ignore").strip() if process.returncode == 0 else ""
                if raw_text:
                    return ExtractedFile(filename=filename, extension="doc", text=raw_text)
            except Exception as e:
                logger.error(f"Error running antiword on '{filename}': {e}")

        # Pure-Python OLE2 / Word97-2003 fallback (works in containers without antiword)
        try:
            from src.ingestion.ao.jal_media import extract_doc_text
            fallback_txt = extract_doc_text(doc_bytes)
            if fallback_txt:
                return ExtractedFile(filename=filename, extension="doc", text=fallback_txt)
        except Exception as e:
            logger.warning(f"Pure-Python .doc fallback failed on '{filename}': {e}")
        return ExtractedFile(filename=filename, extension="doc", text="")

    async def download_and_extract(self, download_url: str) -> ArchiveExtractionResult:
        """Downloads a ZIP/RAR/PDF/DOC/DOCX/image from portal and executes multi-format extraction."""
        if not self.client:
            raise ValueError("PortalHttpClient is required to download attachments")

        logger.info(f"AttachmentWorker: Downloading archive from {download_url}")
        raw_bytes = await self.client.download_binary(download_url)
        stem = download_url.split("/")[-1] or "dossier"
        zip_bytes = wrap_as_tender_zip(raw_bytes, fallback_stem=stem)
        if zip_bytes is None:
            return ArchiveExtractionResult(archive_name=f"{stem}.zip", file_count=0, files=[], combined_text="", combined_tables=[])
        return self.extract_from_zip_bytes(zip_bytes, archive_name=f"{stem}.zip")

