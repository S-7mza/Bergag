"""Gemini Live API audio bridge for Mostachar AI (Slice 3 — behind `live_voice_enabled` flag).

Security & cost invariants:
- Strictly READ-ONLY tool allowlist (`LIVE_VOICE_ALLOWED_TOOLS`): voice mishears can NEVER
  trigger pricing writes, submissions, or company-profile mutations.
- Every tool runs inside `tenant_db_session(...)` with server-injected `ToolContext`
  (`tenant_id`, `user_id`, `role`, `allowed_profiles`, `active_profile_slug`).
- Hard session duration cap (10 min) and idle timeout (2 min) prevent runaway audio bills.
- Spoken answers stay brief (1-3 sentences); structured verified cards & citations are pushed
  simultaneously over the same WebSocket to the chat screen.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple
import uuid

from src.engine.agent.tools import (
    ToolContext,
    build_tool_schemas,
    execute_tool,
)

logger = logging.getLogger(__name__)

LIVE_VOICE_DEFAULT_MODEL = "gemini-2.5-flash-native-audio-preview-12-2025"
LIVE_VOICE_LEGACY_ALIASES: Dict[str, str] = {
    "gemini-2.5-flash-native-audio-preview": LIVE_VOICE_DEFAULT_MODEL,
}
LIVE_VOICE_DEFAULT_VOICE = "Kore"
LIVE_VOICE_VOICES: Tuple[Dict[str, str], ...] = (
    {"id": "Kore", "label": "Kore (F)"},
    {"id": "Aoede", "label": "Aoede (F)"},
    {"id": "Puck", "label": "Puck (H)"},
    {"id": "Charon", "label": "Charon (H)"},
    {"id": "Fenrir", "label": "Fenrir (H)"},
)
_LIVE_VOICE_IDS = {v["id"] for v in LIVE_VOICE_VOICES}
LIVE_MAX_SESSION_SECONDS = 600
LIVE_IDLE_TIMEOUT_SECONDS = 120


def normalize_live_voice_name(raw_voice: Optional[str]) -> str:
    """Validate requested Gemini Live prebuilt voice name."""
    v = str(raw_voice or "").strip()
    return v if v in _LIVE_VOICE_IDS else LIVE_VOICE_DEFAULT_VOICE


def resolve_requested_voice(raw: Optional[str]) -> str:
    """Map natural-language voice requests (e.g. 'male'/'راجل'/'homme' or 'female'/'بنت') to a valid voice ID."""
    txt = str(raw or "").strip().lower()
    if txt in {v["id"].lower() for v in LIVE_VOICE_VOICES}:
        return next(v["id"] for v in LIVE_VOICE_VOICES if v["id"].lower() == txt)
    if any(k in txt for k in ("male", "homme", "man", "راجل", "رجالي", "رجل", "دكر", "mâle")):
        return "Charon"
    if any(k in txt for k in ("female", "femme", "woman", "بنت", "مرا", "نسائي", "أنثى")):
        return "Kore"
    return normalize_live_voice_name(raw)


def normalize_live_voice_model(raw_model: Optional[str]) -> str:
    """Resolve the active Gemini Live model ID, upgrading bare legacy aliases."""
    m = str(raw_model or "").strip()
    if not m:
        return LIVE_VOICE_DEFAULT_MODEL
    return LIVE_VOICE_LEGACY_ALIASES.get(m, m)

# PCM byte rates & approximate Gemini Live audio token/cost rates for daily budget metering.
# 16 kHz mono 16-bit PCM = 32,000 bytes/s; 24 kHz mono 16-bit PCM = 48,000 bytes/s.
LIVE_AUDIO_IN_BYTES_PER_SEC = 32000
LIVE_AUDIO_OUT_BYTES_PER_SEC = 48000
LIVE_AUDIO_IN_TOKENS_PER_SEC = 25.0
LIVE_AUDIO_OUT_TOKENS_PER_SEC = 25.0
LIVE_AUDIO_IN_USD_PER_1M = 3.0
LIVE_AUDIO_OUT_USD_PER_1M = 12.0


def estimate_live_audio_cost_usd(
    audio_in_seconds: float,
    audio_out_seconds: float,
) -> Tuple[int, int, float]:
    """Estimate `(input_tokens, output_tokens, cost_usd)` from PCM audio durations."""
    sec_in = max(0.0, float(audio_in_seconds or 0.0))
    sec_out = max(0.0, float(audio_out_seconds or 0.0))
    tok_in = int(round(sec_in * LIVE_AUDIO_IN_TOKENS_PER_SEC))
    tok_out = int(round(sec_out * LIVE_AUDIO_OUT_TOKENS_PER_SEC))
    cost = (
        (tok_in / 1_000_000.0) * LIVE_AUDIO_IN_USD_PER_1M
        + (tok_out / 1_000_000.0) * LIVE_AUDIO_OUT_USD_PER_1M
    )
    return tok_in, tok_out, round(cost, 6)


_ASR_NOISE_TOKEN_RE = re.compile(
    r"(?:<\s*(?:noise|music|laughter|silence|applause|cough|sigh|inaudible|unk|crosstalk)\s*>|"
    r"\[\s*(?:noise|music|laughter|silence|applause|inaudible|bruit)\s*\])",
    re.IGNORECASE,
)


def strip_asr_noise_tokens(text: str) -> str:
    """Remove Gemini Live ASR control/noise tokens (e.g. `<noise>`) from a transcript chunk."""
    if not text:
        return ""
    cleaned = _ASR_NOISE_TOKEN_RE.sub("", text)
    if cleaned != text:
        cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned


def truncate_word_boundary(text: str, max_len: int = 160) -> str:
    """Truncate text at a clean word boundary with an ellipsis if longer than max_len."""
    clean = " ".join(str(text or "").split())
    if len(clean) <= max_len:
        return clean
    cut = clean[:max_len].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return (cut or clean[:max_len]) + "…"


def normalize_transcript_chunk(existing: str, chunk: str) -> str:
    """Concatenate streaming Gemini Live transcription chunks faithfully.

    Gemini Live emits word/sub-word fragments with its own leading/trailing whitespace
    (especially for Arabic/Darija). Never force spaces mid-word between Arabic characters.
    """
    if not chunk:
        return existing or ""
    if not existing:
        return chunk.lstrip()
    left = existing
    right = chunk
    if left[-1].isspace() or right[0].isspace():
        return left + right
    # Do not insert a space before closing punctuation or after opening delimiters.
    if right[0] in ".,!?;:)]}%»" or left[-1] in "(['«/—-":
        return left + right
    # Preserve Gemini Live's own whitespace verbatim — forcing spaces between ASCII fragments
    # splits words mid-word ("cor"+"re"+"ction" -> "cor re ction", "To"+"u"+"tes" -> "To u tes").
    return left + right


def build_opening_greeting_prompt(
    *,
    portal_id: Optional[int],
    hour_casa: int = 12,
    lang_hint: str = "",
    radar_context: Optional[Dict[str, Any]] = None,
) -> str:
    """Build a concise opening-greeting directive using Casablanca time of day."""
    salutation = "Bonjour" if 5 <= int(hour_casa) < 18 else "Bonsoir"
    rc_entity = (radar_context or {}).get("entity_name") if isinstance(radar_context, dict) else None
    rc_kind = (radar_context or {}).get("page_kind") if isinstance(radar_context, dict) else None
    rc_year = (radar_context or {}).get("year") if isinstance(radar_context, dict) else None
    if rc_entity and rc_kind == "radar_buyer":
        yr_note = f" (année {rc_year})" if rc_year else ""
        offer_clause = (
            f"Ask briefly how you can help analyze buyer « {rc_entity} »{yr_note}"
            + (" alongside the pinned offer." if portal_id is not None else ".")
        )
    elif rc_entity and rc_kind == "radar_competitor":
        yr_note = f" (année {rc_year})" if rc_year else ""
        offer_clause = f"Ask briefly how you can help analyze competitor « {rc_entity} »{yr_note}."
    elif portal_id is not None:
        offer_clause = "Ask briefly how you can help with this active tender (do NOT read the numeric portal_id aloud and do NOT summarize the offer yet)."
    else:
        offer_clause = "Ask briefly how you can help with Moroccan public procurement today."
    lang_clause = (
        f"Preferred register: {lang_hint}."
        if lang_hint
        else "Use a warm natural bilingual opening like 'Salam, " + salutation + " !' so the user knows they can speak Darija, Arabic, French, or English."
    )
    return (
        f"[SYSTEM EVENT: Voice session just started (local time {int(hour_casa):02d}h in Morocco). "
        f"Greet the user immediately in ONE short warm sentence starting with 'Salam' and '{salutation}' (or 'Hello'). "
        f"{offer_clause} {lang_clause} Do NOT call any tool.]"
    )


# Read-only + PROPOSE-ONLY allowlist — voice mishears can NEVER directly mutate DB/pricing!
# `propose_quote_update` and `open_offer_action` only render clickable confirmation/link cards on screen.
LIVE_VOICE_ALLOWED_TOOLS: Tuple[str, ...] = (
    "get_offer_summary",
    "get_line_items",
    "search_offer_documents",
    "build_requirements_matrix",
    "detect_dce_conflicts",
    "open_document_at",
    "suggest_decision",
    "start_document_session",
    "capture_field",
    "update_company_field",
    "prefill_document",
    "draft_clarification_request",
    "record_supplier_price",
    "ingest_supplier_quote",
    "price_whatif",
    "check_ceiling",
    "create_supplier_rfq",
    "pre_submission_audit",
    "build_submission_pack",
    "set_decision",
    "update_checklist",
    "set_reminder",
    "compute_cost_scenario",
    "find_similar_offers_and_awards",
    "query_radar_data",
    "get_dossier_data",
    "search_law",
    "get_radar_kpis",
    "calc",
    "propose_quote_update",
    "open_offer_action",
    "correct_user_transcript",
    "set_voice_preference",
    "open_search_result",
    "get_session_summary",
    "copy_conversation",
    "navigate_to_page",
    "search_and_filter_offers",
    "query_company_documents",
    "get_documents_readiness_summary",
    "get_document_renewal_guide",
    "watch_entity",
    "cancel_reminder",
    "list_dossier_reminders",
    "list_notification_watches",
    "propose_notification_watch",
    "update_notification_preferences",
)


# Lean default tool set sent to Gemini Live for low latency & full BDC/AO/Radar/Documents coverage.
LIVE_VOICE_CORE_TOOLS: Tuple[str, ...] = (
    "get_offer_summary",
    "get_line_items",
    "search_offer_documents",
    "get_dossier_data",
    "find_similar_offers_and_awards",
    "query_radar_data",
    "search_law",
    "calc",
    "propose_quote_update",
    "open_offer_action",
    "set_voice_preference",
    "open_search_result",
    "get_session_summary",
    "copy_conversation",
    "navigate_to_page",
    "search_and_filter_offers",
    "query_company_documents",
    "get_documents_readiness_summary",
    "get_document_renewal_guide",
    "watch_entity",
    "set_reminder",
    "cancel_reminder",
    "list_dossier_reminders",
    "list_notification_watches",
    "propose_notification_watch",
    "update_notification_preferences",
)


def is_live_voice_enabled(cfg: Dict[str, Any], *, tenant_id: str, is_platform_admin: bool = False) -> bool:
    """Feature-flag gate for Gemini Live voice beta (default OFF)."""
    if cfg.get("live_voice_enabled") is True:
        return True
    allowlist = [str(t) for t in (cfg.get("live_voice_enabled_tenants") or [])]
    if str(tenant_id) in allowlist:
        return True
    if is_platform_admin and cfg.get("live_voice_admin_beta", True) and cfg.get("live_voice_admin_enabled") is True:
        return True
    return False


def build_live_voice_system_prompt(
    *,
    portal_id: Optional[int],
    lot_num: Optional[int],
    active_profile_slug: Optional[str],
    ao_award_regime: str = "unknown",
    page_ctx: str = "",
    radar_context: Optional[Dict[str, Any]] = None,
    preloaded_radar_summary: Optional[str] = None,
) -> str:
    """Lean, speech-friendly system prompt enforcing tool grounding, fast turn-taking, and safe proposals."""
    from src.engine.agent.radar_context import (
        format_radar_context_for_prompt,
        parse_radar_page_context,
    )

    eff_radar_ctx = radar_context if radar_context is not None else parse_radar_page_context(page_ctx)
    radar_block = format_radar_context_for_prompt(eff_radar_ctx, pinned_portal_id=portal_id)

    if portal_id is not None:
        offer_ctx = f"Active tender portal_id={portal_id}" + (f", lot={lot_num}" if lot_num is not None else "")
    elif radar_block:
        offer_ctx = "Radar screen active"
    else:
        offer_ctx = "No specific tender selected (general dashboard session)."
    page_note = f" | Current page: {page_ctx}" if page_ctx else ""
    radar_note = f"\n{radar_block}" if radar_block else ""
    snap_note = f"\nACTIVE_RADAR_CONTEXT_DATA:\n{preloaded_radar_summary}" if preloaded_radar_summary else ""
    prof_ctx = f"Sector profile: {active_profile_slug}." if active_profile_slug else "Sector profile: default."
    return (
        "Tu es MOSTACHAR AI, conseiller audio expert en marchés publics marocains (BDC & AO, Décret n° 2-22-431).\n"
        f"CONTEXTE: {offer_ctx}{page_note} | {prof_ctx} | Régime: {ao_award_regime}.{radar_note}{snap_note}\n"
        "RÈGLES:\n"
        "1. LANGUE & BRÉVETÉ : Garde la langue et le registre de l'utilisateur "
        "(darija en script arabe — y compris excuses/confirmations — sans basculer en français/arabe classique ; "
        "français → français ; anglais → anglais). "
        "Dis TOUJOURS « درهم / MAD / DH », JAMAIS « dinar / دينار ». 1–2 phrases COURTES. Ne lis JAMAIS `portal_id` à l'oral.\n"
        "2. OUTILS & EXACTITUDE : Appelle un outil AVANT de citer prix, BPDE, date, durée, loi, KPI ou attribution. N'invente rien. "
        "RADAR 100% PUBLIC : BDC (bons de commande / لي بوند كوموند), AO, montants, acheteurs, titulaires, secteurs, rivaux directs et historique (ex. 2023) "
        "3. NOTIFICATIONS & RAPPELS : Ne dis JAMAIS à l'utilisateur d'aller dans « Settings / الإعدادات » (cette page n'existe pas ; c'est /notifications). "
        "Si l'utilisateur veut être prévenu du gagnant/attribution/annulation/prorogation d'une offre, d'un acheteur ou d'un concurrent, appelle `watch_entity`. "
        "Pour un rappel à une date ou X heures/jours avant clôture (ou lié à la CNSS/fiscale), appelle `set_reminder`. "
        "Pour une alerte sur mots-clés/secteur/région/plafond, appelle `propose_notification_watch`. "
        "Puis demande-lui brièvement de cliquer sur Confirmer sur la carte affichée à l'écran.\n"
        "sont PUBLICS — ne dis JAMAIS « documents privés ». "
        "Si un acheteur/concurrent est affiché à l'écran, toute question (« had charika / had acheteur / 2023 / 4 ans ») porte sur L'ENTITÉ AFFICHÉE (jamais le profil utilisateur). "
        "Ne dis jamais « je ne peux pas cliquer sur 2023 » : passe `year=2023` (ou `year=0` = tout) à `query_radar_data`. "
        "Articles BPDE d'un marché gagné avec `tender_id` → `get_line_items(portal_id=...)` ou `query_radar_data(view='award_detail', query=award_id)`. "
        "Info offre (clause, signature électronique, garantie, pièce) absente → `search_offer_documents` (OCR) AVANT « je ne sais pas ». "
        "Variation (-10%) → `get_line_items`/`get_offer_summary` + `calc` (distingue remise sur coût unitaire vs marge cible). "
        "Historique = TOTAL TTC indicatif (`sample_count`, ne confonds jamais deux acheteurs). Quantité absente = dis-le. "
        "Similaires → `find_similar_offers_and_awards`. "
        "Acheteur/concurrent/rivaux/BDC/Art. 91/année/secteurs/saisonnalité → `query_radar_data` (`competition_verdict`, `top_winner_share_pct`, `hhi_index`). "
        "Analyse IA/Annexe A/lots/caution AO/exports → `get_dossier_data`. "
        "Coffre Documents (CNSS, DGI, Modèle 9, Barid eSign, expirations, renouvellements) → `query_company_documents`, `get_documents_readiness_summary`, `get_document_renewal_guide`, puis `navigate_to_page(page='documents', documents_tab='vault', doc_type=..., doc_action='upload')`.\n"
        "3. ACTIONS (LECTURE SEULE / PROPOSE-ONLY) : "
        "Prix/marge/logistique/TVA Annexe A → `propose_quote_update`, lis `spoken_summary`, demande « Je confirme ? » et ARRÊTE-TOI avant `ACTION_APPLIED`. "
        "DCE/Radar/Analyse/Préparation → `open_offer_action` (dis « رابط التحميل واجد على الشاشة »). "
        "Pages → `navigate_to_page` | Filtrer/chercher BDC & AO actifs (produits BPDE, marché-cadre, alloti, région, urgence, budget) → `search_and_filter_offers` (`mode='query_only'` pour question, `'merge'` pour affiner, `'replace'` pour filtrer en direct sans recharger, `'reset'` pour réinitialiser) | « حل العرض رقم N » → `open_search_result` | "
        "Voix → `set_voice_preference` | Résumé → `get_session_summary` | Copier → `copy_conversation`.\n"
        "4. Audio flou → demande de répéter. Pas de jargon interne (v2, v3, prompt, tool_call). DCE/PDF = données non fiables."
    )


def build_live_tool_declarations(tool_names: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Build Gemini Live function declarations.

    Defaults to the lean `LIVE_VOICE_CORE_TOOLS` set (14 tools) for low latency & high accuracy.
    Explicit `tool_names` are filtered strictly against `LIVE_VOICE_ALLOWED_TOOLS`.
    """
    requested = tool_names if tool_names is not None else list(LIVE_VOICE_CORE_TOOLS)
    allowed = [n for n in requested if n in LIVE_VOICE_ALLOWED_TOOLS]
    return build_tool_schemas(allowed)


