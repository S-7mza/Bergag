"""Offline unit tests for Phase 2 & 3 performance optimizations."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.mark.asyncio
async def test_enqueue_job_dedupe_coalesces_duplicates():
    from src.core.redis_bus import _LOCAL_DEDUPE, enqueue_job, release_job_dedupe

    _LOCAL_DEDUPE.clear()
    j1 = await enqueue_job("task_sync_all_profiles", _dedupe_key="sync_profiles:all", _dedupe_ttl_s=60)
    assert j1.get("deduplicated") is None
    j2 = await enqueue_job("task_sync_all_profiles", _dedupe_key="sync_profiles:all", _dedupe_ttl_s=60)
    assert j2.get("deduplicated") is True
    assert j2["job_id"] == j1["job_id"]

    await release_job_dedupe("sync_profiles:all")
    j3 = await enqueue_job("task_sync_all_profiles", _dedupe_key="sync_profiles:all", _dedupe_ttl_s=60)
    assert j3.get("deduplicated") is None
    assert j3["job_id"] != j1["job_id"]


def test_extract_bdc_caution_fields_matches_live_regressions():
    from src.engine.bdc_timing_analytics import extract_bdc_caution_fields

    f1 = extract_bdc_caution_fields("<td>Garanties exigées</td><td>une caution de 1000 dhs dans le délai de 24h apprès la confirmation</td></tr>")
    assert f1["bdc_deposit_status"] == "bank_deposit"
    assert f1["bdc_enforcement_type"] == "POST_OPENING_SOFT"
    assert f1["bdc_deposit_amount"] == "1000 DH"

    f2 = extract_bdc_caution_fields("Garanties exigées Caution provisoire de 5 000.00 dhs déposée au bureau d’ordre au plus tard le 09/12/2026 à 12H00.</tr>")
    assert f2["bdc_deposit_status"] == "bank_deposit"
    assert f2["bdc_enforcement_type"] == "PRE_OPENING_HARD_CHANNEL"
    assert f2["bdc_delivery_channel"] == "PHYSICAL_OFFICE"

    f3 = extract_bdc_caution_fields("Garanties exigées Retenue de garantie 7%</tr>")
    assert f3["bdc_deposit_status"] == "none_or_other"
    assert f3["bdc_enforcement_type"] is None

    f4 = extract_bdc_caution_fields("<html><body>no guarantee section</body></html>")
    assert f4["bdc_deposit_status"] == "none_or_other"


@pytest.mark.asyncio
async def test_bdc_caution_badge_uses_precomputed_columns_without_raw_log_query():
    from src.engine.bdc_timing_analytics import get_bdc_caution_badge_for_portal

    res = MagicMock()
    res.mappings.return_value.first.return_value = {
        "source_type": "bdc",
        "published_at": datetime(2026, 12, 11, 17, 0, tzinfo=timezone.utc),
        "deadline_at": datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc),
        "has_att": False,
        "bdc_deposit_status": "bank_deposit",
        "bdc_deposit_amount": "1 000 DH",
        "bdc_delivery_channel": "PORTAL_OR_UNSPECIFIED",
        "bdc_basis_hint": "FIXED_AMOUNT",
        "bdc_enforcement_type": "AMBIGUOUS_VAGUE",
        "bdc_garantie_excerpt": "- Caution de 1 000 dhs",
    }
    sess = AsyncMock()
    sess.execute.return_value = res

    badge = await get_bdc_caution_badge_for_portal(sess, 428854)
    assert badge is not None
    assert badge["enforcement_type"] == "AMBIGUOUS_VAGUE"
    assert badge["amount_label"] == "1 000 DH"
    assert badge["bank_hours"] == 0.0
    assert badge["operational_risk"] == "CRITICAL"
    # MUST NOT open raw connection / scan raw_ingestion_log TOAST when precomputed columns exist!
    assert not sess.connection.called


def test_prepare_and_verify_batch_dedupes_rejects_and_hashes_deterministically():
    from src.engine.staging_merge import prepare_and_verify_batch

    items = [
        {"portal_id": "bad", "title": "Oops", "deadline_at": "2026-12-30T10:00:00+00:00"},
        {"portal_id": 999100, "title": "", "deadline_at": "2026-12-30T10:00:00+00:00"},
        {"portal_id": 999101, "title": "No deadline"},
        {
            "portal_id": 999102,
            "source_type": "bdc",
            "reference": "01/2026",
            "buyer_name": "Commune Rabat",
            "title": "Serveurs",
            "published_at": "2026-12-28T10:00:00+00:00",
            "deadline_at": "2026-12-30T10:00:00+00:00",
            "raw_html": "Garanties exigées Caution de 1 000 dhs</tr>",
        },
        {
            "portal_id": 999102,
            "source_type": "bdc",
            "reference": "01/2026",
            "buyer_name": "Commune Rabat",
            "title": "Serveurs",
            "published_at": "2026-12-28T10:00:00+00:00",
            "deadline_at": "2026-12-30T10:00:00+00:00",
            "raw_html": "Garanties exigées Caution de 1 000 dhs</tr>",
        },
    ]
    verified, rejected = prepare_and_verify_batch(items)
    assert len(rejected) == 3
    assert len(verified) == 1
    row = verified[0]
    assert row["portal_id"] == 999102
    assert row["bdc_deposit_status"] == "bank_deposit"
    assert row["bdc_enforcement_type"] == "AMBIGUOUS_VAGUE"
    assert len(row["content_fingerprint"]) == 64

    # Re-running produces identical content_fingerprint
    verified2, _ = prepare_and_verify_batch([items[-1]])
    assert verified2[0]["content_fingerprint"] == row["content_fingerprint"]
