"""Idempotent backfill script: index all existing data/attachments/*.zip OCR text into `dce_chunks`.

Run on prod:
    docker compose exec -T web env PYTHONPATH=. python scripts/backfill_dce_chunks.py
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
import re
import sys

from src.database.session import system_db_session
from src.engine.agent.dce_store import upsert_dce_chunks
from src.engine.agent.tools import _read_offer_documents_sync
from src.models.tenant import DEFAULT_TENANT_ID

logger = logging.getLogger("backfill_dce_chunks")
_ZIP_RE = re.compile(r"(\d+)")


async def run_backfill(attachments_dir: Path = Path("data/attachments"), tenant_id=DEFAULT_TENANT_ID) -> None:
    zips = sorted(attachments_dir.glob("*.zip"))
    print(f"Found {len(zips)} ZIP archive(s) in {attachments_dir}")
    ok_offers = 0
    total_inserted = 0
    skipped = 0

    for zp in zips:
        m = _ZIP_RE.search(zp.stem)
        if not m:
            skipped += 1
            continue
        portal_id = int(m.group(1))
        try:
            res = await asyncio.to_thread(
                _read_offer_documents_sync,
                portal_id,
                str(tenant_id),
                "",
                60,
                attachments_dir,
            )
            matches = res.get("matches") or []
            if not matches:
                skipped += 1
                continue
            per_page_idx: dict[tuple[str, int], int] = {}
            chunks = []
            for ch in matches:
                raw_text = re.sub(r"</?untrusted_dce[^>]*>", "", str(ch.get("content") or "")).strip()
                if not raw_text:
                    continue
                fname = str(ch.get("file_name") or "Document")
                page = max(1, int(ch.get("page") or 1))
                cidx = per_page_idx.get((fname, page), 0)
                per_page_idx[(fname, page)] = cidx + 1
                chunks.append({
                    "file_name": fname,
                    "page": page,
                    "chunk_idx": cidx,
                    "sha256": hashlib.sha256(f"{portal_id}|{fname}|{page}|{cidx}|{raw_text}".encode("utf-8")).hexdigest(),
                    "source_trust": ch.get("source_trust") or "tenant_browser_upload",
                    "language": ch.get("language") or "fr",
                    "ocr_confidence": ch.get("ocr_confidence") if ch.get("ocr_confidence") is not None else 1.0,
                    "needs_vision_fallback": bool(ch.get("needs_vision_fallback", False)),
                    "text": raw_text,
                })
            if not chunks:
                skipped += 1
                continue
            async with system_db_session() as sess:
                ins = await upsert_dce_chunks(sess, tenant_id=tenant_id, portal_id=portal_id, chunks=chunks)
                await sess.commit()
            if ins > 0:
                ok_offers += 1
                total_inserted += ins
            if (ok_offers + skipped) % 25 == 0:
                print(f"Progress: indexed_offers={ok_offers}, inserted_chunks={total_inserted}, skipped={skipped}")
        except Exception as exc:
            skipped += 1
            print(f"WARN portal_id={portal_id}: {type(exc).__name__}: {str(exc)[:140]}")

    print(f"DONE: indexed_offers={ok_offers}, inserted_chunks={total_inserted}, skipped={skipped}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    asyncio.run(run_backfill())
    sys.exit(0)
