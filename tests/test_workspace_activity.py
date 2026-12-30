"""Offline-first tests for workspace activity & cross-device resume trail."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.services.workspace_activity import (
    WORK_EVENT_TYPES,
    _collapse_consecutive_same,
    _default_step_url,
)


def test_collapse_consecutive_opened_preserves_real_actions():
    t0 = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)
    raw = [
        {"event_type": "opened", "label": "Fiche consultée", "created_at": t0},
        {"event_type": "opened", "label": "Page d'analyse ouverte", "created_at": t0 + timedelta(minutes=2)},
        {"event_type": "dce_downloaded", "label": "DCE téléchargé", "created_at": t0 + timedelta(minutes=5)},
        {"event_type": "zip_uploaded", "label": "ZIP importé (4 fichiers)", "created_at": t0 + timedelta(minutes=8)},
        {"event_type": "bpde_edited", "label": "Prix / BPDE modifié (2 lignes)", "created_at": t0 + timedelta(minutes=12)},
        {"event_type": "opened", "label": "Fiche consultée", "created_at": t0 + timedelta(minutes=15)},
        {"event_type": "opened", "label": "Fiche consultée", "created_at": t0 + timedelta(minutes=16)},
    ]
    collapsed = _collapse_consecutive_same(raw)
    assert [e["event_type"] for e in collapsed] == [
        "opened",
        "dce_downloaded",
        "zip_uploaded",
        "bpde_edited",
        "opened",
    ]
    # Latest consecutive opened wins
    assert collapsed[0]["label"] == "Page d'analyse ouverte"


def test_default_step_urls_route_to_exact_step():
    assert _default_step_url(438604, "ao", "dce_downloaded") == "/ao/438604"
    assert _default_step_url(438604, "bdc", "dce_downloaded") == "/avis/438604"
    assert _default_step_url(438604, "ao", "bpde_edited") == "/dossier/438604/analyse"
    assert _default_step_url(438604, "ao", "price_simulated") == "/dossier/438604/analyse"
    assert _default_step_url(438604, "ao", "prep_updated") == "/dossier/438604/preparer"
    assert _default_step_url(438604, "ao", "doc_downloaded") == "/dossier/438604/preparer"
    assert "dce_downloaded" in WORK_EVENT_TYPES
    assert "zip_uploaded" in WORK_EVENT_TYPES
    assert "bpde_edited" in WORK_EVENT_TYPES
    assert "opened" not in WORK_EVENT_TYPES


def test_migration_059_and_ui_wiring_invariants():
    mig = Path("alembic/versions/059_workspace_activity.py").read_text(encoding="utf-8")
    assert 'revision = "059_workspace_activity"' in mig
    assert 'down_revision = "058_user_func_role_perms"' in mig
    assert len("059_workspace_activity") <= 32

    index_html = Path("src/api/templates/index.html").read_text(encoding="utf-8")
    assert "workspace_history.js" in index_html
    assert "Historique complet" in index_html
    assert "/pipeline?tab=history" in index_html

    pipeline_html = Path("src/api/templates/pages/pipeline.html").read_text(encoding="utf-8")
    assert "Historique &amp; En cours" in pipeline_html
    assert "visibleEventsFor(item)" in pipeline_html
    assert "followFromHistory(item)" in pipeline_html

    base_html = Path("src/api/templates/layouts/base.html").read_text(encoding="utf-8")
    assert "workspace_history.js" in base_html

    js = Path("src/api/static/js/core/workspace_history.js").read_text(encoding="utf-8")
    assert "/api/workspace/recent" in js
    assert "/api/workspace/visit" in js
    assert "window.BergagWorkspace" in js

    # Confirm UUID import works and model exists cleanly
    from src.models.workspace import WorkspaceTenderEvent
    assert WorkspaceTenderEvent.__tablename__ == "workspace_tender_events"
    assert isinstance(uuid.uuid4(), uuid.UUID)
