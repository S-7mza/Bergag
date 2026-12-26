"""Offline unit tests for Moustashar's find_similar_offers_and_awards tool (Slice 1)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.engine.agent.orchestrator import _is_similarity_query
from src.engine.agent.tools import (
    TOOL_REGISTRY,
    ToolContext,
    build_tool_schemas,
    execute_tool,
    get_tool_subset,
)


class _ScalarResult:
    def __init__(self, one=None, many=None):
        self._one = one
        self._many = many if many is not None else []

    def scalar_one_or_none(self):
        return self._one

    def scalars(self):
        return self

    def all(self):
        return list(self._many)


class _FakeSession:
    def __init__(self, ref_tender, active_candidates, awards):
        self._calls = 0
        self._ref = ref_tender
        self._active = active_candidates
        self._awards = awards

    async def execute(self, stmt):
        sql = str(stmt)
        if "FROM awards" in sql:
            return _ScalarResult(many=self._awards)
        if "WHERE tenders.portal_id =" in sql:
            return _ScalarResult(one=self._ref)
        return _ScalarResult(many=self._active)


def _ctx(session):
    return ToolContext(
        tenant_id="t-1",
        user_id="u-1",
        role="owner",
        allowed_profiles=["it"],
        active_profile_slug="it",
        portal_id=434071,
        lot_num=None,
        session=session,
    )


def test_tool_registered_and_routed_without_tenant_leak():
    assert "find_similar_offers_and_awards" in TOOL_REGISTRY
    for intent in ("pricing", "radar_qa", "mixed"):
        subset = get_tool_subset(intent)
        assert "find_similar_offers_and_awards" in subset
        assert len(subset) <= 8
        assert len(subset) < len(TOOL_REGISTRY)

    schemas = build_tool_schemas(["find_similar_offers_and_awards"])
    assert len(schemas) == 1
    props = schemas[0]["parameters"].get("properties", {})
    assert "tenant_id" not in props
    assert "user_id" not in props
    assert "portal_id" in props and "scope" in props


def test_similarity_query_matcher():
    for msg in (
        "y a-t-il des offres similaires actives ?",
        "quel est le prix médian des BDC attribués comparables ?",
        "ch7al tba3ou BDC b7al hada ?",
        "عروض مشابهة والأسعار المسندة",
        "show similar awarded tenders",
    ):
        assert _is_similarity_query(msg) is True

    for msg in (
        "quelle est la date limite ?",
        "résume le cahier des charges",
        "bonjour",
    ):
        assert _is_similarity_query(msg) is False


@pytest.mark.asyncio
async def test_find_similar_offers_and_awards_returns_active_and_closed_indicatif():
    now = datetime.now(timezone.utc)
    buyer = SimpleNamespace(official_name="Agence Urbaine Casablanca")
    ref_tender = SimpleNamespace(
        portal_id=434071,
        source_type="bdc",
        reference="09/2026",
        title="Développement d'une application informatique de gestion globale des courriers",
        buyer=buyer,
        line_items=[SimpleNamespace(designation="Application web de gestion des courriers")],
        published_at=now - timedelta(days=2),
        deadline_at=now + timedelta(days=4),
        status="active",
        city="Casablanca",
        normalized_city="casablanca",
    )
    active_match = SimpleNamespace(
        portal_id=434999,
        source_type="bdc",
        reference="12/2026",
        title="Conception et développement d'une application informatique de gestion des courriers",
        buyer=buyer,
        published_at=now - timedelta(days=1),
        deadline_at=now + timedelta(days=5),
        status="active",
        city="Casablanca",
        normalized_city="casablanca",
    )
    closed_noise = SimpleNamespace(
        portal_id=435000,
        source_type="bdc",
        reference="13/2026",
        title="Développement d'une application informatique de gestion des courriers",
        buyer=buyer,
        published_at=now - timedelta(days=1),
        deadline_at=now + timedelta(days=5),
        status="clôturé",
        city="Casablanca",
        normalized_city="casablanca",
    )
    fake_award_result = {
        "keywords_used": ["application", "gestion", "courriers"],
        "total_matched": 2,
        "similar_awards": [
            {
                "reference": "04/2026",
                "compound_ref_key": "au-casa:04/2026:2026",
                "title": "Application de gestion des courriers",
                "buyer_name": "Agence Urbaine Casablanca",
                "winner_name": "STE ALPHA TECH",
                "amount_ttc": 62000.0,
                "devis_received_count": 4,
                "published_at": "12/09/2026",
                "similarity_pct": 81.5,
                "same_buyer": True,
                "matched_terms": ["application", "courriers"],
            }
        ],
        "price_estimation": {
            "sample_size": 2,
            "confidence": "Moyenne",
            "is_estimation_benchmark": False,
            "min_mad": 54000.0,
            "p25_mad": 56000.0,
            "median_mad": 62000.0,
            "weighted_avg_mad": 61200.0,
            "p75_mad": 66000.0,
            "max_mad": 70000.0,
            "avg_devis_count": 4.0,
            "competition_level": "Modérée",
        },
        "top_competitors": [{"winner_name": "STE ALPHA TECH", "wins_count": 1}],
        "estimation_comparables": [],
    }

    ctx = _ctx(_FakeSession(ref_tender, [active_match, closed_noise], []))
    with patch(
        "src.engine.award_similarity.AwardSimilarityEngine.find_similar_awards",
        new=AsyncMock(return_value=fake_award_result),
    ):
        res = await execute_tool(
            "find_similar_offers_and_awards",
            {"portal_id": 434071, "scope": "both", "limit": 6},
            ctx,
        )

    assert res["found"] is True
    assert res["matching_mode"] == "lexical_fallback"
    assert res["vector_stats"]["award_vector_hits"] == 0
    assert len(res["active_similar_offers"]) == 1
    assert res["active_similar_offers"][0]["portal_id"] == 434999
    assert res["active_similar_offers"][0]["url"] == "/avis/434999"
    assert res["active_similar_offers"][0]["same_buyer"] is True

    assert len(res["closed_similar_awards"]) == 1
    assert res["closed_similar_awards"][0]["amount_ttc_mad"] == 62000.0
    assert res["price_corridor"]["sample_size"] == 2
    assert res["price_corridor"]["median_mad"] == 62000.0
    assert "indicatif" in res["price_corridor"]["label"].lower()

    assert "similarity:434071" in ctx.retrieved_source_refs
    assert "offer:434999" in ctx.retrieved_source_refs
    assert any(
        c["source_type"] == "similarity" and c["verification_status"] == "INDICATIF"
        for c in ctx.collected_citations
    )


def test_embeddings_math_and_canonical_text():
    from pathlib import Path
    from src.engine.embeddings import (
        EMBEDDING_DIM,
        build_award_embed_text,
        build_tender_embed_text,
        cosine_similarity,
        format_pgvector_literal,
        hybrid_score,
        normalize_l2,
    )

    v = normalize_l2([3.0, 4.0])
    assert round(v[0], 4) == 0.6 and round(v[1], 4) == 0.8
    assert format_pgvector_literal([0.5, -0.25]) == "[0.500000,-0.250000]"
    assert round(cosine_similarity([1.0, 0.0], [1.0, 0.0]), 4) == 1.0
    assert round(cosine_similarity([1.0, 0.0], [0.0, 1.0]), 4) == 0.0

    assert hybrid_score(60.0, None) == 60.0
    assert hybrid_score(0.0, 0.82) == round(0.55 * 82.0, 1)
    assert hybrid_score(80.0, 0.90) == round(0.45 * 80.0 + 0.55 * 90.0, 1)

    t_txt = build_tender_embed_text(
        title="Caméras de sécurité réseau",
        category="Fournitures",
        prestation_type="Vidéosurveillance",
        line_item_titles=["Caméra IP dôme 4MP"],
    )
    assert "Caméras de sécurité réseau" in t_txt and "Caméra IP dôme 4MP" in t_txt
    a_txt = build_award_embed_text(title_raw="Installation vidéosurveillance IP", sector_slug="securite_ip")
    assert "securite ip" in a_txt and "vidéosurveillance" in a_txt

    mig = Path("alembic/versions/034_pgvector_offer_embeddings.py").read_text(encoding="utf-8")
    assert 'down_revision: Union[str, None] = "033_supplier_price_evidence"' in mig
    assert f"vector({EMBEDDING_DIM})" in mig
    assert "USING hnsw (embedding vector_cosine_ops)" in mig


@pytest.mark.asyncio
async def test_hybrid_cosine_fusion_recalls_synonym_awards_and_active_offers():
    import uuid

    now = datetime.now(timezone.utc)
    buyer = SimpleNamespace(official_name="Commune de Rabat")
    ref_tender = SimpleNamespace(
        portal_id=500001,
        source_type="bdc",
        reference="20/2026",
        title="Fourniture de caméras de sécurité réseau",
        main_category="Fournitures",
        prestation_type="Sécurité",
        buyer=buyer,
        line_items=[],
        published_at=now - timedelta(days=2),
        deadline_at=now + timedelta(days=6),
        status="active",
        city="Rabat",
        normalized_city="rabat",
    )
    # Zero lexical overlap ("télésurveillance CCTV") — recalled ONLY via cosine similarity!
    synonym_award_id = uuid.uuid4()
    synonym_award = SimpleNamespace(
        id=synonym_award_id,
        reference="07/2025",
        compound_ref_key="rabat:07/2025:2025",
        title_raw="Acquisition système de télésurveillance CCTV",
        buyer_name_raw="Ministère de l'Intérieur",
        winner_name="STE VISION SEC",
        amount_ttc=48000.0,
        devis_received_count=5,
        published_at=now - timedelta(days=120),
        status="Attribué",
    )
    synonym_active = SimpleNamespace(
        portal_id=500099,
        source_type="bdc",
        reference="31/2026",
        title="Déploiement télésurveillance CCTV bâtiment annexe",
        buyer=SimpleNamespace(official_name="Wilaya"),
        published_at=now - timedelta(days=1),
        deadline_at=now + timedelta(days=5),
        status="active",
        city="Rabat",
        normalized_city="rabat",
    )

    class _HybridFakeSession:
        async def execute(self, stmt):
            sql = str(stmt)
            if "WHERE tenders.portal_id =" in sql:
                return _ScalarResult(one=ref_tender)
            if "FROM awards" in sql:
                return _ScalarResult(many=[synonym_award])
            if "WHERE tenders.portal_id IN" in sql:
                return _ScalarResult(many=[synonym_active])
            return _ScalarResult(many=[])

    dummy_vec = [0.0] * 768
    dummy_vec[0] = 1.0
    ctx = _ctx(_HybridFakeSession())
    with patch("src.engine.embeddings.fetch_stored_tender_embedding", new=AsyncMock(return_value=dummy_vec)), \
         patch("src.engine.embeddings.vector_search_awards", new=AsyncMock(return_value=[(str(synonym_award_id), 0.82)])), \
         patch("src.engine.embeddings.vector_search_active_tenders", new=AsyncMock(return_value=[(500099, 0.79)])):
        res = await execute_tool(
            "find_similar_offers_and_awards",
            {"portal_id": 500001, "scope": "both", "limit": 6},
            ctx,
        )

    assert res["found"] is True
    assert res["matching_mode"] == "hybrid_pgvector_cosine"
    assert res["vector_stats"]["query_embedded"] is True
    assert res["vector_stats"]["award_vector_hits"] == 1
    assert res["vector_stats"]["active_vector_hits"] == 1

    assert len(res["closed_similar_awards"]) == 1
    aw = res["closed_similar_awards"][0]
    assert aw["amount_ttc_mad"] == 48000.0
    assert aw["cosine_sim"] == 0.82
    assert aw["similarity_pct"] == round(0.55 * 82.0, 1)

    assert res["price_corridor"]["sample_size"] == 1
    assert res["price_corridor"]["median_mad"] == 48000.0
    assert "hybride" in res["price_corridor"]["label"].lower()

    assert len(res["active_similar_offers"]) == 1
    assert res["active_similar_offers"][0]["portal_id"] == 500099
    assert res["active_similar_offers"][0]["cosine_sim"] == 0.79
