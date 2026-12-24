from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.engine.buyer_radar import BuyerRadar


class _FakeSqlAlchemyRow(Sequence):
    """Mimics sqlalchemy.engine.row.Row (Sequence, NOT tuple/list)."""

    def __init__(self, *items):
        self._items = items

    def __getitem__(self, idx):
        return self._items[idx]

    def __len__(self):
        return len(self._items)


@pytest.mark.asyncio
async def test_buyer_radar_surfaces_awaiting_tenders_and_relaunch_hint_without_polluting_kpis():
    now = datetime.now(timezone.utc)
    t_new = SimpleNamespace(
        portal_id=10001071550,
        reference="02/2026",
        title="ACQUISITION D'UNE TRACTOPELLE CAT 426 -07 OU ÉQUIVALENT.",
        source_type="ao",
        published_at=now - timedelta(days=14),
        deadline_at=now - timedelta(days=2),
    )
    t_old = SimpleNamespace(
        portal_id=10001057485,
        reference="01/2026",
        title="l’acquisition d’une tractopelle Cat 426 -07 ou équivalent au profit de la Commune Bni Oulid, Province de Taounate.",
        source_type="ao",
        published_at=now - timedelta(days=26),
        deadline_at=now - timedelta(days=23),
    )

    years_res = MagicMock()
    years_res.all.return_value = []
    main_res = MagicMock()
    main_res.all.return_value = []
    other_res = MagicMock()
    other_res.all.return_value = []
    active_cnt_res = MagicMock()
    active_cnt_res.scalar.return_value = 0
    awaiting_cnt_res = MagicMock()
    awaiting_cnt_res.scalar.return_value = 2
    awaiting_rows_res = MagicMock()
    awaiting_rows_res.all.return_value = [
        _FakeSqlAlchemyRow(t_new, 980000.0, "https://www.marchespublics.gov.ma/?refConsultation=1071550"),
        _FakeSqlAlchemyRow(t_old, 910000.0, "https://www.marchespublics.gov.ma/?refConsultation=1057485"),
    ]

    session = AsyncMock()
    session.execute = AsyncMock(
        side_effect=[years_res, main_res, other_res, active_cnt_res, awaiting_cnt_res, awaiting_rows_res]
    )

    radar = BuyerRadar(session)
    prof = await radar.get_buyer_dossier("Commune rurale de BNI OULID", year=2026, source_type="ao")

    assert prof["found"] is False
    assert prof["ao_awards"] == []
    assert prof["top_winners"] == []
    assert prof["reconciliation"]["awaiting_tenders_count"] == 2
    assert len(prof["awaiting_tenders"]) == 2

    by_id = {x["portal_id"]: x for x in prof["awaiting_tenders"]}
    assert by_id[10001071550]["aging_bucket"] == "evaluation"
    assert by_id[10001071550]["estimation_mad"] == 980000.0
    assert by_id[10001071550]["relaunched_by_portal_id"] is None

    assert by_id[10001057485]["aging_bucket"] == "waiting"
    assert by_id[10001057485]["relaunched_by_portal_id"] == 10001071550


@pytest.mark.asyncio
async def test_buyer_radar_returns_tabbed_non_awarded_outcomes_with_reasons_and_award_fallback():
    now = datetime.now(timezone.utc)
    t_ann = SimpleNamespace(
        portal_id=10001064921,
        reference="09/2026",
        title="ACQUISITION D'UN VEHICULE UTILITAIRE",
        source_type="ao",
        deadline_at=now - timedelta(days=10),
        published_at=now - timedelta(days=23),
    )
    to_ann = SimpleNamespace(
        outcome_status="annule",
        cancellation_reason="Vice de procédure (Art. 49)",
        cancellation_mode="in_place",
        superseded_by_portal_id=None,
        check_source="manual_pdf_verified",
        last_checked_at=now - timedelta(days=5),
    )
    t_inf_to = SimpleNamespace(
        portal_id=10001057485,
        reference="01/2026",
        title="TRACTOPELLE CAT 426",
        source_type="ao",
        deadline_at=now - timedelta(days=23),
        published_at=now - timedelta(days=35),
    )
    to_inf = SimpleNamespace(
        outcome_status="infructueux",
        cancellation_reason="Extrait PV du 01/12/2026 : Néant",
        cancellation_mode="extrait_pv",
        superseded_by_portal_id=10001071550,
        check_source="tgr_extrait_pv",
        last_checked_at=now - timedelta(days=1),
    )
    t_inf_aw = SimpleNamespace(
        portal_id=10001050001,
        reference="12/2026",
        title="FOURNITURE DE BUREAUX",
        source_type="ao",
        deadline_at=now - timedelta(days=30),
        published_at=now - timedelta(days=45),
    )
    aw_inf = SimpleNamespace(
        extraction_method="jal_infructueux",
        status="Infructueux",
        published_at=now - timedelta(days=28),
    )

    years_res = MagicMock()
    years_res.all.return_value = []
    main_res = MagicMock()
    main_res.all.return_value = []
    other_res = MagicMock()
    other_res.all.return_value = []
    active_cnt_res = MagicMock()
    active_cnt_res.scalar.return_value = 0
    awaiting_cnt_res = MagicMock()
    awaiting_cnt_res.scalar.return_value = 0
    out_rows_res = MagicMock()
    out_rows_res.all.return_value = [
        _FakeSqlAlchemyRow(to_ann, t_ann, 785600.0, "https://www.marchespublics.gov.ma/?refConsultation=1064921"),
        _FakeSqlAlchemyRow(to_inf, t_inf_to, 910000.0, "https://www.marchespublics.gov.ma/?refConsultation=1057485"),
    ]
    aw_out_res = MagicMock()
    aw_out_res.all.return_value = [
        # Duplicate of 10001057485 -> must be deduplicated in favor of TenderOutcome
        _FakeSqlAlchemyRow(aw_inf, t_inf_to, 910000.0, None),
        # Award-only jal_infructueux -> must be surfaced & enriched from AoJalExtraction
        _FakeSqlAlchemyRow(aw_inf, t_inf_aw, 320000.0, None),
    ]
    jal_reason_res = MagicMock()
    jal_reason_res.all.return_value = [
        _FakeSqlAlchemyRow(10001050001, {"failure_reason": "Aucune offre conforme"}, "https://www.marchespublics.gov.ma/jal/1050001.pdf"),
    ]

    session = AsyncMock()
    session.execute = AsyncMock(
        side_effect=[
            years_res,
            main_res,
            other_res,
            active_cnt_res,
            awaiting_cnt_res,
            out_rows_res,
            aw_out_res,
            jal_reason_res,
        ]
    )

    prof = await BuyerRadar(session).get_buyer_dossier("COMMUNE TEST", year=2026, source_type="ao")
    assert prof["reconciliation"]["annule_outcome_count"] == 1
    assert prof["reconciliation"]["infructueux_outcome_count"] == 2
    assert prof["reconciliation"]["non_awarded_total_count"] == 3
    by_id = {x["portal_id"]: x for x in prof["outcome_tenders"]}
    assert set(by_id.keys()) == {10001064921, 10001057485, 10001050001}
    assert by_id[10001064921]["reason"] == "Vice de procédure (Art. 49)"
    assert by_id[10001057485]["superseded_by_portal_id"] == 10001071550
    assert by_id[10001057485]["check_source"] == "tgr_extrait_pv"
    assert by_id[10001050001]["reason"] == "Aucune offre conforme"
    assert by_id[10001050001]["pdf_url"] == "https://www.marchespublics.gov.ma/jal/1050001.pdf"
