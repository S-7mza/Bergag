"""Server-side Speech-to-Text dictation powered by Gemini multimodal audio.

Designed specifically for Moroccan public procurement (Bergag / Mostachar):
- Handles Moroccan Darija (الدارجة المغربية), Modern Standard Arabic, French,
  English, and seamless Darija ↔ French code-switching.
- Preserves procurement acronyms & references (AO, BDC, CPS, RC, BPDE, CNSS,
  RIB, Modèle 9, Art. 91, Décret 2-22-431, ONSSA, TGR, DH/TTC/HT).
- Pure verbatim transcription only: never answers the user's question and
  never fabricates text on silent/noisy audio.
"""

from __future__ import annotations

import json
import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from src.config.settings import settings
from src.engine.ai_runner import _extract_usage_tokens, estimate_cost_usd

logger = logging.getLogger(__name__)

DICTATION_MAX_BYTES = 10 * 1024 * 1024  # 10 MB (~2+ min compressed opus/mp4)
DICTATION_MIN_BYTES = 256
DICTATION_MAX_CHARS = 2000
DICTATION_TIMEOUT_S = 25

ALLOWED_AUDIO_MIME_TYPES: Dict[str, str] = {
    "audio/webm": "audio/webm",
    "video/webm": "audio/webm",
    "audio/mp4": "audio/mp4",
    "audio/x-m4a": "audio/mp4",
    "audio/m4a": "audio/mp4",
    "audio/ogg": "audio/ogg",
    "audio/wav": "audio/wav",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/mpeg": "audio/mpeg",
    "audio/mp3": "audio/mpeg",
    "audio/aac": "audio/aac",
    "audio/flac": "audio/flac",
}

SUPPORTED_DICTATION_LANGS = ("auto", "fr", "darija", "ar")

_SILENCE_SENTINELS = {
    "empty",
    "[empty]",
    "(empty)",
    "[silence]",
    "(silence)",
    "silence",
    "[musique]",
    "(musique)",
    "[music]",
    "(music)",
    "[bruit]",
    "(bruit)",
    "[noise]",
    "(noise)",
    "[inaudible]",
    "(inaudible)",
    "...",
    "…",
    "-",
    "—",
    "aucune parole",
    "pas de parole",
    "no speech",
    "لا يوجد كلام",
}

_EXT_TO_MIME = {
    ".webm": "audio/webm",
    ".mp4": "audio/mp4",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
}


def normalize_dictation_lang(raw: Optional[str]) -> str:
    """Normalize user-selected dictation language hint."""
    val = str(raw or "auto").strip().lower()
    if val in ("fr", "fr-fr", "french", "français", "francais"):
        return "fr"
    if val in ("darija", "ar-ma", "ma", "moroccan", "الدارجة"):
        return "darija"
    if val in ("ar", "ar-sa", "arabic", "arabe", "العربية"):
        return "ar"
    return "auto"


def normalize_audio_mime_type(raw_mime: Optional[str], filename: Optional[str] = None) -> Optional[str]:
    """Return canonical Gemini-compatible audio MIME type, or None if unsupported."""
    base = str(raw_mime or "").split(";", 1)[0].strip().lower()
    if base in ALLOWED_AUDIO_MIME_TYPES:
        return ALLOWED_AUDIO_MIME_TYPES[base]
    fname = str(filename or "").strip().lower()
    for ext, mime in _EXT_TO_MIME.items():
        if fname.endswith(ext):
            return mime
    return None


