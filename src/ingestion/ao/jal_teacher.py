"""LLM-as-a-Teacher client for the self-improving AO JAL OCR framework.

Uses `gemini-2.5-flash-lite` (matching `src/engine/ai_runner.py`) with strict JSON output.
Text-first to minimize cost (~$0.0001-$0.0003/AO), with optional inline PDF-vision fallback
only when OCR text is empty or illegible.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Dict, Optional, Tuple

from src.ingestion.ao.jal_rules import JalExtraction, JalRule

logger = logging.getLogger(__name__)

# gemini-2.5-flash-lite standard rates (USD per 1M tokens)
_PRICING_PER_1M: Dict[str, Tuple[float, float]] = {
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-3.5-flash-lite": (0.30, 2.50),
}

_TEACHER_SYSTEM_PROMPT = """You are a Moroccan public procurement document analyst AND regex/template engineer.
You receive an official 'Résultat définitif' / 'Extrait de PV' / 'Avis d'attribution' notice from marchespublics.gov.ma.

Return STRICT JSON with this exact schema:
{
  "outcome": "attribue" | "infructueux" | "annule" | "not_a_result" | "unknown",
  "winner_names": ["EXACT company name(s) as written in the doc"],
  "amount_mad": 123456.78 or null,
  "tax_basis": "ttc" | "ht" | "unknown",
  "is_multi_lot": true | false,
  "failure_stage": "layout_table" | "bare_amount" | "rotation" | "ocr_noise" | "multi_lot" | "arabic_rtl" | "not_a_result_pdf" | "no_winner_in_doc" | "other",
  "confidence": 0.0 to 1.0,
  "rule_proposal": {
    "rule_id": "lowercase_snake_case_id",
    "buyer_hint": "short buyer/ministry name or null",
    "template_signature": {
      "must_contain_all": ["at least 2 lowercase distinctive literal phrases copied verbatim from the text"],
      "must_contain_any": []
    },
    "preprocess": {"strip_bidi": true, "drop_embedded_text_layer": false, "rotate_deg": 0, "tesseract_psm": null},
    "outcome_mode": "attribue" | "infructueux" | "annule",
    "extraction_strategy": "regex_table_rows" | "winner_pattern_only" | "amount_pattern_only" | "keyword_infructueux",
    "row_pattern": "single safe regex with (?P<winner>...) and (?P<amount>...) groups, or null",
    "winner_pattern": "single safe regex with (?P<winner>...) group, or null",
    "amount_pattern": "single safe regex with (?P<amount>...) group, or null",
    "tax_basis_from_header": "ttc" | "ht" | "unknown",
    "reject_winner_substrings": ["boilerplate phrases nearby that are NOT company names"],
    "anchor_evidence": {
      "winner_quote": "exact substring from text",
      "amount_quote": "exact substring from text"
    }
  } or null
}

Strict rules:
- Copy winner names and amounts EXACTLY as they appear in the document. NEVER invent or estimate.
- If the document only says 'HT', set tax_basis='ht'. If it explicitly says 'TTC', set tax_basis='ttc'. Otherwise 'unknown'.
- If the notice declares the whole AO infructueux/sans suite (no awarded lots), set outcome='infructueux', winner_names=[], amount_mad=null.
- If SOME lots are infructueux and SOME lots are awarded, set outcome='attribue' and list the awarded winner(s) + sum of awarded lot amounts (do NOT double-count a Total row).
- For rule_proposal: ONLY propose simple, safe regexes (max 250 chars, NO backreferences, NO nested quantifiers like (.*)+). If you cannot propose a reliable reusable regex, set rule_proposal=null.
- CRITICAL for template_signature: must_contain_all MUST include at least one buyer/ministry/agency-specific literal phrase (e.g. "arep", "province de safi", "haut-commissariat au plan", "branche eau", "mefpp", "cnss") — NEVER only generic phrases like "resultat definitif" + "appel d'offres ouvert national sur offres de prix".
- CRITICAL for extraction_strategy:
  * If extraction_strategy == "regex_table_rows", you MUST populate `row_pattern` (non-null) containing BOTH `(?P<winner>...)` and `(?P<amount>...)`.
  * If extraction_strategy == "winner_pattern_only", you MUST populate `winner_pattern` with `(?P<winner>...)`.
  * If extraction_strategy == "amount_pattern_only", you MUST populate `amount_pattern` with `(?P<amount>...)`.
