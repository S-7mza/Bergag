"""Multi-format attachment sniffing and text extraction for TGR AO JAL result notices.

Handles `.pdf`, `.doc` (legacy OLE2 Word), `.docx`, `.jpg`/`.png`/`.webp`, and `.zip`
without requiring LibreOffice/antiword in the container (though it uses them if present).
"""
from __future__ import annotations

import io
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


_DISPOSITION_FILENAME_RE = re.compile(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', re.IGNORECASE)


def _extract_filename(content_disposition: str) -> str:
    if not content_disposition:
        return ""
    m = _DISPOSITION_FILENAME_RE.search(content_disposition)
    return m.group(1).strip() if m else ""


def sniff_jal_attachment(
    data: bytes,
    *,
    content_type: str = "",
    content_disposition: str = "",
) -> Dict[str, Any]:
    """Identifies actual attachment format from magic bytes, filename, and Content-Type."""
    filename = _extract_filename(content_disposition)
    ext_hint = Path(filename).suffix.lower() if filename else ""
    ct_low = (content_type or "").lower()

    if not data:
        return {"kind": "unknown", "ext": ext_hint or ".bin", "mime_type": ct_low or "application/octet-stream", "filename": filename}

    head = data[:16]
    if head.startswith(b"%PDF"):
        return {"kind": "pdf", "ext": ".pdf", "mime_type": "application/pdf", "filename": filename}
    if head.startswith(b"\xff\xd8\xff"):
        return {"kind": "image", "ext": ".jpg", "mime_type": "image/jpeg", "filename": filename}
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return {"kind": "image", "ext": ".png", "mime_type": "image/png", "filename": filename}
    if head[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return {"kind": "image", "ext": ".webp", "mime_type": "image/webp", "filename": filename}
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return {"kind": "doc", "ext": ".doc", "mime_type": "application/msword", "filename": filename}
    if head.startswith(b"Rar!\x1a\x07"):
        return {"kind": "rar", "ext": ".rar", "mime_type": "application/vnd.rar", "filename": filename}
    if head.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = set(zf.namelist())
            if "word/document.xml" in names or ext_hint == ".docx":
                return {
                    "kind": "docx",
                    "ext": ".docx",
                    "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    "filename": filename,
                }
            return {"kind": "zip", "ext": ".zip", "mime_type": "application/zip", "filename": filename}
        except zipfile.BadZipFile:
            pass
    if head.lstrip()[:5].lower() in (b"<html", b"<!doc"):
        return {"kind": "html", "ext": ".html", "mime_type": "text/html", "filename": filename}
    return {"kind": "unknown", "ext": ext_hint or ".bin", "mime_type": ct_low or "application/octet-stream", "filename": filename}


def extract_docx_text(data: bytes) -> str:
    """Extracts paragraph & table text from a `.docx` file using stdlib zipfile + XML."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            xml_bytes = zf.read("word/document.xml")
    except Exception:
        return ""

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return ""

    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    lines: list[str] = []

    def _p_text(p_elem: ET.Element) -> str:
        parts = [t.text for t in p_elem.iter(f"{ns}t") if t.text]
        return re.sub(r"\s+", " ", "".join(parts)).strip()

    body = root.find(f"{ns}body")
    if body is None:
        return ""
    for child in body:
        if child.tag == f"{ns}p":
            txt = _p_text(child)
            if txt:
                lines.append(txt)
        elif child.tag == f"{ns}tbl":
            for tr in child.findall(f"{ns}tr"):
                cells = []
                for tc in tr.findall(f"{ns}tc"):
                    c_txt = " ".join(p for p in (_p_text(pe) for pe in tc.findall(f"{ns}p")) if p)
                    cells.append(c_txt)
                row_txt = " | ".join(cells).strip()
                if row_txt:
                    lines.append(row_txt)
    return "\n".join(lines).strip()


def _clean_doc_text_runs(runs: list[str]) -> str:
    seen: list[str] = []
    for r in runs:
        s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\u200b-\u200f\ufeff]+", " ", r)
        s = re.sub(r"[ \t]+", " ", s).strip()
        if len(s) < 3:
            continue
        # Drop pure OLE metadata/font boilerplate
        low = s.lower()
        if any(
            skip in low
            for skip in (
                "times new roman",
                "calibri",
                "arial unicode",
                "microsoft word",
                "normal.dot",
                "root entry",
                "worddocument",
                "1table",
                "compobj",
                "summaryinformation",
            )
        ):
            continue
        seen.append(s)
    return "\n".join(seen).strip()


def extract_doc_text(data: bytes) -> str:
    """Extracts readable text from a legacy `.doc` (OLE2) notice.

    Uses `antiword` if installed on the system; otherwise falls back to pure-Python
    UTF-16LE + CP1252 printable run extraction (zero system dependencies).
    """
    antiword = shutil.which("antiword")
    if antiword:
        try:
            with tempfile.NamedTemporaryFile(suffix=".doc", delete=True) as tf:
                tf.write(data)
                tf.flush()
                proc = subprocess.run([antiword, "-w", "0", tf.name], capture_output=True, text=True, timeout=15)
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout.strip()
        except Exception:
            pass

    # Pure-Python fallback: UTF-16LE runs (captures French/Arabic Word text) + CP1252 runs
    u16_matches = re.findall(rb"(?:[\x20-\x7e\xa0-\xff]\x00|[\x00-\xff]\x06){6,}", data)
    u16_runs: list[str] = []
    for raw in u16_matches:
        try:
            u16_runs.append(raw.decode("utf-16-le", errors="ignore"))
        except Exception:
            continue

    cp_matches = re.findall(rb"[\x20-\x7e\xc0-\xff\x80\x92\x93\x94\x96\x97\r\n\t]{12,}", data)
    cp_runs: list[str] = []
    for raw in cp_matches:
        try:
            cp_runs.append(raw.decode("cp1252", errors="ignore"))
        except Exception:
            continue

    u16_text = _clean_doc_text_runs(u16_runs)
    cp_text = _clean_doc_text_runs(cp_runs)
    # Prefer whichever extracted substantially more real prose
    return cp_text if len(cp_text) >= len(u16_text) else u16_text


def unwrap_jal_zip(data: bytes) -> Optional[Tuple[bytes, str]]:
    """Extracts the highest-priority result document inside a `.zip` archive."""
    priority = {".pdf": 1, ".docx": 2, ".doc": 3, ".jpg": 4, ".jpeg": 4, ".png": 5, ".webp": 6}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            candidates = []
            for info in zf.infolist():
                if info.is_dir() or "__MACOSX" in info.filename or info.file_size <= 100 or info.file_size > 4_000_000:
                    continue
                ext = Path(info.filename).suffix.lower()
                if ext in priority:
                    candidates.append((priority[ext], -info.file_size, info))
            if not candidates:
                return None
            candidates.sort(key=lambda x: (x[0], x[1]))
            best = candidates[0][2]
            return zf.read(best), best.filename
    except Exception:
        return None


_ARCHIVE_PRIORITY = {".pdf": 1, ".docx": 2, ".doc": 3, ".jpg": 4, ".jpeg": 4, ".png": 5, ".webp": 6}


def _pick_best_extracted_file(root: Path) -> Optional[Tuple[bytes, str]]:
    candidates = []
    for fp in root.rglob("*"):
        if not fp.is_file() or "__MACOSX" in fp.parts:
            continue
        ext = fp.suffix.lower()
        if ext not in _ARCHIVE_PRIORITY:
            continue
        try:
            sz = fp.stat().st_size
        except OSError:
            continue
        if sz <= 100 or sz > 4_000_000:
            continue
        candidates.append((_ARCHIVE_PRIORITY[ext], -sz, fp))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], x[1]))
    best = candidates[0][2]
    try:
        return best.read_bytes(), best.name
    except OSError:
        return None


def unwrap_jal_rar(data: bytes) -> Optional[Tuple[bytes, str]]:
    """Extracts the highest-priority result document inside a `.rar` archive.

    Tries `bsdtar`, `7z`, `7za`, `unrar`, `unrar-free`, and `unar` in order.
    Returns None cleanly if no extractor binary is available or extraction fails.
    """
    candidates_cmds = [
        ("bsdtar", lambda rar_p, out_d: ["bsdtar", "-xf", rar_p, "-C", out_d]),
        ("7z", lambda rar_p, out_d: ["7z", "x", "-y", f"-o{out_d}", rar_p]),
        ("7za", lambda rar_p, out_d: ["7za", "x", "-y", f"-o{out_d}", rar_p]),
        ("unrar", lambda rar_p, out_d: ["unrar", "x", "-y", rar_p, out_d]),
        ("unrar-free", lambda rar_p, out_d: ["unrar-free", "-x", rar_p, out_d]),
        ("unar", lambda rar_p, out_d: ["unar", "-force-overwrite", "-o", out_d, rar_p]),
    ]
    for bin_name, cmd_fn in candidates_cmds:
        exe = shutil.which(bin_name)
        if not exe:
            continue
        try:
            with tempfile.TemporaryDirectory() as td:
                rar_path = Path(td) / "notice.rar"
                out_dir = Path(td) / "out"
                out_dir.mkdir()
                rar_path.write_bytes(data)
                cmd = cmd_fn(str(rar_path), str(out_dir))
                cmd[0] = exe
                proc = subprocess.run(cmd, capture_output=True, timeout=20)
                if proc.returncode == 0:
                    picked = _pick_best_extracted_file(out_dir)
                    if picked is not None:
                        return picked
        except Exception:
            continue
    return None


def extract_rar_all_files(
    data: bytes,
    *,
    max_files: int = 80,
    max_total_bytes: int = 100_000_000,
) -> list[Tuple[bytes, str]]:
    """Extracts all regular files inside a `.rar` archive with zip-bomb/traversal guards."""
    candidates_cmds = [
        ("bsdtar", lambda rar_p, out_d: ["bsdtar", "-xf", rar_p, "-C", out_d]),
        ("7z", lambda rar_p, out_d: ["7z", "x", "-y", f"-o{out_d}", rar_p]),
        ("7za", lambda rar_p, out_d: ["7za", "x", "-y", f"-o{out_d}", rar_p]),
        ("unrar", lambda rar_p, out_d: ["unrar", "x", "-y", rar_p, out_d]),
        ("unrar-free", lambda rar_p, out_d: ["unrar-free", "-x", rar_p, out_d]),
        ("unar", lambda rar_p, out_d: ["unar", "-force-overwrite", "-o", out_d, rar_p]),
    ]
    for bin_name, cmd_fn in candidates_cmds:
        exe = shutil.which(bin_name)
        if not exe:
            continue
        try:
            with tempfile.TemporaryDirectory() as td:
                rar_path = Path(td) / "archive.rar"
                out_dir = Path(td) / "out"
                out_dir.mkdir()
                rar_path.write_bytes(data)
                cmd = cmd_fn(str(rar_path), str(out_dir))
                cmd[0] = exe
                proc = subprocess.run(cmd, capture_output=True, timeout=25)
                if proc.returncode != 0:
                    continue
                results: list[Tuple[bytes, str]] = []
                total_bytes = 0
                root_resolved = out_dir.resolve()
                for p in sorted(out_dir.rglob("*")):
                    if not p.is_file() or p.is_symlink():
                        continue
                    try:
                        p.resolve().relative_to(root_resolved)
                    except ValueError:
                        continue
                    rel = str(p.relative_to(out_dir)).replace("\\", "/")
                    if rel.startswith("__MACOSX") or rel.endswith(".DS_Store"):
                        continue
                    sz = p.stat().st_size
                    if sz <= 0 or total_bytes + sz > max_total_bytes or len(results) >= max_files:
                        continue
                    total_bytes += sz
                    results.append((p.read_bytes(), rel))
                return results
        except Exception:
            continue
    return []