def build_dictation_prompt(lang: str = "auto") -> str:
    """Build concise, procurement-aware verbatim transcription prompt."""
    mode = normalize_dictation_lang(lang)
    glossary = (
        "Termes fréquents des marchés publics marocains : "
        "AO, AOO, AOS, BDC, Bon de Commande, Appel d'Offres, CPS, RC, BPDE, DQE, "
        "DCE, RIB, CNSS, ICE, RC Modèle 9, TGR, ONSSA, ANRT, DGSSI, PASSI, "
        "Décret 2-22-431, Art. 91, Art. 28, Art. 43, DH, MAD, TTC, HT, TVA, "
        "caution provisoire, attestation fiscale, délai, lot, GO, NO-GO, Mostachar."
    )
    if mode == "fr":
        lang_rule = (
            "L'utilisateur parle principalement en français (avec d'éventuels mots arabes/darija). "
            "Transcris fidèlement en français."
        )
    elif mode == "darija":
        lang_rule = (
            "L'utilisateur parle en **darija marocaine (الدارجة المغربية)**, souvent mélangée avec du français "
            "(code-switching courant au Maroc). "
            "Transcris en écriture arabe pour les mots darija/arabes et garde les sigles et termes techniques "
            "français en alphabet latin (ex: « واش هاد الـ BDC فيه caution provisoire؟ »). "
            "Ne traduis PAS la darija en arabe classique ni en français."
        )
    elif mode == "ar":
        lang_rule = (
            "L'utilisateur parle en arabe ou darija marocaine. Transcris fidèlement en écriture arabe "
            "en conservant les sigles techniques (AO, BDC, CPS, CNSS, RIB, Art. 91) en latin."
        )
    else:
        lang_rule = (
            "Détecte automatiquement la langue parlée : français, darija marocaine (الدارجة المغربية), "
            "arabe standard, anglais, ou mélange darija + français (code-switching). "
            "Transcris chaque segment dans la langue réellement prononcée : "
            "si l'utilisateur parle français, écris en français ; "
            "si l'utilisateur parle darija/arabe, écris en écriture arabe en gardant les sigles/termes techniques "
            "français en latin (ex: BDC, AO, CPS, caution provisoire, délai, prix, Art. 91). "
            "Ne traduis jamais."
        )
    return (
        "Tu es un moteur de transcription vocale (Speech-to-Text) strictement fidèle.\n"
        f"{lang_rule}\n"
        f"{glossary}\n"
        "Règles strictes :\n"
        "- Retourne UNIQUEMENT le texte transcrit, avec ponctuation naturelle.\n"
        "- NE réponds JAMAIS à la question dictée.\n"
        "- N'ajoute ni guillemets, ni préfixe (« Transcription : »), ni explication, ni markdown.\n"
        "- Préserve exactement les numéros de référence (ex: 12/2026), pourcentages et montants.\n"
        "- Si l'audio est silencieux, vide ou ne contient aucune parole intelligible, retourne exactement EMPTY."
    )


def clean_transcription_output(raw: Optional[str]) -> str:
    """Clean model output and suppress silence hallucinations."""
    txt = str(raw or "").strip()
    if not txt:
        return ""
    # Strip markdown code fences if emitted
    txt = re.sub(r"^```[a-zA-Z]*\s*", "", txt)
    txt = re.sub(r"\s*```$", "", txt).strip()
    # Strip common accidental prefixes
    txt = re.sub(
        r"^(transcription|texte\s+transcrit|transcript|النص)\s*[:：\-]\s*",
        "",
        txt,
        flags=re.IGNORECASE,
    ).strip()
    # Strip balanced outer quotes
    if len(txt) >= 2 and txt[0] == txt[-1] and txt[0] in ('"', "'", "«", "»"):
        txt = txt[1:-1].strip()
    elif txt.startswith("«") and txt.endswith("»"):
        txt = txt[1:-1].strip()
    low = txt.lower().strip(" .!?,:;\"'()[]")
    if not low or txt.lower() in _SILENCE_SENTINELS or low in _SILENCE_SENTINELS:
        return ""
    txt = re.sub(r"[ \t]{2,}", " ", txt)
    return txt[:DICTATION_MAX_CHARS]


