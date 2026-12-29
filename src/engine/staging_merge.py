"""Isolated off-DB verification + PostgreSQL <2s atomic delta-merge engine for tender batches.

Pipeline:
  1. `prepare_and_verify_batch(items)` — pure Python (ZERO DB connections/transactions held):
     validates required fields, deduplicates by `portal_id`, precomputes BDC caution columns,
     and calculates a deterministic SHA-256 `content_fingerprint`.
  2. `merge_verified_tenders_batch(session, verified)` — single short PostgreSQL transaction:
     - bulk `COPY` into transaction-scoped `TEMP TABLE` (no WAL/indexes, invisible to web readers),
     - single set-based buyer upsert (`ON CONFLICT (slug) DO NOTHING`),
     - single set-based `INSERT ... ON CONFLICT (portal_id) DO UPDATE ...
       WHERE tenders.content_fingerprint IS DISTINCT FROM EXCLUDED.content_fingerprint
       RETURNING portal_id, (xmax = 0) AS inserted`.
  Returns ONLY changed `portal_id`s so scoring, alerts, and cache bumps run incrementally.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.bdc_timing_analytics import extract_bdc_caution_fields
from src.ingestion.awards.matcher import compute_compound_ref_key
from src.ingestion.utils import slugify

_CASABLANCA_TZ = ZoneInfo("Africa/Casablanca")


def _safe_dt(val: Any) -> Optional[datetime]:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.astimezone(_CASABLANCA_TZ) if val.tzinfo else val.replace(tzinfo=_CASABLANCA_TZ)
    try:
        dt = datetime.fromisoformat(str(val))
        return dt.astimezone(_CASABLANCA_TZ) if dt.tzinfo else dt.replace(tzinfo=_CASABLANCA_TZ)
    except Exception:
        return None


def compute_tender_fingerprint(payload: Dict[str, Any]) -> str:
    """Deterministic SHA-256 over semantic tender fields (excludes volatile crawl timestamps)."""
    canonical = {
        "source_type": str(payload.get("source_type") or "bdc").lower(),
        "reference": str(payload.get("reference") or "").strip(),
        "buyer_slug": str(payload.get("buyer_slug") or ""),
        "title": str(payload.get("title") or "").strip(),
        "main_category": str(payload.get("main_category") or "Fournitures").strip(),
        "prestation_type": str(payload.get("prestation_type") or "").strip(),
        "execution_location": str(payload.get("execution_location") or "").strip(),
        "published_at": payload["published_at"].astimezone(timezone.utc).isoformat() if isinstance(payload.get("published_at"), datetime) else str(payload.get("published_at") or ""),
        "deadline_at": payload["deadline_at"].astimezone(timezone.utc).isoformat() if isinstance(payload.get("deadline_at"), datetime) else str(payload.get("deadline_at") or ""),
        "status": str(payload.get("status") or "active").lower(),
        "attachment_available": bool(payload.get("attachment_available", False)),
        "attachment_url": str(payload.get("attachment_url") or ""),
        "line_item_count": int(payload.get("line_item_count") or 0),
        "bdc_deposit_status": str(payload.get("bdc_deposit_status") or ""),
        "bdc_deposit_amount": str(payload.get("bdc_deposit_amount") or ""),
        "bdc_enforcement_type": str(payload.get("bdc_enforcement_type") or ""),
    }
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def prepare_and_verify_batch(raw_items: Sequence[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Validate, normalize, dedupe, and fingerprint a batch completely OUTSIDE PostgreSQL."""
    by_pid: Dict[int, Dict[str, Any]] = {}
    rejected: List[Dict[str, Any]] = []
    now_ma = datetime.now(_CASABLANCA_TZ)

    for item in raw_items:
        pid_raw = item.get("portal_id")
        try:
            pid = int(pid_raw)
        except Exception:
            rejected.append({"item": pid_raw, "reason": "invalid_portal_id"})
            continue
        if pid <= 0:
            rejected.append({"item": pid_raw, "reason": "non_positive_portal_id"})
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            rejected.append({"portal_id": pid, "reason": "missing_title"})
            continue

        src = str(item.get("source_type") or "bdc").strip().lower()[:32]
        ref = str(item.get("reference") or "").strip()[:64]
        buyer_name = str(item.get("buyer_name") or "Acheteur Inconnu").strip()
        buyer_slug = slugify(buyer_name)[:255]
        buyer_type = ("commune" if "commune" in buyer_name.lower() else "organisme")[:64]

        pub_dt = _safe_dt(item.get("published_at"))
        dl_dt = _safe_dt(item.get("deadline_at"))
        if pub_dt is None:
            pub_dt = now_ma
            pub_verified = False
        else:
            pub_verified = True
        if dl_dt is None:
            rejected.append({"portal_id": pid, "reason": "missing_deadline_at"})
            continue

        year = dl_dt.year
        compound_key = compute_compound_ref_key(buyer_name, ref, year)[:255]
        line_cnt = int(item.get("line_item_count") if item.get("line_item_count") is not None else len(item.get("line_items") or []))
        att_url = str(item.get("attachment_url")).strip() if item.get("attachment_url") else None
        att_avail = bool(item.get("attachment_available", False) or att_url)

        caution_cols: Dict[str, Optional[str]] = {
            "bdc_deposit_status": item.get("bdc_deposit_status"),
            "bdc_deposit_amount": item.get("bdc_deposit_amount"),
            "bdc_delivery_channel": item.get("bdc_delivery_channel"),
            "bdc_basis_hint": item.get("bdc_basis_hint"),
            "bdc_enforcement_type": item.get("bdc_enforcement_type"),
            "bdc_garantie_excerpt": item.get("bdc_garantie_excerpt"),
        }
        if src == "bdc" and not caution_cols["bdc_deposit_status"] and item.get("raw_html"):
            caution_cols = extract_bdc_caution_fields(item["raw_html"])

        rec: Dict[str, Any] = {
            "portal_id": pid,
            "source_type": src,
            "reference": ref,
            "compound_natural_key": compound_key,
            "buyer_slug": buyer_slug,
            "buyer_name": buyer_name,
            "buyer_type": buyer_type,
            "buyer_city": str(item.get("execution_location"))[:64] if item.get("execution_location") else None,
            "title": title,
            "main_category": str(item.get("main_category") or "Fournitures")[:32],
            "prestation_type": str(item.get("prestation_type")).strip() if item.get("prestation_type") else None,
            "execution_location": str(item.get("execution_location")).strip() if item.get("execution_location") else None,
            "published_at": pub_dt,
            "deadline_at": dl_dt,
            "published_at_verified": pub_verified,
            "status": str(item.get("status") or "active")[:32],
            "attachment_available": att_avail,
            "attachment_url": att_url,
            "line_item_count": max(0, line_cnt),
            **caution_cols,
        }
        rec["content_fingerprint"] = compute_tender_fingerprint(rec)
        # Dedup last-write-wins within the batch
        by_pid[pid] = rec

    return list(by_pid.values()), rejected


