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
import ipaddress
import json
import logging
import re
import statistics
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

import httpx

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
- Qualifie impérativement `price_tier` (`b2c_retail|local_wholesale|tier1_distributor|oem_msrp|import_exworks`) et `moq` (quantité min. si indiquée) ; ne confonds jamais un prix vitrine B2C (Jumia, Electroplanet, UltraPC) avec un tarif grossiste/distributeur agréé.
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
      "price_tier": "b2c_retail|local_wholesale|tier1_distributor|oem_msrp|import_exworks",
      "moq": number_or_null,
      "market_scope": "morocco|international_fallback",
      "source_country": "Maroc|États-Unis|France|...",
      "availability": "in_stock|on_order|out_of_stock|unknown",
      "pack_qty": number_or_null,
      "pack_unit": "ramette|film|piece|boite|cartouche|litre|null",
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
      "pack_qty": number_or_null,
      "pack_unit": "ramette|film|piece|boite|cartouche|litre|null",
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


def _is_deep_product_url(url: Optional[str]) -> bool:
    """Return True if URL is a direct non-root page (not a bare homepage and not a Google redirect wrapper)."""
    if not url:
        return False
    u = str(url).strip()
    if not u.startswith(("http://", "https://")) or "vertexaisearch.cloud.google.com" in u:
        return False
    try:
        parsed = urlparse(u)
        path = (parsed.path or "").strip("/")
        return bool(parsed.hostname and (path or parsed.query))
    except Exception:
        return False


def _is_safe_public_redirect_target(url: str) -> bool:
    """Allow only public http(s) targets (blocks private/loopback IPs and nested vertex redirects)."""
    u = str(url or "").strip()
    if not u.startswith(("http://", "https://")):
        return False
    try:
        parsed = urlparse(u)
        host = (parsed.hostname or "").lower().strip()
        if not host or host in ("localhost", "vertexaisearch.cloud.google.com") or host.endswith(".local"):
            return False
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        except ValueError:
            pass
        return True
    except Exception:
        return False


async def _resolve_vertex_redirect(
    client: httpx.AsyncClient,
    redirect_url: str,
    timeout_s: float = 2.5,
) -> Optional[str]:
    """Resolve one Google `grounding-api-redirect` Location header without fetching the merchant page."""
    try:
        resp = await client.head(redirect_url, follow_redirects=False, timeout=timeout_s)
        if resp.status_code in (403, 405, 501):
            async with client.stream("GET", redirect_url, follow_redirects=False, timeout=timeout_s) as gresp:
                loc = gresp.headers.get("location")
        else:
            loc = resp.headers.get("location")
        if loc and _is_safe_public_redirect_target(loc):
            return loc.strip()[:1024]
    except Exception:
        return None
    return None


async def resolve_grounding_redirect_urls(
    urls: Set[str],
    *,
    max_urls: int = 16,
    timeout_s: float = 2.5,
) -> Tuple[Set[str], List[str], List[str]]:
    """Resolve `vertexaisearch.cloud.google.com/grounding-api-redirect/` URLs into real direct product URLs.

    Returns `(all_urls_including_resolved, verified_domains, verified_deep_product_urls)`.
    Safe fallback: any URL that fails to resolve keeps the existing domain fallback.
    """
    out_urls: Set[str] = set(urls or set())
    vertex_urls = [
        u for u in sorted(out_urls)
        if "vertexaisearch.cloud.google.com/grounding-api-redirect/" in u
    ][:max_urls]

    if vertex_urls:
        sem = asyncio.Semaphore(6)
        async with httpx.AsyncClient(headers={"User-Agent": "Mozilla/5.0 (compatible; BergagPriceBot/1.0)"}) as hclient:
            async def _one(vu: str) -> Optional[str]:
                async with sem:
                    return await _resolve_vertex_redirect(hclient, vu, timeout_s=timeout_s)

            results = await asyncio.gather(*(_one(vu) for vu in vertex_urls), return_exceptions=True)
            for res in results:
                if isinstance(res, str) and res:
                    out_urls.add(res)

    domains = sorted({
        (_extract_domain(u) or "").removeprefix("www.")
        for u in out_urls
        if (_extract_domain(u) or "") and "vertexaisearch.cloud.google.com" not in u
    })
    deep_urls = sorted({u for u in out_urls if _is_deep_product_url(u)})
    return out_urls, domains, deep_urls