async def transcribe_dictation_audio(
    audio_bytes: bytes,
    mime_type: str,
    *,
    lang: str = "auto",
    config: Optional[Dict[str, Any]] = None,
    api_key: Optional[str] = None,
    client_factory: Optional[Any] = None,
) -> Dict[str, Any]:
    """Transcribe an audio clip via Gemini multimodal generate_content."""
    key = (api_key if api_key is not None else (settings.gemini_api_key or "")).strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY non configurée.")

    cfg = config or {}
    norm_lang = normalize_dictation_lang(lang)
    prompt = build_dictation_prompt(norm_lang)

    primary = str(cfg.get("default_model") or "gemini-3.5-flash-lite").strip()
    candidates: List[str] = []
    for m in (primary, str(cfg.get("fallback_model") or "").strip(), "gemini-2.5-flash-lite", "gemini-2.5-flash"):
        if m and m not in candidates:
            candidates.append(m)

    if client_factory is not None:
        client = client_factory(key)
    else:
        from google import genai
        client = genai.Client(api_key=key)

    from google.genai import types

    audio_part = types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)
    last_exc: Optional[Exception] = None

    for model_name in candidates:
        gen_kwargs: Dict[str, Any] = {
            "temperature": 0.0,
            "max_output_tokens": 1024,
        }
        # Gemini 3.x rejects thinking_budget=0 with 400 INVALID_ARGUMENT
        if "2.5" in model_name:
            try:
                gen_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
            except Exception:
                pass
        gen_cfg = types.GenerateContentConfig(**gen_kwargs)

        t0 = time.monotonic()
        try:
            resp = await asyncio.wait_for(
                client.aio.models.generate_content(
                    model=model_name,
                    contents=[audio_part, prompt],
                    config=gen_cfg,
                ),
                timeout=DICTATION_TIMEOUT_S,
            )
            latency_ms = int((time.monotonic() - t0) * 1000)
            raw_text = getattr(resp, "text", "") or ""
            cleaned = clean_transcription_output(raw_text)
            in_t, out_t, think_t = _extract_usage_tokens(resp)
            cost_usd = estimate_cost_usd(model_name, in_t, out_t, think_t, cfg)
            return {
                "ok": True,
                "text": cleaned,
                "lang": norm_lang,
                "model": model_name,
                "latency_ms": latency_ms,
                "input_tokens": in_t,
                "output_tokens": out_t,
                "cost_usd": cost_usd,
            }
        except Exception as exc:
            last_exc = exc
            msg = str(exc).lower()
            retryable = any(
                tok in msg
                for tok in ("429", "503", "404", "not found", "quota", "rate", "unavailable", "overloaded", "timeout")
            )
            logger.warning("[Dictation] Gemini STT failed on %s: %s: %s", model_name, type(exc).__name__, str(exc)[:200])
            if not retryable:
                break

    assert last_exc is not None
    raise last_exc


# ── Grounded 2-CTA Extraction (Post-Transcript) & Thread Summary CTAs ────────

_SAFE_ROUTE_PATTERNS = (
    re.compile(r"^/(app|offres|radar|documents|dossiers|notifications|notifications/matches|settings|billing)$"),
    re.compile(r"^/(avis|ao)/\d+$"),
    re.compile(r"^/dossier/\d+/preparer$"),
    re.compile(r"^/radar/(acheteur|concurrent)/[^/?#]+$"),
)

_ALLOWED_CTA_KINDS = {
    "ask_agent",
    "open_route",
    "confirm_action_prompt",
    "edit_transcript",
}


def is_safe_bergag_route(route: Optional[str]) -> bool:
    """Strictly allowlist internal Bergag routes for AI-proposed CTAs."""
    val = str(route or "").strip()
    if not val or not val.startswith("/") or val.startswith("//"):
        return False
    base = val.split("?", 1)[0].split("#", 1)[0]
    return any(p.match(base) for p in _SAFE_ROUTE_PATTERNS)


