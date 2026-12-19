"""Low-cost Gemini API runner, payload compactor, and runtime config loader."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.settings import settings
from src.models.ai_auto import AiRuntimeConfig, DEFAULT_AI_RUNTIME_CONFIG

logger = logging.getLogger(__name__)

API_PAYLOAD_VERSION = "v1"
_CONFIG_REDIS_KEY = "bergag:ai_auto:runtime_config"
_SEMAPHORE_MAP: Dict[int, asyncio.Semaphore] = {}

_CLAUSE_KEYWORDS = re.compile(
    r"(caution|provisoire|définitive|garantie|référence|attestation|chiffre d'affaires|"
    r"capacité financière|agrément|qualification|iso|visite|échantillon|démonstration|"
    r"délai d'exécution|délai de livraison|pénalité|allotissement|critère|notation|"
    r"moins-disant|mieux-disant|bordereau|anrt|import|dédouanement|maintenance|sav|"
    r"formation|cv|profil|éliminatoire|rejet)",
    re.IGNORECASE,
)


def mask_api_key(key: Optional[str]) -> str:
    """Return masked preview (`····abcd`) or empty string when unset."""
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) <= 4:
        return "····"
    return f"····{k[-4:]}"


def merge_runtime_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge persisted JSON onto `DEFAULT_AI_RUNTIME_CONFIG` safely."""
    merged = json.loads(json.dumps(DEFAULT_AI_RUNTIME_CONFIG))
    if not isinstance(raw, dict):
        return merged
    for k, v in raw.items():
        if k in ("price_in_per_1m", "price_out_per_1m") and isinstance(v, dict):
            merged[k].update({str(mk): float(mv) for mk, mv in v.items()})
        elif k in merged and v is not None:
            merged[k] = v
    return merged


async def load_ai_runtime_config(session: AsyncSession) -> Dict[str, Any]:
    """Load singleton `ai_runtime_config` (Redis-cached 60s, DB authoritative)."""
    try:
        from src.core.redis_bus import get_cached_json

        cached = await get_cached_json(_CONFIG_REDIS_KEY)
        if isinstance(cached, dict):
            return merge_runtime_config(cached)
    except Exception:
        pass

    stmt = select(AiRuntimeConfig).where(AiRuntimeConfig.id == "default")
    row = (await session.execute(stmt)).scalar_one_or_none()
    cfg = merge_runtime_config(row.config_json if row is not None else None)
    try:
        from src.core.redis_bus import set_cached_json

        await set_cached_json(_CONFIG_REDIS_KEY, cfg, ttl_seconds=60)
    except Exception:
        pass
    return cfg


async def save_ai_runtime_config(
    session: AsyncSession,
    updates: Dict[str, Any],
    updated_by_email: str,
) -> Dict[str, Any]:
    """Persist validated runtime config updates and invalidate Redis cache."""
    stmt = select(AiRuntimeConfig).where(AiRuntimeConfig.id == "default")
    row = (await session.execute(stmt)).scalar_one_or_none()
    current = merge_runtime_config(row.config_json if row is not None else None)
    for k, v in updates.items():
        if v is None:
            continue
        if k in ("price_in_per_1m", "price_out_per_1m") and isinstance(v, dict):
            current[k].update({str(mk): float(mv) for mk, mv in v.items()})
        elif k in current:
            current[k] = v

    if row is None:
        row = AiRuntimeConfig(
            id="default",
            config_json=current,
            updated_by_email=updated_by_email,
        )
        session.add(row)
    else:
        row.config_json = current
        row.updated_by_email = updated_by_email
    await session.flush()

    try:
        from src.core.redis_bus import get_redis_client

        r = await get_redis_client()
        if r is not None:
            await r.delete(_CONFIG_REDIS_KEY)
    except Exception:
        pass
    return current


def select_model(
    source_type: str,
    estimation_mad: Optional[float],
    config: Dict[str, Any],
) -> str:
    """Route BDC -> cheap Flash-Lite; AO or high-value offer -> AO model (Flash)."""
    st = (source_type or "bdc").lower()
    default_model = str(config.get("default_model") or "gemini-2.5-flash-lite")
    ao_model = str(config.get("ao_model") or default_model)
    threshold = float(config.get("ao_routing_threshold_mad") or 500000.0)
    if st == "ao":
        return ao_model
    if estimation_mad is not None and float(estimation_mad) > threshold:
        return ao_model
    return default_model