def _pick_best_product_url_for_offer(
    *,
    current_url: Optional[str],
    model_ref: Optional[str],
    product_title: Optional[str],
    grounding_urls: Set[str],
) -> Optional[str]:
    """Upgrade a bare homepage URL (or vertex wrapper) to the best matching deep product URL for the same domain."""
    if _is_deep_product_url(current_url):
        return current_url
    cand_host = (_extract_domain(current_url) or "").removeprefix("www.")
    if not cand_host:
        return current_url

    same_host_deep: List[str] = []
    for gu in grounding_urls:
        if not _is_deep_product_url(gu):
            continue
        gh = (_extract_domain(gu) or "").removeprefix("www.")
        if gh and (gh == cand_host or gh.endswith("." + cand_host) or cand_host.endswith("." + gh)):
            same_host_deep.append(gu)
    if not same_host_deep:
        return current_url

    ref_clean = re.sub(r"[^a-z0-9]+", "", str(model_ref or "").lower())
    tok_src = f"{model_ref or ''} {product_title or ''}".lower()
    tokens = {t for t in re.findall(r"[a-z0-9]{3,}", tok_src) if t not in ("prix", "maroc", "mad", "avec", "pour", "dans", "sans", "climatiseur", "split", "inverter", "btu")}

    best_url: Optional[str] = None
    best_score = 0
    for u in same_host_deep:
        u_low = u.lower()
        u_compact = re.sub(r"[^a-z0-9]+", "", u_low)
        score = 0
        if len(ref_clean) >= 5 and ref_clean in u_compact:
            score += 10
        for tok in tokens:
            if tok in u_low:
                score += 2
        if score > best_score:
            best_score = score
            best_url = u

    if best_url and best_score >= 2:
        return best_url[:1024]
    if len(same_host_deep) == 1:
        return same_host_deep[0][:1024]
    return current_url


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
            upgraded_url = _pick_best_product_url_for_offer(
                current_url=raw_url,
                model_ref=item.get("model_ref"),
                product_title=item.get("product_title"),
                grounding_urls=grounding_urls,
            )
            eff_url: Optional[str] = (upgraded_url or raw_url)[:1024]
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
        pack_qty_raw = item.get("pack_qty")
        pack_unit_raw = str(item.get("pack_unit") or "").strip().lower()[:32]
        try:
            pack_qty_val = float(pack_qty_raw) if pack_qty_raw is not None else None
        except (TypeError, ValueError):
            pack_qty_val = None
        if pack_qty_val and pack_qty_val > 1 and pack_unit_raw:
            pq_str = f"{int(pack_qty_val)}" if pack_qty_val.is_integer() else f"{pack_qty_val:g}"
            prefixes.append(f"[PACK: {pq_str} {pack_unit_raw}]")
        if prefixes:
            notes_raw = (" ".join(prefixes) + " " + notes_raw).strip()
        raw_tier = str(item.get("price_tier") or "").strip().lower()
        price_tier = raw_tier if raw_tier in (
            "b2c_retail",
            "local_wholesale",
            "tier1_distributor",
            "oem_msrp",
            "import_exworks",
        ) else None
        moq_val: Optional[int] = None
        if item.get("moq") is not None:
            try:
                _m = int(float(item.get("moq")))
                if _m > 0:
                    moq_val = _m
            except (TypeError, ValueError):
                moq_val = None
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
            "price_tier": price_tier,
            "moq": moq_val,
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


