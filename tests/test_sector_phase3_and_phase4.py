"""Phase 3 & Phase 4 tests: Alembic 025 provenance, Tender+LineItem backfill, sector diagnostics, save-time lint gate, and admin review/override APIs."""
from __future__ import annotations

import ast
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

from fastapi.testclient import TestClient
import pytest

from scripts.backfill_award_enrichment import backfill_sector_awards
from src.api.auth import User, get_current_user
from src.api.main import app
from src.database.session import get_db_session
from src.engine.award_enrichment import enrich_award
from src.engine.competitor_radar import get_radar_sector_catalog
from src.engine.sector_matcher import diagnose_sector_near_miss, rank_sector_candidates
from src.models.tender import Award


def _admin_user() -> User:
    return User(
        id="adm-sec-p4",
        email="admin@bergag.ma",
        full_name="Admin",
        title="Admin",
        role="admin",
        avatar_color="#6366f1",
        permissions=["*"],
        is_active=True,
        is_platform_admin=True,
    )


def test_migration_025_sector_provenance_contract_and_award_fields():
    mig_path = Path("alembic/versions/025_sector_signal_provenance.py")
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

    assert assigns.get("revision") == "025_sector_signal_provenance"
    assert assigns.get("down_revision") == "024_art91_signal_provenance"
    assert {"upgrade", "downgrade"}.issubset(funcs)
    for col in (
        "sector_source",
        "sector_score",
        "sector_margin",
        "sector_runner_up",
        "sector_match_status",
    ):
        assert hasattr(Award, col)


def test_enrich_award_populates_provenance_and_protects_manual():
    aw_auto = Award(
        tender_id=101,
        compound_ref_key="buyer:1/2026:2026",
        buyer_name_raw="MINISTERE TEST",
        title_raw="Acquisition de matériel informatique",
        winner_name="TECH MAROC SARL",
    )
    enrich_award(
        aw_auto,
        designations_text="Serveurs rack et switches réseau",
        main_category="Fournitures",
    )
    assert aw_auto.sector_slug == "it_hardware"
    assert aw_auto.sector_source in ("signals", "hybrid_a4")
    assert aw_auto.sector_match_status in ("accepted", "review")
    assert isinstance(aw_auto.sector_score, float) and aw_auto.sector_score > 0
    assert aw_auto.winner_key == "techmaroc"

    aw_manual = Award(
        tender_id=102,
        compound_ref_key="buyer:2/2026:2026",
        buyer_name_raw="MINISTERE TEST",
        title_raw="Acquisition d'ordinateurs portables et imprimantes",
        winner_name="MEDEQUIP SARL",
        sector_slug="medical_sante",
        sector_source="manual",
        sector_match_status="accepted",
        sector_confidence=1.0,
    )
    enrich_award(aw_manual, main_category="Fournitures")
    assert aw_manual.sector_slug == "medical_sante"
    assert aw_manual.sector_source == "manual"
    assert aw_manual.winner_key == "medequip"


@pytest.mark.asyncio
async def test_backfill_sector_awards_joins_tender_and_line_items():
    id_li = uuid.uuid4()
    id_unres = uuid.uuid4()

    count_res = MagicMock()
    count_res.scalar.return_value = 2

    rows_batch = [
        SimpleNamespace(
            id=id_li,
            tender_id=501,
            title_raw="Fourniture de matériels et accessoires divers pour administration",
            winner_name="ALPHATECH SARL",
            legal_nature_code=None,
            main_category="Fournitures",
        ),
        SimpleNamespace(
            id=id_unres,
            tender_id=None,
            title_raw="Prestations administratives diverses sans précision",
            winner_name="BETA PRESTATIONS",
            legal_nature_code=None,
            main_category="Services",
        ),
    ]
    batch_res = MagicMock()
    batch_res.all.return_value = rows_batch

    li_res = MagicMock()
    li_res.all.return_value = [
        (501, "Serveur rack Dell PowerEdge et pare-feu Fortinet", "32 Go RAM SSD NVMe"),
    ]

    update_ok = MagicMock()
    empty_batch = MagicMock()
    empty_batch.all.return_value = []

    executed_stmts = []

    async def _fake_exec(stmt, *args, **kwargs):
        executed_stmts.append(stmt)
        idx = len(executed_stmts)
        if idx == 1:
            return count_res
        if idx == 2:
            return batch_res
        if idx == 3:
            return li_res
        if idx in (4, 5):
            return update_ok
        return empty_batch

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_fake_exec)
    session.commit = AsyncMock()

    stats = await backfill_sector_awards(session, force=True, batch_size=50)
    assert stats["total_candidates"] == 2
    assert stats["processed"] == 2
    assert stats["accepted"] >= 1
    assert stats["unresolved"] >= 1
    session.commit.assert_awaited_once()

    # Check the count query explicitly excludes manual rows
    sql_count = str(executed_stmts[0])
    assert "sector_source" in sql_count

    # Verify update parameters enriched row 1 via joined LineItems into it_hardware
    upd1_params = executed_stmts[3].compile().params
    assert upd1_params["sector_slug"] == "it_hardware"
    assert upd1_params["sector_source"] in ("signals", "hybrid_a4")


