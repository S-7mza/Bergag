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
