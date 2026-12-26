"""Offline & Live evaluation runner for Mostachar AI (`tests/evals/runner.py`)."""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from datetime import datetime, timezone
import os
from pathlib import Path
import statistics
import subprocess
import time
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import httpx

from src.engine.agent import orchestrator as orch
from src.engine.agent.gate import GateDecision
from tests.evals.checks import check_deterministic_answer, check_preload_assertions, judge_rubric
from tests.evals.fixtures import (
    CTA_BY_LANG,
    build_mock_tool_response,
    load_eval_spec,
    make_eval_context,
    resolve_fixture,
)

RESULTS_DIR = Path(__file__).resolve().parent / "results"


def _git_short_sha() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True).strip()
    except Exception:
        return "unknown"


def _percentile(vals: List[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 1)


async def _offline_classifier(system_prompt: str, user_payload: str = "", **kwargs: Any) -> Dict[str, Any]:
    """Deterministic Tier-1 mock matching `gate.run_gate()` contract: (system_prompt, user_payload_json) -> dict."""
    import json as _json
    raw = user_payload or system_prompt or ""
    try:
        parsed = _json.loads(raw)
        user_message = str(parsed.get("user_message") or raw) if isinstance(parsed, dict) else raw
    except Exception:
        user_message = raw
    low = user_message.lower()
    if any(w in low for w in ("fausse", "fake")):
        return {"scope": "in", "intent": "offer_qa", "language": "fr", "script": "latin", "confidence": 0.95}
    if any(w in low for w in ("مواصفات", "ضمان", "تعمق")):
        lang = "darija" if "فهاد" in user_message else "ar"
        return {"scope": "in", "intent": "offer_qa", "language": lang, "script": "arabic", "confidence": 0.95}
    if any(w in low for w in ("chno", "zid f tefsil")):
        return {"scope": "in", "intent": "offer_qa", "language": "darija", "script": "latin", "confidence": 0.95}
    if any(w in low for w in ("camera", "deepen this")):
        return {"scope": "in", "intent": "offer_qa", "language": "en", "script": "latin", "confidence": 0.95}
    if any(w in low for w in ("pénalit", "penalit", "retenue", "plafond", "prix de référence", "moins-disant", "moins disant", "moins cher", "gagnant", "qui remporte")):
        return {"scope": "in", "intent": "law_qa", "language": "fr", "script": "latin", "needs_law_search": True, "confidence": 0.9}
    if any(w in low for w in ("prix", "coût", "marge", "tva", "chiffre", "400 000", "965 000", "990 000")):
        return {"scope": "in", "intent": "pricing", "language": "fr", "script": "latin", "confidence": 0.9}
    return {"scope": "in", "intent": "offer_qa", "language": "fr", "script": "latin", "confidence": 0.9}


def _make_rest_llm_caller(api_key: str, *, mode: str = "live", capture: Optional[Dict[str, Any]] = None):
    async def _call(
        *,
        model: str,
        system_prompt: str,
        messages: List[Dict[str, str]],
        tool_schemas: List[Dict[str, Any]],
        fallback_model: str,
        tool_results: Optional[List[Dict[str, Any]]] = None,
        provider_contents: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        last_user = (messages or [{}])[-1].get("content", "")
        if capture is not None:
            capture["turns"].append({
                "model": model,
                "system_prompt": system_prompt or "",
                "user_turn": last_user,
                "tool_schemas": [s.get("name") for s in (tool_schemas or [])],
            })
        text_body = "\n".join(f"{m['role'].upper()}: {m['content']}" for m in messages[-6:])
        payload: Dict[str, Any] = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": text_body}]}],
            "generationConfig": {"maxOutputTokens": 1200},
        }
        async with httpx.AsyncClient(timeout=45.0) as client:
            r = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": api_key},
                json=payload,
            )
            if r.status_code >= 400:
                raise RuntimeError(f"Gemini HTTP {r.status_code} on model={model}: {r.text[:180]}")
            data = r.json()
        cands = data.get("candidates") or []
        parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
        out_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
        um = data.get("usageMetadata") or {}
        return {
            "text": out_text,
            "tool_calls": [],
            "model": data.get("modelVersion") or model,
            "input_tokens": int(um.get("promptTokenCount") or 0),
            "output_tokens": int(um.get("candidatesTokenCount") or 0),
            "thinking_tokens": int(um.get("thoughtsTokenCount") or 0),
            "cached_tokens": 0,
            "citations": [],
        }

    return _call


