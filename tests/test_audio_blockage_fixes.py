"""Targeted tests for the 4 audio/reminder reliability fixes."""

from __future__ import annotations

import inspect
from pathlib import Path


def test_dictate_endpoint_does_not_hold_db_dependency():
    from src.api.routes.agent_chat import transcribe_agent_dictation

    sig = inspect.signature(transcribe_agent_dictation)
    assert "session" not in sig.parameters


def test_tasks_reminder_and_doc_readiness_import_settings():
    from src.workers import tasks

    src_doc = inspect.getsource(tasks.task_evaluate_document_readiness)
    src_rem = inspect.getsource(tasks.task_dispatch_due_reminders)
    assert "from src.config.settings import settings" in src_doc
    assert "from src.config.settings import settings" in src_rem


def test_live_voice_parallel_tools_and_go_away():
    code = Path("src/api/routes/agent_live.py").read_text(encoding="utf-8")
    assert "asyncio.gather(*[_run_one_fc(fc) for fc in fcs]" in code
    assert "LIVE_TOOL_TIMEOUT_SECONDS = 10.0" in code
    assert '"type": "go_away"' in code
    assert '"recoverable": True' in code
    assert "cancelled_tool_call_ids" in code

    js = Path("src/api/static/js/components/agent_live_voice.js").read_text(encoding="utf-8")
    assert 'msg.type === "go_away"' in js
    assert "msg.recoverable && reconnectAttempts < MAX_RECONNECTS" in js
