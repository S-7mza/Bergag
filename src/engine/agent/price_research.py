"""Gemini `google_search` Moroccan supplier price-research engine.

Anti-hallucination invariants:
- Extracts REAL grounding URLs from `grounding_metadata.grounding_chunks[*].web.uri`.
- Any URL claimed by the model that does NOT appear in real grounding chunks is
  dropped (source_url=None) and downgraded to `SNIPPET_ONLY`.
- HT normalization (`TTC / (1 + vat_rate)`) is computed strictly in Python, never by LLM.
- Summary ranges only aggregate `exact` matches in `MAD` with known `price_ht_normalized`.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import re
import statistics
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set
from urllib.parse import urlparse

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.price_evidence import SupplierPriceEvidence

logger = logging.getLogger(__name__)

DEFAULT_VAT_RATE = 0.20
DEFAULT_FX_TO_MAD: Dict[str, float] = {"MAD": 1.0, "USD": 10.0, "EUR": 10.8}

_VALID_MATCH_TYPES = {"exact", "equivalent", "unknown"}
_VALID_TAX_BASES = {"HT", "TTC", "UNKNOWN"}
_VALID_AVAILABILITY = {"in_stock", "on_order", "out_of_stock", "unknown"}
_VALID_SOURCE_KINDS = {
    "supplier_quote",
    "authorized_distributor",
    "moroccan_retailer",
    "manufacturer_datasheet",
    "marketplace",
    "google_search_snippet",
}

PRICE_RESEARCH_SYSTEM_PROMPT = """Tu es un acheteur-sourcing au Maroc.
Utilise Google Search pour rechercher le prix actuel de la référence produit demandée en 2 étapes :
1. PRIORITÉ MAROC : Cherche d'abord la référence exacte + "Maroc" + "MAD"/"DH" auprès de distributeurs / revendeurs marocains (`market_scope: "morocco"`, `source_country: "Maroc"`).
2. FALLBACK INTERNATIONAL (OBLIGATOIRE si aucun prix public n'existe au Maroc, ex: consommables médicaux, matériel industriel, réactifs, équipements B2B) : Cherche le prix public chez des distributeurs / fabricants internationaux en `USD` ou `EUR` (`market_scope: "international_fallback"`, `source_country`: pays exact ex. `"États-Unis"`, `"France"`, `"Allemagne"`, `"Inde"`).
Règles strictes :
- Sépare clairement "exact" (même marque/format/quantité par boîte) de "equivalent".
- Indique `currency` (`MAD|EUR|USD`) et `tax_basis` (`HT|TTC|UNKNOWN`) exactement tel qu'affiché.
- Ne fabrique JAMAIS de prix, fournisseur ni URL.
- Retourne UNIQUEMENT un JSON valide :
{
  "offers": [
    {
      "supplier_name": "string",
      "product_title": "string",
      "model_ref": "string|null",
      "match_type": "exact|equivalent|unknown",
      "price_raw": number_or_null,
      "currency": "MAD|EUR|USD",
      "tax_basis": "HT|TTC|UNKNOWN",
      "market_scope": "morocco|international_fallback",
      "source_country": "Maroc|États-Unis|France|...",
      "availability": "in_stock|on_order|out_of_stock|unknown",
      "delivery_included": true_or_false_or_null,
      "source_url": "https://...",
      "source_kind": "authorized_distributor|moroccan_retailer|manufacturer_datasheet|marketplace|google_search_snippet",
      "notes": "string|null"
    }
  ]
}"""


SAAS_PRICE_RESEARCH_SYSTEM_PROMPT = """Tu es un acheteur IT / Cloud au Maroc.
Utilise Google Search pour trouver le prix public officiel (éditeur ou partenaire CSP/revendeur au Maroc) de la licence logicielle / abonnement Cloud demandé.
Règles strictes :
1. Cherche d'abord le prix officiel par utilisateur/mois ou /an (ex: microsoft.com, adobe.com, cloud.google.com) et les offres de revendeurs au Maroc si disponibles.
2. Précise la devise exacte affichée (`MAD`, `EUR` ou `USD`) et `tax_basis` (`HT`, `TTC` ou `UNKNOWN`).
3. Dans `notes`, indique impérativement l'unité de facturation (ex: "par utilisateur/mois, facturation annuelle").
4. Ne fabrique JAMAIS de prix ni d'URL. Retourne UNIQUEMENT un JSON valide :
{
  "offers": [
    {
      "supplier_name": "string",
      "product_title": "string",
      "model_ref": "string|null",
      "match_type": "exact|equivalent|unknown",
      "price_raw": number_or_null,
      "currency": "MAD|EUR|USD",
      "tax_basis": "HT|TTC|UNKNOWN",
      "availability": "in_stock|on_order|out_of_stock|unknown",
      "delivery_included": true_or_false_or_null,
      "source_url": "https://...",
      "source_kind": "authorized_distributor|moroccan_retailer|manufacturer_datasheet|marketplace|google_search_snippet",
      "notes": "string|null"
    }
  ]
}"""


def normalize_price_ht(
    price_raw: Optional[float],
    currency: str = "MAD",
    tax_basis: str = "UNKNOWN",
    vat_rate: float = DEFAULT_VAT_RATE,
    fx_to_mad: Optional[Dict[str, float]] = None,
) -> Optional[float]:
    """Deterministic HT normalization in MAD.

    Without `fx_to_mad`, foreign currencies return None (strict backwards compatibility).
    With `fx_to_mad`, USD/EUR prices are deterministically converted to MAD HT.
    """
    if price_raw is None:
        return None
    try:
        val = float(price_raw)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    cur = (currency or "").upper()
    if cur != "MAD":
        if not fx_to_mad:
            return None
        rate = fx_to_mad.get(cur)
        try:
            rate_f = float(rate) if rate is not None else 0.0
        except (TypeError, ValueError):
            rate_f = 0.0
        if rate_f <= 0:
            return None
        val = val * rate_f
    basis = (tax_basis or "UNKNOWN").upper()
    if basis == "HT":
        return round(val, 2)
    if basis == "TTC":
        return round(val / (1.0 + max(0.0, float(vat_rate))), 2)
    return None


def _extract_domain(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    try:
        return (urlparse(url).hostname or "").lower() or None
    except Exception:
        return None


def _parse_json_object(raw_text: str) -> Dict[str, Any]:
    txt = (raw_text or "").strip()
    if not txt:
        return {"offers": []}
    m = re.search(r"```(?:json)?\s*(\{[\s\S]*\})\s*```", txt, re.IGNORECASE)
    if m:
        txt = m.group(1)
    try:
        parsed = json.loads(txt)
        return parsed if isinstance(parsed, dict) else {"offers": []}
    except Exception:
        m2 = re.search(r"(\{[\s\S]*\})", txt)
        if m2:
            try:
                parsed = json.loads(m2.group(1))
                return parsed if isinstance(parsed, dict) else {"offers": []}
            except Exception:
                pass
    logger.warning("[PriceResearch] Failed to parse JSON (len=%d): %r", len(txt), txt[:220])
    return {"offers": []}


def _extract_grounding_urls(response: Any) -> Set[str]:
    """Extract real verified URLs and domains from Gemini `grounding_metadata.grounding_chunks`.

    Note: Google Search wraps URIs in `vertexaisearch.cloud.google.com/grounding-api-redirect/...`
    and puts the actual source domain (e.g. `medelem.com`) inside `web.title`.
    """
    urls: Set[str] = set()
    candidates = getattr(response, "candidates", None) or []
    for cand in candidates:
        gm = getattr(cand, "grounding_metadata", None)
        if gm is None:
            continue
        chunks = getattr(gm, "grounding_chunks", None) or []
        for ch in chunks:
            web = getattr(ch, "web", None)
            uri = getattr(web, "uri", None) if web is not None else None
            title = getattr(web, "title", None) if web is not None else None
            if uri and str(uri).startswith(("http://", "https://")):
                urls.add(str(uri).strip())
            # Also record real domain when title is a bare hostname (e.g. "medelem.com")
            if title:
                t_clean = str(title).strip().lower()
                if re.match(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)+$", t_clean):
                    urls.add(f"https://{t_clean}/")
    return urls


def _url_matches_grounding(candidate_url: Optional[str], grounding_urls: Set[str]) -> bool:
    if not candidate_url or not grounding_urls:
        return False
    cand = candidate_url.strip().rstrip("/")
    if not cand.startswith(("http://", "https://")):
        return False
    if cand in {u.rstrip("/") for u in grounding_urls}:
        return True
    # Match exact or bare-subdomain host against grounding URIs & decoded web.title domains
    cand_host = (_extract_domain(cand) or "").removeprefix("www.")
    if cand_host:
        for gu in grounding_urls:
            gu_host = (_extract_domain(gu) or "").removeprefix("www.")
            if gu_host and (gu_host == cand_host or gu_host.endswith("." + cand_host) or cand_host.endswith("." + gu_host)):
                return True
    return False


def sanitize_grounded_offers(
    raw_offers: List[Dict[str, Any]],
    grounding_urls: Set[str],
    *,
    query_ref: str,
    fx_to_mad: Optional[Dict[str, float]] = None,
) -> List[Dict[str, Any]]:
    """Cross-verify model JSON offers against real Google Search grounding URLs."""
    cleaned: List[Dict[str, Any]] = []
    for item in raw_offers[:10]:
        if not isinstance(item, dict):
            continue
        supplier = str(item.get("supplier_name") or "").strip()[:255]
        if not supplier:
            continue
        match_type = str(item.get("match_type") or "unknown").lower()
        if match_type not in _VALID_MATCH_TYPES:
            match_type = "unknown"
        currency = str(item.get("currency") or "MAD").upper()[:16]
        tax_basis = str(item.get("tax_basis") or "UNKNOWN").upper()
        if tax_basis not in _VALID_TAX_BASES:
            tax_basis = "UNKNOWN"
        availability = str(item.get("availability") or "unknown").lower()
        if availability not in _VALID_AVAILABILITY:
            availability = "unknown"
        source_kind = str(item.get("source_kind") or "google_search_snippet").lower()
        if source_kind not in _VALID_SOURCE_KINDS:
            source_kind = "google_search_snippet"

        raw_price = item.get("price_raw")
        try:
            price_val = round(float(raw_price), 2) if raw_price is not None else None
        except (TypeError, ValueError):
            price_val = None
        if price_val is not None and price_val <= 0:
            price_val = None

        raw_url = str(item.get("source_url") or "").strip() or None
        is_grounded = _url_matches_grounding(raw_url, grounding_urls)
        if is_grounded and raw_url:
            eff_url: Optional[str] = raw_url[:1024]
            eff_domain = _extract_domain(eff_url)
            verification = "GROUNDED_WEB"
        else:
            # Drop ungrounded/fabricated URLs strictly!
            eff_url = None
            eff_domain = None
            verification = "SNIPPET_ONLY"

        norm_ht = normalize_price_ht(
            price_val,
            currency=currency,
            tax_basis=tax_basis,
            fx_to_mad=fx_to_mad,
        )
        notes_raw = (str(item.get("notes") or "")[:440]) or ""
        market_scope = str(item.get("market_scope") or "").strip().lower()
        source_country = str(item.get("source_country") or "").strip()[:64]
        is_intl = market_scope == "international_fallback" or (
            currency != "MAD" and source_country.lower() not in ("", "maroc", "morocco")
        ) or (currency != "MAD")
        prefixes: List[str] = []
        if is_intl:
            country_lbl = source_country or ("international (" + currency + ")")
            prefixes.append(f"[Source internationale : {country_lbl} — hors transport, douane et frais d'importation]")
        if fx_to_mad and currency != "MAD" and norm_ht is not None:
            rate = fx_to_mad.get(currency)
            prefixes.append(f"[FX {currency}->MAD @ {float(rate):.2f}]")
        if prefixes:
            notes_raw = (" ".join(prefixes) + " " + notes_raw).strip()
        cleaned.append({
            "query_ref": query_ref[:255],
            "supplier_name": supplier,
            "product_title": (str(item.get("product_title") or "")[:512]) or None,
            "model_ref": (str(item.get("model_ref") or "")[:128]) or None,
            "match_type": match_type,
            "price_raw": price_val,
            "currency": currency,
            "tax_basis": tax_basis,
            "price_ht_normalized": norm_ht,
            "availability": availability,
            "delivery_included": item.get("delivery_included") if isinstance(item.get("delivery_included"), bool) else None,
            "source_url": eff_url,
            "source_domain": eff_domain,
            "source_kind": source_kind,
            "verification_status": verification,
            "notes": (notes_raw[:600]) or None,
        })
    return cleaned


def summarize_evidence_prices(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Deterministic min/median/max HT MAD strictly across exact matches with known tax basis."""
    exact_ht = [
        float(r["price_ht_normalized"])
        for r in rows
        if r.get("verification_status") != "REJECTED"
        and r.get("match_type") == "exact"
        and r.get("price_ht_normalized") is not None
    ]
    verified_quotes = [
        float(r["price_ht_normalized"])
        for r in rows
        if r.get("verification_status") == "VERIFIED_QUOTE"
        and r.get("price_ht_normalized") is not None
    ]
    equiv_cnt = sum(1 for r in rows if r.get("match_type") == "equivalent")
    if not exact_ht:
        return {
            "exact_count": 0,
            "equivalent_count": equiv_cnt,
            "verified_quote_count": len(verified_quotes),
            "min_ht_mad": None,
            "median_ht_mad": None,
            "max_ht_mad": None,
            "label": "aucun prix HT exact vérifié",
        }
    return {
        "exact_count": len(exact_ht),
        "equivalent_count": equiv_cnt,
        "verified_quote_count": len(verified_quotes),
        "min_ht_mad": round(min(exact_ht), 2),
        "median_ht_mad": round(float(statistics.median(exact_ht)), 2),
        "max_ht_mad": round(max(exact_ht), 2),
        "label": "indicatif — basé uniquement sur correspondances exactes MAD HT",
    }


def _build_price_research_candidate_models(
    model: Optional[str],
    fallback_model: Optional[str] = None,
) -> List[str]:
    """Return deduplicated Gemini model candidates ordered primary -> fallback -> live defaults."""
    raw = [
        (model or "").strip(),
        (fallback_model or "").strip(),
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
    ]
    out: List[str] = []
    for m in raw:
        if m and m not in out:
            out.append(m)
    return out


def _extract_response_text(resp: Any) -> str:
    """Safely extract text from a Gemini response without crashing on grounding-only candidates."""
    try:
        txt = getattr(resp, "text", None)
        if isinstance(txt, str) and txt.strip():
            return txt
    except Exception:
        pass
    parts_out: List[str] = []
    for cand in getattr(resp, "candidates", None) or []:
        content = getattr(cand, "content", None)
        for part in getattr(content, "parts", None) or []:
            ptxt = getattr(part, "text", None)
            if isinstance(ptxt, str) and ptxt:
                parts_out.append(ptxt)
    return "\n".join(parts_out).strip()


def _is_retryable_search_error(exc: Exception) -> bool:
    if isinstance(exc, asyncio.TimeoutError):
        return True
    msg = str(exc or "").lower()
    return any(
        tok in msg
        for tok in (
            "503",
            "502",
            "504",
            "429",
            "timeout",
            "timed out",
            "unavailable",
            "overloaded",
            "resource_exhausted",
            "rate",
            "not found",
            "404",
        )
    )


async def _default_gemini_google_search_caller(
    *,
    model: str,
    query_ref: str,
    fallback_model: Optional[str] = None,
    timeout_s: int = 25,
    mode: str = "sku",
) -> Dict[str, Any]:
    """Live Gemini call with native `google_search` grounding, safe thinking_config, and 503/429 model fallback."""
    from google import genai
    from google.genai import types
    from src.config.settings import settings

    key = (settings.gemini_api_key or "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY non configurée.")

    is_saas = (mode or "sku").lower() == "saas"
    sys_prompt = SAAS_PRICE_RESEARCH_SYSTEM_PROMPT if is_saas else PRICE_RESEARCH_SYSTEM_PROMPT
    prompt = (
        (
            f"Recherche le prix public officiel (éditeur USD/EUR ou revendeur Maroc MAD) pour la licence / abonnement : {query_ref}\n"
            "Précise le prix unitaire par utilisateur/mois ou /an et HT/TTC. Retourne le JSON strict."
        )
        if is_saas
        else (
            f"Recherche le prix actuel pour : {query_ref}\n"
            "Cherche d'abord au Maroc (MAD). Si aucun prix public n'existe au Maroc, cherche chez des distributeurs/fabricants internationaux (USD ou EUR) "
            "en renseignant `market_scope: \"international_fallback\"` et `source_country` (ex: États-Unis, France, Inde). "
            "Si le prix n'est pas étiqueté HT ou TTC, indique `tax_basis: \"HT\"` seulement pour les tarifs B2B/catalogue HT ou `\"UNKNOWN\"`. "
            "Retourne le JSON strict."
        )
    )
    candidates = _build_price_research_candidate_models(model, fallback_model)[:3]
    client = genai.Client(api_key=key)
    last_exc: Optional[Exception] = None

    try:
        for idx, attempt_model in enumerate(candidates):
            cfg_kwargs: Dict[str, Any] = {
                "system_instruction": sys_prompt,
                "tools": [types.Tool(google_search=types.GoogleSearch())],
                "temperature": 0.1,
                "max_output_tokens": 4096,
            }
            # Gemini 3.x thinking tokens share max_output_tokens; cap thinking so JSON never truncates mid-string!
            m_low = attempt_model.lower()
            if "2.5-flash" in m_low:
                cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
            elif "3." in m_low or "gemini-3" in m_low:
                cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level="low")

            try:
                resp = await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=attempt_model,
                        contents=prompt,
                        config=types.GenerateContentConfig(**cfg_kwargs),
                    ),
                    timeout=timeout_s,
                )
            except Exception as exc:
                # If ThinkingConfig caused 400 INVALID_ARGUMENT, retry the same model once without thinking_config
                err_low = str(exc or "").lower()
                if "thinking_config" in cfg_kwargs and ("thinking" in err_low or "400" in err_low or "invalid" in err_low):
                    cfg_kwargs.pop("thinking_config", None)
                    try:
                        resp = await asyncio.wait_for(
                            client.aio.models.generate_content(
                                model=attempt_model,
                                contents=prompt,
                                config=types.GenerateContentConfig(**cfg_kwargs),
                            ),
                            timeout=timeout_s,
                        )
                    except Exception as retry_exc:
                        exc = retry_exc
                        resp = None
                else:
                    resp = None

                if resp is None:
                    if isinstance(exc, asyncio.TimeoutError):
                        last_exc = TimeoutError(f"Délai dépassé ({timeout_s}s) lors de la recherche Google Search ({attempt_model}).")
                    else:
                        last_exc = exc
                    logger.warning(f"[PriceResearch] Gemini search failed on {attempt_model}: {type(last_exc).__name__}: {last_exc}")
                    if _is_retryable_search_error(exc) and idx < len(candidates) - 1:
                        await asyncio.sleep(0.35)
                        continue
                    raise last_exc

            parsed = _parse_json_object(_extract_response_text(resp))
            grounding_urls = _extract_grounding_urls(resp)
            return {
                "offers": list(parsed.get("offers") or []),
                "grounding_urls": grounding_urls,
                "model": attempt_model,
            }
    finally:
        try:
            aio_obj = getattr(client, "aio", None)
            if aio_obj is not None and hasattr(aio_obj, "aclose"):
                await aio_obj.aclose()
        except Exception:
            pass

    raise last_exc or RuntimeError("Échec de la recherche prix Google Search.")