_STG_COLUMNS = (
    "portal_id",
    "source_type",
    "reference",
    "compound_natural_key",
    "buyer_slug",
    "buyer_name",
    "buyer_type",
    "buyer_city",
    "title",
    "main_category",
    "prestation_type",
    "execution_location",
    "published_at",
    "deadline_at",
    "published_at_verified",
    "status",
    "attachment_available",
    "attachment_url",
    "line_item_count",
    "content_fingerprint",
    "bdc_deposit_status",
    "bdc_deposit_amount",
    "bdc_delivery_channel",
    "bdc_basis_hint",
    "bdc_enforcement_type",
    "bdc_garantie_excerpt",
)


async def merge_verified_tenders_batch(
    session: AsyncSession,
    verified_rows: Sequence[Dict[str, Any]],
    *,
    commit: bool = True,
) -> Dict[str, Any]:
    """Atomic <2s delta merge using PostgreSQL TEMP staging + asyncpg COPY + single set-based upsert."""
    t0 = time.perf_counter()
    if not verified_rows:
        return {"inserted_ids": [], "updated_ids": [], "unchanged_count": 0, "elapsed_ms": 0.0}

    conn = await session.connection()
    raw_sa_conn = await conn.get_raw_connection()
    pg_conn = raw_sa_conn.driver_connection  # asyncpg.Connection

    await pg_conn.execute("DROP TABLE IF EXISTS _stg_tenders_merge")
    await pg_conn.execute(
        """
        CREATE TEMP TABLE _stg_tenders_merge (
            portal_id bigint NOT NULL,
            source_type varchar(32) NOT NULL,
            reference varchar(64) NOT NULL,
            compound_natural_key varchar(255) NOT NULL,
            buyer_slug varchar(255) NOT NULL,
            buyer_name text NOT NULL,
            buyer_type varchar(64) NOT NULL,
            buyer_city varchar(64),
            title text NOT NULL,
            main_category varchar(32) NOT NULL,
            prestation_type text,
            execution_location text,
            published_at timestamptz NOT NULL,
            deadline_at timestamptz NOT NULL,
            published_at_verified boolean NOT NULL,
            status varchar(32) NOT NULL,
            attachment_available boolean NOT NULL,
            attachment_url text,
            line_item_count integer NOT NULL,
            content_fingerprint varchar(64) NOT NULL,
            bdc_deposit_status varchar(24),
            bdc_deposit_amount varchar(64),
            bdc_delivery_channel varchar(32),
            bdc_basis_hint varchar(32),
            bdc_enforcement_type varchar(32),
            bdc_garantie_excerpt varchar(240)
        ) ON COMMIT DROP
        """
    )

    records = [tuple(r.get(col) for col in _STG_COLUMNS) for r in verified_rows]
    await pg_conn.copy_records_to_table("_stg_tenders_merge", records=records, columns=_STG_COLUMNS)

    # 1. Bulk upsert buyers (1 query for the entire batch)
    await pg_conn.execute(
        """
        INSERT INTO buyers (id, slug, official_name, buyer_type, city, created_at, updated_at)
        SELECT DISTINCT ON (s.buyer_slug)
               gen_random_uuid(), s.buyer_slug, s.buyer_name, s.buyer_type, s.buyer_city, NOW(), NOW()
        FROM _stg_tenders_merge s
        ON CONFLICT (slug) DO NOTHING
        """
    )

    # 2. Single atomic set-based delta upsert (skips unchanged rows completely!)
    changed_rows = await pg_conn.fetch(
        """
        INSERT INTO tenders (
            portal_id, source_type, reference, compound_natural_key, buyer_id,
            title, main_category, prestation_type, execution_location,
            published_at, deadline_at, published_at_verified, status,
            attachment_available, attachment_url, line_item_count,
            content_fingerprint, last_seen_on_portal_at, missing_scan_strikes,
            bdc_deposit_status, bdc_deposit_amount, bdc_delivery_channel,
            bdc_basis_hint, bdc_enforcement_type, bdc_garantie_excerpt,
            created_at, updated_at
        )
        SELECT
            s.portal_id, s.source_type, s.reference, s.compound_natural_key, b.id,
            s.title, s.main_category, s.prestation_type, s.execution_location,
            s.published_at, s.deadline_at, s.published_at_verified, s.status,
            s.attachment_available, s.attachment_url, s.line_item_count,
            s.content_fingerprint, NOW(), 0,
            s.bdc_deposit_status, s.bdc_deposit_amount, s.bdc_delivery_channel,
            s.bdc_basis_hint, s.bdc_enforcement_type, s.bdc_garantie_excerpt,
            NOW(), NOW()
        FROM _stg_tenders_merge s
        JOIN buyers b ON b.slug = s.buyer_slug
        ON CONFLICT (portal_id) DO UPDATE SET
            reference = EXCLUDED.reference,
            compound_natural_key = EXCLUDED.compound_natural_key,
            buyer_id = EXCLUDED.buyer_id,
            title = EXCLUDED.title,
            main_category = EXCLUDED.main_category,
            prestation_type = EXCLUDED.prestation_type,
            execution_location = EXCLUDED.execution_location,
            published_at = EXCLUDED.published_at,
            deadline_at = EXCLUDED.deadline_at,
            published_at_verified = EXCLUDED.published_at_verified OR tenders.published_at_verified,
            status = EXCLUDED.status,
            attachment_available = EXCLUDED.attachment_available OR tenders.attachment_available,
            attachment_url = COALESCE(EXCLUDED.attachment_url, tenders.attachment_url),
            line_item_count = EXCLUDED.line_item_count,
            content_fingerprint = EXCLUDED.content_fingerprint,
            last_seen_on_portal_at = NOW(),
            missing_scan_strikes = 0,
            bdc_deposit_status = COALESCE(EXCLUDED.bdc_deposit_status, tenders.bdc_deposit_status),
            bdc_deposit_amount = COALESCE(EXCLUDED.bdc_deposit_amount, tenders.bdc_deposit_amount),
            bdc_delivery_channel = COALESCE(EXCLUDED.bdc_delivery_channel, tenders.bdc_delivery_channel),
            bdc_basis_hint = COALESCE(EXCLUDED.bdc_basis_hint, tenders.bdc_basis_hint),
            bdc_enforcement_type = COALESCE(EXCLUDED.bdc_enforcement_type, tenders.bdc_enforcement_type),
            bdc_garantie_excerpt = COALESCE(EXCLUDED.bdc_garantie_excerpt, tenders.bdc_garantie_excerpt),
            updated_at = NOW()
        WHERE tenders.content_fingerprint IS DISTINCT FROM EXCLUDED.content_fingerprint
        RETURNING portal_id, (xmax = 0) AS inserted
        """
    )

    inserted_ids = [int(r["portal_id"]) for r in changed_rows if r["inserted"]]
    updated_ids = [int(r["portal_id"]) for r in changed_rows if not r["inserted"]]
    unchanged_count = len(verified_rows) - len(changed_rows)

    if commit:
        await session.commit()

    return {
        "inserted_ids": inserted_ids,
        "updated_ids": updated_ids,
        "unchanged_count": unchanged_count,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