MOROCCO_SEARCH_PROMPT = """Tu es un acheteur-sourcing professionnel au Maroc.
Utilise la recherche Google pour trouver les prix actuels AU MAROC (en MAD / DH) du produit demandé auprès de distributeurs, grossistes et revendeurs marocains (ex: sites .ma ou distributeurs établis au Maroc).
Indique pour chaque distributeur trouvé :
- Le nom du distributeur et son site web
- Le titre exact du produit / référence fabricant (ajoute les équivalences cm/inch si pertinent, ex: 10×14" = 26×36 cm)
- Le prix exact affiché en MAD/DH et s'il est HT, TTC ou non précisé
- Le niveau commercial du prix (`b2c_retail` si boutique grand public/e-commerce type Jumia/Electroplanet, `local_wholesale` si grossiste B2B, `tier1_distributor` si distributeur officiel/importateur agréé, `oem_msrp` si tarif catalogue fabricant) et la quantité minimale (MOQ) si indiquée
- La disponibilité (en stock, sur commande, rupture, non précisé)
- Si le match est exact ou équivalent
Sois complet : cite tous les distributeurs marocains pertinents trouvés. N'invente aucun prix ni aucun site."""

INTERNATIONAL_FALLBACK_SEARCH_PROMPT = """Tu es un acheteur-sourcing international.
Aucun prix public fiable n'a été trouvé au Maroc pour ce produit.
Utilise la recherche Google pour trouver les prix publics chez des distributeurs, grossistes ou fabricants internationaux (en USD ou EUR).
Indique pour chaque offre trouvée :
- Le nom du fournisseur, le pays exact (ex: France, Allemagne, Royaume-Uni, États-Unis) et son site web
- Le titre exact du produit et le conditionnement (ex: boîte de 150)
- Le prix exact affiché avec la devise (USD/EUR) et HT/TTC/non précisé
- Le niveau commercial (`import_exworks` / `oem_msrp` / `tier1_distributor` / `b2c_retail`) et la quantité minimale (MOQ) si mentionnée
- La disponibilité (en stock, sur commande, rupture, non précisé)
- Si le match est exact ou équivalent
N'invente aucun prix ni aucun site."""

STRUCTURED_EXTRACT_SYSTEM_PROMPT = """Tu es un extracteur JSON strict.
À partir UNIQUEMENT du texte de recherche fourni et de la liste de domaines vérifiés, extrais toutes les offres de prix chiffrées en JSON valide.
Règles strictes :
- Ne fabrique JAMAIS un prix, fournisseur, devise ou URL absent du texte.
- Pour `source_url`, utilise EN PRIORITÉ l'URL directe exacte de la page produit présente dans le texte ou dans `URLs produits vérifiées`. Si aucune URL produit exacte ne correspond au fournisseur, utilise `https://<domaine_verifie>/`. Sinon `null`.
- Indique `currency` (`MAD|EUR|USD`) et `tax_basis` (`HT|TTC|UNKNOWN`) exactement tel que mentionné (`UNKNOWN` si non précisé).
- Renseigne `price_tier` (`b2c_retail|local_wholesale|tier1_distributor|oem_msrp|import_exworks`) selon le canal commercial du fournisseur, et `moq` (entier >= 1 ou `null`) si un minimum de commande est indiqué.
- Renseigne `pack_qty` et `pack_unit` si le prix correspond à un lot/conditionnement (ex: carton de 5 ramettes -> `pack_qty: 5, pack_unit: "ramette"`, boîte de 150 films -> `pack_qty: 150, pack_unit: "film"`). Sinon `null`.
- Pour `market_scope`: `"morocco"` si distributeur au Maroc / prix MAD, sinon `"international_fallback"` avec `source_country` exact.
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
      "price_tier": "b2c_retail|local_wholesale|tier1_distributor|oem_msrp|import_exworks",
      "moq": integer_or_null,
      "market_scope": "morocco|international_fallback",
      "source_country": "Maroc|États-Unis|France|...",
      "availability": "in_stock|on_order|out_of_stock|unknown",
      "pack_qty": number_or_null,
      "pack_unit": "ramette|film|piece|boite|cartouche|litre|null",
      "delivery_included": true_or_false_or_null,
      "source_url": "https://...|null",
      "source_kind": "authorized_distributor|moroccan_retailer|manufacturer_datasheet|marketplace|google_search_snippet",
      "notes": "string|null"
    }
  ]
}"""


