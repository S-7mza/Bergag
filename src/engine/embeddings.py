"""Semantic embedding & pgvector HNSW hybrid retrieval helpers for public offers and awards.

Design invariants:
- ONLY embed public procurement data (`tenders`, `awards` metadata + public BPDE designations).
  Never embed tenant-private costs, margins, CVs, or unverified tenant-uploaded files.
- Use `gemini-embedding-001` with `output_dimensionality=768` (Matryoshka) + explicit L2
  normalization so cosine distance `<=>` is exact.
- Never transfer `embedding` vectors on normal ORM `select(Tender)` page loads; query them
  only inside dedicated vector-search SQL with nested savepoint isolation so missing DDL or
  missing API keys fall back cleanly to lexical matching.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.settings import settings

logger = logging.getLogger(__name__)

EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIM = 768
HYBRID_LEXICAL_WEIGHT = 0.45
HYBRID_VECTOR_WEIGHT = 0.55
QUERY_EMBED_CACHE_TTL_SECONDS = 86400

_CLIENT_LOCK = threading.Lock()
_CLIENT_CACHE: Dict[str, Any] = {}


def _get_genai_client(api_key: str) -> Any:
    """Thread-safe process-level singleton `genai.Client` keyed by API key."""
    key = (api_key or "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY non configurée.")
    client = _CLIENT_CACHE.get(key)
    if client is not None:
        return client
    with _CLIENT_LOCK:
        client = _CLIENT_CACHE.get(key)
        if client is None:
            from google import genai

            client = genai.Client(api_key=key)
            _CLIENT_CACHE[key] = client
    return client


def _query_cache_key(query: str, *, model: str, dim: int, task_type: str) -> str:
    norm = " ".join(str(query or "").strip().lower().split())
    digest = hashlib.sha256(f"{model}|{dim}|{task_type}|{norm}".encode("utf-8")).hexdigest()[:32]
    return f"bergag:qemb:{model}:{dim}:{digest}"


@asynccontextmanager
async def _maybe_savepoint(session: AsyncSession):
    begin_fn = getattr(session, "begin_nested", None)
    if begin_fn is not None and isinstance(session, AsyncSession):
        async with begin_fn():
            yield
    else:
        yield


def normalize_l2(vec: Sequence[float]) -> List[float]:
    """Return L2-normalized float list (unit norm for Matryoshka 768-dim cosine search)."""
    vals = [float(x) for x in vec]
    norm = math.sqrt(sum(v * v for v in vals))
    if norm <= 0.0 or not math.isfinite(norm):
        return vals
    return [v / norm for v in vals]


def format_pgvector_literal(vec: Sequence[float]) -> str:
    """Serialize float sequence as pgvector text literal '[0.1,-0.2,...]'."""
    return "[" + ",".join(f"{float(v):.6f}" for v in vec) + "]"


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Pure-Python cosine similarity in [-1.0, 1.0] (used in unit tests & in-memory scoring)."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(float(x) * float(y) for x, y in zip(a, b))
    na = math.sqrt(sum(float(x) * float(x) for x in a))
    nb = math.sqrt(sum(float(y) * float(y) for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (na * nb)))


def hybrid_score(lexical_pct: float, cosine_sim: Optional[float]) -> float:
    """Fuse lexical AwardSimilarityEngine score (0..100) with pgvector cosine similarity (-1..1)."""
    lex = max(0.0, min(100.0, float(lexical_pct or 0.0)))
    if cosine_sim is None:
        return round(lex, 1)
    sem_pct = max(0.0, min(100.0, float(cosine_sim) * 100.0))
    return round(max(0.0, min(100.0, HYBRID_LEXICAL_WEIGHT * lex + HYBRID_VECTOR_WEIGHT * sem_pct)), 1)


def build_tender_embed_text(
    *,
    title: str,
    category: Optional[str] = None,
    prestation_type: Optional[str] = None,
    line_item_titles: Optional[Sequence[str]] = None,
) -> str:
    """Build clean canonical public text for Tender embedding (excludes buyer/city noise)."""
    parts: List[str] = []
    if category:
        parts.append(str(category).strip())
    if prestation_type:
        parts.append(str(prestation_type).strip())
    if title:
        parts.append(str(title).strip())
    if line_item_titles:
        items = [str(x).strip() for x in line_item_titles[:6] if str(x).strip()]
        if items:
            parts.append("Articles: " + "; ".join(items))
    return " | ".join(p for p in parts if p)[:1200]


def build_award_embed_text(
    *,
    title_raw: str,
    sector_slug: Optional[str] = None,
    legal_nature_code: Optional[str] = None,
) -> str:
    """Build clean canonical public text for Award embedding."""
    parts: List[str] = []
    if sector_slug:
        parts.append(str(sector_slug).strip().replace("_", " "))
    if legal_nature_code:
        parts.append(str(legal_nature_code).strip().replace("_", " "))
    if title_raw:
        parts.append(str(title_raw).strip())
    return " | ".join(p for p in parts if p)[:1200]


def embed_texts_sync(
    texts: Sequence[str],
    *,
    task_type: str = "RETRIEVAL_DOCUMENT",
    api_key: Optional[str] = None,
    model: str = EMBEDDING_MODEL,
    dim: int = EMBEDDING_DIM,
) -> List[List[float]]:
    """Call Google GenAI `embed_content` synchronously and return L2-normalized 768-dim vectors."""
    clean = [str(t or "").strip()[:1200] or " " for t in texts]
    if not clean:
        return []
    key = (api_key or settings.gemini_api_key or "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY non configurée.")

    from google.genai import types

    client = _get_genai_client(key)
    last_exc: Optional[Exception] = None
    response = None
    for attempt in range(3):
        try:
            response = client.models.embed_content(
                model=model,
                contents=clean,
                config=types.EmbedContentConfig(
                    task_type=task_type,
                    output_dimensionality=dim,
                ),
            )
            break
        except Exception as exc:
            last_exc = exc
            ename = type(exc).__name__
            emsg = str(exc).lower()
            transient = any(
                k in ename.lower() or k in emsg
                for k in ("remoteprotocol", "timeout", "temporar", "429", "500", "502", "503", "504", "connection", "closed")
            )
            if not transient or attempt == 2:
                raise
            time.sleep(1.5 * (2 ** attempt))
    if response is None and last_exc is not None:
        raise last_exc
    out: List[List[float]] = []
    for emb in response.embeddings or []:
        vals = list(emb.values or [])
        if len(vals) != dim:
            raise ValueError(f"Expected {dim}-dim embedding, got {len(vals)}")
        out.append(normalize_l2(vals))
    if len(out) != len(clean):
        raise ValueError(f"Expected {len(clean)} embeddings, got {len(out)}")
    return out


async def embed_texts_async(
    texts: Sequence[str],
    *,
    task_type: str = "RETRIEVAL_DOCUMENT",
    api_key: Optional[str] = None,
    model: str = EMBEDDING_MODEL,
    dim: int = EMBEDDING_DIM,
) -> List[List[float]]:
    """Non-blocking wrapper around `embed_texts_sync` for FastAPI/async SQLAlchemy paths."""
    return await asyncio.to_thread(
        embed_texts_sync,
        texts,
        task_type=task_type,
        api_key=api_key,
        model=model,
        dim=dim,
    )


async def embed_query_cached_async(
    query: str,
    *,
    task_type: str = "RETRIEVAL_QUERY",
    api_key: Optional[str] = None,
    model: str = EMBEDDING_MODEL,
    dim: int = EMBEDDING_DIM,
    ttl_seconds: int = QUERY_EMBED_CACHE_TTL_SECONDS,
) -> Optional[List[float]]:
    """Embed one search query with Redis SHA-256 caching (24h TTL) and graceful fallback."""
    cleaned = str(query or "").strip()
    if not cleaned:
        return None
    cache_key = _query_cache_key(cleaned, model=model, dim=dim, task_type=task_type)
    redis_client = None
    if api_key is None:
        try:
            from src.core.redis_bus import get_redis_client

            redis_client = await get_redis_client()
            if redis_client is not None:
                raw = await redis_client.get(cache_key)
                if raw:
                    cached = json.loads(raw)
                    if isinstance(cached, list) and len(cached) == dim:
                        await redis_client.aclose()
                        return [float(x) for x in cached]
        except Exception:
            if redis_client is not None:
                try:
                    await redis_client.aclose()
                except Exception:
                    pass
            redis_client = None

    try:
        vecs = await embed_texts_async(
            [cleaned],
            task_type=task_type,
            api_key=api_key,
            model=model,
            dim=dim,
        )
        vec = vecs[0] if vecs else None
        if vec is not None and redis_client is not None:
            try:
                await redis_client.set(cache_key, json.dumps([round(float(v), 6) for v in vec]), ex=max(60, int(ttl_seconds)))
            except Exception:
                pass
        return vec
    finally:
        if redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception:
                pass


async def fetch_stored_tender_embedding(
    session: AsyncSession,
    portal_id: int,
) -> Optional[List[float]]:
    """Read stored 768-dim vector for a Tender (returns None if missing or DDL not migrated)."""
    try:
        async with _maybe_savepoint(session):
            row = (
                await session.execute(
                    text("SELECT embedding::text FROM tenders WHERE portal_id = :pid AND embedding IS NOT NULL LIMIT 1"),
                    {"pid": int(portal_id)},
                )
            ).first()
        if not row or not row[0]:
            return None
        raw = str(row[0]).strip().strip("[]")
        if not raw:
            return None
        vals = [float(x) for x in raw.split(",")]
        return vals if len(vals) == EMBEDDING_DIM else None
    except Exception:
        return None


async def vector_search_awards(
    session: AsyncSession,
    query_vec: Sequence[float],
    *,
    source_type: Optional[str] = None,
    min_cosine: float = 0.45,
    limit: int = 40,
) -> List[Tuple[str, float]]:
    """Return list of `(award_id_str, cosine_sim)` ordered by cosine similarity descending.

    Returns `[]` gracefully if migration `034` isn't applied yet or on non-PostgreSQL engines.
    """
    if len(query_vec) != EMBEDDING_DIM:
        return []
    qvec_lit = format_pgvector_literal(normalize_l2(query_vec))
    clauses = [
        "status = 'Attribué'",
        "embedding IS NOT NULL",
    ]
    params: Dict[str, Any] = {
        "qvec": qvec_lit,
        "lim": int(limit),
    }
    if source_type == "ao":
        clauses.append("(compound_ref_key ILIKE 'AO:%' OR amount_ttc >= 150000)")
    elif source_type == "bdc":
        clauses.append("amount_ttc > 0")
    where_sql = " AND ".join(clauses)
    sql = text(
        f"""
        SELECT id::text AS award_id,
               (1.0 - (embedding <=> CAST(:qvec AS vector))) AS cosine_sim
        FROM awards
        WHERE {where_sql}
        ORDER BY embedding <=> CAST(:qvec AS vector) ASC
        LIMIT :lim
        """
    )
    try:
        async with _maybe_savepoint(session):
            rows = (await session.execute(sql, params)).all()
        return [
            (str(r[0]), round(float(r[1]), 4))
            for r in rows
            if r[0] is not None and r[1] is not None and float(r[1]) >= float(min_cosine)
        ]
    except Exception as exc:
        logger.debug("[Embeddings] vector_search_awards skipped (%s: %s)", type(exc).__name__, str(exc)[:160])
        return []


async def vector_search_active_tenders(
    session: AsyncSession,
    query_vec: Sequence[float],
    *,
    exclude_portal_id: Optional[int] = None,
    source_type: Optional[str] = None,
    now_utc: Optional[datetime] = None,
    min_cosine: float = 0.45,
    limit: int = 40,
) -> List[Tuple[int, float]]:
    """Return list of `(portal_id, cosine_sim)` for open tenders ordered by cosine similarity."""
    if len(query_vec) != EMBEDDING_DIM:
        return []
    qvec_lit = format_pgvector_literal(normalize_l2(query_vec))
    clauses = [
        "deadline_at >= :now_utc",
        "embedding IS NOT NULL",
        "LOWER(COALESCE(status, 'active')) NOT IN ('closed','clôturé','cloture','cancelled','annulé','annule','infructueux')",
    ]
    params: Dict[str, Any] = {
        "qvec": qvec_lit,
        "now_utc": now_utc or datetime.now(timezone.utc),
        "lim": int(limit),
    }
    if exclude_portal_id is not None:
        clauses.append("portal_id <> :excl_pid")
        params["excl_pid"] = int(exclude_portal_id)
    if source_type in ("bdc", "ao"):
        clauses.append("source_type = :stype")
        params["stype"] = source_type
    where_sql = " AND ".join(clauses)
    sql = text(
        f"""
        SELECT portal_id,
               (1.0 - (embedding <=> CAST(:qvec AS vector))) AS cosine_sim
        FROM tenders
        WHERE {where_sql}
        ORDER BY embedding <=> CAST(:qvec AS vector) ASC
        LIMIT :lim
        """
    )
    try:
        async with _maybe_savepoint(session):
            rows = (await session.execute(sql, params)).all()
        return [
            (int(r[0]), round(float(r[1]), 4))
            for r in rows
            if r[0] is not None and r[1] is not None and float(r[1]) >= float(min_cosine)
        ]
    except Exception as exc:
        logger.debug("[Embeddings] vector_search_active_tenders skipped (%s: %s)", type(exc).__name__, str(exc)[:160])
        return []


async def upsert_tender_embedding(
    session: AsyncSession,
    portal_id: int,
    vec: Sequence[float],
    *,
    model: str = EMBEDDING_MODEL,
) -> None:
    """Persist one tender's normalized embedding vector (PostgreSQL only)."""
    if len(vec) != EMBEDDING_DIM:
        raise ValueError(f"Expected {EMBEDDING_DIM}-dim vector, got {len(vec)}")
    await session.execute(
        text(
            """
            UPDATE tenders
            SET embedding = CAST(:vec AS vector),
                embedding_model = :model,
                embedded_at = :now_utc
            WHERE portal_id = :pid
            """
        ),
        {
            "vec": format_pgvector_literal(normalize_l2(vec)),
            "model": model,
            "now_utc": datetime.now(timezone.utc),
            "pid": int(portal_id),
        },
    )


