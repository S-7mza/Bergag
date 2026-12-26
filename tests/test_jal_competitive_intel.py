"""Offline unit tests for JAL competitive intelligence extractor, tool registration, and embedding retry."""

from __future__ import annotations

from unittest.mock import MagicMock, patch


def test_extract_jal_rejection_motifs_and_counts():
    from src.ingestion.ao.jal_competitive_intel import (
        build_jal_insight_embed_text,
        extract_jal_competitive_intel,
    )

    text = (
        "Extrait du procès-verbal de la séance d'ouverture des plis. "
        "Nombre de concurrents : 6 concurrents ont déposé leurs plis. "
        "2 concurrents écartés : l'offre de la société X a été écartée pour caution provisoire non conforme, "
        "et l'offre de la société Y a été jugée anormalement basse. "
        "Barème / note technique éliminatoire appliquée."
    )
    res = extract_jal_competitive_intel(text, doc_type="extrait_pv", outcome="attribue")
    assert res["has_rich_signal"] is True
    assert res["bidder_count"] == 6
    assert res["rejected_count"] == 2
    assert res["technical_scores_present"] is True
    codes = {m["code"] for m in res["rejection_motifs"]}
    assert "CAUTION_NON_CONFORME" in codes
    assert "OAB_ANORMALEMENT_BASSE" in codes
    assert "OFFRE_ECARTEE_AUTRE" not in codes  # suppressed when specific motif fired
    assert res["excerpt"]

    emb_txt = build_jal_insight_embed_text({**res, "buyer_slug": "cour-des-comptes"})
    assert "extrait pv" in emb_txt
    assert "Caution provisoire" in emb_txt


def test_extract_jal_cancellation_and_empty_text_never_invents():
    from src.ingestion.ao.jal_competitive_intel import extract_jal_competitive_intel

    c = extract_jal_competitive_intel(
        "Avis d'annulation de l'appel d'offres n° 14/2026 suite à indisponibilité des crédits budgétaires.",
        doc_type="annulation",
        outcome="annule",
    )
    assert c["has_rich_signal"] is True
    assert c["cancellation_reason"] == "Crédits / budget indisponibles"
    assert c["bidder_count"] is None
    assert c["rejected_count"] is None

    empty_def = extract_jal_competitive_intel("", doc_type="resultat_definitif", outcome="attribue")
    assert empty_def["has_rich_signal"] is False
    assert empty_def["bidder_count"] is None
    assert empty_def["rejection_motifs"] == []


def test_embed_texts_sync_retries_transient_error():
    from src.engine.embeddings import EMBEDDING_DIM, embed_texts_sync

    fake_emb = MagicMock()
    fake_emb.values = [1.0] + [0.0] * (EMBEDDING_DIM - 1)
    fake_resp = MagicMock()
    fake_resp.embeddings = [fake_emb]

    calls = {"n": 0}

    def _flaky_embed(**_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("RemoteProtocolError: peer closed connection")
        return fake_resp

    fake_client = MagicMock()
    fake_client.models.embed_content.side_effect = _flaky_embed

    import sys
    import types as _types

    fake_genai = _types.ModuleType("google.genai")
    fake_genai.Client = MagicMock(return_value=fake_client)
    fake_genai.types = _types.SimpleNamespace(EmbedContentConfig=lambda **kw: kw)
    fake_google = _types.ModuleType("google")
    fake_google.genai = fake_genai

    with patch.dict(sys.modules, {"google": fake_google, "google.genai": fake_genai, "google.genai.types": fake_genai.types}), patch("src.engine.embeddings.time.sleep"):
        vecs = embed_texts_sync(["hello"], api_key="test-key", dim=EMBEDDING_DIM)

    assert calls["n"] == 2
    assert len(vecs) == 1 and len(vecs[0]) == EMBEDDING_DIM


def test_query_jal_competitive_intel_tool_registered():
    from src.engine.agent.tools import INTENT_TOOL_SUBSETS, TOOL_REGISTRY

    assert "query_jal_competitive_intel" in TOOL_REGISTRY
    assert "query_jal_competitive_intel" in INTENT_TOOL_SUBSETS["radar_qa"]
    assert "query_jal_competitive_intel" in INTENT_TOOL_SUBSETS["mixed"]