def test_diagnose_sector_near_miss_and_rank_sector_candidates():
    catalog = get_radar_sector_catalog()

    diag_none = diagnose_sector_near_miss("Objet abstrait sans rapport xyzqwk", catalog)
    assert diag_none["miss_reason_code"] == "no_signal"
    assert diag_none["nearest_slug"] is None

    diag_single = diagnose_sector_near_miss(
        "Fourniture et installation de matériels divers pour bureau",
        catalog,
        main_category="Fournitures",
    )
    assert diag_single["miss_reason_code"] in (
        "single_contextual_hit",
        "below_score_floor",
        "penalized_below_floor",
        "title_veto",
        "no_signal",
    )

    ranked = rank_sector_candidates(
        "Acquisition de serveurs informatiques et climatisation de précision pour salle IT",
        catalog,
        main_category="Fournitures",
    )
    assert ranked["detected_action"] == "fourniture"
    cands = ranked["candidates"]
    assert len(cands) == len(catalog)
    assert [c["rank"] for c in cands] == list(range(1, len(catalog) + 1))
    top_slugs = [c["slug"] for c in cands[:4]]
    assert "it_hardware" in top_slugs


def test_put_profile_yaml_enforces_sector_linter_at_save_time():
    app.dependency_overrides[get_current_user] = _admin_user
    base_yaml = (
        'version: "1.0"\n'
        'tenant_id: "probe-morocco"\n'
        'profile_name: "Probe Unique Label"\n'
        'macro_filters:\n'
        '  categories: ["Fournitures"]\n'
        '  prestation_types: []\n'
        '  geographic_coverage: {mode: "national"}\n'
        '  financial_bands: {min_amount_mad: 0, max_amount_mad: 500000}\n'
        '  minimum_deadline_hours: 0\n'
        'catalog: []\n'
        'negative_constraints: {keywords: [], disallowed_buyer_types: []}\n'
        'scoring_weights: {line_item_coverage: 0.4, semantic_similarity: 0.3, feasibility_proximity: 0.2, commercial_attractiveness: 0.1}\n'
    )
    try:
        client = TestClient(app)

        # 1. Colliding annexe4_code already owned by `it_hardware`
        bad_collision_yaml = base_yaml + (
            'radar:\n'
            '  enabled: true\n'
            '  display_label: "Probe Unique Label"\n'
            '  short_label: "Probe"\n'
            '  annexe4_codes: ["annexe4_fourn_it_materiel"]\n'
            '  signals:\n'
            '    strong: ["spectroscopie avancée"]\n'
        )
        res1 = client.put("/api/profiles/test_lint_probe/yaml", json={"yaml_content": bad_collision_yaml})
        assert res1.status_code == 400
        assert "annexe4_codes" in res1.json()["detail"]

        # 2. Signal self-conflict with title_exclusions
        bad_conflict_yaml = base_yaml.replace("Probe Unique Label", "Probe Unique Label 2") + (
            'radar:\n'
            '  enabled: true\n'
            '  display_label: "Probe Unique Label 2"\n'
            '  short_label: "Probe2"\n'
            '  signals:\n'
            '    strong: ["spectroscopie"]\n'
            '  title_exclusions: ["spectroscopie"]\n'
        )
        res2 = client.put("/api/profiles/test_lint_probe/yaml", json={"yaml_content": bad_conflict_yaml})
        assert res2.status_code == 400
        assert "signals and exclusions" in res2.json()["detail"]
    finally:
        app.dependency_overrides.clear()