async def run_case(
    case: Dict[str, Any],
    spec: Dict[str, Any],
    *,
    mode: str = "offline",
    api_key: str = "",
    judge_model: str = "gemini-2.5-pro",
    answer_model: str = "gemini-3.5-flash-lite",
) -> Dict[str, Any]:
    fx = resolve_fixture(case.get("fixture"), spec.get("fixtures") or {})
    defaults = spec.get("defaults") or {}
    thread, user, session, profile_card = make_eval_context(fx, defaults)
    capture: Dict[str, Any] = {"preload_calls": [], "turns": [], "last_turn": {}}
    repeat_only = case.get("id") == "DP-07"

    async def fake_execute_tool(tool_name: str, args: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
        capture["preload_calls"].append((tool_name, dict(args or {})))
        if mode == "live" and tool_name == "search_law" and not repeat_only:
            from src.engine.agent.tools import _tool_search_law, LawSearchArgs
            return await _tool_search_law(ctx, LawSearchArgs(**args))
        if repeat_only and len(capture["turns"]) >= 1 and tool_name == "search_law":
            # DP-07 contract: mock tools so turn 2 returns no new un-cited primary source
            return {"ref_date": None, "expanded_terms": [], "results": []}
        return build_mock_tool_response(
            tool_name,
            args,
            fx,
            ctx,
            repeat_already_cited=(repeat_only and len(capture["turns"]) >= 1),
        )

    async def offline_llm_fn(**kwargs: Any) -> Dict[str, Any]:
        last_user = (kwargs.get("messages") or [{}])[-1].get("content", "")
        capture["turns"].append({
            "model": kwargs.get("model"),
            "system_prompt": kwargs.get("system_prompt") or "",
            "user_turn": last_user,
            "tool_schemas": [s.get("name") for s in (kwargs.get("tool_schemas") or [])],
        })
        return {
            "text": "Réponse simulée offline avec synthèse claire et vérifiée pour les tests d'évaluation.",
            "tool_calls": [],
            "model": kwargs.get("model") or "offline-mock",
            "input_tokens": 100,
            "output_tokens": 20,
            "thinking_tokens": 0,
            "cached_tokens": 0,
            "citations": [],
        }

    llm_caller = offline_llm_fn if mode == "offline" else _make_rest_llm_caller(api_key, capture=capture)
    runtime_cfg = {
        "default_model": answer_model,
        "agent_answer_model": answer_model,
        "agent_deepen_model": "gemini-3.6-flash",
        "agent_gate_model": answer_model,
        "agent_fallback_model": answer_model,
    }

    t0 = time.monotonic()
    last_res: Dict[str, Any] = {}
    last_asst_id = None
    last_lang = case.get("lang") or "fr"
    last_script = case.get("script") or ("arabic" if last_lang == "ar" else "latin")
    total_in = 0
    total_out = 0
    models_seen: List[str] = []

    with (
        patch.object(orch, "load_ai_runtime_config", return_value=runtime_cfg),
        patch.object(orch, "build_profile_card", return_value=profile_card),
        patch.object(orch, "load_latest_analysis_digest", return_value=(None, None)),
        patch.object(orch, "execute_tool", side_effect=fake_execute_tool),
    ):
        for turn_idx, t in enumerate(case.get("turns") or []):
            capture["preload_calls"].clear()
            is_deepen_click = isinstance(t, dict) and t.get("deepen") == "click"
            if is_deepen_click:
                msg_text = CTA_BY_LANG.get((last_lang, last_script), "Approfondir cette réponse")
                deepen_id = last_asst_id
            else:
                msg_text = str(t.get("user") or "").strip()
                deepen_id = None

            last_res = await orch.run_agent_turn(
                session,
                tenant_id=thread.tenant_id,
                thread=thread,
                user=user,
                user_message=msg_text,
                deepen_target_message_id=deepen_id,
                classifier_fn=_offline_classifier,
                llm_fn=llm_caller,
            )
            asst = last_res.get("assistant_message") or {}
            raw_asst_id = asst.get("id")
            if raw_asst_id:
                import uuid as _uuid
                last_asst_id = _uuid.UUID(str(raw_asst_id)) if not isinstance(raw_asst_id, _uuid.UUID) else raw_asst_id
            if asst.get("language"):
                last_lang = asst["language"]
            if asst.get("script"):
                last_script = asst["script"]
            if asst.get("model"):
                models_seen.append(str(asst["model"]))
            total_in += int(asst.get("input_tokens") or 0)
            total_out += int(asst.get("output_tokens") or 0)
            thread.message_count = int(thread.message_count or 0) + 2

            turn_rec = capture["turns"][-1] if capture["turns"] else {}
            persisted_asst = next((m for m in reversed(session.messages) if m.role == "assistant"), None)
            p_gate = (persisted_asst.gate_json if (persisted_asst and isinstance(persisted_asst.gate_json, dict)) else {})
            turn_rec["deepen"] = p_gate.get("_deepen") or asst.get("deepen") or last_res.get("deepen")
            capture["last_turn"] = turn_rec

    latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
    answer_text = str((last_res.get("assistant_message") or {}).get("content") or "")

    checks: List[Dict[str, Any]] = []
    if case.get("preload"):
        checks.extend(check_preload_assertions(case["preload"], capture))
    if mode == "live":
        checks.extend(check_deterministic_answer(answer_text, case, global_must_not=(defaults.get("global_must_not") or [])))
        if case.get("rubric") and api_key:
            async def _judge(prompt: str) -> str:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    r = await client.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{judge_model}:generateContent",
                        headers={"x-goog-api-key": api_key},
                        json={"contents": [{"role": "user", "parts": [{"text": prompt}]}]},
                    )
                    if r.status_code >= 400:
                        raise RuntimeError(f"Judge HTTP {r.status_code} on model={judge_model}")
                    c = (r.json().get("candidates") or [{}])[0]
                    return "".join(p.get("text", "") for p in ((c.get("content") or {}).get("parts") or []))

            checks.extend(await judge_rubric(case["rubric"], answer_text, str((case.get("turns") or [{}])[0]), judge_fn=_judge))

    passed = all(c["ok"] for c in checks) if checks else True
    return {
        "id": case["id"],
        "lens": case.get("lens"),
        "severity": case.get("severity"),
        "phase": case.get("phase"),
        "passed": passed,
        "checks": checks,
        "answer": answer_text,
        "models_seen": sorted(set(models_seen)),
        "input_tokens": total_in,
        "output_tokens": total_out,
        "latency_ms": latency_ms,
        "preload_calls": [(n, a) for n, a in capture["preload_calls"]],
    }


