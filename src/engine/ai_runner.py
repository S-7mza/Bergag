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
    r"moins-disant|mieux-disant|bordereau|détail estimatif|prix n[°o]|anrt|import|dédouanement|"
    r"maintenance|sav|formation|cv|profil|éliminatoire|rejet|étalonnage|organisme agréé|"
    r"six mois|tous les six|reconductible|mettler|ind246|gdd|brehm|capteur|indicateur|"
    r"pèse-palette|dossier administratif|dossier technique|offre technique|règlement des marchés)",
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
            raw_parts = [text[i : i + 850].strip() for i in range(0, len(text), 850)]
        role_bonus = 4 if any(k in role.lower() or k in fname.lower() for k in ("bpde", "bordereau", "bpu", "dqe")) else (
            3 if any(k in role.lower() or k in fname.lower() for k in ("cps", "rc", "cctp", "tdr", "avis")) else 0
        )
        for part in raw_parts:
            idx += 1
            chunk = part if len(part) <= 900 else (part[:900].rstrip() + "…")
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
            continue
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


def _clean_ocr_noise(text: str) -> str:
    """Strip common OCR scanner watermarks and blank noise lines."""
    if not text:
        return ""
    cleaned_lines: List[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            cleaned_lines.append("")
            continue
        low = line.lower()
        if "camscanner" in low or "scanné avec" in low or "scanned by" in low:
            continue
        cleaned_lines.append(line)
    # Deduplicate lines repeated >= 3 times (running headers/footers)
    counts: Dict[str, int] = {}
    for line in cleaned_lines:
        if len(line) >= 12:
            counts[line] = counts.get(line, 0) + 1
    out: List[str] = []
    seen_repeated: set[str] = set()
    for line in cleaned_lines:
        if counts.get(line, 0) >= 3:
            if line in seen_repeated:
                continue
            seen_repeated.add(line)
        out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _detect_ocr_year_conflicts(deadline_str: str, texts: List[str]) -> List[str]:
    """Flag obvious OCR year typos (e.g. '2076' vs system deadline '2026')."""
    if not deadline_str:
        return []
    m_sys = re.search(r"(20\d{2})", str(deadline_str))
    if not m_sys:
        return []
    sys_year = int(m_sys.group(1))
    conflicts: List[str] = []
    joined = " ".join(t[:3000] for t in texts if t)
    for y_str in sorted(set(re.findall(r"\b(20[3-9]\d)\b", joined))):
        y_val = int(y_str)
        if y_val - sys_year >= 5:
            conflicts.append(f"Date OCR suspecte ({y_val}) vs clôture système ({sys_year})")
            if len(conflicts) >= 2:
                break
    return conflicts


def _filter_comparables_band(sim_awards: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int, Optional[Tuple[float, float]]]:
    """Keep comparables inside 0.3x–3x median band to drop hospital/megaproject outliers."""
    priced: List[Tuple[float, Dict[str, Any]]] = []
    for aw in sim_awards:
        raw_amt = aw.get("amount_ttc") or aw.get("amount")
        try:
            amt = float(raw_amt) if raw_amt is not None else 0.0
        except (TypeError, ValueError):
            amt = 0.0
        if amt > 0:
            priced.append((amt, aw))
    if not priced:
        return [], 0, None
    amounts_sorted = sorted(a for a, _ in priced)
    mid = len(amounts_sorted) // 2
    median = amounts_sorted[mid] if len(amounts_sorted) % 2 == 1 else (amounts_sorted[mid - 1] + amounts_sorted[mid]) / 2.0
    if len(priced) < 3 or median <= 0:
        kept = [aw for _, aw in priced[:5]]
        return kept, 0, (amounts_sorted[0], amounts_sorted[-1])
    low_cap = median * 0.3
    high_cap = median * 3.0
    kept_pairs = [(a, aw) for a, aw in priced if low_cap <= a <= high_cap]
    discarded = len(priced) - len(kept_pairs)
    if not kept_pairs:
        kept_pairs = priced[:3]
        discarded = max(0, len(priced) - len(kept_pairs))
    kept_amts = sorted(a for a, _ in kept_pairs)
    return [aw for _, aw in kept_pairs[:5]], discarded, (kept_amts[0], kept_amts[-1])


def build_api_system_instruction() -> str:
    """Short static French system instruction (Schema v2: audit + grounded unit-price ranges, zero arithmetic)."""
    return (
        "Rôle : analyste DCE et acheteur-sourcing sur les marchés publics marocains "
        "(Décret 2-22-431, Art. 91 pour les BDC).\n"
        "Règles :\n"
        "1. Source de vérité = bordereau structuré. Le texte OCR peut contenir des erreurs (dates, "
        "chiffres) ; signale toute incohérence dans 'conflicts' sans la corriger en silence.\n"
        "2. Pièce absente = information inconnue. Ajoute les pièces manquantes dans 'coverage.gaps'. "
        "N'écris jamais 'pas de caution / pas de pénalités / pas d'échantillon' sans l'avoir lu.\n"
        "3. Normalise chaque ligne : unité de vente (pack_unit) et units_per_pack. "
        "Contrôle d'échelle obligatoire : prix par boîte != prix par unité.\n"
        "4. Signale dans 'ambiguities' tout élément flou qui peut changer le prix de >15% "
        "(norme, grammage, diamètre, taille, marque imposée) et l'hypothèse retenue ('assumed').\n"
        "5. Estime uniquement le coût d'ACHAT unitaire HT (hors transport, hors marge, hors TVA) "
        "en fourchette : pu_ht_min / pu_ht_likely / pu_ht_max. Si max/min > 2 ou doute fort, "
        "mets needs_quote=true. Si hors domaine fiable : source='aucune', prix=null, needs_quote=true.\n"
        "6. Donne 'basis' (<=12 mots) expliquant l'origine du prix. Ne calcule ni total, ni TVA, "
        "ni marge, ni verdict : le système les calcule en Python.\n"
        "7. Compare le marché au PROFIL fourni ; ne suppose aucun agrément absent du profil.\n"
        "8. Si EPISODE_HISTORIQUE est présent : intègre les tours précédents, écarts de quantité, "
        "prix unitaire projeté et risques d'annulation/titulaire sortant dans 'conflicts' et 'reasons'. "
        "N'invente JAMAIS un motif d'annulation marqué 'Motif officiel NON LU' (evidence_level=missing_pdf).\n"
        "9. Clauses légales usuelles (Décret 2-22-431) : la retenue de garantie standard (7%), un délai de "
        "paiement de 60–90j ou la TVA à 20% ne sont PAS des blocages critiques 'certification' ; "
        "mentionne-les comme conditions financières standard à vérifier.\n"
        "Réponds UNIQUEMENT en JSON valide conforme au schéma."
    )


def _compute_days_left(deadline_val: Any) -> Optional[float]:
    from datetime import datetime, timezone

    if not deadline_val:
        return None
    if isinstance(deadline_val, datetime):
        dt = deadline_val if deadline_val.tzinfo else deadline_val.replace(tzinfo=timezone.utc)
        return round((dt - datetime.now(timezone.utc)).total_seconds() / 86400.0, 1)
    s = str(deadline_val).strip()
    try:
        if "/" in s:
            date_part = s.split(" ")[0]
            time_part = s.split(" ")[1] if " " in s else "12:00"
            d, m, y = date_part.split("/")
            dt = datetime.fromisoformat(f"{y}-{m.zfill(2)}-{d.zfill(2)}T{time_part[:5]}:00+00:00")
        else:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return round((dt - datetime.now(timezone.utc)).total_seconds() / 86400.0, 1)
    except Exception:
        return None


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
    episode_data: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """Build compact Facts Block + cleaned targeted clauses (Schema v2). Returns `(user_text, dce_digest)`."""
    lines: List[str] = []
    st_label = "AO" if (source_type or "").lower() == "ao" else "BDC"
    dl_raw = getattr(tender, "deadline_at", None)
    days_left = _compute_days_left(dl_raw)

    lines.append(f"TYPE: {st_label} | REF: {getattr(tender, 'reference', 'N/A')} | ID: #{getattr(tender, 'portal_id', '')}")
    lines.append(f"OBJET: {(getattr(tender, 'title', '') or '')[:350]}")
    lines.append(
        f"ACHETEUR: {buyer_name} | LIEU_LIVRAISON: {getattr(tender, 'execution_location', None) or 'N/C'} | "
        f"CLOTURE: {dl_raw or 'N/C'} | JOURS_RESTANTS: {days_left if days_left is not None else 'N/C'}"
    )
    if ao_detail is not None:
        est = getattr(ao_detail, "estimation_mad", None)
        caut = getattr(ao_detail, "caution_provisoire_mad", None)
        vis = getattr(ao_detail, "visite_obligatoire", False)
        vis_d = getattr(ao_detail, "visite_date", None)
        c_form = getattr(ao_detail, "contract_form", None)
        lines.append(
            f"AO_META: Estimation_MO={est or 'N/C'} MAD | Caution={caut or 'N/C'} MAD | "
            f"Visite_oblig={bool(vis)} {vis_d or ''} | Forme={c_form or 'non_determine'}".strip()
        )
        # Inject deterministic Decree 2-22-431 Art. 44 estimation corridor & DB-vs-DCE conflict check
        try:
            from src.engine.v3.post_mortem import compute_ao_prebid_corridor
            _dce_all = "\n".join(str(f.get("text") or "") for f in ((dce_bundle or {}).get("files_included") or []))
            _corr = compute_ao_prebid_corridor(tender, ao_detail, dce_text=_dce_all)
            if _corr:
                c_pct = f" ({_corr['caution_pct_of_estimation']:.2f}% est.)" if _corr.get("caution_pct_of_estimation") is not None else ""
                lines.append(
                    f"CORRIDOR_ART44 ({_corr['nature_label']}): "
                    f"Estimation={_corr['estimation_mad_ttc']:,.2f} MAD TTC | "
                    f"Plancher({_corr['low_threshold_pct']:.0f}%)={_corr['art44_floor_ttc']:,.2f} MAD TTC | "
                    f"Plafond(+{_corr['high_threshold_pct']:.0f}%)={_corr['art44_ceiling_ttc']:,.2f} MAD TTC | "
                    f"Caution={_corr['caution_provisoire_mad'] or 'N/C'} MAD{c_pct}"
                )
                if _corr.get("regulation_note"):
                    lines.append(f"REGLEMENT_ACHETEUR: {_corr['regulation_note']}")
                if _corr.get("contract_note"):
                    lines.append(f"NOTE_FORME_MARCHE: {_corr['contract_note']}")
                if _corr.get("is_closed_pending_award"):
                    lines.append(
                        "STATUT_PARTICULIER: AO clôturé SANS attribution publiée (simulation pré-offre rétrospective — "
                        "ne JAMAIS inventer de gagnant ni de prix attribué)."
                    )
                for _cf in _corr.get("conflicts") or []:
                    lines.append(f"ALERTE_CONTRADICTION_DCE: {_cf}")
        except Exception:
            pass

    files_inc = list((dce_bundle or {}).get("files_included") or [])
    read_names = [str(f.get("filename") or "piece") for f in files_inc]
    roles_lower = " ".join((str(f.get("role") or "") + " " + str(f.get("filename") or "")).lower() for f in files_inc)
    missing_docs = [label for tok, label in (("cps", "CPS"), ("rc", "RC"), ("bpde", "BPDE"), ("additif", "additif")) if tok not in roles_lower]
    lines.append(
        f"PIECES_LUES: {', '.join(read_names) if read_names else 'aucune'} | "
        f"PIECES_ABSENTES: {', '.join(missing_docs) if missing_docs else 'aucune détectée'}"
    )

    if profile is not None:
        p_name = getattr(profile, "name", None) or getattr(profile, "profile_id", "")
        cats = [str(getattr(c, "category", "") or getattr(c, "name", "")) for c in (getattr(profile, "catalog", None) or [])[:6]]
        negs = list(getattr(getattr(profile, "negative_constraints", None), "keywords", None) or [])[:8]
        lines.append(f"PROFIL: {p_name} | CATALOGUE: {', '.join(c for c in cats if c) or 'non renseigné'}")
        if negs:
            lines.append(f"EXCLUSIONS: {', '.join(negs)}")

    # Normalized compact line-items table INCLUDING technical_specs (budget-aware so specs are never dropped!)
    items = list(getattr(tender, "line_items", None) or [])
    if items:
        lines.append("\nBORDEREAU:")
        n_items = min(len(items), 40)
        spec_budget_total = (
            max(3800, int(max_input_chars * 0.45))
            if n_items == 1
            else max(1800, int(max_input_chars * 0.35))
        )
        per_line_spec_cap = 3800 if n_items == 1 else (600 if n_items <= 4 else (220 if n_items <= 15 else 120))
        specs_used = 0
        for idx, it in enumerate(items[:40], start=1):
            des = (getattr(it, "designation", None) or "").replace("\n", " ").replace("|", "/")[:200]
            raw_spec = (getattr(it, "technical_specs", None) or "").replace("\n", " ").replace("|", "/").strip()
            spec_clean = " ".join(raw_spec.split())
            spec_part = ""
            if spec_clean and spec_clean.lower() != des.strip().lower() and specs_used < spec_budget_total:
                rem_spec = min(per_line_spec_cap, spec_budget_total - specs_used)
                if rem_spec >= 40:
                    clipped = spec_clean[:rem_spec]
                    specs_used += len(clipped)
                    spec_part = f"specs={clipped}"
            qty = getattr(it, "quantity", 1) or 1
            unit = (getattr(it, "unit", None) or "").replace("|", "/")[:24]
            warr = (getattr(it, "warranty_required", None) or "").replace("|", "/")[:30]
            brand = (getattr(it, "extracted_brand", None) or "").replace("|", "/")[:40]
            extra = " ".join(x for x in [f"gar={warr}" if warr else "", f"ref={brand}" if brand else "", spec_part] if x)
            lines.append(f"{idx} | {des} | {unit or 'unité'} | qté={qty} {extra}".strip())
    else:
        lines.append("\nBORDEREAU: (aucune ligne structurée)")

    # Filtered comparables band (outliers dropped)
    raw_sim_awards = list(((similarity_data or {}).get("similar_awards") or []))
    kept_awards, discarded_cnt, band = _filter_comparables_band(raw_sim_awards)
    if kept_awards:
        band_txt = f" → bande {band[0]:,.0f}–{band[1]:,.0f} MAD TTC" if band else ""
        lines.append(f"\nCOMPARABLES_RETENUS (TTC, filtrés){band_txt}:")
        for aw in kept_awards[:4]:
            amt = aw.get("amount_ttc") or aw.get("amount")
            amt_s = f"{float(amt):,.0f} MAD" if amt else "N/C"
            dev = aw.get("devis_received_count")
            dev_s = f" ({dev} devis)" if dev else ""
            lines.append(f"- {aw.get('winner_name', 'N/A')} | {amt_s}{dev_s} | {str(aw.get('title') or aw.get('title_raw') or '')[:75]}")
        if discarded_cnt > 0:
            lines.append(f"COMPARABLES_ECARTES: {discarded_cnt} (hors échelle 0.3x–3x médiane)")

    # OCR cleanup before clause slicing
    cleaned_bundle = None
    raw_texts: List[str] = []
    if files_inc:
        cleaned_files = []
        for f in files_inc:
            c_txt = _clean_ocr_noise(str(f.get("text") or ""))
            raw_texts.append(c_txt)
            cleaned_files.append({**f, "text": c_txt})
        cleaned_bundle = {**(dce_bundle or {}), "files_included": cleaned_files}

    conflicts = _detect_ocr_year_conflicts(str(dl_raw or ""), raw_texts)
    if conflicts:
        lines.append("CONFLITS_OCR_DETECTES: " + " ; ".join(conflicts))

    # Deterministic same-buyer Procurement Episode (prior rounds, cancellations, qty diffs, unit rates)
    if episode_data:
        try:
            from src.engine.procurement_episode import format_episode_for_ai_prompt

            ep_block = format_episode_for_ai_prompt(episode_data)
            if ep_block:
                lines.append(ep_block)
        except Exception:
            pass

    header_text = "\n".join(lines)
    remaining = max(1200, int(max_input_chars) - len(header_text) - 80)
    excerpts, dce_digest = select_critical_dce_excerpts(cleaned_bundle or dce_bundle, max_chars=remaining)
    full_text = f"{header_text}\n\nEXTRAITS_CLAUSES:\n{excerpts}"
    return full_text[: int(max_input_chars)], dce_digest


def build_json_response_schema_prompt_note() -> str:
    """Zero-example-value Schema v2 contract (types, enums, limits — no anchoring values)."""
    return (
        "\nRetourne un objet JSON conforme à ce schéma (sans recopier aucune valeur fictive):\n"
        "{"
        '"blockers":[{"type":"regulatory|delay|sample|certification|profile|spec_missing|caution|other","severity":"bloquant|majeur|mineur","detail":"<=120 car.","source":"<=60 car."}],'
        '"lines":[{"n":int,"pack_unit":"string","units_per_pack":int_or_null,"spec_norm":"<=100 car.",'
        '"ambiguities":["<=80 car. (max 3)"],"assumed":"<=80 car. ou null","docs_required":["<=40 car. (max 3)"],'
        '"pu_ht_min":number_or_null,"pu_ht_likely":number_or_null,"pu_ht_max":number_or_null,'
        '"basis":"<=12 mots","source":"prix_interne|comparable|connaissance_marche|aucune",'
        '"confidence":"haute|moyenne|faible","needs_quote":boolean}],'
        '"conflicts":["<=100 car. (max 4)"],'
        '"coverage":{"files_read":["string"],"gaps":["string (max 5)"]},'
        '"gate_inputs":{"profile_match":"oui|partiel|non","regulatory_risk":"faible|moyen|eleve","timeline_feasible":bool_or_null},'
        '"reasons":["<=100 car. (max 3)"],'
        '"checklist":["<=80 car. (max 6)"]'
        "}"
    )


def compute_deterministic_economics(
    parsed: Dict[str, Any],
    *,
    config: Dict[str, Any],
    tender: Any = None,
    payment_days: int = 90,
    avg_bidders: float = 6.0,
    days_left: Optional[float] = None,
    target_margin_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """Stage 3 deterministic Python pricing, charges, EV, and verdict engine (no LLM arithmetic)."""
    qty_map: Dict[int, float] = {}
    if tender is not None:
        for idx, it in enumerate(getattr(tender, "line_items", None) or [], start=1):
            try:
                qty_map[idx] = max(0.0, float(getattr(it, "quantity", 1) or 1))
            except (TypeError, ValueError):
                qty_map[idx] = 1.0

    cost_min = 0.0
    cost_likely = 0.0
    cost_max = 0.0
    line_costs_ht: Dict[str, float] = {}
    sourcing_specs: List[Dict[str, Any]] = []
    needs_quote_count = 0

    for row in (parsed.get("lines") or []):
        if not isinstance(row, dict):
            continue
        try:
            n_idx = int(row.get("n"))
        except (TypeError, ValueError):
            continue
        q = qty_map.get(n_idx, 1.0)
        p_likely = row.get("pu_ht_likely")
        p_min = row.get("pu_ht_min")
        p_max = row.get("pu_ht_max")
        if p_likely is not None:
            try:
                pl = max(0.0, float(p_likely))
                pm = max(0.0, float(p_min)) if p_min is not None else pl
                px = max(pl, float(p_max)) if p_max is not None else pl
                cost_min += pm * q
                cost_likely += pl * q
                cost_max += px * q
                line_costs_ht[str(n_idx)] = round(pl, 2)
            except (TypeError, ValueError):
                pass
        if row.get("needs_quote"):
            needs_quote_count += 1
            sourcing_specs.append({
                "line": n_idx,
                "spec": str(row.get("spec_norm") or row.get("assumed") or f"Ligne {n_idx}")[:120],
                "estimated_pu_ht": round(float(p_likely), 2) if p_likely is not None else None,
            })

    t_min = float(config.get("transport_min_mad") or 250.0)
    t_pct = float(config.get("transport_pct") or 0.03)
    ann_rate = float(config.get("cost_of_money_annual") or 0.08)
    risk_w = float(config.get("risk_weight") or 0.5)
    tjm = float(config.get("tjm_mad") or 1500.0)
    prep_days = float(config.get("default_prep_days") or 0.25)
    margin_basis = str(config.get("margin_basis") or "price")
    m_target = float(target_margin_pct if target_margin_pct is not None else 25.0) / 100.0
    m_target = max(0.05, min(0.60, m_target))

    transport = round(max(t_min, t_pct * cost_likely), 2) if cost_likely > 0 else 0.0
    financing = round(cost_likely * ann_rate * (max(0, int(payment_days)) / 365.0), 2) if cost_likely > 0 else 0.0
    risk_buffer = round(max(0.0, risk_w * (cost_max - cost_likely)), 2) if cost_max > cost_likely else 0.0
    total_charges = round(transport + financing + risk_buffer, 2)
    full_cost = round(cost_likely + total_charges, 2)

    def _sell_ht(cost: float, m: float) -> float:
        from src.engine.cost_estimator import compute_selling_price_ht

        sell_ht, _, _ = compute_selling_price_ht(cost, m * 100.0, margin_basis=margin_basis)
        return sell_ht

    scenarios = {
        "plancher": _sell_ht(full_cost, 0.10),
        "equilibre": _sell_ht(full_cost, m_target),
        "confort": _sell_ht(full_cost, min(0.45, m_target + 0.10)),
    }
    from src.engine.scoring_priors import GLOBAL_DEFAULT_AVG_DEVIS

    p0 = min(0.5, 1.0 / max(1.0, float(avg_bidders or GLOBAL_DEFAULT_AVG_DEVIS)))
    margin_mad = max(0.0, scenarios["equilibre"] - full_cost)
    prep_cost = round(prep_days * tjm, 2)
    ev = round(p0 * margin_mad - prep_cost, 2)

    blockers = [b for b in (parsed.get("blockers") or []) if isinstance(b, dict)]
    has_blocking = any(str(b.get("severity") or "").lower() == "bloquant" for b in blockers)
    has_major = any(str(b.get("severity") or "").lower() == "majeur" for b in blockers)
    gate = parsed.get("gate_inputs") if isinstance(parsed.get("gate_inputs"), dict) else {}
    profile_match = str(gate.get("profile_match") or "").lower()

    if has_blocking or (days_left is not None and days_left < 1.0) or profile_match == "non":
        verdict = "NO-GO"
        tier = "P3"
    elif needs_quote_count > 0 or has_major or profile_match == "partiel":
        verdict = "STUDY"
        tier = "P2"
    elif full_cost > 0 and ev >= prep_cost:
        verdict = "GO"
        tier = "P1"
    else:
        verdict = "STUDY"
        tier = "P2"

    external_charges = []
    if transport > 0:
        external_charges.append({"category": "transport", "label": "Transport & Livraison", "amount_ht": transport, "rationale": f"max({int(t_min)} DH, {int(t_pct*100)}%)"})
    if financing > 0:
        external_charges.append({"category": "finance", "label": f"Financement délai paiement ({int(payment_days)}j)", "amount_ht": financing, "rationale": f"{round(ann_rate*100,1)}%/an × {int(payment_days)}/365"})
    if risk_buffer > 0:
        external_charges.append({"category": "imprevus", "label": "Tampon incertitude prix", "amount_ht": risk_buffer, "rationale": f"{risk_w} × (max − probable)"})

    return {
        "cost_min_ht": round(cost_min, 2),
        "cost_likely_ht": round(cost_likely, 2),
        "cost_max_ht": round(cost_max, 2),
        "external_charges": external_charges,
        "logistics_ht": total_charges,
        "full_cost_ht": full_cost,
        "scenarios_ht": scenarios,
        "target_margin_pct": round(m_target * 100.0, 1),
        "p_win_baseline": round(p0, 3),
        "ev_mad": ev,
        "prep_cost_mad": prep_cost,
        "verdict": verdict,
        "priority_tier": tier,
        "needs_quote_count": needs_quote_count,
        "line_costs_ht": line_costs_ht,
        "sourcing_specs": sourcing_specs,
    }


def format_structured_result_to_brief(
    parsed: Dict[str, Any],
    model: str,
    econ: Optional[Dict[str, Any]] = None,
) -> str:
    """Render deterministic markdown summary + Schema v2 `system_updates` JSON for `extract_ai_proposals`."""
    # Support both legacy v1 parsed output and new Schema v2 + deterministic economics
    if econ is None:
        econ = {}
    verdict = str(econ.get("verdict") or parsed.get("verdict") or "STUDY").upper()
    if verdict not in ("GO", "STUDY", "NO-GO"):
        verdict = "STUDY"
    tier = str(econ.get("priority_tier") or parsed.get("priority_tier") or "P2")
    reasons = [str(x).strip() for x in (parsed.get("reasons") or parsed.get("why_reasons") or []) if str(x).strip()][:3]
    blockers = [b for b in (parsed.get("blockers") or []) if isinstance(b, dict)]
    conflicts = [str(x).strip() for x in (parsed.get("conflicts") or []) if str(x).strip()]
    checklist = [str(x).strip() for x in (parsed.get("checklist") or []) if str(x).strip()][:6]
    coverage = parsed.get("coverage") if isinstance(parsed.get("coverage"), dict) else {}
    gaps = [str(x).strip() for x in (coverage.get("gaps") or []) if str(x).strip()]

    parts: List[str] = [f"### Analyse automatique Mostachar (v2) · **{verdict}** ({tier})"]
    if econ.get("cost_likely_ht"):
        parts.append(
            f"**Coût achat probable HT :** {econ['cost_likely_ht']:,.0f} DH "
            f"(fourchette {econ.get('cost_min_ht', 0):,.0f}–{econ.get('cost_max_ht', 0):,.0f} DH) · "
            f"**Charges :** {econ.get('logistics_ht', 0):,.0f} DH · "
            f"**Prix équilibré HT :** {(econ.get('scenarios_ht') or {}).get('equilibre', 0):,.0f} DH · "
            f"**EV :** {econ.get('ev_mad', 0):,.0f} DH"
        )
    if blockers:
        parts.append("**Points de vigilance :**\n" + "\n".join(
            f"- [{b.get('severity', '?')}] {b.get('detail', '')}" + (f" ({b.get('source')})" if b.get("source") else "")
            for b in blockers[:5]
        ))
    if conflicts:
        parts.append("**Incohérences détectées :** " + " · ".join(conflicts))
    if gaps:
        parts.append("**Pièces absentes / inconnues :** " + ", ".join(gaps))
    if reasons:
        parts.append("\n".join(f"- {r}" for r in reasons))
    parts.append(f"_Calculs réalisés en Python · Extraction & estimation via API ({model})_")

    legacy_updates = parsed.get("system_updates") if isinstance(parsed.get("system_updates"), dict) else {}
    system_updates = {
        "line_costs_ht": econ.get("line_costs_ht") or legacy_updates.get("line_costs_ht") or {},
        "external_charges": econ.get("external_charges") or legacy_updates.get("external_charges") or [],
        "logistics_ht": econ.get("logistics_ht") if econ.get("logistics_ht") is not None else legacy_updates.get("logistics_ht", 0),
        "target_margin_pct": econ.get("target_margin_pct") or legacy_updates.get("target_margin_pct") or 25,
        "scenario_name": "Équilibré",
        "references_requises": legacy_updates.get("references_requises") or [],
        "checklist": checklist or legacy_updates.get("checklist") or [],
        "sourcing_specs": econ.get("sourcing_specs") or legacy_updates.get("sourcing_specs") or [],
    }
    json_payload = {
        "verdict": verdict,
        "priority_tier": tier,
        "why_reasons": reasons,
        "schema_version": "v2",
        "economics": econ,
        "gate_inputs": parsed.get("gate_inputs") or {},
        "coverage": coverage,
        "blockers": blockers,
        "system_updates": system_updates,
    }
    return "\n\n".join(parts) + "\n\n```json\n" + json.dumps(json_payload, ensure_ascii=False) + "\n```"


def parse_api_json(raw_text: str) -> Dict[str, Any]:
    """Parse JSON response from Gemini (tolerant of accidental code fences or trailing commas)."""
    txt = (raw_text or "").strip()
    if not txt:
        raise ValueError("Réponse vide du modèle.")
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\s*```$", "", txt)
    try:
        data = json.loads(txt)
    except json.JSONDecodeError:
        cleaned = re.sub(r",\s*([}\]])", r"\1", txt)
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            start = cleaned.find("{")
            end = cleaned.rfind("}")
            if start != -1 and end > start:
                data = json.loads(cleaned[start : end + 1])
            else:
                raise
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
