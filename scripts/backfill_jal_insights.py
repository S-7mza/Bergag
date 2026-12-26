"""Populate `ao_jal_insights` from `ao_jal_extractions` (regex + selective PV/annulation OCR + rich-only embeddings).

Usage:
    python scripts/backfill_jal_insights.py --ocr-missing-pv --embed-rich
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from src.database.session import async_session_factory  # noqa: E402
from src.engine.embeddings import EMBEDDING_DIM, embed_texts_async, format_pgvector_literal  # noqa: E402
from src.ingestion.ao.jal_competitive_intel import (  # noqa: E402
    build_jal_insight_embed_text,
    extract_jal_competitive_intel,
    extract_pdf_text_light,
)


async def run(args: argparse.Namespace) -> None:
    t0 = time.monotonic()

    # 1. Optional selective OCR for missing extrait_pv / annulation PDFs (~197 files max)
    ocr_filled = 0
    if args.ocr_missing_pv:
        async with async_session_factory() as s:
            rows = (
                await s.execute(
                    text(
                        """
                        SELECT id::text, pdf_local_path
                        FROM ao_jal_extractions
                        WHERE doc_type IN ('extrait_pv', 'annulation')
                          AND (ocr_text IS NULL OR length(ocr_text) < 60)
                          AND pdf_local_path IS NOT NULL
                        """
                    )
                )
            ).all()
        print(f"[jal-insights] selective OCR candidates (extrait_pv/annulation): {len(rows)}", flush=True)
        for ext_id, local_path in rows:
            p = Path(str(local_path))
            if not p.is_absolute():
                p = ROOT / p
            txt = await asyncio.to_thread(extract_pdf_text_light, p)
            if len(txt) >= 40:
                async with async_session_factory() as s:
                    await s.execute(
                        text("UPDATE ao_jal_extractions SET ocr_text = :t, ocr_applied = true WHERE id = CAST(:id AS uuid)"),
                        {"t": txt, "id": ext_id},
                    )
                    await s.commit()
                ocr_filled += 1
        print(f"[jal-insights] selective OCR filled: {ocr_filled}", flush=True)

    # 2. Deterministic regex pass on all extractions with ocr_text OR doc_type in (extrait_pv, annulation)
    async with async_session_factory() as s:
        rows = (
            await s.execute(
                text(
                    """
                    SELECT e.id::text AS id,
                           e.tender_id,
                           split_part(t.compound_natural_key, ':', 1) AS buyer_slug,
                           e.doc_type,
                           e.outcome,
                           e.ocr_text
                    FROM ao_jal_extractions e
                    LEFT JOIN tenders t ON t.portal_id = e.tender_id
                    WHERE (e.ocr_text IS NOT NULL AND length(e.ocr_text) > 20)
                       OR e.doc_type IN ('extrait_pv', 'annulation')
                    """
                )
            )
        ).mappings().all()

    print(f"[jal-insights] extracting competitive signals from {len(rows)} rows...", flush=True)
    rich_count = 0
    motif_counts: Dict[str, int] = {}
    upserted = 0
    async with async_session_factory() as s:
        for r in rows:
            intel = extract_jal_competitive_intel(
                r["ocr_text"], doc_type=r["doc_type"], outcome=r["outcome"]
            )
            if intel["has_rich_signal"]:
                rich_count += 1
            for m in intel["rejection_motifs"]:
                motif_counts[m["code"]] = motif_counts.get(m["code"], 0) + 1
            await s.execute(
                text(
                    """
                    INSERT INTO ao_jal_insights (
                        extraction_id, tender_id, buyer_slug, doc_type,
                        bidder_count, rejected_count, rejection_motifs,
                        cancellation_reason, technical_scores_present,
                        has_rich_signal, excerpt, extractor_version, updated_at
                    ) VALUES (
                        CAST(:eid AS uuid), :tid, :bslug, :dtype,
                        :bc, :rc, CAST(:motifs AS jsonb),
                        :creason, :tscore,
                        :rich, :excerpt, :ever, now()
                    )
                    ON CONFLICT (extraction_id) DO UPDATE SET
                        buyer_slug = EXCLUDED.buyer_slug,
                        doc_type = EXCLUDED.doc_type,
                        bidder_count = EXCLUDED.bidder_count,
                        rejected_count = EXCLUDED.rejected_count,
                        rejection_motifs = EXCLUDED.rejection_motifs,
                        cancellation_reason = EXCLUDED.cancellation_reason,
                        technical_scores_present = EXCLUDED.technical_scores_present,
                        has_rich_signal = EXCLUDED.has_rich_signal,
                        excerpt = EXCLUDED.excerpt,
                        extractor_version = EXCLUDED.extractor_version,
                        updated_at = now()
                    """
                ),
                {
                    "eid": r["id"],
                    "tid": int(r["tender_id"]),
                    "bslug": r["buyer_slug"],
                    "dtype": intel["doc_type"],
                    "bc": intel["bidder_count"],
                    "rc": intel["rejected_count"],
                    "motifs": json.dumps(intel["rejection_motifs"], ensure_ascii=False),
                    "creason": intel["cancellation_reason"],
                    "tscore": intel["technical_scores_present"],
                    "rich": intel["has_rich_signal"],
                    "excerpt": intel["excerpt"],
                    "ever": intel["extractor_version"],
                },
            )
            upserted += 1
        await s.commit()
    print(f"[jal-insights] upserted={upserted} rich={rich_count} motifs={motif_counts}", flush=True)

    # 3. Selective embedding ONLY for rich rows lacking vectors
    embedded = 0
    if args.embed_rich:
        async with async_session_factory() as s:
            to_embed = (
                await s.execute(
                    text(
                        """
                        SELECT extraction_id::text AS id, doc_type, buyer_slug,
                               cancellation_reason, rejection_motifs, excerpt
                        FROM ao_jal_insights
                        WHERE has_rich_signal = true AND embedding IS NULL
                        ORDER BY updated_at DESC
                        """
                    )
                )
            ).mappings().all()
        print(f"[jal-insights] rich rows to embed: {len(to_embed)}", flush=True)
        for i in range(0, len(to_embed), 32):
            batch = to_embed[i : i + 32]
            texts = [build_jal_insight_embed_text(dict(x)) for x in batch]
            vecs = await embed_texts_async(texts, task_type="RETRIEVAL_DOCUMENT", dim=EMBEDDING_DIM)
            async with async_session_factory() as s:
                for row, vec in zip(batch, vecs):
                    await s.execute(
                        text("UPDATE ao_jal_insights SET embedding = CAST(:vec AS vector) WHERE extraction_id = CAST(:id AS uuid)"),
                        {"vec": format_pgvector_literal(vec), "id": row["id"]},
                    )
                    embedded += 1
                await s.commit()
        print(f"[jal-insights] embedded={embedded}", flush=True)

    print(f"[jal-insights] DONE elapsed={time.monotonic() - t0:.1f}s", flush=True)


def main() -> None:
    p = argparse.ArgumentParser(description="Backfill ao_jal_insights")
    p.add_argument("--ocr-missing-pv", action="store_true")
    p.add_argument("--embed-rich", action="store_true")
    args = p.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
