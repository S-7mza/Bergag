"""Regression test: Competitor Radar Trajectoire Pluriannuelle uses exact per-lot amounts."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
import pytest
from sqlalchemy.dialects import postgresql

from src.engine.competitor_radar import CompetitorRadar


@pytest.mark.asyncio
async def test_yearly_trajectory_uses_per_lot_union_all_when_year_filtered():
    captured = []

    async def fake_exec(stmt, *a, **kw):
        captured.append(str(stmt.compile(dialect=postgresql.dialect())))
        m = MagicMock()
        m.all.return_value = []
        m.scalars.return_value.all.return_value = []
        return m

    sess = MagicMock()
    sess.get_bind.return_value = MagicMock()
    sess.get_bind.return_value.dialect.name = "postgresql"
    sess.execute = AsyncMock(side_effect=fake_exec)

    await CompetitorRadar(sess).get_competitor_profile("STE ISOMED SARL", year=2026, source_type="ao")

    yr_sql = [s for s in captured if "yr_combined" in s]
    assert len(yr_sql) == 1
    assert "UNION ALL" in yr_sql[0]
    assert "ao_award_lots" in yr_sql[0]
    assert "tax_basis" in yr_sql[0]