- Never copy dates, lot numbers, object descriptions, addresses, or column headers into winner_names.
"""


def _estimate_cost(model: str, in_tokens: int, out_tokens: int) -> float:
    in_r, out_r = _PRICING_PER_1M.get(model, (0.10, 0.40))
    return round((in_tokens * in_r + out_tokens * out_r) / 1_000_000.0, 6)


def _safe_parse_json(raw: str) -> Dict[str, Any]:
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.IGNORECASE | re.DOTALL).strip()

    def _loads_lenient(txt: str) -> Dict[str, Any]:
        try:
            return json.loads(txt, strict=False)
        except json.JSONDecodeError:
            # Strip trailing commas before closing brackets/braces (common LLM glitch)
            cleaned = re.sub(r",\s*([}\]])", r"\1", txt)
            return json.loads(cleaned, strict=False)

    try:
        return _loads_lenient(s)
    except Exception:
        m = re.search(r"\{.*\}", s, re.DOTALL)
        if m:
            return _loads_lenient(m.group(0))
        raise


def _parse_teacher_payload(
    payload: Dict[str, Any],
    *,
    tender_id: int,
    source_mode: str,
) -> Tuple[JalExtraction, Optional[JalRule]]:
    ext = JalExtraction(
        outcome=payload.get("outcome") if payload.get("outcome") in ("attribue", "infructueux", "annule", "not_a_result", "unknown") else "unknown",
        winner_names=[str(w).strip() for w in (payload.get("winner_names") or []) if str(w).strip()],
        amount_mad=float(payload["amount_mad"]) if payload.get("amount_mad") not in (None, "", 0) else None,
        tax_basis=payload.get("tax_basis") if payload.get("tax_basis") in ("ttc", "ht", "unknown") else "unknown",
        is_multi_lot=bool(payload.get("is_multi_lot", False)),
        failure_stage=str(payload.get("failure_stage") or "other"),
        confidence=float(payload.get("confidence") or 0.0),
        source="llm_vision" if source_mode == "vision" else "llm_text",
    )
    rule_obj: Optional[JalRule] = None
    rp = payload.get("rule_proposal")
    if isinstance(rp, dict):
        try:
            rp_copy = dict(rp)
            rp_copy["created_from_tender_id"] = tender_id
            # Sanitize rule_id strictly
            rid = re.sub(r"[^a-z0-9_]+", "_", str(rp_copy.get("rule_id") or f"rule_{tender_id}").lower()).strip("_")[:60]
            rp_copy["rule_id"] = rid if len(rid) >= 3 else f"rule_{tender_id}"
            rule_obj = JalRule.model_validate(rp_copy)
        except Exception as exc:
            logger.debug(f"Teacher rule_proposal rejected by schema for {tender_id}: {exc}")
            rule_obj = None
    return ext, rule_obj


JAL_ENRICHED_PROMPT_VERSION = "jal_extract_v1"

_ENRICHED_SYSTEM_PROMPT = """You are a Moroccan public procurement document analyst extracting structured archive records from official 'Résultat définitif' / 'Extrait de PV' / 'Avis d'attribution' / 'Décision d'annulation' notices from marchespublics.gov.ma.

Return STRICT JSON:
{
  "results": [
    {
      "index": 1,
      "doc_type": "resultat_definitif" | "extrait_pv" | "annulation" | "avis_ao" | "other",
      "outcome": "attribue" | "infructueux" | "annule" | "not_a_result" | "unknown",
      "winner_names": ["EXACT company name(s) as written in the doc"],
      "amount_mad": 123456.78 or null,
      "tax_basis": "ttc" | "ht" | "unknown",
      "is_multi_lot": true | false,
      "opening_date": "YYYY-MM-DD" or null,
      "award_date": "YYYY-MM-DD" or null,
      "lots": [{"lot_no": 1, "title": "short label or null", "winner_name": "name or null", "amount_mad": 12345.00 or null, "tax_basis": "ttc|ht|unknown", "status": "attribue|infructueux|annule"}],
      "infructueux_lots": [3, 4],
      "price_adjustment": "e.g. +0.01% majoration or -5% rabais or null",
      "cancellation_reason": "verbatim summary if annule/sans suite, else null",
      "signatory": "name/title of signatory or null",
      "observations": "concise relevant note or null"
    }
  ]
}

