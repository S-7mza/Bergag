"""Diagnostic smoke script for the Bergag AO/BDC agent (Part A1).

Usage:
    python scripts/agent_smoke.py --portal-id 433843
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config.settings import settings
from src.engine.agent.tools import build_tool_schemas, TOOL_REGISTRY


async def run_smoke(portal_id: int, question: str) -> int:
    key = (settings.gemini_api_key or "").strip()
    print(f"[0] GEMINI_API_KEY present: {bool(key)} | portal_id={portal_id}")

    # 1. Verify all registered tool schemas are Gemini-safe
    all_names = list(TOOL_REGISTRY.keys())
    schemas = build_tool_schemas(all_names)
    bad = []
    for s in schemas:
        raw = json.dumps(s["parameters"])
        for forbidden in ('"additionalProperties"', '"$defs"', '"$ref"', '"anyOf"', '"title"'):
            if forbidden in raw:
                bad.append((s["name"], forbidden))
    if bad:
        print(f"[FAIL] Schema sanitization found forbidden keywords: {bad}")
        return 1
    print(f"[OK] All {len(schemas)} tool schemas sanitized cleanly.")

    if not key:
        print("[SKIP] No GEMINI_API_KEY configured — skipping live provider checks.")
        return 0

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=key)
    model = "gemini-2.5-flash-lite"

    # 2. Direct model call with no tools
    try:
        r1 = await client.aio.models.generate_content(
            model=model,
            contents="Reply with OK only.",
            config=types.GenerateContentConfig(temperature=0.0, max_output_tokens=16),
        )
        print(f"[OK] Step 1 (no tools, {model}): {repr((r1.text or '').strip())}")
    except Exception as exc:
        print(f"[FAIL] Step 1 (no tools): {type(exc).__name__}: {exc}")
        return 2

    # 3. Single call with one declared tool
    try:
        line_schema = build_tool_schemas(["get_line_items"])[0]
        tool = types.Tool(
            function_declarations=[
                types.FunctionDeclaration(
                    name=line_schema["name"],
                    description=line_schema["description"],
                    parameters=line_schema["parameters"],
                )
            ]
        )
        r2 = await client.aio.models.generate_content(
            model=model,
            contents=f"Call get_line_items for portal_id={portal_id} to check: {question}",
            config=types.GenerateContentConfig(temperature=0.0, max_output_tokens=200, tools=[tool]),
        )
        calls = getattr(r2, "function_calls", None) or []
        print(f"[OK] Step 2 (1 tool declared): function_calls={[c.name for c in calls]}")
    except Exception as exc:
        print(f"[FAIL] Step 2 (1 tool declared): {type(exc).__name__}: {exc}")
        return 3

    print("[DONE] Smoke checks passed.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--portal-id", type=int, default=433843)
    parser.add_argument("--question", default="how many Sacs poubelle parfumés is needed in this?")
    args = parser.parse_args()
    return asyncio.run(run_smoke(args.portal_id, args.question))


if __name__ == "__main__":
    raise SystemExit(main())
