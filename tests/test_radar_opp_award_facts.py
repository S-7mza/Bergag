"""Offline unit tests for SQL-backed `radar_opp_award_facts` pre-aggregation and `_matched_profiles` parity."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.engine import radar_opportunities as engine_mod
from src.engine.competitor_radar import sector_catalog_version
from src.profiles.loader import load_profile


def test_compile_profile_matcher_uses_precomputed_matched_profiles():
    """When `_matched_profiles` is present, keyword match is O(1) without needing `title_raw`."""
    profile = load_profile("special_ai_hybrid")
    pid = profile.profile_id
    matcher = engine_mod._compile_profile_matcher(profile)

    row_hit = {
        "title_raw": "",
        "prestation_type": None,
        "amount_ttc": 80_000.0,
        "region": None,
        "_matched_profiles": frozenset([pid]),
    }
    row_miss = {
        "title_raw": "Developpement application web IA logiciel cloud",
        "prestation_type": None,
        "amount_ttc": 80_000.0,
        "region": None,
        "_matched_profiles": frozenset(["other_profile"]),
    }

    assert matcher(row_hit)[0] is True
    assert matcher(row_miss)[0] is False


@pytest.mark.asyncio
async def test_award_facts_loader_matches_raw_evaluation_parity(monkeypatch):
    """`_load_award_facts_from_db` rows produce exact KPI parity (`v`, `n`, `fit_score`, `v_addr`) vs raw rows."""
    monkeypatch.setenv("BERGAG_ENABLE_AWARD_FACTS_TEST", "1")
    engine_mod.clear_radar_opportunities_process_cache()

    profile = load_profile("special_ai_hybrid")
    pid = profile.profile_id
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    cat_ver = sector_catalog_version()

    raw_rows = [
        {
            "id": str(uuid.uuid4()),
            "source_type": "bdc",
            "compound_ref_key": f"b{i}:r{i}:2026",
            "buyer_name_raw": f"MINISTERE TEST {i % 2}",
            "title_raw": "Acquisition de logiciels et licences cloud" if i % 2 == 0 else "Achat de ciment et gravier",
            "winner_name": f"STE ALPHA {i % 3} SARL",
            "winner_key": f"stealpha{i % 3}",
            "amount_ttc": 50_000.0 + i * 5_000.0,
            "devis_received_count": 4 + (i % 3),
            "status": "Attribué",
            "published_at": now - timedelta(days=15 + i * 10),
            "sector_slug": "it_software" if i % 2 == 0 else "btp_construction",
            "tax_basis": "ttc",
            "legal_nature_code": "annexe4_fourn_it_logiciels" if i % 2 == 0 else "annexe4_trav_construction",
            "prestation_type": "Fournitures" if i % 2 == 0 else "Travaux",
            "category": "Fournitures" if i % 2 == 0 else "Travaux",
            "buyer_region": "Rabat-Salé-Kénitra",
            "buyer_city": "Rabat",
        }
        for i in range(10)
    ]

    matcher = engine_mod._compile_profile_matcher(profile)
    prepared_raw = engine_mod.prepare_award_records_for_opportunities(raw_rows, source_type="bdc", resolve_segments=True)

    fact_db_rows = []
    for r in prepared_raw:
        if r.get("_excluded_only"):
            continue
        sec_id, sec_label, sec_unc = r["_sec_identity"]
        seg_id, seg_label, seg_unc = r["_seg_identity"]
        matched = [pid] if matcher(r)[0] else []
        fact_db_rows.append(
            SimpleNamespace(
                published_ts=r["dt_local"].astimezone(timezone.utc),
                amount_ttc=float(r["amount_ttc"]),
                devis_received_count=r.get("devis_received_count"),
                buyer_key=r.get("buyer_key") or "",
                buyer_name=r.get("buyer_name_raw") or "",
                winner_key=r.get("winner_canon") or "",
                winner_name=r.get("winner_name") or "",
                region=r.get("region") or "",
                category_id=r.get("category"),
                sector_slug=r.get("sector_slug"),
                legal_nature_code=r.get("legal_nature_code"),
                sector_id=sec_id,
                sector_label=sec_label,
                sector_unclassified=bool(sec_unc),
                segment_id=seg_id,
                segment_label=seg_label,
                segment_unclassified=bool(seg_unc),
                unclassified_title=(r.get("title_raw") if (sec_unc or seg_unc) else None),
                matched_profiles=matched,
            )
        )

    mock_sess = AsyncMock()
    res_cnt = MagicMock()
    res_cnt.scalar.return_value = len(fact_db_rows)
    res_rows = MagicMock()
    res_rows.all.return_value = fact_db_rows
    mock_sess.execute = AsyncMock(side_effect=[res_cnt, res_rows])

    loaded_facts = await engine_mod._load_award_facts_from_db(
        mock_sess,
        source_type="bdc",
        since_ts=None,
        level="segment",
    )
    assert loaded_facts is not None
    assert len(loaded_facts) == len(fact_db_rows)

    res_raw = engine_mod.evaluate_opportunities_from_records(
        prepared_raw,
        profile=profile,
        source_type="bdc",
        window_months=12,
        mode="overall",
        level="segment",
        scope="all",
        now_utc=now,
    )
    res_facts = engine_mod.evaluate_opportunities_from_records(
        loaded_facts,
        profile=profile,
        source_type="bdc",
        window_months=12,
        mode="overall",
        level="segment",
        scope="all",
        now_utc=now,
    )

    raw_by_id = {n["id"]: n["kpis"] for n in res_raw["niches"]}
    facts_by_id = {n["id"]: n["kpis"] for n in res_facts["niches"]}
    assert set(raw_by_id.keys()) == set(facts_by_id.keys())
    for nid in raw_by_id:
        assert facts_by_id[nid]["n"] == raw_by_id[nid]["n"]
        assert facts_by_id[nid]["v"] == raw_by_id[nid]["v"]
        assert facts_by_id[nid]["fit"] == raw_by_id[nid]["fit"]
        assert facts_by_id[nid]["v_addr"] == raw_by_id[nid]["v_addr"]

    assert engine_mod._FACTS_STATUS_CACHE[f"bdc:{cat_ver}"][1] is True
    engine_mod.clear_radar_opportunities_process_cache()
