import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
import pytest

from src.models.tender import Award, Buyer, Tender, TenderOutcome
from src.engine.dossier_followup import DossierFollowupService, _serialize_outcome
from src.engine.cancellation_tracker import (
    is_cancellation_notice,
    reconcile_database_cancellations,
)


def _scalar_result(val):
    res = MagicMock()
    res.scalar_one_or_none.return_value = val
    scalars = MagicMock()
    scalars.first.return_value = val
    scalars.all.return_value = [val] if val is not None else []
    res.scalars.return_value = scalars
    return res


def _list_result(vals):
    res = MagicMock()
    scalars = MagicMock()
    scalars.first.return_value = vals[0] if vals else None
    scalars.all.return_value = vals
    res.scalars.return_value = scalars
    return res


@pytest.mark.asyncio
async def test_dossier_followup_resolves_award_price_and_delta():
    now = datetime.now(timezone.utc)
    buyer = Buyer(id=uuid.uuid4(), slug="commune-test", official_name="Commune Test", buyer_type="commune")
    tender = Tender(
        portal_id=900101,
        source_type="bdc",
        reference="35/2026",
        compound_natural_key="commune-test:35-2026:2026",
        buyer_id=buyer.id,
        title="Acquisition matériel informatique",
        main_category="Fournitures",
        published_at=now - timedelta(days=10),
        deadline_at=now - timedelta(days=2),
        status="active",
    )
    tender.buyer = buyer

    award = Award(
        id=uuid.uuid4(),
        tender_id=None,
        compound_ref_key="commune-test:35-2026:2026",
        reference="35/2026",
        buyer_name_raw="Commune Test",
        title_raw="Acquisition matériel informatique",
        winner_name="OMNIDATA MAROC SA",
        amount_ttc=Decimal("184500.00"),
        devis_received_count=4,
        status="Attribué",
        published_at=now - timedelta(days=1),
    )

    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.execute.side_effect = [
        _scalar_result(tender),   # Tender lookup
        _scalar_result(None),     # TenderOutcome lookup
        _scalar_result(None),     # Award by tender_id
        _scalar_result(award),    # Award by compound_ref_key
    ]

    outcome = await DossierFollowupService.resolve_dossier_outcome(
        session=mock_session,
        portal_id=900101,
        force_live=False,
        bid_amount_mad=195000.0,
    )

    assert outcome["status"] == "attribue"
    assert outcome["winner_name"] == "OMNIDATA MAROC SA"
    assert outcome["awarded_amount_ttc"] == 184500.0
    assert outcome["devis_count"] == 4
    assert outcome["bid_delta_mad"] == 10500.0
    assert award.tender_id == 900101
    assert tender.status == "attribue"


@pytest.mark.asyncio
async def test_dossier_followup_cancellation_provenance_modes():
    now = datetime.now(timezone.utc)
    buyer_id = uuid.uuid4()

    t_orig = Tender(
        portal_id=900201,
        source_type="bdc",
        reference="14/2026",
        compound_natural_key="ministere-test:14-2026:2026",
        buyer_id=buyer_id,
        title="Prestations de maintenance réseau",
        main_category="Services",
        published_at=now - timedelta(days=7),
        deadline_at=now + timedelta(days=3),
        status="active",
    )
    t_cancel = Tender(
        portal_id=900202,
        source_type="bdc",
        reference="DA14/2026",
        compound_natural_key="ministere-test:da14-2026:2026",
        buyer_id=buyer_id,
        title="Décision d'annulation du bon de commande n° 14/2026",
        main_category="Services",
        published_at=now - timedelta(days=1),
        deadline_at=now + timedelta(days=1),
        status="active",
    )
    t_inplace = Tender(
        portal_id=900203,
        source_type="bdc",
        reference="19/2026",
        compound_natural_key="ministere-test:19-2026:2026",
        buyer_id=buyer_id,
        title="Fourniture serveurs",
        main_category="Fournitures",
        published_at=now - timedelta(days=5),
        deadline_at=now + timedelta(days=2),
        status="annule",
    )
    t_replacement = Tender(
        portal_id=900205,
        source_type="bdc",
        reference="22B/2026",
        compound_natural_key="ministere-test:22b-2026:2026",
        buyer_id=buyer_id,
        title="Audit sécurité SI (Annule et remplace avis n° 22/2026)",
        main_category="Services",
        published_at=now,
        deadline_at=now + timedelta(days=6),
        status="active",
    )

    assert is_cancellation_notice(t_replacement.title, t_replacement.reference) is False
    assert is_cancellation_notice(t_cancel.title, t_cancel.reference) is True

    # Dedicated notice provenance
    mock_sess_ded = AsyncMock()
    mock_sess_ded.add = MagicMock()
    mock_sess_ded.execute.side_effect = [
        _scalar_result(t_orig),
        _scalar_result(None),       # TenderOutcome
        _scalar_result(None),       # Award by tender_id
        _scalar_result(None),       # Award by compound_ref_key
        _list_result([t_cancel]),   # Dedicated cancellation notice in DB
    ]
    out_ded = await DossierFollowupService.resolve_dossier_outcome(mock_sess_ded, 900201, force_live=False)
    assert out_ded["status"] == "annule"
    assert out_ded["cancellation_mode"] == "dedicated_notice"
    assert out_ded["cancellation_source_portal_id"] == 900202
    assert out_ded["cancellation_source_ref"] == "DA14/2026"

    # In-place cancellation provenance
    mock_sess_inp = AsyncMock()
    mock_sess_inp.add = MagicMock()
    mock_sess_inp.execute.side_effect = [
        _scalar_result(t_inplace),
        _scalar_result(None),       # TenderOutcome
        _scalar_result(None),       # Award by tender_id
        _scalar_result(None),       # Award by compound_ref_key
        _list_result([]),           # No dedicated notice
    ]
    out_inp = await DossierFollowupService.resolve_dossier_outcome(mock_sess_inp, 900203, force_live=False)
    assert out_inp["status"] == "annule"
    assert out_inp["cancellation_mode"] == "in_place"

    # Replacement tender provenance via _serialize_outcome
    rep_outcome = TenderOutcome(
        tender_id=900204,
        outcome_status="replaced",
        cancellation_mode="annule_et_remplace",
        cancellation_source_portal_id=900205,
        cancellation_source_ref="22B/2026",
        cancellation_reason=t_replacement.title,
        superseded_by_portal_id=900205,
    )
    out_rep = _serialize_outcome(rep_outcome)
    assert out_rep["status"] == "replaced"
    assert out_rep["cancellation_mode"] == "annule_et_remplace"
    assert out_rep["superseded_by_portal_id"] == 900205