def estimate_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    thinking_tokens: int,
    config: Dict[str, Any],
) -> float:
    """Compute billed USD cost (thinking tokens billed at output rate)."""
    price_in = float((config.get("price_in_per_1m") or {}).get(model, 0.15))
    price_out = float((config.get("price_out_per_1m") or {}).get(model, 0.60))
    billable_out = max(0, int(output_tokens)) + max(0, int(thinking_tokens))
    billable_in = max(0, int(input_tokens))
    return round((billable_in / 1_000_000.0) * price_in + (billable_out / 1_000_000.0) * price_out, 6)


def compute_content_hash(
    portal_id: int,
    dce_text_digest: str,
    profile_id: Optional[str],
    target_margin_pct: float,
    version: str = API_PAYLOAD_VERSION,
) -> str:
    """Deterministic cache key so unchanged offers never trigger a second paid call."""
    raw = f"{version}|{portal_id}|{profile_id or 'all'}|{round(float(target_margin_pct), 1)}|{dce_text_digest}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def select_critical_dce_excerpts(dce_bundle: Optional[Dict[str, Any]], max_chars: int) -> Tuple[str, str]:
    """Select the highest-signal procurement clauses within `max_chars` + return SHA digest."""
    files = list((dce_bundle or {}).get("files_included") or [])
    if not files:
        return "(Aucune pièce jointe textuelle extraite.)", "no_dce"

    scored_chunks: List[Tuple[int, int, str, str]] = []
    idx = 0
    hasher = hashlib.sha256()
    for f in files:
        fname = str(f.get("filename") or "piece")
        role = str(f.get("role") or "")
        text = str(f.get("text") or "").strip()
        if not text:
            continue
        hasher.update(fname.encode("utf-8", errors="ignore"))
        hasher.update(text[:4000].encode("utf-8", errors="ignore"))
        # Split on paragraphs or double newlines; fallback on fixed windows
        raw_parts = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
        if len(raw_parts) <= 1 and len(text) > 1000:
            raw_parts = [text[i : i + 900].strip() for i in range(0, len(text), 900)]
        role_bonus = 3 if any(k in role.lower() or k in fname.lower() for k in ("cps", "rc", "cctp", "tdr", "avis")) else 0
        for part in raw_parts:
            idx += 1
            chunk = part if len(part) <= 850 else (part[:850].rstrip() + "…")
            hits = len(set(m.group(0).lower() for m in _CLAUSE_KEYWORDS.finditer(chunk)))
            # Always keep opening lines (identification/objet/date) high-priority
            pos_bonus = 2 if idx <= 3 else 0
            score = hits * 2 + role_bonus + pos_bonus
            scored_chunks.append((score, idx, fname, chunk))

    if not scored_chunks:
        return "(Aucune clause exploitable extraite.)", hasher.hexdigest()[:16]

    # Pick highest-signal chunks up to budget, then restore document order
    scored_chunks.sort(key=lambda t: (-t[0], t[1]))
    chosen: List[Tuple[int, str, str]] = []
    used = 0
    for _sc, order, fname, chunk in scored_chunks:
        cost = len(chunk) + len(fname) + 12
        if used + cost > max_chars:
            if not chosen and max_chars > 200:
                chosen.append((order, fname, chunk[: max_chars - 30]))
            break
        chosen.append((order, fname, chunk))
        used += cost

    chosen.sort(key=lambda t: t[0])
    out_lines: List[str] = []
    cur_file = ""
    for _order, fname, chunk in chosen:
        if fname != cur_file:
            out_lines.append(f"\n[{fname}]")
            cur_file = fname
        out_lines.append(chunk)
    return "\n".join(out_lines).strip(), hasher.hexdigest()[:16]


def build_api_system_instruction() -> str:
    """Short static French system instruction (identical across calls -> implicit cache friendly)."""
    return (
        "Tu es un expert senior en marchés publics marocains (Décret 2-22-431, BDC Art. 91 et AO). "
        "Analyse l'offre fournie et réponds UNIQUEMENT en JSON valide respectant strictement le schéma demandé. "
        "Tous les montants sont en MAD HT. N'invente aucune référence, aucun agrément ni aucune caution "
        "absent(e) du dossier. Sois concis et pragmatique : pas de blabla, uniquement les faits exploitables "
        "pour le Go/No-Go et le chiffrage."
    )