def extract_deterministic_slots(transcript: str, *, active_portal_id: Optional[int] = None) -> Dict[str, Any]:
    """Extract verifiable numeric/procurement slots without LLM guesswork."""
    txt = str(transcript or "").strip()
    low = txt.lower()
    portal_ids = [int(m) for m in re.findall(r"(?:#|ao\s*|bdc\s*|avis\s*|dossier\s*)?(\b\d{6,11}\b)", low)]
    refs = re.findall(r"\b\d{1,5}(?:/[A-Za-z0-9\-]+){1,4}/\d{4}\b|\b\d{1,5}/\d{4}\b", txt)
    amounts = re.findall(r"\b\d[\d\s.,]{0,12}\s*(?:k|m|millions?|mille)?\s*(?:dh|mad|ttc|ht)\b", low)
    mutating_intent = any(
        w in low
        for w in (
            "rappel", "alerte", "surveill", "watch", "notif", "programme",
            "retenir", "écarter", "ecarter", "supprimer", "annuler", "modifier",
            "فكرني", "نبهني", "راقب", "احفظ", "بدل", "الغي", "سجل", "دير rappel",
        )
    )
    ambiguous_markers = []
    if len(set(portal_ids)) >= 2:
        ambiguous_markers.append(f"Plusieurs identifiants détectés : {', '.join(str(x) for x in sorted(set(portal_ids))[:4])}")
    if len(txt) < 3 or re.fullmatch(r"[\s\W]+", txt):
        ambiguous_markers.append("Transcription trop courte ou incomplète.")
    if "???" in txt or "[inaudible]" in low:
        ambiguous_markers.append("Passage incertain détecté dans la transcription.")

    resolved_portal_id = portal_ids[0] if len(set(portal_ids)) == 1 else (int(active_portal_id) if active_portal_id else None)
    return {
        "portal_ids_mentioned": sorted(set(portal_ids)),
        "portal_id": resolved_portal_id,
        "references": refs[:4],
        "amounts": [a.strip() for a in amounts[:4]],
        "mutating_intent": mutating_intent,
        "ambiguous_markers": ambiguous_markers,
    }


def _sanitize_cta(raw: Dict[str, Any], idx: int, *, active_portal_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "").strip()
    if kind not in _ALLOWED_CTA_KINDS:
        return None
    label = str(raw.get("label") or "").strip()[:64]
    if not label:
        return None
    sublabel = str(raw.get("sublabel") or "").strip()[:140]
    route = raw.get("route")
    if kind == "open_route":
        if not is_safe_bergag_route(route):
            return None
        route = str(route).strip()
    else:
        route = None
    prompt_text = str(raw.get("prompt_text") or "").strip()[:1200] or None
    if kind in ("ask_agent", "confirm_action_prompt") and not prompt_text:
        return None
    requires_conf = bool(raw.get("requires_confirmation")) or kind == "confirm_action_prompt"
    slots_echo = [str(s).strip()[:80] for s in (raw.get("slots_echo") or []) if str(s).strip()][:4]
    return {
        "id": str(raw.get("id") or f"cta-{idx}")[:32],
        "kind": kind,
        "label": label,
        "sublabel": sublabel,
        "route": route,
        "prompt_text": prompt_text,
        "requires_confirmation": requires_conf,
        "slots_echo": slots_echo,
    }