async def upsert_award_embedding(
    session: AsyncSession,
    award_id: str,
    vec: Sequence[float],
    *,
    model: str = EMBEDDING_MODEL,
) -> None:
    """Persist one award's normalized embedding vector (PostgreSQL only)."""
    if len(vec) != EMBEDDING_DIM:
        raise ValueError(f"Expected {EMBEDDING_DIM}-dim vector, got {len(vec)}")
    await session.execute(
        text(
            """
            UPDATE awards
            SET embedding = CAST(:vec AS vector),
                embedding_model = :model,
                embedded_at = :now_utc
            WHERE id = CAST(:aid AS uuid)
            """
        ),
        {
            "vec": format_pgvector_literal(normalize_l2(vec)),
            "model": model,
            "now_utc": datetime.now(timezone.utc),
            "aid": str(award_id),
        },
    )


async def bulk_upsert_tender_embeddings(
    session: AsyncSession,
    items: Sequence[Tuple[int, Sequence[float]]],
    *,
    model: str = EMBEDDING_MODEL,
) -> int:
    """Persist a batch of tender vectors in a single PostgreSQL UNNEST UPDATE (fallback row-by-row)."""
    if not items:
        return 0
    pids: List[int] = []
    vec_lits: List[str] = []
    for pid, vec in items:
        if len(vec) != EMBEDDING_DIM:
            raise ValueError(f"Expected {EMBEDDING_DIM}-dim vector, got {len(vec)}")
        pids.append(int(pid))
        vec_lits.append(format_pgvector_literal(normalize_l2(vec)))
    now_utc = datetime.now(timezone.utc)
    bind = getattr(session, "bind", None)
    if bind is None:
        try:
            bind = session.get_bind()
        except Exception:
            bind = None
    is_pg = bool(bind is not None and getattr(getattr(bind, "dialect", None), "name", "") == "postgresql")
    if is_pg:
        await session.execute(
            text(
                """
                UPDATE tenders AS t
                SET embedding = CAST(v.vec AS vector),
                    embedding_model = :model,
                    embedded_at = :now_utc
                FROM unnest(CAST(:pids AS bigint[]), CAST(:vecs AS text[])) AS v(pid, vec)
                WHERE t.portal_id = v.pid
                """
            ),
            {"pids": pids, "vecs": vec_lits, "model": model, "now_utc": now_utc},
        )
        return len(pids)
    for pid, vec in items:
        await upsert_tender_embedding(session, int(pid), vec, model=model)
    return len(pids)