async def _run_grounded_text_search(
    *,
    client: Any,
    model: str,
    prompt: str,
    sys_prompt: str,
    timeout_s: int,
) -> tuple[str, Set[str], List[str], List[str]]:
    """Pass A: Natural-language Google Search call (no JSON forcing so Gemini always fires real grounding_chunks)."""
    from google.genai import types

    cfg_kwargs: Dict[str, Any] = {
        "system_instruction": sys_prompt,
        "tools": [types.Tool(google_search=types.GoogleSearch())],
        "temperature": 0.1,
        "max_output_tokens": 2500,
    }
    m_low = model.lower()
    if "2.5-flash" in m_low:
        cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
    elif "3." in m_low or "gemini-3" in m_low:
        cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level="low")

    try:
        resp = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(**cfg_kwargs),
            ),
            timeout=timeout_s,
        )
    except Exception as exc:
        err_low = str(exc or "").lower()
        if "thinking_config" in cfg_kwargs and ("thinking" in err_low or "400" in err_low or "invalid" in err_low):
            cfg_kwargs.pop("thinking_config", None)
            resp = await asyncio.wait_for(
                client.aio.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=types.GenerateContentConfig(**cfg_kwargs),
                ),
                timeout=timeout_s,
            )
        else:
            raise

    text = _extract_response_text(resp)
    raw_urls = _extract_grounding_urls(resp)
    urls, domains, deep_urls = await resolve_grounding_redirect_urls(raw_urls, max_urls=16, timeout_s=2.5)
    return text, urls, domains, deep_urls


async def _extract_offers_json(
    *,
    client: Any,
    text: str,
    verified_domains: List[str],
    verified_urls: Optional[List[str]] = None,
    query_ref: str,
    market_hint: str,
    extract_model: str = "gemini-3.5-flash-lite",
    timeout_s: int = 18,
) -> List[Dict[str, Any]]:
    """Pass B: Fast deterministic JSON extraction strictly from Pass A grounded text (no search tool)."""
    from google.genai import types

    if not (text or "").strip():
        return []
    dom_list = ", ".join(verified_domains[:20]) if verified_domains else "(aucun domaine vérifié)"
    urls_block = "\n".join(f"- {u}" for u in (verified_urls or [])[:25]) if verified_urls else "(aucune URL directe)"
    user_msg = (
        f"Produit recherché : {query_ref}\n"
        f"Marché ciblé : {market_hint}\n"
        f"Domaines vérifiés (grounding Google Search) : {dom_list}\n"
        f"URLs produits vérifiées (grounding Google Search) :\n{urls_block}\n\n"
        f"Texte de recherche :\n{text[:7000]}"
    )
    cfg_kwargs: Dict[str, Any] = {
        "system_instruction": STRUCTURED_EXTRACT_SYSTEM_PROMPT,
        "temperature": 0.0,
        "max_output_tokens": 6000,
        "response_mime_type": "application/json",
    }
    resp = await asyncio.wait_for(
        client.aio.models.generate_content(
            model=extract_model,
            contents=user_msg,
            config=types.GenerateContentConfig(**cfg_kwargs),
        ),
        timeout=timeout_s,
    )
    parsed = _parse_json_object(_extract_response_text(resp))
    offers = parsed.get("offers")
    return list(offers) if isinstance(offers, list) else []