def _fallback_transcript_ctas(
    transcript: str,
    slots: Dict[str, Any],
    *,
    active_portal_id: Optional[int] = None,
) -> Tuple[str, List[Dict[str, Any]], Optional[str]]:
    """Deterministic safe fallback producing up to 2 grounded CTAs."""
    if not transcript.strip():
        return "empty", [], "Aucune parole détectée."
    if slots["ambiguous_markers"]:
        reason = slots["ambiguous_markers"][0]
        return (
            "ambiguous",
            [
                {
                    "id": "edit-transcript",
                    "kind": "edit_transcript",
                    "label": "Corriger le texte",
                    "sublabel": reason,
                    "route": None,
                    "prompt_text": None,
                    "requires_confirmation": False,
                    "slots_echo": [],
                },
                {
                    "id": "ask-clarify",
                    "kind": "ask_agent",
                    "label": "Demander clarification",
                    "sublabel": "Envoyer tel quel pour que Mostachar vérifie",
                    "route": None,
                    "prompt_text": transcript[:1200],
                    "requires_confirmation": False,
                    "slots_echo": [],
                },
            ],
            reason,
        )
    echo = []
    if slots.get("portal_id"):
        echo.append(f"Consultation #{slots['portal_id']}")
    for r in (slots.get("references") or [])[:1]:
        echo.append(f"Réf. {r}")
    for a in (slots.get("amounts") or [])[:1]:
        echo.append(a)

    if slots.get("mutating_intent"):
        ctas = [
            {
                "id": "confirm-action",
                "kind": "confirm_action_prompt",
                "label": "Préparer la confirmation",
                "sublabel": "Mostachar proposera une carte à confirmer avant toute écriture",
                "route": None,
                "prompt_text": transcript[:1200],
                "requires_confirmation": True,
                "slots_echo": echo,
            },
            {
                "id": "edit-transcript",
                "kind": "edit_transcript",
                "label": "Modifier avant d'envoyer",
                "sublabel": "Vérifier les montants, dates ou références",
                "route": None,
                "prompt_text": None,
                "requires_confirmation": False,
                "slots_echo": [],
            },
        ]
        return "ready", ctas, None

    ctas = [
        {
            "id": "ask-now",
            "kind": "ask_agent",
            "label": "Poser cette question",
            "sublabel": "Envoyer directement à Mostachar",
            "route": None,
            "prompt_text": transcript[:1200],
            "requires_confirmation": False,
            "slots_echo": echo,
        },
    ]
    pid = slots.get("portal_id") or active_portal_id
    low = transcript.lower()
    if any(k in low for k in ("cnss", "fiscal", "modèle 9", "modele 9", "document", "attestation", "coffre", "وثيقة", "شهادة")):
        ctas.append({
            "id": "open-docs",
            "kind": "open_route",
            "label": "Ouvrir le Coffre Documents",
            "sublabel": "Vérifier ou mettre à jour vos pièces",
            "route": "/documents",
            "prompt_text": None,
            "requires_confirmation": False,
            "slots_echo": [],
        })
    elif pid:
        ctas.append({
            "id": "open-prep",
            "kind": "open_route",
            "label": f"Préparer #{pid}",
            "sublabel": "Ouvrir la fiche de préparation du dossier",
            "route": f"/dossier/{pid}/preparer",
            "prompt_text": None,
            "requires_confirmation": False,
            "slots_echo": [f"#{pid}"],
        })
    else:
        ctas.append({
            "id": "edit-transcript",
            "kind": "edit_transcript",
            "label": "Modifier le texte",
            "sublabel": "Ajuster avant l'envoi",
            "route": None,
            "prompt_text": None,
            "requires_confirmation": False,
            "slots_echo": [],
        })
    return "ready", ctas[:2], None