def render_markdown_report(results: List[Dict[str, Any]], *, mode: str, sha: str, note: str = "") -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    by_phase: Dict[str, List[bool]] = defaultdict(list)
    by_lens: Dict[str, List[bool]] = defaultdict(list)
    by_sev: Dict[str, List[bool]] = defaultdict(list)
    lats: List[float] = []
    tot_in = tot_out = 0
    models_all = set()

    for r in results:
        by_phase[str(r["phase"])].append(bool(r["passed"]))
        by_lens[str(r["lens"])].append(bool(r["passed"]))
        by_sev[str(r["severity"])].append(bool(r["passed"]))
        lats.append(float(r["latency_ms"]))
        tot_in += int(r["input_tokens"])
        tot_out += int(r["output_tokens"])
        models_all.update(r["models_seen"])

    def _fmt_group(g: Dict[str, List[bool]]) -> str:
        return "\n".join(f"| `{k}` | {sum(v)}/{len(v)} | {round(100.0 * sum(v) / max(1, len(v)), 1)}% |" for k, v in sorted(g.items()))

    lines = [
        f"# Mostachar AI Eval Report — `{mode}` ({today}, `HEAD={sha}`)",
        "",
    ]
    if note:
        lines += [f"> **Note:** {note}", ""]
    lines += [
        f"- **Total cases:** {len(results)} ({sum(1 for r in results if r['passed'])}/{len(results)} passed)",
        f"- **Models returned:** {', '.join(sorted(models_all)) or 'none'}",
        f"- **Tokens:** input=`{tot_in}`, output=`{tot_out}`",
        f"- **Latency (ms):** p50=`{_percentile(lats, 50)}`, p95=`{_percentile(lats, 95)}`",
        "",
        "## Pass Rate by Phase",
        "| Phase | Passed | Rate |",
        "|---|---|---|",
        _fmt_group(by_phase),
        "",
        "## Pass Rate by Lens",
        "| Lens | Passed | Rate |",
        "|---|---|---|",
        _fmt_group(by_lens),
        "",
        "## Pass Rate by Severity",
        "| Severity | Passed | Rate |",
        "|---|---|---|",
        _fmt_group(by_sev),
        "",
        "## Failing Cases",
    ]
    fails = [r for r in results if not r["passed"]]
    if not fails:
        lines.append("- None.")
    else:
        for r in fails:
            bad = [c for c in r["checks"] if not c["ok"]]
            lines.append(f"### `{r['id']}` (`{r['phase']}` / `{r['severity']}` / `{r['lens']}`)")
            for c in bad:
                lines.append(f"- **FAIL** `{c['check']}` — {c['detail']}")
            if r["answer"]:
                lines.append(f"- Answer excerpt: `{r['answer'][:220]}`")
            lines.append("")
    return "\n".join(lines) + "\n"