Strict rules:
- Return exactly one entry per Example (index 1..K). NEVER mix fields across examples.
- Copy winner names, amounts, dates, and legal reasons EXACTLY from THAT document. NEVER invent or estimate.
- `opening_date`: date of 'ouverture des plis' (YYYY-MM-DD). `award_date`: 'date d'achèvement des travaux de la commission' or signature 'Fait à ..., le DD/MM/YYYY' (YYYY-MM-DD). Set null if missing or garbled.
- If ONLY 'HT' is stated, set tax_basis='ht'. If 'TTC', set tax_basis='ttc'. Otherwise 'unknown'.
- If the WHOLE AO is infructueux/sans suite (no awarded lots), set outcome='infructueux', winner_names=[], amount_mad=null.
- If some lots are infructueux and some are awarded, set outcome='attribue', list awarded winner(s), sum awarded lot amounts (NEVER double-count a Total row), and put failed lot numbers in `infructueux_lots`.
- Never copy dates, lot numbers, object descriptions, addresses, or column headers into winner_names.
"""


async def ask_jal_enriched_batch(
    *,
    buyer_family: str,
    items: list[Dict[str, Any]],
    model: str = "gemini-3.5-flash-lite",
    api_key: Optional[str] = None,
    timeout_s: float = 55.0,
) -> Dict[str, Any]:
    """Extracts full enriched JSON (incl. opening_date, award_date, lots, adjustments) for 3–5 notices in one call."""
    import asyncio
    from google import genai
    from google.genai import types

    key = api_key or os.getenv("GEMINI_API_KEY") or ""
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set")
    if not items:
        return {"records": {}, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}

    parts = [f"Buyer family: {buyer_family} ({len(items)} notices)"]
    for idx, it in enumerate(items, 1):
        txt = re.sub(r"[\u200b-\u200f\u202a-\u202e\ufeff]", "", it.get("ocr_text") or "")[:5000]
        parts.append(f"\n=== EXAMPLE {idx} (ref={it.get('reference') or it.get('tender_id')}) ===\n{txt}")
    prompt = "\n".join(parts)

    total_in = 0
    total_out = 0
    total_cost = 0.0
    payload: Dict[str, Any] = {}
    client = genai.Client(api_key=key)

    for attempt_idx, (max_tok, compact_note) in enumerate(
        [
            (max(2400, 900 * len(items)), ""),
            (
                max(4096, 1200 * len(items)),
                "\nCRITICAL: Output MINIFIED single-line JSON (no indentation/newlines), escape all quotes inside strings, and keep each lot 'title' <= 6 words (or null).",
            ),
        ]
    ):
        cfg_kwargs: Dict[str, Any] = {
            "system_instruction": _ENRICHED_SYSTEM_PROMPT,
            "response_mime_type": "application/json",
            "temperature": 0.0,
            "max_output_tokens": max_tok,
        }
        if "2.5" in model:
            try:
                cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
            except Exception:
                pass

        resp = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=model,
                contents=prompt + compact_note,
                config=types.GenerateContentConfig(**cfg_kwargs),
            ),
            timeout=timeout_s if attempt_idx == 0 else max(timeout_s, 80.0),
        )
        usage = getattr(resp, "usage_metadata", None)
        in_t = int(getattr(usage, "prompt_token_count", 0) or 0)
        out_t = int(getattr(usage, "candidates_token_count", 0) or 0)
        total_in += in_t
        total_out += out_t
        total_cost = round(total_cost + _estimate_cost(model, in_t, out_t), 6)

        try:
            payload = _safe_parse_json(getattr(resp, "text", "") or "{}")
            break
        except Exception:
            if attempt_idx == 1:
                raise
            logger.warning(
                f"JAL batch JSON invalid for {buyer_family} (n={len(items)}, out_tokens={out_t}, max={max_tok}); "
                f"retrying with minified JSON"
            )

    in_t, out_t, cost_usd = total_in, total_out, total_cost
    records: Dict[int, Dict[str, Any]] = {}
    for row in (payload.get("results") or []):
        if not isinstance(row, dict):
            continue
        idx = int(row.get("index") or 0) - 1
        if 0 <= idx < len(items):
            records[int(items[idx]["tender_id"])] = row
    return {
        "records": records,
        "input_tokens": in_t,
        "output_tokens": out_t,
        "cost_usd": cost_usd,
        "model": model,
        "prompt_version": JAL_ENRICHED_PROMPT_VERSION,
    }


async def ask_jal_enriched_vision(
    *,
    tender_id: int,
    reference: str,
    pdf_bytes: bytes,
    mime_type: str = "application/pdf",
    ocr_text: str = "",
    model: str = "gemini-3.5-flash-lite",
    feedback_hint: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout_s: float = 55.0,
) -> Dict[str, Any]:
    """Direct PDF/image-vision extraction returning the full enriched JSON record."""
    import asyncio
    from google import genai
    from google.genai import types

    key = api_key or os.getenv("GEMINI_API_KEY") or ""
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set")

    hint = f"\nNote: {feedback_hint}\n" if feedback_hint else ""
    doc_label = "PDF" if mime_type == "application/pdf" else "image"
    base_prompt = f"Extract Example 1 (ref={reference or tender_id}) directly from this official {doc_label}.{hint}"
    client = genai.Client(api_key=key)

    total_in = 0
    total_out = 0
    total_cost = 0.0
    last_exc: Optional[Exception] = None

    # Huge hospital/lab multi-lot PVs (40–100+ lots) exceed 4096 pretty-printed tokens.
    # Start at 8192; if truncated/invalid JSON, retry once with 16384 + minified compact JSON hint.
    for attempt_idx, (max_tok, compact_note) in enumerate(
        [
            (8192, ""),
            (
                16384,
                "\nCRITICAL: Output MINIFIED single-line JSON (no indentation/newlines) and keep each lot 'title' <= 6 words (or null) so every lot fits cleanly.",
            ),
        ]
    ):
        contents = [
            types.Part.from_bytes(data=pdf_bytes, mime_type=mime_type),
            base_prompt + compact_note,
        ]
        cfg_kwargs: Dict[str, Any] = {
            "system_instruction": _ENRICHED_SYSTEM_PROMPT,
            "response_mime_type": "application/json",
            "temperature": 0.0,
            "max_output_tokens": max_tok,
        }
        if "2.5" in model:
            try:
                cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
            except Exception:
                pass

        resp = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=model,
                contents=contents,
                config=types.GenerateContentConfig(**cfg_kwargs),
            ),
            timeout=timeout_s if attempt_idx == 0 else max(timeout_s, 90.0),
        )
        usage = getattr(resp, "usage_metadata", None)
        in_t = int(getattr(usage, "prompt_token_count", 0) or 0)
        out_t = int(getattr(usage, "candidates_token_count", 0) or 0)
        total_in += in_t
        total_out += out_t
        total_cost = round(total_cost + _estimate_cost(model, in_t, out_t), 6)

        try:
            payload = _safe_parse_json(getattr(resp, "text", "") or "{}")
            break
        except Exception as exc:
            last_exc = exc
            if attempt_idx == 1:
                raise
            logger.warning(
                f"JAL vision JSON truncated/invalid for {tender_id} (out_tokens={out_t}, max={max_tok}); "
                f"retrying with 16384 minified JSON"
            )
    else:
        raise last_exc or RuntimeError(f"Vision extraction failed for {tender_id}")

    rows = payload.get("results") or []
    rec = rows[0] if (isinstance(rows, list) and rows and isinstance(rows[0], dict)) else (payload if isinstance(payload, dict) else {})
    return {
        "record": rec,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "cost_usd": total_cost,
        "model": model,
        "prompt_version": JAL_ENRICHED_PROMPT_VERSION,
    }


_BATCH_SYSTEM_PROMPT = """You are a Moroccan public procurement document analyst.
You receive K OCR texts (Example 1..K) from official 'Résultat définitif' / 'Extrait de PV' / 'Avis d'attribution' notices belonging to the same buyer family on marchespublics.gov.ma.

