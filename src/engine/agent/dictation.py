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

import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional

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