async def build_transcript_confirmation_ctas(
    transcript: str,
    *,
    active_portal_id: Optional[int] = None,
    page_ctx: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    api_key: Optional[str] = None,
    client_factory: Optional[Any] = None,
) -> Dict[str, Any]:
    """Propose up to 2 strictly grounded confirmation CTAs for a finalized dictation transcript."""
    clean_txt = clean_transcription_output(transcript)
    slots = extract_deterministic_slots(clean_txt, active_portal_id=active_portal_id)
    if not clean_txt:
        return {
            "ok": True,
            "status": "empty",
            "confidence": 0.0,
            "ambiguity_reason": "Aucune parole détectée.",
            "slots": slots,
            "ctas": [],
        }

    # Always short-circuit obvious ambiguity safely without fabricating confident mutations
    if slots["ambiguous_markers"]:
        status, ctas, reason = _fallback_transcript_ctas(clean_txt, slots, active_portal_id=active_portal_id)
        return {
            "ok": True,
            "status": status,
            "confidence": 0.35,
            "ambiguity_reason": reason,
            "slots": slots,
            "ctas": ctas,
        }

    key = (api_key if api_key is not None else (settings.gemini_api_key or "")).strip()
    if not key:
        status, ctas, reason = _fallback_transcript_ctas(clean_txt, slots, active_portal_id=active_portal_id)
        return {"ok": True, "status": status, "confidence": 0.75, "ambiguity_reason": reason, "slots": slots, "ctas": ctas}

    cfg = config or {}
    model_name = str(cfg.get("default_model") or "gemini-3.5-flash-lite").strip()
    prompt = (
        "Tu es un routeur d'intentions pour l'assistant marchés publics marocains Mostachar (Bergag).\n"
        f"Contexte page: portal_id={active_portal_id}, page={page_ctx or 'inconnue'}.\n"
        f"Slots extraits déterministes: {json.dumps(slots, ensure_ascii=False)}.\n"
        f"Transcription dictée (français/darija/arabe): « {clean_txt} »\n\n"
        "Retourne UNIQUEMENT un JSON strict avec:\n"
        '{\n'
        '  "status": "ready" | "ambiguous",\n'
        '  "confidence": 0.0..1.0,\n'
        '  "ambiguity_reason": string | null,\n'
        '  "ctas": [  // MAXIMUM 2 éléments\n'
        '    {\n'
        '      "id": "cta-1",\n'
        '      "kind": "ask_agent" | "confirm_action_prompt" | "open_route" | "edit_transcript",\n'
        '      "label": "Action courte (max 32 car.)",\n'
        '      "sublabel": "Ce qui sera vérifié/fait (max 90 car.)",\n'
        '      "prompt_text": "Texte exact si ask_agent ou confirm_action_prompt",\n'
        '      "route": "/documents" | "/radar" | "/dossiers" | "/notifications" | "/app" | "/avis/ID" | "/ao/ID" | "/dossier/ID/preparer" | null,\n'
        '      "requires_confirmation": true|false,\n'
        '      "slots_echo": ["max 3 valeurs vérifiées ex: #436726, J-2, CNSS"]\n'
        '    }\n'
        '  ]\n'
        '}\n'
        "Règles de sécurité:\n"
        "- Réponds dans la langue principale de l'utilisateur (français par défaut si mixte).\n"
        "- Si la demande modifie des données (rappel, veille, alerte, décision, profil), utilise kind='confirm_action_prompt' et requires_confirmation=true.\n"
        "- Si la transcription est ambiguë ou confidence < 0.6, mets status='ambiguous' et propose edit_transcript en premier.\n"
        "- N'invente jamais d'identifiant ni de route hors liste."
    )

    try:
        if client_factory is not None:
            client = client_factory(key)
        else:
            from google import genai
            client = genai.Client(api_key=key)
        from google.genai import types

        gen_kwargs: Dict[str, Any] = {
            "response_mime_type": "application/json",
            "temperature": 0.0,
            "max_output_tokens": 512,
        }
        if "2.5" in model_name:
            try:
                gen_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
            except Exception:
                pass
        resp = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(**gen_kwargs),
            ),
            timeout=10,
        )
        parsed = json.loads((getattr(resp, "text", "") or "").strip() or "{}")
        conf = float(parsed.get("confidence") if parsed.get("confidence") is not None else 0.7)
        status = "ambiguous" if (str(parsed.get("status")) == "ambiguous" or conf < 0.6) else "ready"
        sanitized = []
        for idx, item in enumerate(parsed.get("ctas") or [], start=1):
            c = _sanitize_cta(item, idx, active_portal_id=active_portal_id)
            if c:
                sanitized.append(c)
            if len(sanitized) >= 2:
                break
        if not sanitized:
            status, sanitized, amb = _fallback_transcript_ctas(clean_txt, slots, active_portal_id=active_portal_id)
        else:
            amb = str(parsed.get("ambiguity_reason") or "").strip()[:160] or None
        return {
            "ok": True,
            "status": status,
            "confidence": round(max(0.0, min(1.0, conf)), 2),
            "ambiguity_reason": amb,
            "slots": slots,
            "ctas": sanitized[:2],
        }
    except Exception as exc:
        logger.warning("[Dictation] CTA extraction fallback (%s: %s)", type(exc).__name__, str(exc)[:140])
        status, ctas, reason = _fallback_transcript_ctas(clean_txt, slots, active_portal_id=active_portal_id)
        return {"ok": True, "status": status, "confidence": 0.65, "ambiguity_reason": reason, "slots": slots, "ctas": ctas}


