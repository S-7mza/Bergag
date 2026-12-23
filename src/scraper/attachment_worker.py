import hashlib
import io
import json
import re
import shutil
import zipfile
import logging
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
import pypdf
from src.scraper.client import PortalHttpClient

logger = logging.getLogger(__name__)
PDF_TEXT_CACHE_DIR = Path("data/attachments/text_cache")

# Check if external binaries are available in system environment
HAS_TESSERACT = shutil.which("tesseract") is not None
HAS_ANTIWORD = shutil.which("antiword") is not None
HAS_PDFTOPPM = shutil.which("pdftoppm") is not None

if HAS_TESSERACT:
    try:
        import pytesseract
        from PIL import Image, ImageOps
    except ImportError:
        HAS_TESSERACT = False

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

    # Fallback when OSD is unavailable or low-confidence (e.g. short upside-down Avis)
    best_deg = 0
    best_score = -1.0
    for deg in (0, 180):
        candidate = _rotate_clockwise_pil(gray, deg)
        try:
            score, _ = _score_ocr_readability(candidate)
        except Exception:
            score = -1.0
        if score > best_score:
            best_score = score
            best_deg = deg

    # If both 0 and 180 produced weak readability, also check 90 and 270
    if best_score < 35.0:
        for deg in (90, 270):
            candidate = _rotate_clockwise_pil(gray, deg)
            try:
                score, _ = _score_ocr_readability(candidate)
            except Exception:
                score = -1.0
            if score > best_score:
                best_score = score
                best_deg = deg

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

@dataclass
class ArchiveExtractionResult:
    archive_name: str
    file_count: int
    files: List[ExtractedFile]
    combined_text: str
    combined_tables: List[List[List[str]]]

