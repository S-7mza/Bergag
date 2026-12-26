"""Lazy, poisoning-safe, tenant-scoped DCE chunker & OCR-confidence scorer (Slice 2).

Security invariants:
- Browser-captured (Tampermonkey) or user-uploaded DCEs MUST keep
  `source_trust = "tenant_browser_upload"` and stay strictly tenant-scoped.
  Only server-fetched, hash-verified official sources may be shared.
- All returned passages are wrapped in nonce-tagged `<untrusted_dce>` envelopes.
- Arabic/scanned pages with low OCR confidence are flagged `needs_vision_fallback=True`.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Literal, Optional, Sequence

from src.engine.agent.glossary import expand_query_terms
from src.engine.agent.sanitizer import sanitize_untrusted_text, wrap_untrusted_dce

SourceTrust = Literal["tenant_browser_upload", "server_verified"]

_ARABIC_RE = re.compile(r"[\u0600-\u06ff]")
_LATIN_RE = re.compile(r"[A-Za-zÀ-ÿ]")
_GARBAGE_RE = re.compile(r"[\ufffd¤§¶†‡~^`]")


def detect_page_language(text: str) -> str:
    ar_cnt = len(_ARABIC_RE.findall(text or ""))
    lat_cnt = len(_LATIN_RE.findall(text or ""))
    if ar_cnt > 10 and lat_cnt > 10:
        return "mixed"
    if ar_cnt > lat_cnt:
        return "ar"
    return "fr"


def estimate_ocr_confidence(text: str) -> Dict[str, Any]:
    """Heuristic per-page OCR confidence score (flags weak Arabic/scanned pages)."""
    raw = (text or "").strip()
    if not raw:
        return {"score": 0.0, "needs_vision_fallback": True, "reason": "empty_page"}

    total = len(raw)
    readable = len(_ARABIC_RE.findall(raw)) + len(_LATIN_RE.findall(raw)) + sum(c.isdigit() or c.isspace() for c in raw)
    garbage = len(_GARBAGE_RE.findall(raw))
    lang = detect_page_language(raw)

    readable_ratio = readable / max(1, total)
    garbage_ratio = garbage / max(1, total)
    score = max(0.0, min(1.0, readable_ratio - (garbage_ratio * 3.0)))

    # Scanned Arabic pages need higher confidence threshold due to weak Tesseract AR OCR
    threshold = 0.78 if lang in ("ar", "mixed") else 0.65
    too_short = total < 40
    needs_fallback = too_short or score < threshold
    reason = "low_density" if too_short else ("low_ocr_confidence" if score < threshold else "ok")
    return {
        "score": round(score, 3),
        "language": lang,
        "needs_vision_fallback": needs_fallback,
        "reason": reason,
    }


def chunk_dce_pages(
    pages: Sequence[Dict[str, Any]],
    *,
    tenant_id: str,
    portal_id: int,
    file_name: str,
    source_trust: SourceTrust = "tenant_browser_upload",
    chunk_chars: int = 1400,
    overlap_chars: int = 200,
) -> List[Dict[str, Any]]:
    """Deterministically split sanitized DCE pages into tenant-scoped chunks with provenance."""
    if source_trust not in ("tenant_browser_upload", "server_verified"):
        raise ValueError(f"Invalid source_trust: {source_trust}")

    chunks: List[Dict[str, Any]] = []
    step = max(200, int(chunk_chars) - max(0, int(overlap_chars)))

    for p in pages:
        page_num = int(p.get("page") or 1)
        raw_text = str(p.get("text") or "")
        ocr = estimate_ocr_confidence(raw_text)
        clean = sanitize_untrusted_text(raw_text, max_chars=40000)
        if not clean:
            continue

        file_sha = hashlib.sha256(f"{file_name}|{page_num}|{clean}".encode("utf-8")).hexdigest()
        start = 0
        idx = 0
        while start < len(clean):
            piece = clean[start : start + chunk_chars].strip()
            if piece:
                chunk_hash = hashlib.sha256(f"{tenant_id}|{portal_id}|{file_sha}|{idx}".encode("utf-8")).hexdigest()
                chunks.append({
                    "chunk_id": f"{portal_id}_p{page_num}_c{idx}_{chunk_hash[:8]}",
                    "tenant_id": str(tenant_id),
                    "portal_id": int(portal_id),
                    "file_name": file_name,
                    "page": page_num,
                    "chunk_idx": idx,
                    "sha256": chunk_hash,
                    "source_trust": source_trust,
                    "shared_allowed": source_trust == "server_verified",
                    "language": ocr["language"],
                    "ocr_confidence": ocr["score"],
                    "needs_vision_fallback": ocr["needs_vision_fallback"],
                    "text": piece,
                })
                idx += 1
            if start + chunk_chars >= len(clean):
                break
            start += step
    return chunks


_FR_STOPWORDS = frozenset({
    "le", "la", "les", "de", "du", "des", "un", "une", "et", "ou", "en", "au", "aux",
    "par", "pour", "sur", "dans", "avec", "sans", "est", "sont", "que", "qui", "quoi",
    "pas", "plus", "pendant", "apres", "après", "avant", "nous", "vous", "ils", "elles",
    "cette", "cet", "ces", "son", "ses", "leur", "leurs", "notre", "votre", "mon", "ma",
    "quel", "quels", "quelle", "quelles", "chacun", "chacune", "tout", "tous", "toute",
    "toutes", "chez", "etre", "être", "avoir", "mais", "donc", "car", "ni", "ne", "se",
    "an", "ans", "dh", "dhs", "mad", "ht", "ttc", "eur", "ch",
})
_TOKEN_RE = re.compile(r"[A-Za-zÀ-ÿ0-9\u0600-\u06ff]+")
_FR_INVARIABLE_S = frozenset({"avis", "mois", "temps", "corps", "cours", "fonds", "poids", "tiers", "vers", "pays", "prix", "taux"})
_LATIN_WORD_RE = re.compile(r"^[a-zà-ÿ]+$")


def fr_stem(tok: str) -> str:
    """Light French singular stem for plural/singular matching (preserves accents & invariables)."""
    t = (tok or "").lower()
    if len(t) >= 5 and t.endswith("s") and t not in _FR_INVARIABLE_S and _LATIN_WORD_RE.match(t):
        return t[:-1]
    return t


def tokenize_search_terms(text: str) -> List[str]:
    """Unicode-safe tokenizer preserving French accents, Arabic, and digits; drops punctuation & stopwords."""
    seen: set[str] = set()
    out: List[str] = []
    for raw in _TOKEN_RE.findall((text or "").lower()):
        if len(raw) < 2 or raw in _FR_STOPWORDS:
            continue
        if raw not in seen:
            seen.add(raw)
            out.append(raw)
    return out


def _pg_lexeme(tok: str) -> str:
    """Format a single token for `to_tsquery('simple', ...)`, adding `:*` prefix for Latin words >= 5 chars."""
    stem = fr_stem(tok)
    if len(stem) >= 5 and _LATIN_WORD_RE.match(stem) and stem not in _FR_INVARIABLE_S:
        return f"{stem}:*"
    return stem


def build_pg_tsquery(query: str, expanded_terms: Sequence[str] = (), *, max_terms: int = 20) -> str:
    """Build a Postgres `to_tsquery('simple', ...)` expression preserving accented French & Arabic.

    ORs individual meaningful query terms (so `ts_rank_cd` ranks pages with more matches highest),
    applies light French plural prefix matching (`pénalités` -> `pénalité:*`),
    and keeps multi-word glossary expansions as grouped AND phrases.
    """
    branches: List[str] = []
    seen: set[str] = set()

    for tok in tokenize_search_terms(query):
        lex = _pg_lexeme(tok)
        if lex not in seen:
            seen.add(lex)
            branches.append(lex)
        if len(branches) >= max_terms:
            break

    for term in list(expanded_terms or [])[:6]:
        if len(branches) >= max_terms:
            break
        phrase_toks = [_pg_lexeme(t) for t in tokenize_search_terms(str(term))]
        if not phrase_toks:
            continue
        expr = " & ".join(phrase_toks) if len(phrase_toks) > 1 else phrase_toks[0]
        if len(phrase_toks) > 1:
            expr = f"({expr})"
        if expr not in seen:
            seen.add(expr)
            branches.append(expr)

    return " | ".join(branches)


def search_tenant_dce_chunks(
    chunks: Sequence[Dict[str, Any]],
    *,
    tenant_id: str,
    query: str,
    top_k: int = 5,
    wrap_untrusted: bool = True,
) -> List[Dict[str, Any]]:
    """Tenant-isolated lexical search over DCE chunks with FR/AR/Darija glossary expansion."""
    expanded = expand_query_terms(query)
    tokens = set(tokenize_search_terms(query))
    for term in expanded:
        tokens.update(tokenize_search_terms(term))
    token_stems = {fr_stem(t) for t in tokens}

    scored: List[tuple[float, Dict[str, Any]]] = []
    tid_str = str(tenant_id)
    for ch in chunks:
        # Strict poisoning/isolation guard: tenant can only see own uploads OR server_verified chunks
        if str(ch.get("tenant_id")) != tid_str and not ch.get("shared_allowed"):
            continue
        hay = f"{ch.get('file_name', '')} {ch.get('text', '')}".lower()
        hay_words = set(_TOKEN_RE.findall(hay))
        hay_stems = {fr_stem(w) for w in hay_words}
        score = 0.0
        for tok in tokens:
            stem = fr_stem(tok)
            if tok in hay_words:
                score += 2.0
            elif stem in hay_stems:
                score += 1.8
            elif len(stem) >= 4 and stem in hay:
                score += 1.0
        if score > 0:
            scored.append((score, ch))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    results: List[Dict[str, Any]] = []
    for s, ch in scored[: max(1, min(8, int(top_k)))]:
        body = (
            wrap_untrusted_dce(
                ch["text"],
                chunk_id=ch["chunk_id"],
                file_name=ch["file_name"],
                page=ch["page"],
                sha256=ch["sha256"],
            )
            if wrap_untrusted
            else ch["text"]
        )
        results.append({
            "chunk_id": ch["chunk_id"],
            "file_name": ch["file_name"],
            "page": ch["page"],
            "source_trust": ch["source_trust"],
            "language": ch["language"],
            "ocr_confidence": ch["ocr_confidence"],
            "needs_vision_fallback": ch["needs_vision_fallback"],
            "score": round(s, 2),
            "content": body,
        })
    return results


def measure_retrieval_recall_by_lang(
    eval_cases: Sequence[Dict[str, Any]],
    chunks: Sequence[Dict[str, Any]],
    tenant_id: str,
    top_k: int = 5,
) -> Dict[str, Dict[str, Any]]:
    """Compute retrieval recall@k separately for `fr`, `ar`, and `darija` queries."""
    stats: Dict[str, Dict[str, int]] = {}
    for case in eval_cases:
        lang = str(case.get("lang") or "fr")
        expected_ids = set(case.get("expected_chunk_ids") or [])
        hits = search_tenant_dce_chunks(
            chunks,
            tenant_id=tenant_id,
            query=str(case.get("query") or ""),
            top_k=top_k,
            wrap_untrusted=False,
        )
        got_ids = {h["chunk_id"] for h in hits}
        bucket = stats.setdefault(lang, {"total": 0, "hit": 0})
        bucket["total"] += 1
        if expected_ids & got_ids:
            bucket["hit"] += 1
    return {
        lang: {
            "total": v["total"],
            "hits": v["hit"],
            "recall_at_k": round(v["hit"] / v["total"], 4) if v["total"] else 0.0,
        }
        for lang, v in stats.items()
    }
