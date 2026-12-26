"""WAF-polite background pre-fetcher for active BDC Avis PDFs -> disk cache -> `dce_chunks` (+ embeddings).

Invariants (per AGENTS.md):
- Strictly targets OPEN/ACTIVE BDCs (`source_type='bdc' AND status='active' AND deadline_at > now()`).
- Reuses a single `PortalHttpClient` session with persistent WAF cookies (`TS01c367b8`, `DCOOKIE`).
- Throttled with jittered delay (default 3.5–5.5s) between downloads.
- Backs off on transient 429/5xx, hard-stops immediately on CAPTCHA / WAF challenge HTML.
- Immediately extracts text (`AttachmentWorker`) and indexes/embeds into `dce_chunks`.

Usage:
    python scripts/prefetch_active_bdc_pdfs.py --limit 5 --min-delay 3.5 --max-delay 5.5
"""

from __future__ import annotations

import argparse
import asyncio
import random
import sys
import time
from pathlib import Path
from typing import List, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from src.database.session import async_session_factory  # noqa: E402
from src.engine.agent.dce_store import index_cached_tender_into_dce_chunks  # noqa: E402
from src.models.tenant import DEFAULT_TENANT_ID  # noqa: E402
from src.scraper.attachment_worker import AttachmentWorker, wrap_as_tender_zip  # noqa: E402
from src.scraper.client import PortalHttpClient  # noqa: E402

_BASE_PORTAL = "https://www.marchespublics.gov.ma"
_CAPTCHA_HINTS = (b"recaptcha", b"hcaptcha", b"captcha", b"cf-turnstile", b"verify you are human", b"request rejected")


def _looks_like_waf_or_captcha(raw: bytes) -> bool:
    if not raw or len(raw) > 200_000:
        return False
    head = raw[:2048].lower()
    if b"<html" not in head and b"<!doctype" not in head:
        return False
    return any(h in head for h in _CAPTCHA_HINTS)


def _normalize_url(raw_url: str) -> str:
    u = str(raw_url or "").strip()
    if u.startswith("http://") or u.startswith("https://"):
        return u
    return f"{_BASE_PORTAL}{u if u.startswith('/') else '/' + u}"


async def _select_candidates(limit: int, buyer_filter: str = "") -> List[Tuple[int, str]]:
    clauses = [
        "t.source_type = 'bdc'",
        "t.status = 'active'",
        "t.deadline_at > now()",
        "t.attachment_url IS NOT NULL",
        "t.attachment_url <> ''",
        "NOT EXISTS (SELECT 1 FROM dce_chunks dc WHERE dc.portal_id = t.portal_id)",
    ]
    params: dict = {"lim": max(1, int(limit))}
    if buyer_filter.strip():
        clauses.append("t.compound_natural_key ILIKE :bflt")
        params["bflt"] = f"%{buyer_filter.strip()}%"
    sql = text(
        f"""
        SELECT t.portal_id, t.attachment_url
        FROM tenders t
        WHERE {' AND '.join(clauses)}
        ORDER BY t.deadline_at ASC, t.portal_id DESC
        LIMIT :lim
        """
    )
    async with async_session_factory() as s:
        rows = (await s.execute(sql, params)).all()
    return [(int(r[0]), str(r[1])) for r in rows]


async def run(args: argparse.Namespace) -> None:
    t0 = time.monotonic()
    cache_dir = ROOT / "data" / "attachments"
    cache_dir.mkdir(parents=True, exist_ok=True)

    candidates = await _select_candidates(args.limit, args.buyer)
    print(f"[prefetch-bdc] candidates={len(candidates)} buyer={args.buyer or '*'}", flush=True)
    if not candidates:
        return

    client = PortalHttpClient()
    worker = AttachmentWorker()
    downloaded = 0
    indexed = 0
    skipped = 0
    waf_stopped = False

    try:
        for idx, (pid, raw_url) in enumerate(candidates, start=1):
            cache_file = cache_dir / f"tender_{pid}.zip"
            if not cache_file.exists():
                url = _normalize_url(raw_url)
                try:
                    raw_bytes = await client.download_binary(url)
                except Exception as exc:
                    msg = str(exc).lower()
                    print(f"[prefetch-bdc] #{pid}: download failed ({type(exc).__name__}: {str(exc)[:120]})", flush=True)
                    if "403" in msg or "429" in msg or "captcha" in msg:
                        print("[prefetch-bdc] STOPPING immediately due to 403/429/WAF signal.", flush=True)
                        waf_stopped = True
                        break
                    skipped += 1
                    continue

                if _looks_like_waf_or_captcha(raw_bytes):
                    print(f"[prefetch-bdc] #{pid}: WAF/CAPTCHA HTML detected — STOPPING immediately.", flush=True)
                    waf_stopped = True
                    break

                zip_bytes = wrap_as_tender_zip(raw_bytes, fallback_stem=f"tender_{pid}")
                if not zip_bytes:
                    print(f"[prefetch-bdc] #{pid}: invalid/empty payload ({len(raw_bytes)} bytes), skipping", flush=True)
                    skipped += 1
                else:
                    cache_file.write_bytes(zip_bytes)
                    downloaded += 1
                    try:
                        await asyncio.to_thread(worker.extract_from_zip_bytes, zip_bytes, archive_name=cache_file.name)
                    except Exception as ext_exc:
                        print(f"[prefetch-bdc] #{pid}: extraction warning ({type(ext_exc).__name__})", flush=True)

            if cache_file.exists():
                try:
                    async with async_session_factory() as s:
                        n_chunks = await index_cached_tender_into_dce_chunks(
                            s, portal_id=pid, tenant_id=DEFAULT_TENANT_ID, auto_commit=True
                        )
                    if n_chunks > 0:
                        indexed += 1
                    print(f"[prefetch-bdc] [{idx}/{len(candidates)}] #{pid}: +{n_chunks} chunks", flush=True)
                except Exception as idx_exc:
                    print(f"[prefetch-bdc] #{pid}: index warning ({type(idx_exc).__name__})", flush=True)

            if idx < len(candidates):
                await asyncio.sleep(random.uniform(args.min_delay, args.max_delay))
    finally:
        await client.close()

    print(
        f"[prefetch-bdc] DONE downloaded={downloaded} indexed={indexed} skipped={skipped} waf_stopped={waf_stopped} elapsed={time.monotonic() - t0:.1f}s",
        flush=True,
    )


def main() -> None:
    p = argparse.ArgumentParser(description="WAF-polite pre-fetch for active BDC Avis PDFs")
    p.add_argument("--limit", type=int, default=20, help="Max open BDCs to fetch per run")
    p.add_argument("--buyer", default="", help="Optional buyer slug substring filter")
    p.add_argument("--min-delay", type=float, default=3.5)
    p.add_argument("--max-delay", type=float, default=5.5)
    asyncio.run(run(p.parse_args()))


if __name__ == "__main__":
    main()