async def _default_gemini_google_search_caller(
    *,
    model: str,
    query_ref: str,
    fallback_model: Optional[str] = None,
    timeout_s: int = 25,
    mode: str = "sku",
) -> Dict[str, Any]:
    """Live 2-pass Gemini `google_search` grounding:

    - Pass A (natural text, NO JSON forcing): reliably populates `grounding_metadata.grounding_chunks`.
    - Pass B (fast JSON extraction from Pass A text only): strict schema without losing grounding URLs.
    - For SKU mode: Morocco-only first; International fallback runs ONLY if Morocco returns 0 priced offers.
    """
    from google import genai
    from src.config.settings import settings

    key = (settings.gemini_api_key or "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY non configurée.")

    is_saas = (mode or "sku").lower() == "saas"
    candidates = _build_price_research_candidate_models(model, fallback_model)[:3]
    client = genai.Client(api_key=key)
    last_exc: Optional[Exception] = None

    try:
        for idx, attempt_model in enumerate(candidates):
            try:
                if is_saas:
                    search_prompt = (
                        f"Recherche sur le web le prix public officiel (éditeur en USD/EUR ou revendeur agréé au Maroc en MAD) "
                        f"pour la licence ou l'abonnement : {query_ref}. "
                        "Précise impérativement l'unité de facturation (par utilisateur/mois ou /an), HT ou TTC, et l'URL officielle."
                    )
                    txt, g_urls, g_domains, g_deep_urls = await _run_grounded_text_search(
                        client=client,
                        model=attempt_model,
                        prompt=search_prompt,
                        sys_prompt=SAAS_PRICE_RESEARCH_SYSTEM_PROMPT.split("Retourne UNIQUEMENT")[0],
                        timeout_s=timeout_s,
                    )
                    offers = await _extract_offers_json(
                        client=client,
                        text=txt,
                        verified_domains=g_domains,
                        verified_urls=g_deep_urls,
                        query_ref=query_ref,
                        market_hint="saas_global_or_morocco",
                    )
                    return {"offers": offers, "grounding_urls": g_urls, "model": attempt_model}

                # Pass 1: Morocco-ONLY grounded sweep
                ma_prompt = (
                    f"Recherche sur le web les prix actuels au Maroc (en MAD/DH) pour : {query_ref}. "
                    "Cite tous les distributeurs et sites marocains trouvés (ex: .ma, revendeurs médicaux/IT au Maroc), "
                    "avec leurs prix, HT/TTC si affiché, stock, équivalences éventuelles cm/inch et URLs."
                )
                ma_txt, ma_urls, ma_domains, ma_deep_urls = await _run_grounded_text_search(
                    client=client,
                    model=attempt_model,
                    prompt=ma_prompt,
                    sys_prompt=MOROCCO_SEARCH_PROMPT,
                    timeout_s=timeout_s,
                )
                ma_offers = await _extract_offers_json(
                    client=client,
                    text=ma_txt,
                    verified_domains=ma_domains,
                    verified_urls=ma_deep_urls,
                    query_ref=query_ref,
                    market_hint="morocco",
                )
                has_priced_morocco = any(
                    isinstance(o, dict)
                    and str(o.get("currency") or "MAD").upper() == "MAD"
                    and (o.get("price_raw") is not None)
                    and float(o.get("price_raw") or 0) > 0
                    for o in ma_offers
                )
                if has_priced_morocco:
                    return {
                        "offers": ma_offers,
                        "grounding_urls": ma_urls,
                        "model": attempt_model,
                    }

                # Pass 2: International fallback ONLY because Morocco returned 0 priced MAD offers!
                intl_prompt = (
                    f"Aucun prix public au Maroc n'a été trouvé pour : {query_ref}. "
                    "Recherche sur le web les prix publics chez des distributeurs ou fabricants internationaux (USD ou EUR), "
                    "avec le pays exact du fournisseur, le conditionnement, HT/TTC, stock et URL."
                )
                intl_txt, intl_urls, intl_domains, intl_deep_urls = await _run_grounded_text_search(
                    client=client,
                    model=attempt_model,
                    prompt=intl_prompt,
                    sys_prompt=INTERNATIONAL_FALLBACK_SEARCH_PROMPT,
                    timeout_s=timeout_s,
                )
                intl_offers = await _extract_offers_json(
                    client=client,
                    text=intl_txt,
                    verified_domains=intl_domains,
                    verified_urls=intl_deep_urls,
                    query_ref=query_ref,
                    market_hint="international_fallback",
                )
                for io in intl_offers:
                    if isinstance(io, dict) and str(io.get("currency") or "").upper() != "MAD":
                        io.setdefault("market_scope", "international_fallback")
                return {
                    "offers": ma_offers + intl_offers,
                    "grounding_urls": ma_urls | intl_urls,
                    "model": attempt_model,
                }
            except Exception as exc:
                if isinstance(exc, asyncio.TimeoutError):
                    last_exc = TimeoutError(f"Délai dépassé ({timeout_s}s) lors de la recherche Google Search ({attempt_model}).")
                else:
                    last_exc = exc
                logger.warning(f"[PriceResearch] Gemini search failed on {attempt_model}: {type(last_exc).__name__}: {last_exc}")
                if _is_retryable_search_error(exc) and idx < len(candidates) - 1:
                    await asyncio.sleep(0.35)
                    continue
                raise last_exc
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
        "price_tier": getattr(row, "price_tier", None),
        "moq": getattr(row, "moq", None),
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