class AttachmentWorker:
    """
    Downloads tender .zip archives from /download/{portal_id}/{file_id}
    and extracts text and tabular specifications across PDF, Word (.docx/.doc),
    with dual-pass PDF reading and multilingual Arabic/French OCR fallback.
    """
    def __init__(self, client: Optional[PortalHttpClient] = None):
        self.client = client

    def extract_from_zip_bytes(self, zip_bytes: bytes, archive_name: str = "dossier.zip") -> ArchiveExtractionResult:
        """Extracts and parses all supported documents inside a ZIP archive"""
        extracted_files: List[ExtractedFile] = []
        all_text_chunks: List[str] = []
        all_tables: List[List[List[str]]] = []

        try:
            with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as zf:
                for member_name in zf.namelist():
                    # Skip internal OS artifacts (__MACOSX, .DS_Store)
                    if member_name.startswith("__MACOSX") or member_name.endswith(".DS_Store"):
                        continue

                    lower_name = member_name.lower()
                    data = zf.read(member_name)

                    if lower_name.endswith(".pdf"):
                        ef = self._extract_pdf(data, member_name)
                    elif lower_name.endswith(".docx"):
                        ef = self._extract_docx(data, member_name)
                    elif lower_name.endswith(".doc"):
                        ef = self._extract_doc(data, member_name)
                    elif lower_name.endswith((".txt", ".csv", ".json")):
                        ext = lower_name.rsplit(".", 1)[-1]
                        ef = ExtractedFile(
                            filename=member_name,
                            extension=ext,
                            text=data.decode("utf-8", errors="ignore").strip(),
                        )
                    else:
                        logger.debug(f"Skipping unsupported file extension: {member_name}")
                        continue

                    extracted_files.append(ef)
                    if ef.text:
                        all_text_chunks.append(f"--- File: {ef.filename} ---\n{ef.text}")
                    if ef.tables:
                        all_tables.extend(ef.tables)

        except zipfile.BadZipFile as e:
            logger.error(f"Corrupt or invalid ZIP archive '{archive_name}': {e}")

        return ArchiveExtractionResult(
            archive_name=archive_name,
            file_count=len(extracted_files),
            files=extracted_files,
            combined_text="\n\n".join(all_text_chunks),
            combined_tables=all_tables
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
            )
        except Exception:
            return None

    def _write_pdf_cache(self, pdf_bytes: bytes, ef: ExtractedFile) -> None:
        """Caches non-empty extracted PDF text/tables by SHA-256 content hash."""
        if not (ef.text or "").strip():
            return
        try:
            PDF_TEXT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(pdf_bytes).hexdigest()[:24]
            cache_file = PDF_TEXT_CACHE_DIR / f"{digest}.json"
            tmp_file = cache_file.with_suffix(".tmp")
            tmp_file.write_text(
                json.dumps(
                    {
                        "text": ef.text,
                        "tables": ef.tables,
                        "is_scanned": ef.is_scanned,
                        "ocr_applied": ef.ocr_applied,
                        "pages_total": ef.pages_total,
                        "pages_read": ef.pages_read,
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
        """2-tier per-page PDF extraction: cached/validated native text (+ tables) first, OSD-rotated OCR fallback."""
        if use_cache:
            cached = self._read_pdf_cache(pdf_bytes, filename)
            if cached is not None:
                return cached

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

            max_native_pages = min(num_pages, 40)
            ocr_pages_done = 0
            max_ocr_pages = 15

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
                        text_pages.append(native_text)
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
                            text_pages.append("\n".join(page_ocr_chunks))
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
        )
        if use_cache and (allow_ocr or not is_scanned):
            self._write_pdf_cache(pdf_bytes, ef)
        return ef

    def _extract_docx(self, docx_bytes: bytes, filename: str) -> ExtractedFile:
        """Extracts narrative paragraphs and structured tables from modern .docx files"""
        if not HAS_PYTHON_DOCX:
            logger.warning("python-docx not installed; skipping .docx parsing")
            return ExtractedFile(filename=filename, extension="docx", text="")

        paragraphs: List[str] = []
        tables: List[List[List[str]]] = []

        try:
            doc = Document(io.BytesIO(docx_bytes))
            for p in doc.paragraphs:
                clean = p.text.strip()
                if clean:
                    paragraphs.append(clean)

            # Extract tables (Bordereau des prix / DQE)
            for tbl in doc.tables:
                table_grid = []
                for row in tbl.rows:
                    row_cells = [cell.text.strip() for cell in row.cells]
                    if any(row_cells):
                        table_grid.append(row_cells)
                if table_grid:
                    tables.append(table_grid)

        except Exception as e:
            logger.error(f"Error reading .docx file '{filename}': {e}")

        return ExtractedFile(
            filename=filename,
            extension="docx",
            text="\n".join(paragraphs),
            tables=tables
        )

    def _extract_doc(self, doc_bytes: bytes, filename: str) -> ExtractedFile:
        """Extracts text from legacy Microsoft Word 97-2003 binary format using antiword"""
        if not HAS_ANTIWORD:
            logger.info("antiword binary not found in environment; skipping legacy .doc extraction")
            return ExtractedFile(filename=filename, extension="doc", text="")

        try:
            # Run antiword on binary stream via stdin
            process = subprocess.run(
                ["antiword", "-m", "UTF-8.txt", "-"],
                input=doc_bytes,
                capture_output=True,
                check=False
            )
            raw_text = process.stdout.decode('utf-8', errors='ignore') if process.returncode == 0 else ""
            return ExtractedFile(filename=filename, extension="doc", text=raw_text.strip())
        except Exception as e:
            logger.error(f"Error running antiword on '{filename}': {e}")
            return ExtractedFile(filename=filename, extension="doc", text="")

    async def download_and_extract(self, download_url: str) -> ArchiveExtractionResult:
        """Downloads the ZIP from portal and executes multi-format extraction"""
        if not self.client:
            raise ValueError("PortalHttpClient is required to download attachments")

        logger.info(f"AttachmentWorker: Downloading archive from {download_url}")
        zip_bytes = await self.client.download_binary(download_url)
        archive_name = download_url.split('/')[-1] + ".zip"
        return self.extract_from_zip_bytes(zip_bytes, archive_name=archive_name)