def build_api_analysis_payload(
    *,
    tender: Any,
    source_type: str,
    ao_detail: Optional[Any],
    buyer_name: str,
    dce_bundle: Optional[Dict[str, Any]],
    similarity_data: Optional[Dict[str, Any]],
    profile: Optional[Any],
    target_margin_pct: float,
    max_input_chars: int,
) -> Tuple[str, str]:
    """Build compact high-signal prompt for the Gemini API call. Returns `(user_text, dce_digest)`."""
    lines: List[str] = []
    st_label = "AO" if (source_type or "").lower() == "ao" else "BDC"
    lines.append(f"TYPE: {st_label} | REF: {getattr(tender, 'reference', 'N/A')} | ID: #{getattr(tender, 'portal_id', '')}")
    lines.append(f"OBJET: {(getattr(tender, 'title', '') or '')[:350]}")
    lines.append(
        f"ACHETEUR: {buyer_name} | LIEU: {getattr(tender, 'execution_location', None) or 'N/C'} | "
        f"CLOTURE: {getattr(tender, 'deadline_at', None) or 'N/C'} | "
        f"MARGE_CIBLE: {round(float(target_margin_pct), 1)}%"
    )
    if ao_detail is not None:
        est = getattr(ao_detail, "estimation_mad", None)
        caut = getattr(ao_detail, "caution_provisoire_mad", None)
        vis = getattr(ao_detail, "visite_obligatoire", False)
        vis_d = getattr(ao_detail, "visite_date", None)
        lines.append(
            f"AO_META: Estimation_MO={est or 'N/C'} MAD | Caution={caut or 'N/C'} MAD | "
            f"Visite_oblig={bool(vis)} {vis_d or ''}".strip()
        )

    if profile is not None:
        p_name = getattr(profile, "name", None) or getattr(profile, "profile_id", "")
        cats = [str(getattr(c, "category", "") or getattr(c, "name", "")) for c in (getattr(profile, "catalog", None) or [])[:6]]
        negs = list(getattr(getattr(profile, "negative_constraints", None), "keywords", None) or [])[:8]
        lines.append(f"PROFIL: {p_name} | Catégories: {', '.join(c for c in cats if c) or 'N/C'}")
        if negs:
            lines.append(f"EXCLUSIONS: {', '.join(negs)}")

    # Compact line-items table
    items = list(getattr(tender, "line_items", None) or [])
    if items:
        lines.append("\nBORDEREAU:")
        for idx, it in enumerate(items[:40], start=1):
            des = (getattr(it, "designation", None) or "").replace("\n", " ").replace("|", "/")[:200]
            qty = getattr(it, "quantity", 1) or 1
            unit = (getattr(it, "unit", None) or "").replace("|", "/")[:20]
            warr = (getattr(it, "warranty_required", None) or "").replace("|", "/")[:30]
            brand = (getattr(it, "extracted_brand", None) or "").replace("|", "/")[:40]
            extra = " ".join(x for x in [f"gar={warr}" if warr else "", f"ref={brand}" if brand else ""] if x)
            lines.append(f"{idx}. {des} | qté={qty} {unit} {extra}".strip())
    else:
        lines.append("\nBORDEREAU: (aucune ligne structurée)")

    # Top-3 comparable awards only (keeps tokens tiny)
    sim_awards = list(((similarity_data or {}).get("similar_awards") or []))[:3]
    if sim_awards:
        lines.append("\nREFERENCES_PRIX_SIMILAIRES (top 3):")
        for aw in sim_awards:
            amt = aw.get("amount_ttc") or aw.get("amount")
            amt_s = f"{float(amt):,.0f} MAD" if amt else "N/C"
            lines.append(f"- {aw.get('winner_name', 'N/A')} | {amt_s} | {str(aw.get('title') or aw.get('title_raw') or '')[:80]}")

    header_text = "\n".join(lines)
    remaining = max(1200, int(max_input_chars) - len(header_text) - 80)
    excerpts, dce_digest = select_critical_dce_excerpts(dce_bundle, max_chars=remaining)
    full_text = f"{header_text}\n\nEXTRAITS_DCE_CRITIQUES:\n{excerpts}"
    return full_text[: int(max_input_chars)], dce_digest