def test_sector_admin_endpoints_end_to_end(monkeypatch):
    aw1 = uuid.uuid4()
    aw2 = uuid.uuid4()

    # 1. /unclassified
    uncl_rows = MagicMock()
    uncl_rows.all.return_value = [
        SimpleNamespace(
            id=aw1,
            tender_id=801,
            reference="10/2026",
            buyer_name_raw="MINISTERE EQUIPEMENT",
            title_raw="Acquisition d'ordinateurs portables et imprimantes réseau",
            amount_ttc=Decimal("120000"),
            sector_slug=None,
            sector_source=None,
            legal_nature_code=None,
            main_category="Fournitures",
        ),
        SimpleNamespace(
            id=aw2,
            tender_id=None,
            reference="11/2026",
            buyer_name_raw="COMMUNE TEST",
            title_raw="Dossier spécifique xyzwq inconnu",
            amount_ttc=Decimal("45000"),
            sector_slug="autre",
            sector_source="none",
            legal_nature_code=None,
            main_category="Services",
        ),
    ]
    uncl_li = MagicMock()
    uncl_li.all.return_value = [(801, "PC Portable HP ProBook", "")]
    uncl_sess = AsyncMock()
    uncl_sess.execute = AsyncMock(side_effect=[uncl_rows, uncl_li])

    async def _db_uncl():
        yield uncl_sess

    app.dependency_overrides[get_current_user] = _admin_user
    app.dependency_overrides[get_db_session] = _db_uncl
    try:
        client = TestClient(app)
        r_uncl = client.get("/api/profiles/sectors/unclassified")
        assert r_uncl.status_code == 200
        d_uncl = r_uncl.json()
        assert d_uncl["classified_count"] == 1
        assert d_uncl["unclassified_count"] == 1
        assert d_uncl["items"][0]["sample_title"] == "Dossier spécifique xyzwq inconnu"
        assert "miss_reason_code" in d_uncl["items"][0]
        assert "ai_missing_prompt" in d_uncl

        # 2. /review
        rev_rows = MagicMock()
        rev_rows.all.return_value = [
            SimpleNamespace(
                id=aw1,
                tender_id=802,
                reference="22/2026",
                buyer_name_raw="CHU RABAT",
                title_raw="Fourniture informatique et matériel médical pour laboratoire",
                amount_ttc=Decimal("250000"),
                sector_slug="it_hardware",
                sector_match_status="review",
                sector_margin=0.4,
                legal_nature_code=None,
                main_category="Fournitures",
            )
        ]
        rev_li = MagicMock()
        rev_li.all.return_value = [(802, "Ordinateur de bureau et analyseur biochimique", "")]
        rev_sess = AsyncMock()
        rev_sess.execute = AsyncMock(side_effect=[rev_rows, rev_li])

        async def _db_rev():
            yield rev_sess

        app.dependency_overrides[get_db_session] = _db_rev
        r_rev = client.get("/api/profiles/sectors/review")
        assert r_rev.status_code == 200
        d_rev = r_rev.json()
        assert d_rev["scanned"] == 1
        if d_rev["review_count"] > 0:
            assert d_rev["items"][0]["match_status"] == "review"
            assert "runner_up" in d_rev["items"][0]

        # 3. /candidates (DB enrichment with LineItems)
        cand_row = MagicMock()
        cand_row.first.return_value = SimpleNamespace(
            title_raw="Achat d'équipements",
            tender_id=803,
            sector_slug="autre",
            legal_nature_code=None,
            main_category="Fournitures",
            portal_id=803,
        )
        cand_li = MagicMock()
        cand_li.all.return_value = [("Switch Cisco Catalyst 24 ports", "PoE+ Gigabit")]
        cand_sess = AsyncMock()
        cand_sess.execute = AsyncMock(side_effect=[cand_row, cand_li])

        async def _db_cand():
            yield cand_sess

        app.dependency_overrides[get_db_session] = _db_cand
        r_cand = client.post("/api/profiles/sectors/candidates", json={"award_id": str(aw1)})
        assert r_cand.status_code == 200
        d_cand = r_cand.json()
        assert d_cand["line_items_total"] == 1
        assert d_cand["candidates"][0]["slug"] == "it_hardware"

        # 4. /override validation + manual persistence
        r_bad_ov = client.post(
            "/api/profiles/sectors/override",
            json={"award_id": str(aw1), "sector_slug": "secteur_inexistant"},
        )
        assert r_bad_ov.status_code == 400

        ov_exec_res = MagicMock()
        ov_exec_res.rowcount = 1
        ov_sess = AsyncMock()
        ov_sess.execute = AsyncMock(return_value=ov_exec_res)
        ov_sess.commit = AsyncMock()

        async def _db_ov():
            yield ov_sess

        app.dependency_overrides[get_db_session] = _db_ov
        r_ov = client.post(
            "/api/profiles/sectors/override",
            json={"award_id": str(aw1), "sector_slug": "it_hardware"},
        )
        assert r_ov.status_code == 200
        d_ov = r_ov.json()
        assert d_ov["sector_source"] == "manual"
        assert d_ov["sector_slug"] == "it_hardware"
        ov_sess.commit.assert_awaited_once()
        upd_stmt = ov_sess.execute.call_args.args[0]
        assert upd_stmt.compile().params["sector_source"] == "manual"

        # 5. /sync
        import scripts.backfill_award_enrichment as backfill_mod

        async def _fake_backfill(session, *, dry_run=False, force=False, batch_size=1500):
            return {"sector_version": "test-v", "processed": 12, "accepted": 10, "review_flagged": 1, "unresolved": 1}

        monkeypatch.setattr(backfill_mod, "backfill_sector_awards", _fake_backfill)
        r_sync = client.post("/api/profiles/sectors/sync?force=false")
        assert r_sync.status_code == 200
        assert r_sync.json()["success"] is True
        assert r_sync.json()["stats"]["processed"] == 12
    finally:
        app.dependency_overrides.clear()


