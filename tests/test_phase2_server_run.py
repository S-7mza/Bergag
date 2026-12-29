"""Phase 2 offline tests: server-owned run state, snapshot contract, stale lease detection,
checkpointed stage ETA, deduplication hash, ARQ registration, and SSE/visibility guards.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from src.engine.v3.server_run import (
    STALE_HEARTBEAT_S,
    build_initial_stages,
    build_run_snapshot,
    compute_eta_s,
    compute_run_dedup_hash,
    extract_early_findings,
    is_run_stale,
)
from src.models.ai_auto import AiAnalysisRun


def test_snapshot_contract_and_stale_lease_becomes_stopped():
    now = datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc)
    rid = uuid.uuid4()
    fresh_row = SimpleNamespace(
        id=rid,
        portal_id=10001073457,
        run_seq=42,
        status="running",
        publication_status="DRAFT",
        verification_status="CURRENT",
        counted=False,
        heartbeat_at=now - timedelta(seconds=5),
        lease_expires_at=now + timedelta(seconds=55),
        progress_json={
            "stages": [
                {"id": "eligibilite", "state": "done", "expected_s": 20},
                {
                    "id": "prix",
                    "state": "running",
                    "expected_s": 40,
                    "started_at": (now - timedelta(seconds=10)).isoformat(),
                    "units": {"kind": "page", "file": "CPS", "done": 10, "total": 25},
                },
                {"id": "dossier", "state": "pending", "expected_s": 15},
            ],
            "findings": [{"label": "Caution provisoire", "value": "24 000 DH", "file": "RC", "page": 4}],
        },
        error_message=None,
        latency_ms=0,
        completed_at=None,
    )
    snap = build_run_snapshot(fresh_row, now_utc=now)
    assert snap["run_id"] == str(rid)
    assert snap["seq"] == 42
    assert snap["status"] == "running"
    assert snap["counted"] is False
    assert snap["eta_s"] is not None and snap["eta_s"] > 0
    assert len(snap["stages"]) == 3
    assert snap["findings"][0]["page"] == 4
    assert snap["server_now"] == now.isoformat()

    # Miss heartbeat beyond 60s -> stale -> snapshot reports stopped (never stuck running)
    fresh_row.heartbeat_at = now - timedelta(seconds=STALE_HEARTBEAT_S + 5)
    fresh_row.lease_expires_at = now - timedelta(seconds=5)
    assert is_run_stale(fresh_row, now_utc=now) is True
    stale_snap = build_run_snapshot(fresh_row, now_utc=now)
    assert stale_snap["status"] == "stopped"
    assert stale_snap["eta_s"] is None


def test_eta_decreases_monotonically_with_page_progress():
    now = datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc)
    stages = build_initial_stages(total_pages=44)
    stages[0]["state"] = "running"
    stages[0]["units"] = {"kind": "page", "file": "RC", "done": 0, "total": 17}
    e0 = compute_eta_s(stages, now_utc=now)

    stages[0]["units"] = {"kind": "page", "file": "RC", "done": 9, "total": 17}
    e1 = compute_eta_s(stages, now_utc=now)

    stages[0]["state"] = "done"
    stages[0].pop("units")
    stages[1]["state"] = "done"
    stages[2]["state"] = "done"
    e2 = compute_eta_s(stages, now_utc=now)

    assert e0 > e1 > e2 == 0


def test_dedup_hash_isolates_tenant_and_file_changes():
    t1 = uuid.uuid4()
    t2 = uuid.uuid4()
    fh1 = {"rc.pdf": "aaa", "cps.pdf": "bbb"}
    fh2 = {"rc.pdf": "aaa", "cps.pdf": "ccc"}

    h_a = compute_run_dedup_hash(tenant_id=t1, portal_id=10001073457, file_hashes=fh1)
    h_b = compute_run_dedup_hash(tenant_id=t1, portal_id=10001073457, file_hashes=fh1)
    h_other_tenant = compute_run_dedup_hash(tenant_id=t2, portal_id=10001073457, file_hashes=fh1)
    h_other_file = compute_run_dedup_hash(tenant_id=t1, portal_id=10001073457, file_hashes=fh2)

    assert h_a == h_b
    assert h_a != h_other_tenant
    assert h_a != h_other_file


def test_early_findings_extract_real_page_citations():
    bundle = {
        "files_included": [
            {
                "filename": "Numérisation_4.PDF",
                "doc_type": "rc",
                "text": (
                    "--- Page 1 ---\nAppel d'offres N° 1/2027\n"
                    "--- Page 5 ---\nLe cautionnement provisoire est fixé à 24 000 DH.\n"
                    "--- Page 10 ---\nL'obtention d'une note technique supérieure ou égale à 60/100 est exigée."
                ),
            }
        ]
    }
    findings = extract_early_findings(bundle)
    by_lbl = {f["label"]: f for f in findings}
    assert by_lbl["Caution provisoire"]["page"] == 5
    assert by_lbl["Caution provisoire"]["file"] == "RC"
    assert "24 000 DH" in by_lbl["Caution provisoire"]["value"]
    assert by_lbl["Note technique éliminatoire"]["page"] == 10


def test_model_migration_arq_routes_and_frontend_watchers():
    for col in (
        "run_seq",
        "heartbeat_at",
        "lease_expires_at",
        "worker_id",
        "progress_json",
        "checkpoint_json",
        "file_hashes_json",
    ):
        assert hasattr(AiAnalysisRun, col), f"Missing AiAnalysisRun.{col}"

    mig = Path("alembic/versions/054_ai_run_server_state.py").read_text(encoding="utf-8")
    assert 'revision = "054_ai_run_server_state"' in mig
    assert 'down_revision = "053_tender_docs_and_overrides"' in mig
    assert "def upgrade()" in mig and "def downgrade()" in mig

    from src.api.routes.ai_auto import router

    arq_src = Path("src/workers/arq_worker.py").read_text(encoding="utf-8")
    assert "task_run_ai_auto_server" in arq_src
    tasks_src = Path("src/workers/tasks.py").read_text(encoding="utf-8")
    assert "async def task_run_ai_auto_server(" in tasks_src

    paths = {getattr(r, "path", "") for r in router.routes}
    assert "/api/tenders/{portal_id}/ai-auto/runs/{run_id}" in paths
    assert "/api/tenders/{portal_id}/ai-auto/runs/{run_id}/events" in paths
    assert "/api/tenders/{portal_id}/ai-auto/runs/{run_id}/resume" in paths
    assert "/api/tenders/{portal_id}/ai-auto/runs/{run_id}/cancel" in paths
    assert "/api/ai-auto/runs/{run_id}" in paths

    js = Path("src/api/static/js/components/radar_dossiers.js").read_text(encoding="utf-8")
    assert "new EventSource(" in js
    assert "visibilitychange" in js
    assert "startPolling" in js
    assert "resumeServerRun" in js
    assert "cancelServerRun" in js