def build_json_response_schema_prompt_note() -> str:
    """Concise schema contract appended to system instruction for reliable structured output."""
    return (
        "\nRetourne exactement cet objet JSON:\n"
        '{"verdict":"GO|STUDY|NO-GO","priority_tier":"P1|P2|P3","opportunity_score":0-100,'
        '"technical_fit_x":0-100,"commercial_value_y":0-100,"win_probability_z":0-100,'
        '"why_reasons":["3 raisons factuelles max"],"bid_strategy":"1 phrase",'
        '"summary_md":"Synthèse concise en markdown (<= 900 caractères)",'
        '"system_updates":{"line_costs_ht":{"1":1000},'
        '"external_charges":[{"category":"transport|import|sav|finance|imprevus","label":"...","amount_ht":0,"rationale":"..."}],'
        '"logistics_ht":0,"effort_jh":0,"target_margin_pct":25,'
        '"references_requises":[],"checklist":["<= 6 vérifications concrètes"],'
        '"sourcing_specs":[{"line":1,"spec":"...","estimated_pu_ht":0}]}}'
    )


def format_structured_result_to_brief(parsed: Dict[str, Any], model: str) -> str:
    """Convert structured API JSON into compact markdown + final JSON block compatible with `extract_ai_proposals`."""
    verdict = str(parsed.get("verdict") or "STUDY").upper()
    if verdict not in ("GO", "STUDY", "NO-GO"):
        verdict = "STUDY"
    tier = str(parsed.get("priority_tier") or "P2")
    score = parsed.get("opportunity_score")
    why = [str(x).strip() for x in (parsed.get("why_reasons") or []) if str(x).strip()][:3]
    strategy = str(parsed.get("bid_strategy") or "").strip()
    summary_md = str(parsed.get("summary_md") or "").strip()[:1200]

    header_parts = [f"### Analyse automatique Bergag · **{verdict}** ({tier}" + (f" · {score}/100" if score is not None else "") + ")"]
    if summary_md:
        header_parts.append(summary_md)
    elif why:
        header_parts.append("\n".join(f"- {w}" for w in why))
    if strategy:
        header_parts.append(f"\n**Stratégie :** {strategy}")
    header_parts.append(f"\n_Généré automatiquement via API ({model})_")

    json_payload = {
        "verdict": verdict,
        "priority_tier": tier,
        "opportunity_score": score,
        "technical_fit_x": parsed.get("technical_fit_x"),
        "commercial_value_y": parsed.get("commercial_value_y"),
        "win_probability_z": parsed.get("win_probability_z"),
        "why_reasons": why,
        "bid_strategy": strategy,
        "system_updates": parsed.get("system_updates") if isinstance(parsed.get("system_updates"), dict) else {},
    }
    return "\n\n".join(header_parts) + "\n\n```json\n" + json.dumps(json_payload, ensure_ascii=False) + "\n```"


