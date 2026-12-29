"""Persistent DCE chunk index, requirements matrix, conflict detector & decision advisor.

Security invariants:
- Strictly tenant-scoped (`tenant_id` always comes from `ToolContext`).
- Every DCE text passage returned to the LLM is wrapped via `wrap_untrusted_dce`.
- Every row in `dossier_requirements` MUST cite `source_file` + `source_page >= 1`, or is dropped.
- `suggest_decision` is read-only (Tier 0) and NEVER mutates the tender decision bar.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import delete, select, text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.agent.config_constants import AGENT_CREDIT_COSTS
from src.engine.agent.dce_indexer import build_pg_tsquery, search_tenant_dce_chunks
from src.engine.agent.glossary import expand_query_terms
from src.engine.agent.sanitizer import wrap_untrusted_dce
from src.models.agent import DceChunk, DossierRequirement

logger = logging.getLogger(__name__)

VALID_REQ_CLASSES = {"eliminatory", "mandatory", "optional", "info"}
VALID_REQ_STATUSES = {"ok", "to_prove", "missing", "unknown"}

_DATE_ISO_RE = re.compile(r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b")
_DATE_FR_RE = re.compile(r"\b(\d{1,2})[-/](\d{1,2})[-/](20\d{2})\b")
_QTY_LINE_RE = re.compile(
    r"(?:ligne|art(?:icle)?|n°|lot)\s*[:#]?\s*(\d{1,3})[^\n]{0,80}?(?:qt[eé]|quantit[eé]|الكمية)\s*[:=]?\s*(\d+(?:[.,]\d+)?)",
    re.IGNORECASE,
)
_CLAUSE_PATTERNS: Tuple[Tuple[str, str, re.Pattern[str]], ...] = (
    (
        "eliminatory",
        "Caution provisoire exigée",
        re.compile(r"(caution(?:nement)?\s+provisoire|الضمان\s+المؤقت)", re.IGNORECASE),
    ),
    (
        "eliminatory",
        "Échantillons / prospectus exigés",
        re.compile(r"(échantillons?|prospectus|عينات)", re.IGNORECASE),
    ),
    (
        "eliminatory",
        "Visite des lieux obligatoire",
        re.compile(r"(visite\s+des\s+lieux|زيارة\s+المكان)", re.IGNORECASE),
    ),
    (
        "mandatory",
        "Qualification / agrément / certificat requis",
        re.compile(r"(agr[eé]ment|certificat\s+de\s+qualification|ISO\s*\d+|شهادة\s+الاعتماد)", re.IGNORECASE),
    ),
    (
        "mandatory",
        "Délai d'exécution / livraison",
        re.compile(r"(d[eé]lai\s+d['’]ex[eé]cution|d[eé]lai\s+de\s+livraison|أجل\s+التنفيذ|أجل\s+التسليم)", re.IGNORECASE),
    ),
    (
        "mandatory",
        "Dépôt / signature électronique",
        re.compile(r"(signature\s+[eé]lectronique|d[eé]p[oô]t\s+[eé]lectronique|التوقيع\s+الإلكتروني)", re.IGNORECASE),
    ),
    (
        "optional",
        "Garantie technique",
        re.compile(r"(garantie\s+de\s+\d+|p[eé]riode\s+de\s+garantie|الضمان)", re.IGNORECASE),
    ),
)

_DEADLINE_FIELD_NAMES = {"deadline", "deadline_at", "date_limite", "cloture", "prorogation", "submission_deadline"}


def _to_uuid(val: Any) -> uuid.UUID:
    return val if isinstance(val, uuid.UUID) else uuid.UUID(str(val))


def _is_postgres(session: AsyncSession) -> bool:
    try:
        bind = session.get_bind()
        return bind is not None and bind.dialect.name == "postgresql"
    except Exception:
        return False


def compute_dce_aggregate_sha(chunks: Sequence[Dict[str, Any]]) -> str:
    """Compute a deterministic SHA-256 fingerprint for a set of DCE chunks."""
    if not chunks:
        return ""
    parts = sorted(
        f"{c.get('file_name', '')}:{int(c.get('page') or 1)}:{c.get('sha256', '')}"
        for c in chunks
    )
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _chunk_row_to_dict(row: DceChunk) -> Dict[str, Any]:
    return {
        "chunk_id": f"{row.portal_id}_p{row.page}_c{row.chunk_idx}_{row.sha256[:8]}",
        "tenant_id": str(row.tenant_id),
        "portal_id": int(row.portal_id),
        "file_name": row.file_name,
        "page": int(row.page),
        "chunk_idx": int(row.chunk_idx),
        "sha256": row.sha256,
        "source_trust": row.source_trust,
        "shared_allowed": row.source_trust == "server_verified",
        "language": row.language,
        "ocr_confidence": float(row.ocr_confidence),
        "needs_vision_fallback": bool(row.needs_vision_fallback),
        "text": row.text,
    }


async def upsert_dce_chunks(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    chunks: Sequence[Dict[str, Any]],
) -> int:
    """Persist chunked DCE passages once per `(tenant_id, portal_id, sha256)`."""
    if not chunks:
        return 0
    tid = _to_uuid(tenant_id)
    existing_res = await session.execute(
        select(DceChunk.sha256).where(
            DceChunk.tenant_id == tid,
            DceChunk.portal_id == int(portal_id),
        )
    )
    existing_shas = set(existing_res.scalars().all())

    inserted = 0
    is_pg = _is_postgres(session)
    for ch in chunks:
        sha = str(ch.get("sha256") or "")
        if not sha or sha in existing_shas:
            continue
        raw_text = str(ch.get("text") or "").strip()
        if not raw_text:
            continue
        row = DceChunk(
            id=uuid.uuid4(),
            tenant_id=tid,
            portal_id=int(portal_id),
            file_name=str(ch.get("file_name") or "Document")[:255],
            page=max(1, int(ch.get("page") or 1)),
            chunk_idx=max(0, int(ch.get("chunk_idx") or 0)),
            text=raw_text,
            language=str(ch.get("language") or "fr")[:16],
            ocr_confidence=float(ch.get("ocr_confidence") if ch.get("ocr_confidence") is not None else 1.0),
            needs_vision_fallback=bool(ch.get("needs_vision_fallback", False)),
            source_trust=str(ch.get("source_trust") or "tenant_browser_upload")[:32],
            tsv=None if is_pg else raw_text.lower(),
            embedding=ch.get("embedding"),
            sha256=sha[:64],
        )
        session.add(row)
        existing_shas.add(sha)
        inserted += 1

    if inserted:
        await session.flush()
        if is_pg:
            await session.execute(
                sa_text(
                    """
                    UPDATE dce_chunks
                    SET tsv = to_tsvector('simple', coalesce(file_name, '') || ' ' || coalesce(text, ''))
                    WHERE tenant_id = :tid AND portal_id = :pid AND tsv IS NULL
                    """
                ),
                {"tid": str(tid), "pid": int(portal_id)},
            )
            try:
                await embed_missing_dce_chunks(
                    session,
                    tenant_id=tid,
                    portal_id=int(portal_id),
                    limit=max(64, inserted),
                    batch_size=32,
                    auto_commit=False,
                )
            except Exception as emb_exc:
                logger.debug("Auto-embedding new DCE chunks skipped: %s", type(emb_exc).__name__)
    return inserted


async def index_cached_tender_into_dce_chunks(
    session: AsyncSession,
    *,
    portal_id: int,
    tenant_id: Optional[Any] = None,
    max_chunks: int = 250,
    auto_commit: bool = True,
) -> int:
    """Read extracted text from `data/attachments/tender_{portal_id}.zip` and upsert+embed into `dce_chunks`.

    Shared single source of truth called by:
    - `schedule_background_attachment_extraction()` (automatic on UI open / upload)
    - `scripts/index_cached_attachments.py` (disk backfill, zero portal traffic)
    - `scripts/prefetch_active_bdc_pdfs.py` (WAF-polite active BDC pre-fetch)
    """
    import asyncio
    from src.engine.agent.tools import _read_offer_documents_sync
    from src.models.tenant import DEFAULT_TENANT_ID

    tid = _to_uuid(tenant_id if tenant_id is not None else DEFAULT_TENANT_ID)
    res = await asyncio.to_thread(_read_offer_documents_sync, int(portal_id), str(tid), "", max_chunks)
    if res.get("status") != "ok":
        return 0
    raw_chunks: List[Dict[str, Any]] = []
    per_page: Dict[tuple[str, int], int] = {}
    for m in res.get("matches") or []:
        raw_text = re.sub(r"</?untrusted_dce[^>]*>", "", str(m.get("content") or "")).strip()
        if not raw_text:
            continue
        fname = str(m.get("file_name") or "Document")
        page = max(1, int(m.get("page") or 1))
        cidx = per_page.get((fname, page), 0)
        per_page[(fname, page)] = cidx + 1
        raw_chunks.append({
            "file_name": fname,
            "page": page,
            "chunk_idx": cidx,
            "sha256": hashlib.sha256(
                f"{int(portal_id)}|{fname}|{page}|{cidx}|{raw_text}".encode("utf-8")
            ).hexdigest(),
            "source_trust": m.get("source_trust") or "tenant_browser_upload",
            "language": m.get("language") or "fr",
            "ocr_confidence": m.get("ocr_confidence") if m.get("ocr_confidence") is not None else 1.0,
            "needs_vision_fallback": bool(m.get("needs_vision_fallback", False)),
            "text": raw_text,
        })
    if not raw_chunks:
        return 0
    inserted = await upsert_dce_chunks(session, tenant_id=tid, portal_id=int(portal_id), chunks=raw_chunks)
    if auto_commit and inserted:
        await session.commit()
    return inserted


async def get_indexed_dce_chunks(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
) -> List[Dict[str, Any]]:
    tid = _to_uuid(tenant_id)
    stmt = (
        select(DceChunk)
        .where(DceChunk.tenant_id == tid, DceChunk.portal_id == int(portal_id))
        .order_by(DceChunk.file_name.asc(), DceChunk.page.asc(), DceChunk.chunk_idx.asc())
    )
    rows = (await session.execute(stmt)).scalars().all()
    if rows:
        return [_chunk_row_to_dict(r) for r in rows]
    # Disk OCR fallback when PostgreSQL dce_chunks has not been backfilled yet for this offer.
    try:
        import asyncio
        import re
        from src.engine.agent.tools import _read_offer_documents_sync

        # Exhaustive disk OCR fallback (Blueprint v3 C-2: removed legacy 24-chunk truncation cap)
        res = await asyncio.to_thread(_read_offer_documents_sync, int(portal_id), str(tid), "", 250)
        fallback: List[Dict[str, Any]] = []
        per_page: Dict[tuple[str, int], int] = {}
        for m in res.get("matches") or []:
            raw_text = re.sub(r"</?untrusted_dce[^>]*>", "", str(m.get("content") or "")).strip()
            if not raw_text:
                continue
            fname = str(m.get("file_name") or "Document")
            page = max(1, int(m.get("page") or 1))
            cidx = per_page.get((fname, page), 0)
            per_page[(fname, page)] = cidx + 1
            fallback.append({
                "id": f"disk:{portal_id}:{fname}:{page}:{cidx}",
                "portal_id": int(portal_id),
                "file_name": fname,
                "page": page,
                "chunk_idx": cidx,
                "text": raw_text,
                "language": str(m.get("language") or "fr"),
                "ocr_confidence": float(m.get("ocr_confidence") if m.get("ocr_confidence") is not None else 1.0),
                "needs_vision_fallback": bool(m.get("needs_vision_fallback", False)),
                "source_trust": str(m.get("source_trust") or "tenant_browser_upload"),
            })
        return fallback
    except Exception:
        return []


async def has_embedded_dce_chunks(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
) -> bool:
    """Fast check whether any `dce_chunks` row for (tenant_id, portal_id) has a 768-dim vector."""
    if not _is_postgres(session):
        return False
    tid = _to_uuid(tenant_id)
    try:
        hit = (
            await session.execute(
                sa_text(
                    "SELECT 1 FROM dce_chunks WHERE tenant_id = :tid AND portal_id = :pid AND embedding IS NOT NULL LIMIT 1"
                ),
                {"tid": str(tid), "pid": int(portal_id)},
            )
        ).scalar_one_or_none()
        return hit is not None
    except Exception:
        return False


async def embed_missing_dce_chunks(
    session: AsyncSession,
    *,
    tenant_id: Optional[Any] = None,
    portal_id: Optional[int] = None,
    limit: int = 128,
    batch_size: int = 32,
    auto_commit: bool = True,
) -> int:
    """Backfill 768-dim L2-normalized vectors for un-embedded `dce_chunks` rows (Postgres only)."""
    if not _is_postgres(session):
        return 0
    from src.engine.embeddings import EMBEDDING_DIM, embed_texts_async, format_pgvector_literal

    clauses = ["embedding IS NULL", "length(coalesce(text, '')) > 0"]
    params: Dict[str, Any] = {"lim": max(1, min(1000, int(limit)))}
    if tenant_id is not None:
        clauses.append("tenant_id = :tid")
        params["tid"] = str(_to_uuid(tenant_id))
    if portal_id is not None:
        clauses.append("portal_id = :pid")
        params["pid"] = int(portal_id)

    rows = (
        await session.execute(
            sa_text(
                f"SELECT id, file_name, text FROM dce_chunks WHERE {' AND '.join(clauses)} ORDER BY id LIMIT :lim"
            ),
            params,
        )
    ).mappings().all()
    if not rows:
        return 0

    updated = 0
    step = max(1, min(64, int(batch_size)))
    for i in range(0, len(rows), step):
        batch = rows[i : i + step]
        texts = [f"{r['file_name'] or ''}: {str(r['text'] or '')[:1100]}" for r in batch]
        vecs = await embed_texts_async(texts, task_type="RETRIEVAL_DOCUMENT", dim=EMBEDDING_DIM)
        for r, vec in zip(batch, vecs):
            await session.execute(
                sa_text("UPDATE dce_chunks SET embedding = CAST(:vec AS vector) WHERE id = :id"),
                {"vec": format_pgvector_literal(vec), "id": r["id"]},
            )
            updated += 1
        if auto_commit:
            await session.commit()
    return updated


async def search_indexed_dce_chunks(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    query: str,
    top_k: int = 5,
    query_embedding: Optional[Sequence[float]] = None,
    wrap_untrusted: bool = True,
) -> Dict[str, Any]:
    """Query persistent `dce_chunks` with SQL full-text + optional pgvector hybrid scoring."""
    tid = _to_uuid(tenant_id)
    eff_k = max(1, min(8, int(top_k or 5)))
    q = (query or "").strip()

    all_chunks = await get_indexed_dce_chunks(session, tenant_id=tid, portal_id=portal_id)
    if not all_chunks:
        return {"indexed_count": 0, "matches": [], "search_mode": "empty"}

    is_pg = _is_postgres(session)
    if is_pg and q:
        try:
            expanded = expand_query_terms(q)
            ts_query = build_pg_tsquery(q, expanded)
            if ts_query:
                if query_embedding is not None:
                    vec_lit = "[" + ",".join(f"{float(x):.6f}" for x in query_embedding) + "]"
                    sql = sa_text(
                        """
                        SELECT file_name, page, chunk_idx, sha256, source_trust, language,
                               ocr_confidence, needs_vision_fallback, text,
                               (0.6 * coalesce(ts_rank_cd(tsv, to_tsquery('simple', :tsq)), 0.0)
                                + 0.4 * CASE WHEN embedding IS NOT NULL
                                             THEN GREATEST(0.0, 1.0 - (embedding <=> CAST(:vec AS vector)))
                                             ELSE 0.0 END) AS score
                        FROM dce_chunks
                        WHERE tenant_id = :tid AND portal_id = :pid
                          AND (tsv @@ to_tsquery('simple', :tsq) OR embedding IS NOT NULL)
                        ORDER BY score DESC
                        LIMIT :lim
                        """
                    )
                    rows = (
                        await session.execute(
                            sql, {"tid": str(tid), "pid": int(portal_id), "tsq": ts_query, "vec": vec_lit, "lim": eff_k}
                        )
                    ).mappings().all()
                    mode = "pg_hybrid_fts_vector"
                else:
                    sql = sa_text(
                        """
                        SELECT file_name, page, chunk_idx, sha256, source_trust, language,
                               ocr_confidence, needs_vision_fallback, text,
                               coalesce(ts_rank_cd(tsv, to_tsquery('simple', :tsq)), 0.0) AS score
                        FROM dce_chunks
                        WHERE tenant_id = :tid AND portal_id = :pid
                          AND tsv @@ to_tsquery('simple', :tsq)
                        ORDER BY score DESC
                        LIMIT :lim
                        """
                    )
                    rows = (
                        await session.execute(
                            sql, {"tid": str(tid), "pid": int(portal_id), "tsq": ts_query, "lim": eff_k}
                        )
                    ).mappings().all()
                    mode = "pg_fts"

                if rows:
                    matches: List[Dict[str, Any]] = []
                    for r in rows:
                        cid = f"{portal_id}_p{r['page']}_c{r['chunk_idx']}_{str(r['sha256'])[:8]}"
                        body = (
                            wrap_untrusted_dce(
                                r["text"],
                                chunk_id=cid,
                                file_name=r["file_name"],
                                page=int(r["page"]),
                                sha256=str(r["sha256"]),
                            )
                            if wrap_untrusted
                            else r["text"]
                        )
                        matches.append({
                            "chunk_id": cid,
                            "file_name": r["file_name"],
                            "page": int(r["page"]),
                            "source_trust": r["source_trust"],
                            "language": r["language"],
                            "ocr_confidence": float(r["ocr_confidence"]),
                            "needs_vision_fallback": bool(r["needs_vision_fallback"]),
                            "score": round(float(r["score"] or 0.0), 4),
                            "content": body,
                        })
                    return {"indexed_count": len(all_chunks), "matches": matches, "search_mode": mode}
        except Exception as exc:
            logger.warning("PG hybrid DCE search fell back to lexical search: %s", type(exc).__name__)

    matches = (
        search_tenant_dce_chunks(
            all_chunks,
            tenant_id=str(tid),
            query=q,
            top_k=eff_k,
            wrap_untrusted=wrap_untrusted,
        )
        if q
        else []
    )
    return {"indexed_count": len(all_chunks), "matches": matches, "search_mode": "lexical_index"}


def extract_and_validate_requirements(
    raw_rows: Sequence[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], int]:
    """Validate strict requirements schema; drop ANY row lacking `source_file` or `source_page`."""
    valid: List[Dict[str, Any]] = []
    dropped = 0
    for idx, row in enumerate(raw_rows or [], start=1):
        if not isinstance(row, dict):
            dropped += 1
            continue
        source_file = str(row.get("source_file") or "").strip()
        raw_page = row.get("source_page")
        try:
            source_page = int(raw_page)
        except (TypeError, ValueError):
            source_page = 0
        req_text = str(row.get("text") or "").strip()

        if not source_file or source_page < 1 or not req_text:
            dropped += 1
            continue

        req_class = str(row.get("class") or row.get("req_class") or "mandatory").strip().lower()
        if req_class not in VALID_REQ_CLASSES:
            req_class = "mandatory"

        status = str(row.get("status") or "unknown").strip().lower()
        if status not in VALID_REQ_STATUSES:
            status = "unknown"

        req_id = str(row.get("req_id") or f"REQ-{idx:03d}").strip()[:64]
        valid.append({
            "req_id": req_id,
            "text": req_text[:1000],
            "class": req_class,
            "source_file": source_file[:255],
            "source_page": source_page,
            "status": status,
            "evidence_ref": str(row.get("evidence_ref")).strip()[:512] if row.get("evidence_ref") else None,
        })
    return valid, dropped


def _deterministic_extract_requirements(chunks: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Fallback deterministic extractor when no LLM extractor callback is supplied."""
    found: List[Dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for ch in chunks:
        text = str(ch.get("text") or "")
        fname = str(ch.get("file_name") or "").strip()
        page = int(ch.get("page") or 0)
        if not fname or page < 1:
            continue
        for req_class, label, pat in _CLAUSE_PATTERNS:
            m = pat.search(text)
            if not m:
                continue
            key = (fname, label)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            start = max(0, m.start() - 60)
            end = min(len(text), m.end() + 140)
            snippet = " ".join(text[start:end].split())
            found.append({
                "req_id": f"REQ-{len(found) + 1:03d}",
                "text": f"{label} — {snippet}",
                "class": req_class,
                "source_file": fname,
                "source_page": page,
                "status": "to_prove" if req_class in ("eliminatory", "mandatory") else "unknown",
                "evidence_ref": f"{fname}:p{page}",
            })
    return found


def _req_row_to_dict(row: DossierRequirement) -> Dict[str, Any]:
    return {
        "req_id": row.req_id,
        "text": row.text,
        "class": row.req_class,
        "source_file": row.source_file,
        "source_page": int(row.source_page),
        "status": row.status,
        "evidence_ref": row.evidence_ref,
        "created_run": row.created_run,
        "dce_sha256": row.dce_sha256,
    }


async def build_requirements_matrix_cached(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    chunks: Optional[Sequence[Dict[str, Any]]] = None,
    extractor_fn: Optional[Callable[[Sequence[Dict[str, Any]]], Awaitable[Sequence[Dict[str, Any]]]]] = None,
    force_rerun: bool = False,
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build or reuse cached `dossier_requirements` matrix keyed by aggregate DCE SHA-256."""
    tid = _to_uuid(tenant_id)
    pid = int(portal_id)
    eff_chunks = list(chunks) if chunks is not None else await get_indexed_dce_chunks(session, tenant_id=tid, portal_id=pid)

    if not eff_chunks:
        return {
            "status": "empty",
            "portal_id": pid,
            "credits_charged": 0,
            "dce_sha256": "",
            "dropped_count": 0,
            "rows": [],
            "message": "Aucune pièce DCE indexée pour l'instant — relancez l'OCR puis réessayez.",
        }

    dce_sha = compute_dce_aggregate_sha(eff_chunks)
    if not force_rerun:
        existing_rows = (
            await session.execute(
                select(DossierRequirement)
                .where(
                    DossierRequirement.tenant_id == tid,
                    DossierRequirement.portal_id == pid,
                    DossierRequirement.dce_sha256 == dce_sha,
                )
                .order_by(DossierRequirement.req_id.asc())
            )
        ).scalars().all()
        if existing_rows:
            return {
                "status": "cached",
                "portal_id": pid,
                "credits_charged": 0,
                "dce_sha256": dce_sha,
                "dropped_count": 0,
                "rows": [_req_row_to_dict(r) for r in existing_rows],
            }

    raw_rows = await extractor_fn(eff_chunks) if extractor_fn is not None else _deterministic_extract_requirements(eff_chunks)
    valid_rows, dropped = extract_and_validate_requirements(raw_rows)

    await session.execute(
        delete(DossierRequirement).where(
            DossierRequirement.tenant_id == tid,
            DossierRequirement.portal_id == pid,
        )
    )
    created_run = run_id or f"req_{uuid.uuid4().hex[:12]}"
    saved: List[DossierRequirement] = []
    for item in valid_rows:
        row = DossierRequirement(
            id=uuid.uuid4(),
            tenant_id=tid,
            portal_id=pid,
            req_id=item["req_id"],
            text=item["text"],
            req_class=item["class"],
            source_file=item["source_file"],
            source_page=item["source_page"],
            status=item["status"],
            evidence_ref=item["evidence_ref"],
            created_run=created_run,
            dce_sha256=dce_sha,
        )
        session.add(row)
        saved.append(row)
    await session.flush()

    return {
        "status": "built",
        "portal_id": pid,
        "credits_charged": AGENT_CREDIT_COSTS["requirements_matrix"],
        "dce_sha256": dce_sha,
        "dropped_count": dropped,
        "created_run": created_run,
        "rows": [_req_row_to_dict(r) for r in saved],
    }


def _extract_normalized_dates(text: str) -> List[str]:
    dates: List[str] = []
    for y, m, d in _DATE_ISO_RE.findall(text or ""):
        iso = f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
        if iso not in dates:
            dates.append(iso)
    for d, m, y in _DATE_FR_RE.findall(text or ""):
        iso = f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
        if iso not in dates:
            dates.append(iso)
    return dates


def _normalize_deadline_value(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    dates = _extract_normalized_dates(str(val))
    return dates[0] if dates else None


async def detect_dce_conflicts(
    *,
    portal_id: int,
    chunks: Sequence[Dict[str, Any]],
    tender_deadline: Any = None,
    change_logs: Optional[Sequence[Dict[str, Any]]] = None,
    line_items: Optional[Sequence[Dict[str, Any]]] = None,
    llm_conflict_fn: Optional[Callable[[Sequence[Dict[str, Any]]], Awaitable[Sequence[Dict[str, Any]]]]] = None,
) -> Dict[str, Any]:
    """Deterministic-first DCE conflict detector returning severity + two citations per item."""
    conflicts: List[Dict[str, Any]] = []

    avis_date = _normalize_deadline_value(tender_deadline)
    # 1. Deadline mismatch: avis deadline vs change log
    for cl in change_logs or []:
        field_name = str(cl.get("field_name") or "").lower()
        if field_name not in _DEADLINE_FIELD_NAMES:
            continue
        new_d = _normalize_deadline_value(cl.get("new_value"))
        old_d = _normalize_deadline_value(cl.get("old_value"))
        if avis_date and new_d and new_d != avis_date:
            conflicts.append({
                "id": f"CONF-{len(conflicts) + 1:02d}",
                "kind": "deadline_mismatch",
                "severity": "high",
                "summary": f"Date limite divergente : fiche offre ({avis_date}) vs journal de modification ({new_d}).",
                "citation_a": {"source": f"fiche_offre:{portal_id}", "value": avis_date},
                "citation_b": {"source": f"change_log:{field_name}", "value": new_d},
            })
        elif old_d and new_d and old_d != new_d:
            conflicts.append({
                "id": f"CONF-{len(conflicts) + 1:02d}",
                "kind": "deadline_changed",
                "severity": "medium",
                "summary": f"Prorogation/modification détectée : {old_d} → {new_d}.",
                "citation_a": {"source": f"change_log:{field_name}:old", "value": old_d},
                "citation_b": {"source": f"change_log:{field_name}:new", "value": new_d},
            })

    # 2. Quantity mismatch: structured bordereau vs DCE text
    bpde_qty_by_line: Dict[int, float] = {}
    for li in line_items or []:
        try:
            ln = int(li.get("line_no") or li.get("num") or 0)
            q = float(li.get("quantity") if li.get("quantity") is not None else li.get("qty"))
        except (TypeError, ValueError):
            continue
        if ln > 0:
            bpde_qty_by_line[ln] = q

    for ch in chunks:
        txt = str(ch.get("text") or "")
        fname = str(ch.get("file_name") or "Document")
        page = int(ch.get("page") or 1)
        for m in _QTY_LINE_RE.finditer(txt):
            ln = int(m.group(1))
            doc_q = float(m.group(2).replace(",", "."))
            bpde_q = bpde_qty_by_line.get(ln)
            if bpde_q is not None and abs(doc_q - bpde_q) > 1e-6:
                conflicts.append({
                    "id": f"CONF-{len(conflicts) + 1:02d}",
                    "kind": "quantity_mismatch",
                    "severity": "high",
                    "summary": f"Quantité divergente ligne {ln} : bordereau ({bpde_q:g}) vs {fname} p.{page} ({doc_q:g}).",
                    "citation_a": {"source": f"bpde:{portal_id}:L{ln}", "value": f"{bpde_q:g}"},
                    "citation_b": {"source": f"{fname}:p{page}", "value": f"{doc_q:g}"},
                })

    # 3. FR vs AR date mismatch across chunks
    fr_dates: Dict[str, str] = {}
    ar_dates: Dict[str, str] = {}
    for ch in chunks:
        lang = str(ch.get("language") or "fr")
        cite = f"{ch.get('file_name', 'Document')}:p{int(ch.get('page') or 1)}"
        for d in _extract_normalized_dates(str(ch.get("text") or "")):
            if lang == "ar" and d not in ar_dates:
                ar_dates[d] = cite
            elif lang == "fr" and d not in fr_dates:
                fr_dates[d] = cite

    if fr_dates and ar_dates:
        only_fr = sorted(set(fr_dates) - set(ar_dates))
        only_ar = sorted(set(ar_dates) - set(fr_dates))
        if only_fr and only_ar:
            conflicts.append({
                "id": f"CONF-{len(conflicts) + 1:02d}",
                "kind": "fr_ar_date_mismatch",
                "severity": "medium",
                "summary": f"Dates différentes entre la version FR ({only_fr[0]}) et la version AR ({only_ar[0]}).",
                "citation_a": {"source": fr_dates[only_fr[0]], "value": only_fr[0]},
                "citation_b": {"source": ar_dates[only_ar[0]], "value": only_ar[0]},
            })

    # 4. Optional LLM semantic clause conflict pass (keep only items with 2 citations)
    if llm_conflict_fn is not None and chunks:
        try:
            llm_items = await llm_conflict_fn(chunks)
            for item in llm_items or []:
                if not isinstance(item, dict):
                    continue
                if not item.get("citation_a") or not item.get("citation_b"):
                    continue
                conflicts.append({
                    "id": f"CONF-{len(conflicts) + 1:02d}",
                    "kind": str(item.get("kind") or "clause_conflict"),
                    "severity": str(item.get("severity") or "medium"),
                    "summary": str(item.get("summary") or "")[:400],
                    "citation_a": item["citation_a"],
                    "citation_b": item["citation_b"],
                })
        except Exception as exc:
            logger.warning("LLM conflict detection failed for portal_id=%s: %s", portal_id, type(exc).__name__)

    return {
        "portal_id": int(portal_id),
        "conflict_count": len(conflicts),
        "conflicts": conflicts,
        "checked_chunks": len(chunks),
    }


def suggest_decision(
    *,
    portal_id: int,
    requirements: Sequence[Dict[str, Any]] = (),
    conflicts: Sequence[Dict[str, Any]] = (),
    eligibility: Optional[Dict[str, Any]] = None,
    validator: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Read-only Tier 0 decision recommendation (`go` | `à étudier` | `no-go`).

    NEVER mutates the tender decision bar.
    """
    reasons: List[str] = []
    blockers = 0
    warnings = 0

    elig = eligibility or {}
    profile_fit = str(elig.get("profile_fit") or "").lower()
    if profile_fit in ("no", "non", "false", "mismatch"):
        blockers += 1
        reasons.append("Inadéquation avec le profil métier actif.")
    reg_risk = str(elig.get("regulatory_risk") or "").lower()
    if reg_risk in ("high", "eleve", "élevé"):
        warnings += 1
        reasons.append("Risque réglementaire élevé (agrément ou habilitation à vérifier).")

    high_conf = [c for c in conflicts if str(c.get("severity") or "").lower() == "high"]
    if high_conf:
        blockers += 1
        reasons.append(f"{len(high_conf)} contradiction(s) critique(s) détectée(s) dans le DCE.")
    elif conflicts:
        warnings += 1
        reasons.append(f"{len(conflicts)} écart(s) documentaire(s) mineur(s) à vérifier.")

    elim_missing = [
        r for r in requirements
        if r.get("class") == "eliminatory" and r.get("status") in ("missing", "to_prove")
    ]
    if elim_missing:
        warnings += 1
        reasons.append(f"{len(elim_missing)} exigence(s) éliminatoire(s) à prouver avant dépôt.")

    val = validator or {}
    if val.get("critical_gaps"):
        warnings += 1
        reasons.append("Le contrôleur relève des pièces critiques manquantes.")

    if not requirements and not conflicts and not elig and not val:
        verdict = "à étudier"
        confidence = "low"
        reasons.append("Matrice et pièces encore incomplètes : lancez l'analyse pour confirmer.")
    elif blockers > 0:
        verdict = "no-go"
        confidence = "high" if requirements else "medium"
    elif warnings > 0:
        verdict = "à étudier"
        confidence = "medium"
    else:
        verdict = "go"
        confidence = "high" if requirements else "medium"
        reasons.append("Aucun blocage détecté sur les exigences et contradictions analysées.")

    return {
        "portal_id": int(portal_id),
        "verdict": verdict,
        "confidence": confidence,
        "top_reasons": reasons[:3],
        "decision_bar_mutated": False,
    }