def _fallback_thread_summary(messages: List[Dict[str, Any]], *, portal_id: Optional[int] = None) -> Dict[str, Any]:
    user_msgs = [m for m in messages if m.get("role") == "user" and (m.get("content") or "").strip()]
    asst_msgs = [m for m in messages if m.get("role") == "assistant" and (m.get("content") or "").strip()]
    checked = [str(m.get("content") or "").strip()[:90] for m in user_msgs[-3:]]
    last_ans = str(asst_msgs[-1].get("content") or "").strip()[:220] if asst_msgs else ""
    recap = (
        f"{len(user_msgs)} question(s) traitée(s)"
        + (f" sur #{portal_id}." if portal_id else ".")
        + (f" Dernier point : {last_ans}" if last_ans else "")
    )
    ctas: List[Dict[str, Any]] = []
    if portal_id:
        ctas.append({
            "id": "sum-prepare",
            "kind": "open_route",
            "label": f"Ouvrir Préparer #{portal_id}",
            "sublabel": "Passer à la checklist et au chiffrage",
            "route": f"/dossier/{portal_id}/preparer",
            "prompt_text": None,
            "requires_confirmation": False,
            "slots_echo": [f"#{portal_id}"],
        })
        ctas.append({
            "id": "sum-remind",
            "kind": "confirm_action_prompt",
            "label": "Programmer un rappel",
            "sublabel": f"Créer une alerte avant clôture sur #{portal_id}",
            "route": None,
            "prompt_text": f"Programme un rappel 48h avant clôture pour la consultation #{portal_id}.",
            "requires_confirmation": True,
            "slots_echo": [f"#{portal_id}"],
        })
    else:
        ctas.append({
            "id": "sum-docs",
            "kind": "open_route",
            "label": "Vérifier mes documents",
            "sublabel": "Ouvrir le Coffre Documents Entreprise",
            "route": "/documents",
            "prompt_text": None,
            "requires_confirmation": False,
            "slots_echo": [],
        })
        ctas.append({
            "id": "sum-dossiers",
            "kind": "open_route",
            "label": "Voir Mes Dossiers",
            "sublabel": "Suivre vos offres actives",
            "route": "/dossiers",
            "prompt_text": None,
            "requires_confirmation": False,
            "slots_echo": [],
        })
    return {
        "ok": True,
        "recap": recap[:360],
        "checked": checked,
        "open_items": [],
        "ctas": ctas[:2],
    }