def parse_api_json(raw_text: str) -> Dict[str, Any]:
    """Parse JSON response from Gemini (tolerant of accidental code fences)."""
    txt = (raw_text or "").strip()
    if not txt:
        raise ValueError("Réponse vide du modèle.")
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\s*```$", "", txt)
    data = json.loads(txt)
    if not isinstance(data, dict):
        raise ValueError("Format JSON inattendu (objet attendu).")
    return data


def _get_semaphore(max_concurrency: int) -> asyncio.Semaphore:
    cap = max(1, min(16, int(max_concurrency or 3)))
    sem = _SEMAPHORE_MAP.get(cap)
    if sem is None:
        sem = asyncio.Semaphore(cap)
        _SEMAPHORE_MAP[cap] = sem
    return sem


def _extract_usage_tokens(resp: Any) -> Tuple[int, int, int]:
    meta = getattr(resp, "usage_metadata", None)
    if meta is None:
        return 0, 0, 0
    in_t = int(getattr(meta, "prompt_token_count", 0) or 0)
    out_t = int(getattr(meta, "candidates_token_count", 0) or 0)
    think_t = int(getattr(meta, "thoughts_token_count", 0) or 0)
    return in_t, out_t, think_t


async def run_gemini_analysis(
    *,
    user_payload: str,
    model: str,
    fallback_model: Optional[str],
    config: Dict[str, Any],
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Call Gemini async API with timeout, concurrency cap, JSON mode, and single 429/503 fallback."""
    key = (api_key or settings.gemini_api_key or "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY non configurée.")

    from google import genai
    from google.genai import types

    sys_inst = build_api_system_instruction() + build_json_response_schema_prompt_note()
    timeout_s = max(10, min(120, int(config.get("timeout_s") or 45)))
    temperature = float(config.get("temperature") if config.get("temperature") is not None else 0.2)
    max_out = max(500, min(8192, int(config.get("max_output_tokens") or 2500)))
    thinking_budget = max(0, int(config.get("thinking_budget") or 0))
    sem = _get_semaphore(int(config.get("max_concurrency") or 3))

    models_to_try = [model]
    if fallback_model and fallback_model != model:
        models_to_try.append(fallback_model)

    last_exc: Optional[Exception] = None
    client = genai.Client(api_key=key)

    for attempt_model in models_to_try:
        gen_cfg_kwargs: Dict[str, Any] = {
            "system_instruction": sys_inst,
            "response_mime_type": "application/json",
            "temperature": temperature,
            "max_output_tokens": max_out,
        }
        # Only set thinking_config on Gemini 2.5 models (3.x rejects thinking_budget=0 with 400 INVALID_ARGUMENT)
        if "2.5" in attempt_model and thinking_budget >= 0:
            try:
                gen_cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=thinking_budget)
            except Exception:
                pass
        gen_cfg = types.GenerateContentConfig(**gen_cfg_kwargs)

        t0 = time.monotonic()
        try:
            async with sem:
                resp = await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=attempt_model,
                        contents=user_payload,
                        config=gen_cfg,
                    ),
                    timeout=timeout_s,
                )
            latency_ms = int((time.monotonic() - t0) * 1000)
            raw_text = getattr(resp, "text", "") or ""
            parsed = parse_api_json(raw_text)
            in_t, out_t, think_t = _extract_usage_tokens(resp)
            cost_usd = estimate_cost_usd(attempt_model, in_t, out_t, think_t, config)
            return {
                "model": attempt_model,
                "parsed": parsed,
                "raw_text": raw_text,
                "input_tokens": in_t,
                "output_tokens": out_t,
                "thinking_tokens": think_t,
                "cost_usd": cost_usd,
                "latency_ms": latency_ms,
            }
        except Exception as exc:
            last_exc = exc
            msg = str(exc).lower()
            retryable = any(tok in msg for tok in ("429", "503", "quota", "rate", "overloaded", "unavailable", "not found"))
            logger.warning(f"[AIRunner] Gemini call failed on {attempt_model}: {type(exc).__name__}: {exc}")
            if not retryable:
                break

    raise last_exc or RuntimeError("Échec de l'appel Gemini.")


async def test_gemini_connection(config: Dict[str, Any], api_key: Optional[str] = None) -> Dict[str, Any]:
    """Minimal ping call verifying the API key and default model."""
    key = (api_key or settings.gemini_api_key or "").strip()
    if not key:
        return {"ok": False, "error": "GEMINI_API_KEY non configurée sur le serveur."}
    model = str(config.get("default_model") or "gemini-2.5-flash-lite")
    t0 = time.monotonic()
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=key)
        resp = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=model,
                contents="Réponds uniquement: OK",
                config=types.GenerateContentConfig(max_output_tokens=10, temperature=0.0),
            ),
            timeout=20,
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
        in_t, out_t, think_t = _extract_usage_tokens(resp)
        return {
            "ok": True,
            "model": model,
            "reply": (getattr(resp, "text", "") or "").strip()[:40],
            "latency_ms": latency_ms,
            "input_tokens": in_t,
            "output_tokens": out_t,
            "cost_usd": estimate_cost_usd(model, in_t, out_t, think_t, config),
        }
    except Exception as exc:
        return {"ok": False, "model": model, "error": f"{type(exc).__name__}: {exc}"[:250]}
