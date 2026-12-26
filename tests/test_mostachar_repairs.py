"""Regression tests for Phase 2 repairs (R1–R5)."""

from __future__ import annotations

from types import SimpleNamespace
import uuid

import pytest

from src.engine.agent.deepen import (
    build_deepen_effective_query,
    is_deepen_request,
    resolve_root_user_request,
)


def test_r1_normal_question_with_detail_is_not_deepen():
    assert is_deepen_request("Quels sont les détails de livraison ?") is False
    assert is_deepen_request("Donne-moi le détail du prix unitaire") is False
    assert is_deepen_request("Approfondir cette réponse") is True
    assert is_deepen_request("Deepen this answer") is True
    assert is_deepen_request("Zid f tefsil f had jawab") is True
    assert is_deepen_request("تعمق أكثر فهاد الجواب") is True
    assert is_deepen_request("تعمق أكثر في هذه الإجابة") is True


def test_r1_three_chained_deepen_clicks_keep_root_question():
    root_u = SimpleNamespace(id=uuid.uuid4(), role="user", content="Quelles caméras sont demandées ?")
    a1 = SimpleNamespace(id=uuid.uuid4(), role="assistant", content="Réponse 1")
    d1 = SimpleNamespace(id=uuid.uuid4(), role="user", content="Approfondir cette réponse")
    a2 = SimpleNamespace(id=uuid.uuid4(), role="assistant", content="Réponse 2")
    d2 = SimpleNamespace(id=uuid.uuid4(), role="user", content="Zid f tefsil f had jawab")
    a3 = SimpleNamespace(id=uuid.uuid4(), role="assistant", content="Réponse 3")

    _, root = resolve_root_user_request([root_u, a1, d1, a2, d2, a3], target_msg_id=a3.id)
    assert root == "Quelles caméras sont demandées ?"

    # Missing target message falls back safely without error
    _, fallback = resolve_root_user_request([root_u, a1], target_msg_id=uuid.uuid4(), fallback_text="fallback")
    assert fallback == "Quelles caméras sont demandées ?"

    # Empty history falls back to fallback_text
    _, empty_fb = resolve_root_user_request([], target_msg_id=None, fallback_text="Ma question")
    assert empty_fb == "Ma question"


def test_r1_cta_strings_and_critique_effective_query():
    ctas = [
        "Approfondir cette réponse",
        "Deepen this answer",
        "تعمق أكثر في هذه الإجابة",
        "تعمق أكثر فهاد الجواب",
        "Zid f tefsil f had jawab",
    ]
    for cta in ctas:
        q = build_deepen_effective_query("Quelle garantie est demandée ?", cta)
        assert q == "Quelle garantie est demandée ?"
        assert cta.lower() not in q.lower()

    q_crit = build_deepen_effective_query("Résume le marché.", "Approfondir, surtout les pénalités")
    assert "marché" in q_crit.lower()
    assert "pénalités" in q_crit.lower()