async def build_thread_summary_ctas(
    messages: List[Dict[str, Any]],
    *,
    portal_id: Optional[int] = None,
    config: Optional[Dict[str, Any]] = None,
    api_key: Optional[str] = None,
    client_factory: Optional[Any] = None,
) -> Dict[str, Any]:
    """Build a verified end-of-conversation recap + exactly 2 grounded next-step CTAs."""
    relevant = [
        {"role": m.get("role"), "content": str(m.get("content") or "").strip()[:500]}
        for m in messages
        if m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()
    ][-12:]
    if not relevant:
        return {
            "ok": True,
            "recap": "Aucun échange à résumer pour le moment.",
            "checked": [],
            "open_items": [],
            "ctas": [],
        }

    key = (api_key if api_key is not None else (settings.gemini_api_key or "")).strip()
    if not key:
        return _fallback_thread_summary(relevant, portal_id=portal_id)

    cfg = config or {}
    model_name = str(cfg.get("default_model") or "gemini-3.5-flash-lite").strip()
    convo_text = "\n".join(f"[{m['role'].upper()}] {m['content']}" for m in relevant)[:4500]
    prompt = (
        "Résume strictement cette conversation Mostachar (marchés publics marocains) sans rien inventer.\n"
        f"portal_id={portal_id}\n"
        f"ÉCHANGES:\n{convo_text}\n\n"
        "Retourne UNIQUEMENT un JSON strict:\n"
        '{\n'
        '  "recap": "Résumé factuel en 1-2 phrases (max 240 car.)",\n'
        '  "checked": ["max 3 points réellement vérifiés"],\n'
        '  "open_items": ["max 2 points restant à faire"],\n'
        '  "ctas": [  // EXACTEMENT 2 prochaines actions concrètes\n'
        '    {\n'
        '      "id": "sum-1",\n'
        '      "kind": "open_route" | "ask_agent" | "confirm_action_prompt",\n'
        '      "label": "Verbe + objet (max 34 car.)",\n'
        '      "sublabel": "Pourquoi cette action (max 90 car.)",\n'
        '      "route": "/documents" | "/radar" | "/dossiers" | "/notifications" | "/app" | "/avis/ID" | "/ao/ID" | "/dossier/ID/preparer" | null,\n'
        '      "prompt_text": "si ask_agent ou confirm_action_prompt",\n'
        '      "requires_confirmation": true|false,\n'
        '      "slots_echo": []\n'
        '    }\n'
        '  ]\n'
        '}\n'
        "N'invente aucune donnée ni route hors liste."
    )
    try:
        if client_factory is not None:
            client = client_factory(key)
        else:
            from google import genai
            client = genai.Client(api_key=key)
        from google.genai import types

        gen_kwargs: Dict[str, Any] = {
            "response_mime_type": "application/json",
            "temperature": 0.0,
            "max_output_tokens": 512,
        }
        if "2.5" in model_name:
            try:
                gen_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
            except Exception:
                pass
        resp = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(**gen_kwargs),
            ),
            timeout=12,
        )
        parsed = json.loads((getattr(resp, "text", "") or "").strip() or "{}")
        sanitized = []
        for idx, item in enumerate(parsed.get("ctas") or [], start=1):
            c = _sanitize_cta(item, idx, active_portal_id=portal_id)
            if c:
                sanitized.append(c)
            if len(sanitized) >= 2:
                break
        if len(sanitized) < 2:
            fb = _fallback_thread_summary(relevant, portal_id=portal_id)
            for c in fb["ctas"]:
                if len(sanitized) >= 2:
                    break
                if all(existing["id"] != c["id"] and existing["label"] != c["label"] for existing in sanitized):
                    sanitized.append(c)
        return {
            "ok": True,
            "recap": str(parsed.get("recap") or "").strip()[:360] or _fallback_thread_summary(relevant, portal_id=portal_id)["recap"],
            "checked": [str(x).strip()[:120] for x in (parsed.get("checked") or []) if str(x).strip()][:3],
            "open_items": [str(x).strip()[:120] for x in (parsed.get("open_items") or []) if str(x).strip()][:2],
            "ctas": sanitized[:2],
        }
    except Exception as exc:
        logger.warning("[Dictation] Thread summary fallback (%s: %s)", type(exc).__name__, str(exc)[:140])
        return _fallback_thread_summary(relevant, portal_id=portal_id)