Return STRICT JSON:
{
  "results": [
    {
      "index": 1,
      "outcome": "attribue" | "infructueux" | "annule" | "not_a_result" | "unknown",
      "winner_names": ["EXACT company name(s) as written in Example 1"],
      "amount_mad": 123456.78 or null,
      "tax_basis": "ttc" | "ht" | "unknown",
      "is_multi_lot": true | false
    }
  ]
}

Strict rules:
- Return exactly one entry per Example (index 1..K).
- Copy winner names and amounts EXACTLY as written in THAT Example. NEVER mix winners/amounts across examples!
- NEVER invent or estimate. If the doc has no awarded price, set amount_mad=null.
- If the doc only states 'HT', set tax_basis='ht'. If 'TTC', set tax_basis='ttc'. Otherwise 'unknown'.
- If the WHOLE AO is declared infructueux/sans suite (no awarded lots), set outcome='infructueux', winner_names=[], amount_mad=null.
- If some lots are infructueux and some are awarded, set outcome='attribue', list awarded winner(s), and sum awarded lot amounts (do NOT double-count a Total row).
- Never copy dates, lot numbers, object descriptions, addresses, or column headers into winner_names.
"""


async def ask_jal_batch_extractor(
    *,
    buyer_family: str,
    items: list[Dict[str, Any]],
    model: str = "gemini-3.5-flash-lite",
    api_key: Optional[str] = None,
    timeout_s: float = 45.0,
) -> Dict[str, Any]:
    """Packs 3–5 OCR texts from the same buyer family into ONE Gemini Flash-Lite JSON call."""
    import asyncio
    from google import genai
    from google.genai import types

    key = api_key or os.getenv("GEMINI_API_KEY") or ""
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set")
    if not items:
        return {"extractions": {}, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}

    parts = [f"Buyer family: {buyer_family} ({len(items)} notices)"]
    for idx, it in enumerate(items, 1):
        txt = re.sub(r"[\u200b-\u200f\u202a-\u202e\ufeff]", "", it.get("ocr_text") or "")[:4500]
        parts.append(f"\n=== EXAMPLE {idx} (ref={it.get('reference') or it.get('tender_id')}) ===\n{txt}")
    prompt = "\n".join(parts)

    cfg_kwargs: Dict[str, Any] = {
        "system_instruction": _BATCH_SYSTEM_PROMPT,
        "response_mime_type": "application/json",
        "temperature": 0.0,
        "max_output_tokens": max(600, 180 * len(items)),
    }
    if "2.5" in model:
        try:
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        except Exception:
            pass

    client = genai.Client(api_key=key)
    resp = await asyncio.wait_for(
        client.aio.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(**cfg_kwargs),
        ),
        timeout=timeout_s,
    )
    usage = getattr(resp, "usage_metadata", None)
    in_t = int(getattr(usage, "prompt_token_count", 0) or 0)
    out_t = int(getattr(usage, "candidates_token_count", 0) or 0)
    cost_usd = _estimate_cost(model, in_t, out_t)

    payload = _safe_parse_json(getattr(resp, "text", "") or "{}")
    extractions: Dict[int, JalExtraction] = {}
    for row in (payload.get("results") or []):
        if not isinstance(row, dict):
            continue
        idx = int(row.get("index") or 0) - 1
        if not (0 <= idx < len(items)):
            continue
        tid = int(items[idx]["tender_id"])
        amt_raw = row.get("amount_mad")
        try:
            amt_val = float(amt_raw) if amt_raw not in (None, "", 0) else None
        except (TypeError, ValueError):
            amt_val = None
        extractions[tid] = JalExtraction(
            outcome=row.get("outcome") if row.get("outcome") in ("attribue", "infructueux", "annule", "not_a_result", "unknown") else "unknown",
            winner_names=[str(w).strip() for w in (row.get("winner_names") or []) if str(w).strip()],
            amount_mad=amt_val,
            tax_basis=row.get("tax_basis") if row.get("tax_basis") in ("ttc", "ht", "unknown") else "unknown",
            is_multi_lot=bool(row.get("is_multi_lot", False)),
            source="llm_text",
        )

    return {
        "extractions": extractions,
        "input_tokens": in_t,
        "output_tokens": out_t,
        "cost_usd": cost_usd,
        "model": model,
    }


def parse_batch_extractions_for_test(payload: Dict[str, Any], items: list[Dict[str, Any]]) -> Dict[int, JalExtraction]:
    """Pure parser helper used for offline unit tests."""
    out: Dict[int, JalExtraction] = {}
    for row in (payload.get("results") or []):
        if not isinstance(row, dict):
            continue
        idx = int(row.get("index") or 0) - 1
        if not (0 <= idx < len(items)):
            continue
        tid = int(items[idx]["tender_id"])
        amt_raw = row.get("amount_mad")
        out[tid] = JalExtraction(
            outcome=row.get("outcome") if row.get("outcome") in ("attribue", "infructueux", "annule", "not_a_result", "unknown") else "unknown",
            winner_names=[str(w).strip() for w in (row.get("winner_names") or []) if str(w).strip()],
            amount_mad=float(amt_raw) if amt_raw not in (None, "", 0) else None,
            tax_basis=row.get("tax_basis") if row.get("tax_basis") in ("ttc", "ht", "unknown") else "unknown",
            is_multi_lot=bool(row.get("is_multi_lot", False)),
            source="llm_text",
        )
    return out


async def ask_jal_teacher(
    *,
    tender_id: int,
    reference: str,
    ocr_text: str,
    pdf_bytes: Optional[bytes] = None,
    model: str = "gemini-3.5-flash-lite",
    allow_vision_fallback: bool = True,
    force_vision: bool = False,
    feedback_hint: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout_s: float = 35.0,
) -> Dict[str, Any]:
    """Calls Gemini Flash-Lite as teacher; returns extraction, optional rule_proposal, and token/cost telemetry."""
    import asyncio
    from google import genai
    from google.genai import types

    key = api_key or os.getenv("GEMINI_API_KEY") or ""
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set")

    use_vision = bool(
        pdf_bytes
        and len(pdf_bytes) <= 2_500_000
        and (force_vision or (allow_vision_fallback and len((ocr_text or "").strip()) < 150))
    )
    mode = "vision" if use_vision else "text"

    hint_block = f"\nPrevious rule feedback (fix this!): {feedback_hint}\n" if feedback_hint else ""
    prompt_text = (
        f"AO Reference: {reference or tender_id}\n"
        f"Mode: {mode}\n"
        f"{hint_block}"
        f"OCR text:\n\"\"\"\n{(ocr_text or '')[:14000]}\n\"\"\""
    )

    contents: Any
    if use_vision:
        contents = [
            types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"),
            "Extract the official awarded/infructueux result directly from this PDF and propose a safe declarative OCR rule if possible. "
            + prompt_text,
        ]
    else:
        contents = prompt_text

    cfg_kwargs: Dict[str, Any] = {
        "system_instruction": _TEACHER_SYSTEM_PROMPT,
        "response_mime_type": "application/json",
        "temperature": 0.0,
        "max_output_tokens": 900,
    }
    if "2.5" in model:
        try:
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        except Exception:
            pass

    client = genai.Client(api_key=key)
    resp = await asyncio.wait_for(
        client.aio.models.generate_content(
            model=model,
            contents=contents,
            config=types.GenerateContentConfig(**cfg_kwargs),
        ),
        timeout=timeout_s,
    )
    raw = getattr(resp, "text", "") or ""
    usage = getattr(resp, "usage_metadata", None)
    in_t = int(getattr(usage, "prompt_token_count", 0) or 0)
    out_t = int(getattr(usage, "candidates_token_count", 0) or 0)
    cost_usd = _estimate_cost(model, in_t, out_t)

    payload = _safe_parse_json(raw)
    ext, rule_obj = _parse_teacher_payload(payload, tender_id=tender_id, source_mode=mode)
    return {
        "extraction": ext,
        "rule_proposal": rule_obj,
        "mode": mode,
        "model": model,
        "input_tokens": in_t,
        "output_tokens": out_t,
        "cost_usd": cost_usd,
        "raw_payload": payload,
    }