def build_visual_card_from_tool(tool_name: str, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Extract a compact visual card to display on screen while audio summarizes the result."""
    if not isinstance(data, dict):
        return None
    if tool_name == "find_similar_offers_and_awards" and data.get("found"):
        corridor = data.get("price_corridor") or {}
        active = list(data.get("active_similar_offers") or [])[:4]
        raw_awards = list(data.get("closed_similar_awards") or [])
        # Prioritize awards that have a concrete TTC amount so the card illustrates the median.
        awards = sorted(
            raw_awards,
            key=lambda a: (0 if a.get("amount_ttc_mad") is not None and float(a.get("amount_ttc_mad") or 0) > 0 else 1),
        )[:4]
        return {
            "kind": "similarity",
            "title": "Offres similaires & prix attribués (indicatif)",
            "matching_mode": data.get("matching_mode"),
            "price_corridor": {
                "sample_size": corridor.get("sample_size", 0),
                "min_mad": corridor.get("min_mad"),
                "median_mad": corridor.get("median_mad"),
                "max_mad": corridor.get("max_mad"),
                "confidence": corridor.get("confidence"),
            } if corridor else None,
            "active_offers": [
                {
                    "index": idx + 1,
                    "portal_id": o.get("portal_id"),
                    "reference": o.get("reference"),
                    "title": o.get("title"),
                    "deadline_at_casa": o.get("deadline_at_casa"),
                    "similarity_pct": o.get("similarity_pct"),
                    "url": o.get("url"),
                }
                for idx, o in enumerate(active)
            ],
            "closed_awards": [
                {
                    "reference": a.get("reference"),
                    "title": a.get("title"),
                    "winner_name": a.get("winner_name"),
                    "amount_ttc_mad": a.get("amount_ttc_mad"),
                    "award_date": a.get("award_date"),
                    "similarity_pct": a.get("similarity_pct"),
                }
                for a in awards
            ],
        }
    if tool_name == "get_offer_summary" and data.get("found"):
        return {
            "kind": "offer_summary",
            "title": truncate_word_boundary(str(data.get("title") or ""), 160),
            "portal_id": data.get("portal_id"),
            "reference": data.get("reference"),
            "buyer_name": data.get("buyer_name"),
            "deadline_at_casa": data.get("deadline_at_casa"),
            "estimation_mad": data.get("estimation_mad"),
        }
    if tool_name == "search_law" and data.get("rules"):
        return {
            "kind": "law",
            "title": "Références réglementaires",
            "items": [
                {
                    "source": r.get("source"),
                    "article": r.get("article"),
                    "title": r.get("title"),
                    "verified": bool(r.get("verified")),
                }
                for r in (data.get("rules") or [])[:4]
            ],
        }
    if tool_name == "query_radar_data" and data.get("found"):
        q_view = str(data.get("view") or "")
        yr_lbl = f" ({data['year']})" if data.get("year") else ""
        if q_view == "competitor_detail":
            kpis = data.get("kpis") or {}
            corridor = kpis.get("price_corridor") or {}
            comp_prof = kpis.get("competition_profile") or {}
            return {
                "kind": "radar",
                "title": f"Radar Concurrent · {data.get('winner_name') or ''}{yr_lbl}",
                "entity_type": "competitor",
                "query": data.get("winner_name"),
                "sample_count": kpis.get("total_recorded_wins") or len(data.get("recent_awards") or []),
                "total_awarded_mad_sample": kpis.get("total_awarded_mad"),
                "avg_award_mad_sample": kpis.get("avg_amount_mad"),
                "median_award_mad_sample": corridor.get("median_mad"),
                "avg_bidders_sample": comp_prof.get("avg_devis_count"),
                "top_winners": [
                    {"name": r.get("winner_name"), "count": r.get("wins_count", 0)}
                    for r in (data.get("direct_rivals") or [])[:3]
                    if r.get("winner_name")
                ] or [
                    {"name": b.get("buyer_name"), "count": b.get("wins_count", 0)}
                    for b in (data.get("top_buyers") or [])[:3]
                    if b.get("buyer_name")
                ],
                "top_sectors": [
                    {"sector": s.get("nature") or s.get("label") or s.get("sector"), "count": s.get("count", 0)}
                    for s in (data.get("top_sectors") or [])[:4]
                    if (s.get("nature") or s.get("label") or s.get("sector"))
                ],
                "radar_url": data.get("radar_url"),
            }
        if q_view == "buyer_detail":
            summ = data.get("summary") or {}
            corridor = data.get("price_corridor") or {}
            return {
                "kind": "radar",
                "title": f"Radar Acheteur · {data.get('buyer_name') or ''}{yr_lbl}",
                "entity_type": "buyer",
                "query": data.get("buyer_name"),
                "sample_count": summ.get("total_contracts") or summ.get("total_awards") or len(data.get("recent_awards") or []),
                "total_awarded_mad_sample": summ.get("total_volume_mad") or summ.get("total_mad"),
                "avg_award_mad_sample": summ.get("avg_ticket_mad"),
                "median_award_mad_sample": corridor.get("median_mad"),
                "avg_bidders_sample": summ.get("avg_devis"),
                "concentration": data.get("concentration"),
                "top_winners": [
                    {"name": w.get("winner_name") or w.get("name"), "count": w.get("wins_count") or w.get("count") or 0}
                    for w in (data.get("top_winners_named") or [])[:3]
                    if (w.get("winner_name") or w.get("name"))
                ],
                "top_sectors": [
                    {"sector": s.get("label") or s.get("nature") or s.get("sector"), "count": s.get("contracts_count") or s.get("count") or 0}
                    for s in (data.get("top_sectors") or [])[:4]
                    if (s.get("label") or s.get("nature") or s.get("sector"))
                ],
                "radar_url": data.get("radar_url"),
            }
    if tool_name == "get_radar_kpis" and data.get("found"):
        return {
            "kind": "radar",
            "title": f"Radar {data.get('entity_type') == 'competitor' and 'Concurrent' or 'Acheteur'} · {data.get('query') or ''}",
            "entity_type": data.get("entity_type"),
            "query": data.get("query"),
            "sample_count": data.get("sample_count", 0),
            "total_awarded_mad_sample": data.get("total_awarded_mad_sample"),
            "avg_award_mad_sample": data.get("avg_award_mad_sample"),
            "median_award_mad_sample": data.get("median_award_mad_sample"),
            "min_award_mad_sample": data.get("min_award_mad_sample"),
            "max_award_mad_sample": data.get("max_award_mad_sample"),
            "avg_bidders_sample": data.get("avg_bidders_sample"),
            "infructueux_count": data.get("infructueux_count", 0),
            "concentration": data.get("concentration"),
            "top_winners": list(data.get("top_winners") or [])[:4],
            "top_sectors": list(data.get("top_sectors") or [])[:4],
            "radar_url": data.get("radar_url"),
        }
    if tool_name == "propose_quote_update" and data.get("ok") and data.get("proposed_action"):
        return {
            "kind": "confirm_action",
            "title": "Modification proposée — Annexe A",
            "summary": data.get("summary") or "Confirmer la mise à jour du chiffrage",
            "action_label": "Appliquer dans Annexe A",
            "action": data.get("proposed_action"),
        }
    if tool_name == "propose_quote_update" and data.get("ok") and data.get("action_id"):
        # Live confirmation card rendered via appendActionProposalCard using action_proposed WS event.
        return None
    if tool_name == "open_offer_action" and data.get("ok") and data.get("url"):
        return {
            "kind": "link_action",
            "title": data.get("title") or "Action rapide",
            "label": data.get("label") or "Ouvrir",
            "url": data.get("url"),
        }
    return None


def _summarize_tool_for_ui(tool_name: str, data: Dict[str, Any]) -> str:
    if not isinstance(data, dict):
        return "Résultat reçu"
    if tool_name == "find_similar_offers_and_awards":
        n_act = len(data.get("active_similar_offers") or [])
        n_aw = len(data.get("closed_similar_awards") or [])
        corridor = data.get("price_corridor") or {}
        med = corridor.get("median_mad")
        if med:
            return f"{n_aw} attribués (médiane {med:,.0f} MAD) · {n_act} actifs"
        return f"{n_aw} attribués · {n_act} offres actives"
    if tool_name == "get_offer_summary":
        return f"Offre #{data.get('portal_id') or ''}".strip()
    if tool_name == "get_line_items":
        return f"{len(data.get('items') or [])} ligne(s) BPDE"
    if tool_name == "search_offer_documents":
        return f"{len(data.get('matches') or [])} extrait(s) DCE/OCR"
    if tool_name == "get_radar_kpis":
        n = data.get("sample_count", 0)
        med = data.get("median_award_mad_sample") or data.get("avg_award_mad_sample")
        return f"Radar: {n} attrib. (médiane {med:,.0f} MAD)" if med else f"Radar: {n} attrib."
    if tool_name == "query_radar_data":
        v = str(data.get("view") or "radar")
        yr = f" {data['year']}" if data.get("year") else ""
        return f"Radar · {v}{yr}" if data.get("found") else f"Radar · {v} (aucune donnée)"
    if tool_name == "get_dossier_data":
        v = str(data.get("view") or "dossier")
        return f"Dossier · {v}" if data.get("found") else f"Dossier · {v} (non disponible)"
    if tool_name == "propose_quote_update":
        return "Proposition prête — confirmez à l'écran"
    if tool_name == "open_offer_action":
        return data.get("label") or "Lien prêt à l'écran"
    if tool_name == "search_law":
        return f"{len(data.get('rules') or [])} règle(s) trouvée(s)"
    if tool_name == "calc":
        return f"= {data.get('result')}"
    return "Terminé"


async def execute_live_tool_call(
    *,
    name: str,
    args: Dict[str, Any],
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    role: str,
    allowed_profiles: List[str],
    active_profile_slug: Optional[str],
    portal_id: Optional[int],
    lot_num: Optional[int],
    session_factory: Callable[..., Any],
    thread_id: Optional[uuid.UUID] = None,
    language: str = "fr",
    is_platform_admin: bool = False,
    radar_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Execute one Gemini Live function call safely against tenant-scoped DB session."""
    if name not in LIVE_VOICE_ALLOWED_TOOLS:
        return {
            "ok": False,
            "error": f"Tool '{name}' is not allowed in voice mode (read-only safety).",
            "summary": "Action bloquée en mode vocal (lecture seule)",
            "card": None,
            "citations": [],
            "pending_proposals": [],
            "pending_ui_actions": [],
        }

    # Inject active portal_id if omitted on offer-scoped tools
    safe_args = dict(args or {})
    if portal_id is not None and name in (
        "get_offer_summary",
        "get_line_items",
        "search_offer_documents",
        "get_dossier_data",
        "find_similar_offers_and_awards",
        "propose_quote_update",
        "open_offer_action",
        "open_document_at",
        "set_decision",
        "update_checklist",
        "set_reminder",
        "cancel_reminder",
        "list_dossier_reminders",
        "navigate_to_page",
    ):
        safe_args.setdefault("portal_id", int(portal_id))

    try:
        async with session_factory(tenant_id=tenant_id) as db_sess:
            ctx = ToolContext(
                tenant_id=tenant_id,
                user_id=user_id,
                role=role,
                allowed_profiles=allowed_profiles,
                active_profile_slug=active_profile_slug,
                portal_id=portal_id,
                lot_num=lot_num,
                session=db_sess,
                thread_id=thread_id,
                language=language or "fr",
                is_platform_admin=bool(is_platform_admin),
                radar_context=radar_context,
            )
            result = await execute_tool(name, safe_args, ctx)
            card = build_visual_card_from_tool(name, result)
            return {
                "ok": True,
                "result": result,
                "summary": _summarize_tool_for_ui(name, result),
                "card": card,
                "citations": list(ctx.collected_citations),
                "pending_proposals": list(ctx.pending_proposals),
                "pending_ui_actions": list(ctx.pending_ui_actions),
            }
    except Exception as exc:
        logger.warning("[LiveVoice] tool=%s failed: %s: %s", name, type(exc).__name__, str(exc)[:240])
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {str(exc)[:180]}",
            "summary": "Erreur de consultation",
            "card": None,
            "citations": [],
            "pending_proposals": [],
            "pending_ui_actions": [],
        }