async def bulk_upsert_award_embeddings(
    session: AsyncSession,
    items: Sequence[Tuple[str, Sequence[float]]],
    *,
    model: str = EMBEDDING_MODEL,
) -> int:
    """Persist a batch of award vectors in a single PostgreSQL UNNEST UPDATE (fallback row-by-row)."""
    if not items:
        return 0
    aids: List[str] = []
    vec_lits: List[str] = []
    for aid, vec in items:
        if len(vec) != EMBEDDING_DIM:
            raise ValueError(f"Expected {EMBEDDING_DIM}-dim vector, got {len(vec)}")
        aids.append(str(aid))
        vec_lits.append(format_pgvector_literal(normalize_l2(vec)))
    now_utc = datetime.now(timezone.utc)
    bind = getattr(session, "bind", None)
    if bind is None:
        try:
            bind = session.get_bind()
        except Exception:
            bind = None
    is_pg = bool(bind is not None and getattr(getattr(bind, "dialect", None), "name", "") == "postgresql")
    if is_pg:
        await session.execute(
            text(
                """
                UPDATE awards AS a
                SET embedding = CAST(v.vec AS vector),
                    embedding_model = :model,
                    embedded_at = :now_utc
                FROM unnest(CAST(:aids AS uuid[]), CAST(:vecs AS text[])) AS v(aid, vec)
                WHERE a.id = v.aid
                """
            ),
            {"aids": aids, "vecs": vec_lits, "model": model, "now_utc": now_utc},
        )
        return len(aids)
    for aid, vec in items:
        await upsert_award_embedding(session, str(aid), vec, model=model)
    return len(aids)


