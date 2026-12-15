"""Phase 3 tests: Alembic 024 provenance columns, safe auto-resync preserving manual edits, and multi-nature telemetry."""
from __future__ import annotations

import ast
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest

from scripts.sync_art91_from_db import sync_art91_awards
from src.engine.art91_mapping import ART91_MAPPING_VERSION
from src.models.tender import Award


def test_migration_024_provenance_contract_and_award_fields():
    mig_path = Path("alembic/versions/024_art91_signal_provenance.py")
    assert mig_path.exists()
    source = mig_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assigns = {}
    funcs = set()
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and isinstance(node.value, ast.Constant):
            assigns[node.target.id] = node.value.value
        elif isinstance(node, ast.FunctionDef):
            funcs.add(node.name)
    assert assigns.get("revision") == "024_art91_signal_provenance"
    assert assigns.get("down_revision") == "023_art91_legal_dimensions"
    assert {"upgrade", "downgrade"}.issubset(funcs)
    for col in (
        "legal_nature_source",
        "legal_nature_score",
        "legal_nature_margin",
        "legal_nature_runner_up",
        "legal_nature_match_status",
    ):
        assert hasattr(Award, col)


@pytest.mark.asyncio
async def test_sync_art91_awards_protects_manual_rows_and_populates_signal_provenance():
    now = datetime(2026, 6, 15, tzinfo=timezone.utc)
    id_sig = uuid.uuid4()
    id_exact = uuid.uuid4()
    id_unres = uuid.uuid4()

    rows_batch = [
        SimpleNamespace(
            id=id_sig,
            tender_id=101,
            compound_ref_key="commune-test:01/2026:2026",
            buyer_name_raw="COMMUNE TEST",
            title_raw="Achat de matériel divers",
            amount_ttc=Decimal("45000.00"),
            status="Attribué",
            published_at=now,
            amount_status=None,
            tax_basis=None,
            record_lifecycle_status=None,
            source_type="bdc",
            main_category="Fournitures",
            prestation_type=None,
        ),
        SimpleNamespace(
            id=id_exact,
            tender_id=102,
            compound_ref_key="commune-test:02/2026:2026",
            buyer_name_raw="COMMUNE TEST",
            title_raw="Achat spécial",
            amount_ttc=Decimal("25000.00"),
            status="Attribué",
            published_at=now,
            amount_status="published",
            tax_basis="ttc",
            record_lifecycle_status="active",
            source_type="bdc",
            main_category="Fournitures",
            prestation_type="Fournitures de bureau et papeterie",
        ),
        SimpleNamespace(
            id=id_unres,
            tender_id=None,
            compound_ref_key="commune-test:03/2026:2026",
            buyer_name_raw="COMMUNE TEST",
            title_raw="Dossier administratif ledit marché",
            amount_ttc=Decimal("10000.00"),
            status="Attribué",
            published_at=now,
            amount_status="published",
            tax_basis="ttc",
            record_lifecycle_status="active",
            source_type="bdc",
            main_category="Fournitures",
            prestation_type=None,
        ),
    ]

    executed_stmts = []
    res_count = MagicMock()
    res_count.scalar.return_value = 3
    res_batch = MagicMock()
    res_batch.all.return_value = rows_batch
    res_li = MagicMock()
    res_li.all.return_value = [(101, "Imprimante à badges Evolis et ruban", "Cartes PVC vierges")]
    res_empty = MagicMock()
    res_empty.all.return_value = []

    call_idx = {"n": 0}

    async def _fake_execute(stmt, *args, **kwargs):
        executed_stmts.append(stmt)
        idx = call_idx["n"]
        call_idx["n"] += 1
        if idx == 0:
            return res_count
        if idx == 1:
            return res_batch
        if idx == 2:
            return res_li
        if str(stmt).lstrip().upper().startswith("UPDATE"):
            return MagicMock()
        return res_empty

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_fake_execute)
    session.commit = AsyncMock()

    stats = await sync_art91_awards(session, force=False)
    assert stats["mapping_version"] == ART91_MAPPING_VERSION
    assert stats["processed"] == 3
    assert stats["resolved_exact"] == 1
    assert stats["resolved_signals"] == 1
    assert stats["unresolved"] == 1

    # Verify the candidate query enforces both manual protection and stale-version selection
    count_sql = str(executed_stmts[0])
    assert "legal_nature_source" in count_sql
    assert "manual" in repr(executed_stmts[0].compile().params)
    assert "art91_mapping_version" in count_sql

    # Inspect UPDATE statements emitted for the 3 awards
    updates = [s for s in executed_stmts if str(s).lstrip().upper().startswith("UPDATE")]
    assert len(updates) == 3

    by_id = {}
    for u in updates:
        params = u.compile().params
        target_id = next(v for k, v in params.items() if isinstance(v, uuid.UUID))
        by_id[target_id] = params

    assert by_id[id_sig]["legal_nature_code"] == "annexe4_fourn_it_materiel"
    assert by_id[id_sig]["legal_nature_source"] == "yaml_signals"
    assert by_id[id_sig]["art91_mapping_version"] == ART91_MAPPING_VERSION
    assert by_id[id_sig]["legal_nature_match_status"] in ("accepted", "review")
    assert (by_id[id_sig]["legal_nature_score"] or 0.0) > 0.0

    assert by_id[id_exact]["legal_nature_code"] == "annexe4_fourn_bureau_papeterie"
    assert by_id[id_exact]["legal_nature_source"] == "legal_natures_exact"
    assert by_id[id_exact]["legal_nature_match_status"] == "accepted"

    assert by_id[id_unres]["legal_nature_code"] == "unresolved"
    assert by_id[id_unres]["legal_nature_source"] == "unresolved"
    assert by_id[id_unres]["legal_nature_match_status"] == "unresolved"
