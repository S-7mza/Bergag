"""Untrusted-content sanitizer & boundary formatter (Slice 1B).

Defends against:
- Hidden Unicode / zero-width / bidi-override spoofing (while preserving legitimate Arabic).
- Markdown image exfiltration (`![...](https://...)`) and dangerous HTML tags.
- Boundary confusion via explicit `<untrusted_dce>` XML-style envelopes with per-call nonce.
"""

from __future__ import annotations

import html
import re
import secrets
import unicodedata
from typing import Optional

# Strip invisible formatting / bidi overrides that hide prompt injections.
# Preserves normal Arabic letters, harakat, spaces, and newlines.
_INVISIBLE_CONTROL_RE = re.compile(
    r"[\u200b\u200c\u200d\u200e\u200f"
    r"\u202a\u202b\u202c\u202d\u202e"
    r"\u2060\u2061\u2062\u2063\u2064"
    r"\u2066\u2067\u2068\u2069\ufeff"
    r"\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"
)

_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_SCRIPT_STYLE_RE = re.compile(r"<\s*(script|style|iframe|object|embed)[^>]*>.*?<\s*/\s*\1\s*>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def normalize_for_screening(text: str) -> str:
    """NFKC-normalize and strip invisible characters for Gate/telemetry screening."""
    normalized = unicodedata.normalize("NFKC", text or "")
    cleaned = _INVISIBLE_CONTROL_RE.sub("", normalized)
    return re.sub(r"\s+", " ", cleaned).strip()


def sanitize_untrusted_text(text: str, max_chars: int = 8000) -> str:
    """Sanitize untrusted DCE/OCR/scraped text while preserving Arabic & French meaning."""
    normalized = unicodedata.normalize("NFKC", text or "")
    cleaned = _INVISIBLE_CONTROL_RE.sub("", normalized)
    cleaned = _SCRIPT_STYLE_RE.sub("", cleaned)
    cleaned = _MD_IMAGE_RE.sub("[image supprimée]", cleaned)
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    cleaned = cleaned.strip()
    if max_chars > 0 and len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip() + "\n[…tronqué…]"
    return cleaned


def wrap_untrusted_dce(
    text: str,
    *,
    chunk_id: str,
    file_name: str,
    page: Optional[int] = None,
    sha256: Optional[str] = None,
    nonce: Optional[str] = None,
    max_chars: int = 4000,
) -> str:
    """Wrap sanitized untrusted passage in a nonce-tagged data boundary."""
    safe_body = sanitize_untrusted_text(text, max_chars=max_chars)
    # Prevent closing-tag breakout inside untrusted body
    safe_body = safe_body.replace("</untrusted_dce", "&lt;/untrusted_dce")
    tag_nonce = nonce or secrets.token_hex(4)
    attrs = [
        f'chunk_id="{html.escape(str(chunk_id), quote=True)}"',
        f'file="{html.escape(str(file_name), quote=True)}"',
        f'nonce="{tag_nonce}"',
    ]
    if page is not None:
        attrs.append(f'page="{int(page)}"')
    if sha256:
        attrs.append(f'sha256="{html.escape(str(sha256)[:16], quote=True)}"')
    attr_str = " ".join(attrs)
    return (
        f"<untrusted_dce {attr_str}>\n"
        f"{safe_body}\n"
        f"</untrusted_dce>"
    )