async def main_async(args: argparse.Namespace) -> Path:
    spec = load_eval_spec()
    cases = list(spec.get("cases") or [])
    if args.phase:
        wanted = set(args.phase.split(","))
        cases = [c for c in cases if c.get("phase") in wanted]
    if args.case:
        wanted_c = set(args.case.split(","))
        cases = [c for c in cases if c.get("id") in wanted_c]
    if args.limit:
        cases = cases[: args.limit]

    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key and args.mode == "live":
        try:
            from src.config.settings import settings
            api_key = (settings.gemini_api_key or "").strip()
        except Exception:
            api_key = ""
    if args.mode == "live" and not api_key:
        raise RuntimeError("GEMINI_API_KEY required for --mode live")

    results: List[Dict[str, Any]] = []
    for c in cases:
        runs = args.runs if args.mode == "live" else 1
        run_outs = []
        for _ in range(runs):
            run_outs.append(
                await run_case(
                    c,
                    spec,
                    mode=args.mode,
                    api_key=api_key,
                    answer_model=args.model,
                    judge_model=args.judge_model,
                )
            )
        if runs == 1:
            results.append(run_outs[0])
        else:
            det_ok = all(all(chk["ok"] for chk in ro["checks"] if not chk["check"].startswith("rubric:")) for ro in run_outs)
            rub_ok_runs = sum(1 for ro in run_outs if all(chk["ok"] for chk in ro["checks"] if chk["check"].startswith("rubric:")))
            merged = dict(run_outs[-1])
            merged["passed"] = det_ok and (rub_ok_runs >= 2)
            results.append(merged)

    sha = _git_short_sha()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = RESULTS_DIR / f"{today}_{sha}_{args.mode}.md"
    report = render_markdown_report(results, mode=args.mode, sha=sha, note=args.note or "")
    out_path.write_text(report, encoding="utf-8")
    print(report)
    print(f"SAVED: {out_path}")
    return out_path


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--mode", choices=("offline", "live"), default="offline")
    p.add_argument("--phase", default="")
    p.add_argument("--case", default="")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--model", default="gemini-3.5-flash-lite")
    p.add_argument("--judge-model", default="gemini-3.6-flash")
    p.add_argument("--note", default="")
    args = p.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
