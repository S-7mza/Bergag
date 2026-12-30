"""Offline tests for P0+P1 agent navigation continuity, RC disambiguation, return_to, permissions & spotlight guides."""

from __future__ import annotations

from types import SimpleNamespace
import pytest

from src.engine.agent.documents_tools import build_documents_deep_link
from src.engine.agent.tools import NavigateToPageArgs, _tool_navigate_to_page


def _ctx(*, portal_id: int | None = None, role: str = "admin", is_platform_admin: bool = False):
    return SimpleNamespace(
        portal_id=portal_id,
        role=role,
        is_platform_admin=is_platform_admin,
        pending_ui_actions=[],
        session=None,
    )


def test_build_documents_deep_link_preserves_safe_return_to():
    url = build_documents_deep_link(
        tab="vault",
        folder_code="legal_corporate",
        doc_type_code="rc_modele_9",
        action="upload",
        return_to="/dossier/438604/preparer",
    )
    assert "tab=vault" in url
    assert "folder=legal_corporate" in url
    assert "doc=rc_modele_9" in url
    assert "action=upload" in url
    assert "return_to=%2Fdossier%2F438604%2Fpreparer" in url

    # Protocol-relative URL must be ignored
    bad = build_documents_deep_link(tab="vault", return_to="//evil.example")
    assert "return_to" not in bad


@pytest.mark.asyncio
async def test_navigate_rc_on_active_tender_requests_disambiguation():
    ctx = _ctx(portal_id=438604, role="analyst")
    res = await _tool_navigate_to_page(
        ctx,
        NavigateToPageArgs(page="documents", doc_type="RC", doc_action="upload"),
    )
    assert res["ok"] is False
    assert res["needs_clarification"] is True
    codes = {c["doc_type"] for c in res["choices"]}
    assert codes == {"rc_modele_9", "cps_rc_signed"}
    assert ctx.pending_ui_actions == []


@pytest.mark.asyncio
async def test_navigate_documents_guide_disables_auto_and_attaches_return_to_and_spotlight():
    ctx = _ctx(portal_id=438604, role="analyst")
    res = await _tool_navigate_to_page(
        ctx,
        NavigateToPageArgs(page="documents", doc_type="rc_modele_9", doc_action="guide"),
    )
    assert res["ok"] is True
    assert res["auto"] is False
    assert res["status"] == "link_ready"
    assert "return_to=%2Fdossier%2F438604%2Fpreparer" in res["url"]
    assert len(ctx.pending_ui_actions) == 1
    act = ctx.pending_ui_actions[0]
    assert act["auto"] is False
    assert act["guide"]["target"] == "upload-btn"


@pytest.mark.asyncio
async def test_navigate_documents_upload_downgraded_for_viewer():
    ctx = _ctx(portal_id=None, role="viewer")
    res = await _tool_navigate_to_page(
        ctx,
        NavigateToPageArgs(page="documents", doc_type="attestation_cnss", doc_action="upload"),
    )
    assert res["ok"] is True
    assert "action=guide" in res["url"]
    assert "action=upload" not in res["url"]
    assert res["auto"] is False
