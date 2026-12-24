"""Regression tests preventing cross-type (BDC<->AO), pre-publication, and unrelated-object award links."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.ingestion.awards.matcher import (
    AwardMatcher,
    infer_award_source_type,
    is_award_compatible_with_tender,
)


def test_taznakhte_ao_10001064921_collision_is_blocked():
    """Exact prod case: BDC 09/2026 (29/04/2026, 23 devis, entretien) must NEVER link to AO 09/2026 (01/12/2026, vehicule)."""
    assert infer_award_source_type(
        compound_ref_key="commune-urbaine-de-taznakht:09-2026:2026",
        devis_received_count=23,
    ) == "bdc"

    assert is_award_compatible_with_tender(
        tender_source_type="ao",
        tender_published_at=datetime(2026, 12, 1, 15, 41, tzinfo=timezone.utc),
        tender_title="ACQUISITION D'UN VEHICULE UTILITAIRE ET D'UN MORTUAIRE AU PROFIT DE LA COMMUNE DE TAZNAKHT",
        award_source_type="",
        award_published_at=datetime(2026, 4, 29, 15, 20, tzinfo=timezone.utc),
        award_title="ACHAT DE MATERIELS D ENTRETIEN",
        award_devis_count=23,
        award_compound_ref_key="commune-urbaine-de-taznakht:09-2026:2026",
    ) is False


def test_healed_ao_award_date_before_synthetic_tender_date_is_allowed():
    """Regression for AO #10001072920: unverified tender.published_at=2026-12-14 vs real PDF award_date=2026-12-11."""
    assert is_award_compatible_with_tender(
        tender_source_type="ao",
        tender_published_at=datetime(2026, 12, 14, tzinfo=timezone.utc),
        tender_title="Fourniture de mobilier de bureau et matériel informatique",
        award_source_type="",
        award_published_at=datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc),
        award_title="Fourniture de mobilier de bureau et materiel informatique",
        award_devis_count=None,
        award_compound_ref_key="AO:1072920",
        tender_published_at_verified=False,
    ) is True
    # Still blocked when tender.published_at IS verified OR when award is BDC
    assert is_award_compatible_with_tender(
        tender_source_type="ao",
        tender_published_at=datetime(2026, 12, 14, tzinfo=timezone.utc),
        tender_title="Fourniture de mobilier de bureau",
        award_source_type="",
        award_published_at=datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc),
        award_title="Fourniture de mobilier de bureau",
        award_devis_count=None,
        award_compound_ref_key="AO:1072920",
        tender_published_at_verified=True,
    ) is False
    assert is_award_compatible_with_tender(
        tender_source_type="ao",
        tender_published_at=datetime(2026, 12, 14, tzinfo=timezone.utc),
        tender_title="Fourniture de mobilier de bureau",
        award_source_type="",
        award_published_at=datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc),
        award_title="Fourniture de mobilier de bureau",
        award_devis_count=5,
        award_compound_ref_key="buyer:10-2026:2026",
        tender_published_at_verified=False,
    ) is False


def test_compatible_bdc_and_ao_matches_pass():
    # Legitimate BDC -> BDC
    assert is_award_compatible_with_tender(
        tender_source_type="bdc",
        tender_published_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
        tender_title="Achat de matériel informatique et imprimantes laser",
        award_source_type="bdc",
        award_published_at=datetime(2026, 3, 25, tzinfo=timezone.utc),
        award_title="Acquisition de materiels informatiques",
        award_devis_count=12,
        award_compound_ref_key="min-test:10-2026:2026",
    ) is True

    # Legitimate AO -> AO (prefix match vehicule / vehicules)
    assert is_award_compatible_with_tender(
        tender_source_type="ao",
        tender_published_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
        tender_title="Acquisition d'un véhicule utilitaire pour la commune",
        award_source_type="",
        award_published_at=datetime(2026, 6, 15, tzinfo=timezone.utc),
        award_title="Fourniture de vehicules utilitaires",
        award_devis_count=None,
        award_compound_ref_key="AO:commune-test:05-2026:2026",
    ) is True


def test_pre_publication_and_unrelated_title_rejected():
    # Same source_type and title, but award published 30 days BEFORE tender
    assert is_award_compatible_with_tender(
        tender_source_type="bdc",
        tender_published_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
        tender_title="Fourniture de produits pharmaceutiques et reactifs",
        award_source_type="bdc",
        award_published_at=datetime(2026, 7, 1, tzinfo=timezone.utc),
        award_title="Fourniture de produits pharmaceutiques et reactifs",
        award_devis_count=6,
    ) is False

    # Same source_type and valid date, but unrelated domain objects
    assert is_award_compatible_with_tender(
        tender_source_type="bdc",
        tender_published_at=datetime(2026, 4, 1, tzinfo=timezone.utc),
        tender_title="Travaux de peinture et etancheite des bureaux",
        award_source_type="bdc",
        award_published_at=datetime(2026, 4, 20, tzinfo=timezone.utc),
        award_title="Acquisition de licences cloud microsoft",
        award_devis_count=8,
    ) is False


@pytest.mark.asyncio
async def test_award_matcher_rejects_cross_type_candidate_cached_and_uncached():
    # Cached path: buyer has only an AO with same compound_natural_key
    sess_cached = AsyncMock()
    res_cached = MagicMock()
    res_cached.all.return_value = [
        (
            10001064921,
            "commune-urbaine-de-taznakht:09/2026:2026",
            "09/2026",
            "ao",
            datetime(2026, 12, 1, tzinfo=timezone.utc),
            "ACQUISITION D'UN VEHICULE UTILITAIRE ET D'UN MORTUAIRE",
        )
    ]
    sess_cached.execute = AsyncMock(return_value=res_cached)

    m_cached = AwardMatcher(sess_cached, cache_buyers=True)
    tid = await m_cached.find_matching_tender(
        buyer_name="Commune urbaine de TAZNAKHT",
        reference="09/2026",
        title="ACHAT DE MATERIELS D ENTRETIEN",
        published_at=datetime(2026, 4, 29, tzinfo=timezone.utc),
        compound_ref_key="commune-urbaine-de-taznakht:09-2026:2026",
        devis_received_count=23,
    )
    assert tid is None

    # Uncached path: returns empty for expected_src='bdc'
    sess_unc = AsyncMock()
    empty_res = MagicMock()
    empty_res.all.return_value = []
    sess_unc.execute = AsyncMock(return_value=empty_res)

    m_unc = AwardMatcher(sess_unc, cache_buyers=False)
    tid2 = await m_unc.find_matching_tender(
        buyer_name="Commune urbaine de TAZNAKHT",
        reference="09/2026",
        title="ACHAT DE MATERIELS D ENTRETIEN",
        published_at=datetime(2026, 4, 29, tzinfo=timezone.utc),
        compound_ref_key="commune-urbaine-de-taznakht:09-2026:2026",
        devis_received_count=23,
    )
    assert tid2 is None