async def embed_missing_offers_incremental(
    session_factory: Any,
    *,
    max_tenders: int = 128,
    max_awards: int = 128,
    batch_size: int = 64,
    award_source_category: Optional[str] = None,
    award_min_published_at: Optional[str] = None,
    award_priced_only: bool = False,
) -> Dict[str, Any]:
    """Incrementally embed newly ingested public tenders & awards where `embedding IS NULL`.

    Orders newest-first so freshly ingested hourly BDC/AO offers become semantically searchable
    immediately even while any historical backfill completes. Safe no-op when API key or
    pgvector DDL is missing.
    """
    if not (settings.gemini_api_key or "").strip():
        return {"tenders": 0, "awards": 0, "skipped": "no_api_key"}

    t_done = 0
    a_done = 0
    b_size = max(1, min(int(batch_size or 64), 100))

    # 1. Newest tenders missing embedding
    try:
        while t_done < max(0, int(max_tenders)):
            lim = min(b_size, int(max_tenders) - t_done)
            async with session_factory() as session:
                rows = (
                    await session.execute(
                        text(
                            """
                            SELECT t.portal_id, t.title, t.main_category, t.prestation_type
                            FROM tenders t
                            WHERE t.embedding IS NULL
                              AND t.canonical_tender_id IS NULL
                            ORDER BY t.portal_id DESC
                            LIMIT :lim
                            """
                        ),
                        {"lim": lim},
                    )
                ).all()
                if not rows:
                    break
                pids = [int(r[0]) for r in rows]
                li_rows = (
                    await session.execute(
                        text(
                            """
                            SELECT tender_id, designation
                            FROM line_items
                            WHERE tender_id = ANY(:pids)
                            ORDER BY tender_id ASC, item_order ASC
                            """
                        ),
                        {"pids": pids},
                    )
                ).all()
                items_by_pid: Dict[int, List[str]] = {}
                for tid, desig in li_rows:
                    lst = items_by_pid.setdefault(int(tid), [])
                    if len(lst) < 6 and desig:
                        lst.append(str(desig))

                texts = [
                    build_tender_embed_text(
                        title=str(r[1] or ""),
                        category=r[2],
                        prestation_type=r[3],
                        line_item_titles=items_by_pid.get(int(r[0])),
                    )
                    for r in rows
                ]
                vecs = await embed_texts_async(texts, task_type="RETRIEVAL_DOCUMENT")
                await bulk_upsert_tender_embeddings(
                    session,
                    [(int(r[0]), vec) for r, vec in zip(rows, vecs)],
                    model=EMBEDDING_MODEL,
                )
                await session.commit()
                t_done += len(rows)
                if len(rows) < lim:
                    break
    except Exception as exc:
        logger.warning("[Embeddings] Incremental tender embed skipped (%s: %s)", type(exc).__name__, str(exc)[:180])

    # 2. Newest awarded contracts missing embedding
    try:
        award_clauses = ["embedding IS NULL"]
        award_base_params: Dict[str, Any] = {}
        if award_source_category:
            award_clauses.append("source_category = :src_cat")
            award_base_params["src_cat"] = str(award_source_category)
        else:
            award_clauses.append("status = 'Attribué'")
        if award_min_published_at:
            from datetime import date as _date

            if isinstance(award_min_published_at, (datetime, _date)):
                min_pub_val: Any = award_min_published_at
            else:
                s_val = str(award_min_published_at).strip()
                min_pub_val = (
                    datetime.fromisoformat(s_val.replace("Z", "+00:00"))
                    if "T" in s_val
                    else datetime.fromisoformat(f"{s_val}T00:00:00+00:00")
                )
            award_clauses.append("published_at >= :min_pub")
            award_base_params["min_pub"] = min_pub_val
        if award_priced_only:
            award_clauses.append("amount_ttc IS NOT NULL AND amount_ttc > 0")
        where_sql = " AND ".join(award_clauses)
        while a_done < max(0, int(max_awards)):
            lim = min(b_size, int(max_awards) - a_done)
            async with session_factory() as session:
                rows = (
                    await session.execute(
                        text(
                            f"""
                            SELECT id::text, title_raw, sector_slug, legal_nature_code
                            FROM awards
                            WHERE {where_sql}
                            ORDER BY published_at DESC NULLS LAST, id ASC
                            LIMIT :lim
                            """
                        ),
                        {**award_base_params, "lim": lim},
                    )
                ).all()
                if not rows:
                    break
                texts = [
                    build_award_embed_text(
                        title_raw=str(r[1] or ""),
                        sector_slug=r[2],
                        legal_nature_code=r[3],
                    )
                    for r in rows
                ]
                vecs = await embed_texts_async(texts, task_type="RETRIEVAL_DOCUMENT")
                await bulk_upsert_award_embeddings(
                    session,
                    [(str(r[0]), vec) for r, vec in zip(rows, vecs)],
                    model=EMBEDDING_MODEL,
                )
                await session.commit()
                a_done += len(rows)
                if len(rows) < lim:
                    break
    except Exception as exc:
        logger.warning("[Embeddings] Incremental award embed skipped (%s: %s)", type(exc).__name__, str(exc)[:180])

    if t_done or a_done:
        logger.info("[Embeddings] Incremental pass embedded tenders=%d awards=%d", t_done, a_done)
    return {"tenders": t_done, "awards": a_done, "skipped": None}
