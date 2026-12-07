import pytest
from src.engine.pipeline_manager import PipelineManager


@pytest.mark.asyncio
async def test_pipeline_status_transition_and_soft_delete(tmp_path, monkeypatch):
    monkeypatch.setattr("src.engine.pipeline_manager.STORAGE_FILE", tmp_path / "pipeline_ledger.json")
    mgr = PipelineManager()

    # 1. Create with initial notes
    await mgr.record_action(
        portal_id=420001,
        action="shortlisted",
        user_notes="Note importante",
        tender_metadata={"title": "Fourniture IT", "reference": "01/2026"},
    )
    # 2. Change status without overwriting existing notes
    await mgr.record_action(portal_id=420001, action="in_preparation", user_notes=None)
    items = await mgr.get_pipeline_items()
    assert len(items) == 1
    assert items[0]["action"] == "in_preparation"
    assert items[0]["user_notes"] == "Note importante"

    # 3. Soft delete preserves record in ledger but hides it from active list
    await mgr.remove_item(420001)
    active = await mgr.get_pipeline_items()
    assert len(active) == 0
    assert mgr._memory_pipeline[420001]["deleted"] is True
    assert mgr._memory_pipeline[420001]["action"] == "deleted"

    # 4. Re-recording restores cleanly
    await mgr.record_action(portal_id=420001, action="bidded")
    restored = await mgr.get_pipeline_items()
    assert len(restored) == 1
    assert restored[0]["action"] == "bidded"
    assert restored[0]["deleted"] is False