def serialize_evidence(row: SupplierPriceEvidence) -> Dict[str, Any]:
    return {
        "id": str(row.id),
        "portal_id": row.portal_id,
        "line_order": row.line_order,
        "query_ref": row.query_ref,
        "supplier_name": row.supplier_name,
        "product_title": row.product_title,
        "model_ref": row.model_ref,
        "match_type": row.match_type,
        "price_raw": row.price_raw,
        "currency": row.currency,
        "tax_basis": row.tax_basis,
        "price_ht_normalized": row.price_ht_normalized,
        "availability": row.availability,
        "delivery_included": row.delivery_included,
        "source_url": row.source_url,
        "source_domain": row.source_domain,
        "source_kind": row.source_kind,
        "verification_status": row.verification_status,
        "is_selected": row.is_selected,
        "notes": row.notes,
        "checked_at": row.checked_at.isoformat() if row.checked_at else None,
    }


async def run_and_store_price_research(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    query_ref: str,
    line_order: Optional[int] = None,
    model: str = "gemini-2.5-flash",
    fallback_model: Optional[str] = None,
    created_by_email: Optional[str] = None,
    search_caller: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = None,
    fx_to_mad: Optional[Dict[str, float]] = None,
    mode: str = "sku",
) -> Dict[str, Any]:
    """Run Gemini `google_search`, drop ungrounded URLs, normalize HT, and persist rows."""
    caller = search_caller or _default_gemini_google_search_caller
    caller_kwargs: Dict[str, Any] = {"model": model, "query_ref": query_ref}
    if caller is _default_gemini_google_search_caller:
        if fallback_model:
            caller_kwargs["fallback_model"] = fallback_model
        caller_kwargs["mode"] = mode
    raw = await caller(**caller_kwargs)
    grounding_urls = set(raw.get("grounding_urls") or set())
    sanitized = sanitize_grounded_offers(
        list(raw.get("offers") or []),
        grounding_urls,
        query_ref=query_ref,
        fx_to_mad=fx_to_mad,
    )

    saved: List[Dict[str, Any]] = []
    now = datetime.now(timezone.utc)
    for item in sanitized:
        row = SupplierPriceEvidence(
            tenant_id=tenant_id,
            portal_id=int(portal_id),
            line_order=line_order,
            checked_at=now,
            created_by_email=created_by_email,
            **item,
        )
        session.add(row)
        await session.flush()
        saved.append(serialize_evidence(row))

    return {
        "portal_id": int(portal_id),
        "query_ref": query_ref,
        "model": raw.get("model") or model,
        "grounding_urls_count": len(grounding_urls),
        "saved_count": len(saved),
        "items": saved,
        "summary": summarize_evidence_prices(saved),
    }


async def list_price_evidence(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    line_order: Optional[int] = None,
) -> Dict[str, Any]:
    stmt = select(SupplierPriceEvidence).where(
        SupplierPriceEvidence.tenant_id == tenant_id,
        SupplierPriceEvidence.portal_id == int(portal_id),
    )
    if line_order is not None:
        stmt = stmt.where(SupplierPriceEvidence.line_order == int(line_order))
    stmt = stmt.order_by(desc(SupplierPriceEvidence.is_selected), desc(SupplierPriceEvidence.checked_at))
    rows = (await session.execute(stmt)).scalars().all()
    items = [serialize_evidence(r) for r in rows]
    return {
        "portal_id": int(portal_id),
        "count": len(items),
        "items": items,
        "summary": summarize_evidence_prices(items),
    }