def _tokenize_product_text(text: str) -> Set[str]:
    """Normalize SKU/designation text into meaningful tokens for cross-tender quote matching."""
    stop = {
        "de", "du", "des", "la", "le", "les", "et", "ou", "en", "au", "aux", "pour", "avec",
        "sans", "sur", "par", "fourniture", "livraison", "installation", "acquisition", "lot",
        "type", "modele", "marque", "unite", "piece", "pieces",
    }
    raw = re.findall(r"[a-z0-9]{2,}", (text or "").lower())
    return {tok for tok in raw if tok not in stop}


async def lookup_tenant_historical_evidence(
    session: AsyncSession,
    *,
    tenant_id: Any,
    query_text: str,
    exclude_portal_id: Optional[int] = None,
    ttl_days: int = 180,
    min_overlap: float = 0.45,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """Tier-2 Cross-Tender Price Memory: reuse fresh verified quotes & grounded web prices across tenders."""
    from datetime import timedelta

    q_tokens = _tokenize_product_text(query_text)
    if not q_tokens:
        return []

    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(ttl_days)))
    stmt = select(SupplierPriceEvidence).where(
        SupplierPriceEvidence.tenant_id == tenant_id,
        SupplierPriceEvidence.verification_status.in_(("VERIFIED_QUOTE", "USER_QUOTE", "GROUNDED_WEB")),
        SupplierPriceEvidence.price_ht_normalized.is_not(None),
        SupplierPriceEvidence.checked_at >= cutoff,
    )
    if exclude_portal_id is not None:
        stmt = stmt.where(SupplierPriceEvidence.portal_id != int(exclude_portal_id))
    stmt = stmt.order_by(desc(SupplierPriceEvidence.is_selected), desc(SupplierPriceEvidence.checked_at)).limit(250)
    rows = (await session.execute(stmt)).scalars().all()

    scored: List[tuple[float, int, Dict[str, Any]]] = []
    q_low = (query_text or "").lower()
    for r in rows:
        cand_txt = " ".join(filter(None, [r.model_ref, r.product_title, r.query_ref]))
        c_tokens = _tokenize_product_text(cand_txt)
        if not c_tokens:
            continue
        inter = q_tokens & c_tokens
        union = q_tokens | c_tokens
        jaccard = len(inter) / max(1, len(union))
        contain = len(inter) / max(1, min(len(q_tokens), len(c_tokens)))
        exact_model = bool(r.model_ref and len(r.model_ref.strip()) >= 4 and r.model_ref.strip().lower() in q_low)
        score = 1.0 if exact_model else max(jaccard, 0.85 * contain)
        if score < min_overlap:
            continue
        verif_pri = 2 if str(r.verification_status or "").upper() in ("VERIFIED_QUOTE", "USER_QUOTE") else 1
        d = serialize_evidence(r)
        d["catalog_match_score"] = round(score, 3)
        d["catalog_source_portal_id"] = int(r.portal_id)
        scored.append((score, verif_pri, d))

    scored.sort(key=lambda t: (t[1], t[0]), reverse=True)
    return [d for _, _, d in scored[:limit]]