def test_sector_sync_stream_auto_catchup_and_ui_buttons(monkeypatch):
    import json as _json
    from src.engine.competitor_radar import classify_award_sector
    from src.workers.tasks import task_sync_sector_catalog
    import scripts.backfill_award_enrichment as backfill_mod

    # 1) BTP priority phrase resolves "ACHAT DE BUSES" cleanly as accepted
    buses = classify_award_sector("ACHAT DE BUSES")
    assert buses["slug"] == "btp_construction"
    assert buses["match_status"] == "accepted"

    # 2) Post-deploy worker registration includes task_sync_sector_catalog
    assert callable(task_sync_sector_catalog)
    arq_src = Path("src/workers/arq_worker.py").read_text(encoding="utf-8")
    assert "task_sync_sector_catalog" in arq_src

    # 3) Streaming NDJSON /api/profiles/sectors/sync/stream + UI controls
    async def _fake_stream_backfill(session, *, dry_run=False, force=False, batch_size=1500, progress_cb=None):
        if progress_cb is not None:
            await progress_cb({"type": "progress", "pct": 35, "stage": "Secteurs DB : 5 / 12", "scanned": 5, "total": 12})
        return {"sector_version": "test-v2", "total_candidates": 12, "processed": 12, "accepted": 11, "review_flagged": 1, "unresolved": 0}

    fake_sess = AsyncMock()

    async def _fake_db():
        yield fake_sess

    monkeypatch.setattr(backfill_mod, "backfill_sector_awards", _fake_stream_backfill)
    app.dependency_overrides[get_current_user] = _admin_user
    app.dependency_overrides[get_db_session] = _fake_db
    try:
        client = TestClient(app)
        stream_res = client.get("/api/profiles/sectors/sync/stream?force=false")
        assert stream_res.status_code == 200, stream_res.text
        evts = [_json.loads(ln) for ln in stream_res.text.splitlines() if ln.strip()]
        assert any(e.get("type") == "progress" and e.get("pct") == 35 for e in evts)
        done = [e for e in evts if e.get("type") == "complete"]
        assert len(done) == 1
        assert done[0]["pct"] == 100
        assert done[0]["data"]["stats"]["processed"] == 12

        radar_html = client.get("/radar").text
        assert "syncSectorsDb(false)" in radar_html
        assert "sectorSyncProgress" in radar_html

        prof_html = client.get("/admin/profils").text
        assert "syncSectorsDb(false)" in prof_html
        assert "sectorSyncProgress" in prof_html

        radar_js = client.get("/static/js/pages/radar.js").text
        assert "/api/profiles/sectors/sync/stream" in radar_js

        prof_js = client.get("/static/js/pages/admin_profiles.js").text
        assert "/api/profiles/sectors/sync/stream" in prof_js
    finally:
        app.dependency_overrides.clear()
