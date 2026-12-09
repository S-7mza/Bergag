"""Offline unit tests for the Bergag Batch Analyst skill CLI."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

SCRIPT_PATH = Path(".agents/skills/bergag-batch-analyst/scripts/bergag_batch.py")

MOCK_PROFILES_RESPONSE = [
    {"id": "all", "profile_name": "Tous les Secteurs", "icon": "🌐"},
    {"id": "special_ai_hybrid", "profile_name": "Solutions Numériques & IA (Profil Hybride Maître)", "icon": "⚡"},
    {"id": "software_data", "profile_name": "Logiciels, Cloud & Data", "icon": "💻"},
    {"id": "it_hardware", "profile_name": "Matériel Informatique & Réseaux", "icon": "🖥️"},
]


def _load_cli_module():
    spec = importlib.util.spec_from_file_location("bergag_batch", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_resolve_config_reads_dotenv_and_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mod = _load_cli_module()
    for var in ("BERGAG_BASE_URL", "BERGAG_USERNAME", "BERGAG_EMAIL", "BERGAG_PASSWORD", "BERGAG_TOKEN"):
        monkeypatch.delenv(var, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        'BERGAG_USERNAME="analyst@bergag.ma"\nBERGAG_PASSWORD=\'secret123\'\n',
        encoding="utf-8",
    )
    cfg = mod.resolve_config(dotenv_path=env_file)
    assert cfg["base_url"] == "https://bergag.nexenflow.com"
    assert cfg["username"] == "analyst@bergag.ma"
    assert cfg["password"] == "secret123"
    assert cfg["token"] == ""


def test_list_and_resolve_sectors_by_number_and_slug(tmp_path: Path):
    mod = _load_cli_module()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/profiles":
            return httpx.Response(200, json=MOCK_PROFILES_RESPONSE)
        return httpx.Response(404)

    client = mod.BergagBatchClient(
        "https://bergag.nexenflow.com",
        token="tok-abc",
        work_dir=tmp_path,
        transport=httpx.MockTransport(handler),
    )
    try:
        sectors = mod.list_sectors(client)
        assert [s["number"] for s in sectors] == [1, 2, 3]
        assert [s["id"] for s in sectors] == ["special_ai_hybrid", "software_data", "it_hardware"]

        assert mod.resolve_sector(client, "1")["id"] == "special_ai_hybrid"
        assert mod.resolve_sector(client, 3)["id"] == "it_hardware"
        assert mod.resolve_sector(client, "software_data")["number"] == 2
        assert mod.resolve_sector(client, "Matériel Informatique")["number"] == 3

        with pytest.raises(ValueError, match="out of range"):
            mod.resolve_sector(client, "99")
    finally:
        client.close()


def test_fetch_queue_uses_selected_sector_number_and_skips_applied(tmp_path: Path):
    mod = _load_cli_module()
    seen_profiles: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"token": "tok-123", "user": {"email": "a@b.ma"}})
        if request.url.path == "/api/profiles":
            return httpx.Response(200, json=MOCK_PROFILES_RESPONSE)
        if request.url.path == "/api/feed":
            seen_profiles.append(str(request.url.params.get("profile_name")))
            src = request.url.params.get("source_type")
            if src == "bdc":
                return httpx.Response(
                    200,
                    json=[
                        {"portal_id": 101, "source_type": "bdc", "match_score": 82.5, "reference": "BDC-101", "title": "Serveurs", "decision_verdict": "GO"},
                        {"portal_id": 102, "source_type": "bdc", "match_score": 50.0, "reference": "BDC-102", "title": "Exact 50", "decision_verdict": "CONSIDER"},
                        {"portal_id": 103, "source_type": "bdc", "match_score": 68.0, "reference": "BDC-103", "title": "Déjà traité", "decision_verdict": "GO"},
                        {"portal_id": 104, "source_type": "bdc", "match_score": 77.0, "reference": "BDC-104", "title": "Clôturé", "decision_verdict": "CLÔTURÉ"},
                    ],
                )
            return httpx.Response(
                200,
                json=[
                    {"portal_id": 900201, "source_type": "ao", "match_score": 61.2, "reference": "AO-201", "title": "Switchs L3", "decision_verdict": "CONSIDER"},
                ],
            )
        if request.url.path == "/api/tenders/101/ai-brief":
            return httpx.Response(200, json={"portal_id": 101, "summary": "", "validation_history": None})
        if request.url.path == "/api/tenders/103/ai-brief":
            return httpx.Response(200, json={"portal_id": 103, "summary": "OK", "validation_history": {"applied_sections": ["study"]}})
        if request.url.path == "/api/tenders/900201/ai-brief":
            return httpx.Response(200, json={"portal_id": 900201, "summary": "", "validation_history": None})
        return httpx.Response(404, json={"detail": "not found"})

    client = mod.BergagBatchClient(
        "https://bergag.nexenflow.com",
        username="a@b.ma",
        password="pw",
        work_dir=tmp_path,
        transport=httpx.MockTransport(handler),
    )
    try:
        # Sector #3 => it_hardware
        q = mod.fetch_queue(client, sector="3", work_dir=tmp_path / "it_hardware")
    finally:
        client.close()

    assert seen_profiles == ["it_hardware", "it_hardware"]
    assert q["sector_number"] == 3
    assert q["profile_id"] == "it_hardware"
    assert q["pending_count"] == 2
    assert [p["portal_id"] for p in q["pending"]] == [101, 900201]
    assert q["skipped"] == [{"portal_id": 103, "reason": "already_applied", "match_score": 68.0}]
    assert (tmp_path / "it_hardware" / "queue.json").exists()


def test_prepare_one_and_submit_one_auto_applies_proposals(tmp_path: Path):
    mod = _load_cli_module()
    ocr_calls = {"n": 0}
    captured_apply: Dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/profiles":
            return httpx.Response(200, json=MOCK_PROFILES_RESPONSE)
        if request.url.path == "/api/tenders/555/attachment/files":
            return httpx.Response(200, json={"available": False})
        if request.url.path == "/api/tenders/555/attachment/fetch-server":
            return httpx.Response(200, json={"available": True, "file_count": 2})
        if request.url.path == "/api/tenders/555/attachment/ocr-status":
            ocr_calls["n"] += 1
            status = "running" if ocr_calls["n"] == 1 else "ready"
            return httpx.Response(200, json={"status": status, "chars_extracted": 4200})
        if request.url.path == "/api/tenders/555/similar-awards":
            return httpx.Response(200, json={"price_estimation": {"sample_size": 3}})
        if request.url.path == "/api/tenders/555/ai-prompt":
            assert request.url.params.get("profile_name") == "software_data"
            return httpx.Response(
                200,
                json={
                    "portal_id": 555,
                    "source_type": "bdc",
                    "reference": "BDC-555/2026",
                    "profile_id": "software_data",
                    "prompt": "# Prompt BDC 555\nAnalyse complète...",
                    "char_count": 35,
                    "has_zip": True,
                    "cps_included": True,
                    "files_included": [{"filename": "CPS.pdf", "role": "CPS"}],
                    "files_skipped": [],
                },
            )
        if request.url.path == "/api/tenders/555/ai-brief":
            body = json.loads(request.content.decode("utf-8"))
            assert body["decision"] == "GO"
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "portal_id": 555,
                    "proposals": {
                        "has_proposals": True,
                        "is_prompt_echo": False,
                        "line_costs": {
                            "available": True,
                            "changed": True,
                            "rows": [{"key": "1", "proposed_unit_ht": 12000.0}],
                        },
                        "logistics": {"available": True, "changed": True, "proposed_mad": 3000.0},
                        "margin": {"available": True, "changed": True, "proposed_pct": 22.0},
                        "study": {
                            "verdict": "GO",
                            "priority_tier": "P1",
                            "opportunity_score": 84.0,
                            "technical_fit_x": 88.0,
                            "commercial_value_y": 80.0,
                            "win_probability_z": 78.0,
                            "why_reasons": ["X: Stack Python/React"],
                            "bid_strategy": "Offre équilibrée",
                        },
                        "checklist_items": ["Attestation CNSS à jour"],
                        "sourcing_items": [{"line_key": "1", "designation": "Licence", "specs": "SaaS 12 mois", "estimated_pu_ht": 12000.0}],
                    },
                },
            )
        if request.url.path == "/api/tenders/555/ai-brief/apply-proposals":
            captured_apply.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "portal_id": 555,
                    "applied_sections": ["line_costs", "logistics", "margin", "study", "checklist", "sourcing"],
                    "updated_pricing": {"recommended_bid_ttc": 21960.0},
                    "updated_study": {"verdict": "GO", "opportunity_score": 84.0},
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    wdir = tmp_path / "software_data"
    client = mod.BergagBatchClient(
        "https://bergag.nexenflow.com",
        token="tok-xyz",
        work_dir=tmp_path,
        transport=httpx.MockTransport(handler),
    )
    try:
        meta = mod.prepare_one(
            client,
            555,
            sector="2",
            ocr_poll_attempts=3,
            ocr_poll_interval=0.0,
            work_dir=wdir,
        )
        assert meta["sector_number"] == 2
        assert meta["profile_id"] == "software_data"
        assert meta["cps_included"] is True
        assert Path(meta["prompt_file"]).read_text(encoding="utf-8").startswith("# Prompt BDC 555")

        resp_file = wdir / "responses" / "555.md"
        resp_file.parent.mkdir(parents=True, exist_ok=True)
        resp_file.write_text(
            "## 1. Verdict Go / No-Go\n- **Décision recommandée** : `GO`\n\n```json\n"
            '{"verdict":"GO","priority_tier":"P1","opportunity_score":84,"technical_fit_x":88,'
            '"commercial_value_y":80,"win_probability_z":78,"why_reasons":["X: Fit"],"bid_strategy":"Offre équilibrée",'
            '"system_updates":{"line_costs_ht":{"1":12000},"logistics_ht":3000,"target_margin_pct":22}}\n```\n',
            encoding="utf-8",
        )
        rec = mod.submit_one(client, 555, response_file=resp_file, work_dir=wdir)
    finally:
        client.close()

    assert captured_apply["apply_line_costs"] is True
    assert captured_apply["line_costs_ht"] == {"1": 12000.0}
    assert captured_apply["apply_logistics"] is True
    assert captured_apply["logistics_cost_mad"] == 3000.0
    assert captured_apply["apply_margin"] is True
    assert captured_apply["target_margin_pct"] == 22.0
    assert captured_apply["apply_study"] is True
    assert captured_apply["apply_checklist"] is True
    assert captured_apply["apply_sourcing"] is True
    assert rec["sector_number"] == 2
    assert rec["profile_id"] == "software_data"

    report = mod.generate_report(work_dir=wdir)
    assert report["processed_count"] == 1
    assert "#2 Logiciels, Cloud & Data (`software_data`)" in report["markdown"]
    assert "#555" in report["markdown"]
    assert "21,960 DH" in report["markdown"]


def test_run_batch_end_to_end_with_mock_llm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mod = _load_cli_module()
    monkeypatch.setattr(mod, "find_agy_cli", lambda: "")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gem-key-123456")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("BERGAG_LLM_PROVIDER", raising=False)

    llm_cfg = mod.resolve_llm_config(dotenv_path=tmp_path / ".env")
    assert llm_cfg["provider"] == "gemini"
    assert llm_cfg["model"] == "gemini-2.5-flash"

    applied_calls: List[Dict[str, Any]] = []

    def bergag_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/profiles":
            return httpx.Response(200, json=MOCK_PROFILES_RESPONSE)
        if request.url.path == "/api/feed":
            if request.url.params.get("source_type") == "bdc":
                return httpx.Response(
                    200,
                    json=[{"portal_id": 777, "source_type": "bdc", "match_score": 81.0, "reference": "BDC-777", "title": "Portail IA", "decision_verdict": "GO"}],
                )
            return httpx.Response(200, json=[])
        if request.url.path == "/api/tenders/777/ai-brief" and request.method == "GET":
            return httpx.Response(200, json={"portal_id": 777, "summary": "", "validation_history": None})
        if request.url.path == "/api/tenders/777/attachment/files":
            return httpx.Response(200, json={"available": True, "file_count": 1})
        if request.url.path == "/api/tenders/777/attachment/ocr-status":
            return httpx.Response(200, json={"status": "ready", "chars_extracted": 1200})
        if request.url.path == "/api/tenders/777/similar-awards":
            return httpx.Response(200, json={})
        if request.url.path == "/api/tenders/777/ai-prompt":
            return httpx.Response(200, json={"portal_id": 777, "source_type": "bdc", "reference": "BDC-777", "profile_id": "special_ai_hybrid", "prompt": "Analyse 777", "char_count": 11, "has_zip": True, "cps_included": True, "files_skipped": []})
        if request.url.path == "/api/tenders/777/ai-brief" and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "portal_id": 777,
                    "proposals": {
                        "has_proposals": True,
                        "is_prompt_echo": False,
                        "line_costs": {"available": True, "rows": [{"key": "1", "proposed_unit_ht": 30000.0}]},
                        "logistics": {"available": True, "proposed_mad": 4000.0},
                        "margin": {"available": True, "proposed_pct": 25.0},
                        "study": {"verdict": "GO", "priority_tier": "P1", "opportunity_score": 85.0, "technical_fit_x": 90.0, "commercial_value_y": 82.0, "win_probability_z": 78.0, "why_reasons": ["X: Match"], "bid_strategy": "GO"},
                        "checklist_items": ["Vérifier CNSS"],
                        "sourcing_items": [],
                    },
                },
            )
        if request.url.path == "/api/tenders/777/ai-brief/apply-proposals":
            payload = json.loads(request.content.decode("utf-8"))
            applied_calls.append(payload)
            return httpx.Response(200, json={"success": True, "applied_sections": ["line_costs", "logistics", "margin", "study", "checklist"], "updated_pricing": {"recommended_bid_ttc": 51000.0}})
        return httpx.Response(404)

    def llm_handler(request: httpx.Request) -> httpx.Response:
        assert "gemini-2.5-flash:generateContent" in request.url.path
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": "## 1. Verdict\n- **Décision recommandée** : `GO`\n\n```json\n"
                                    '{"verdict":"GO","priority_tier":"P1","opportunity_score":85,"technical_fit_x":90,"commercial_value_y":82,"win_probability_z":78,"why_reasons":["X: Match"],"bid_strategy":"GO","system_updates":{"line_costs_ht":{"1":30000},"logistics_ht":4000,"target_margin_pct":25}}\n```'
                                }
                            ]
                        }
                    }
                ]
            },
        )

    client = mod.BergagBatchClient(
        "https://bergag.nexenflow.com",
        token="tok-xyz",
        work_dir=tmp_path,
        transport=httpx.MockTransport(bergag_handler),
    )
    try:
        res = mod.run_batch(
            client,
            sector="1",
            llm_transport=httpx.MockTransport(llm_handler),
            ocr_poll_interval=0.0,
        )
    finally:
        client.close()

    assert res["processed_count"] == 1
    assert res["error_count"] == 0
    assert len(applied_calls) == 1
    assert applied_calls[0]["line_costs_ht"] == {"1": 30000.0}
    assert (tmp_path / "special_ai_hybrid" / "responses" / "777.md").exists()
    assert (tmp_path / "special_ai_hybrid" / "batch_summary.md").exists()


def test_agy_cli_provider_runs_headless_without_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mod = _load_cli_module()
    monkeypatch.setattr(mod, "find_agy_cli", lambda: r"C:\mock\agy.exe")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("BERGAG_LLM_PROVIDER", raising=False)

    cfg = mod.resolve_llm_config(dotenv_path=tmp_path / ".env")
    assert cfg["provider"] == "agy"
    assert cfg["agy_bin"] == r"C:\mock\agy.exe"

    captured_cmd: Dict[str, Any] = {}

    def fake_run(cmd, **kwargs):
        captured_cmd["cmd"] = cmd

        class _Res:
            returncode = 0
            stdout = "## 1. Verdict\nGO\n```json\n{\"verdict\":\"GO\"}\n```"
            stderr = ""

        return _Res()

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    out = mod.generate_analysis_text("Prompt test BDC", llm_config=cfg)
    assert captured_cmd["cmd"] == [
        r"C:\mock\agy.exe",
        "--dangerously-skip-permissions",
        "-p",
        "Prompt test BDC",
        "--output-format",
        "text",
    ]
    assert '"verdict":"GO"' in out
