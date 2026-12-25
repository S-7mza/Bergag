"""Bridge between Mostachar Analysis Engine (v2/v3) and Mostachar AI.

Ensures Mostachar ALWAYS knows whether an offer analysis has been run:
- If an analysis exists for `(tenant_id, portal_id)`: returns a compact digest
  (verdict, confidence, pricing, EV, blockers, conditions, doc gaps) for prompt preload.
- If no analysis exists yet: returns `status="missing"` + exact shortlink URLs to
  trigger it in the background and open the results page directly.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.agent import AgentCitation, AgentMessage, AgentThread
from src.models.ai_auto import AiAnalysisRun
from src.models.tender import Tender

_TRAVAUX_KW_RE = re.compile(
    r"\b(travaux|assainissement|terrassement|remblai|d[ée]blai|tranch[ée]e|buses?|pehd|"
    r"regard(?:s)?\s+de\s+visite|voirie|g[ée]nie\s+civil|btp|construction|r[ée]habilitation|"
    r"renforcement|r[ée]seau\s+d['’][ée]gout|ma[çc]onnerie|b[ée]ton|curage|canalisation|"
    r"plomberie|[ée]tanch[ée]it[ée]|reprofilage|goudronnage|enrob[ée])\b",
    re.IGNORECASE,
)
_SERVICE_KW_RE = re.compile(
    r"\b(service|prestation|maintenance|entretien|nettoyage|gardiennage|s[ée]curit[ée]|"
    r"installation|d[ée]ploiement|formation|conseil|[ée]tude|audit|assistance|support|"
    r"h[ée]bergement|cloud|d[ée]veloppement|logiciel|infog[ée]rance|transport|location|"
    r"restauration|r[ée]paration)\b",
    re.IGNORECASE,
)
_PRODUCT_KW_RE = re.compile(
    r"\b(fourniture|acquisition|achat|livraison|mat[ée]riel|[ée]quipement|consommable|"
    r"mobilier|pc|ordinateur|serveur|imprimante|switch|c[âa]ble|papier|toner|"
    r"produit|m[ée]dicament|r[ée]actif|seringue|masque|v[êe]tement|tenue|v[ée]hicule|"
    r"pi[èe]ce|outillage|cam[ée]ra|extincteur|climatiseur)\b",
    re.IGNORECASE,
)

_VERDICT_FR = {
    "GO": "GO — Participer",
    "GO_WITH_CONDITIONS": "GO sous conditions",
    "STUDY": "À étudier",
    "NO_GO": "NO-GO — Écarter",
    "NO-GO": "NO-GO — Écarter",
}


def classify_offer_scope(
    *,
    main_category: Optional[str],
    title: Optional[str],
    line_designations: Optional[List[str]] = None,
) -> Dict[str, str]:
    """Classify whether the company must prepare Travaux/BTP, a Product, a Service, or Mixte."""
    cat_low = str(main_category or "").strip().lower()
    title_str = str(title or "")
    blob = " ".join([title_str, *(line_designations or [])[:30]])
    travaux_hits = len(set(m.group(1).lower() for m in _TRAVAUX_KW_RE.finditer(blob)))
    is_travaux_cat = any(k in cat_low for k in ("travaux", "btp", "assainissement", "voirie", "génie civil", "genie civil"))
    if is_travaux_cat or travaux_hits >= 2 or re.search(r"\btravaux\b", title_str, re.IGNORECASE):
        return {
            "code": "TRAVAUX",
            "label": "Travaux / BTP",
        }

    has_srv = bool(_SERVICE_KW_RE.search(blob)) or any(k in cat_low for k in ("service", "etude", "étude"))
    has_prd = bool(_PRODUCT_KW_RE.search(blob)) or ("fourniture" in cat_low)

    if has_prd and has_srv:
        return {
            "code": "MIXED",
            "label": "Mixte (Produits / Fournitures + Services / Prestations)",
        }
    if has_srv:
        return {
            "code": "SERVICE",
            "label": "Service / Prestation",
        }
    if has_prd:
        return {
            "code": "PRODUCT",
            "label": "Produit / Fournitures",
        }
    return {
        "code": "UNKNOWN",
        "label": "Nature exacte à confirmer dans les pièces (CPS / avis)",
    }


def _fmt_mad(val: Any) -> Optional[str]:
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return f"{num:,.2f} MAD".replace(",", " ").replace(".", ",")


def build_analysis_opening_brief(
    run_row: AiAnalysisRun,
    *,
    portal_id: int,
    source_type: str,
    main_category: Optional[str] = None,
    title_fallback: Optional[str] = None,
) -> str:
    """Generate a rich, deterministic, zero-LLM opening advisor brief from `BergagReportV3`."""
    rj = run_row.result_json if isinstance(run_row.result_json, dict) else {}
    urls = build_analysis_urls(portal_id, source_type)
    opp = rj.get("opportunity") if isinstance(rj.get("opportunity"), dict) else {}
    dec = rj.get("decision") if isinstance(rj.get("decision"), dict) else {}
    meta = rj.get("meta") if isinstance(rj.get("meta"), dict) else {}
    summary = rj.get("executive_summary") if isinstance(rj.get("executive_summary"), dict) else {}
    comm = rj.get("commercial_analysis") if isinstance(rj.get("commercial_analysis"), dict) else {}
    rec_p = comm.get("recommended_price") if isinstance(comm.get("recommended_price"), dict) else {}
    comp = rj.get("competition") if isinstance(rj.get("competition"), dict) else {}
    docs = rj.get("documentation") if isinstance(rj.get("documentation"), dict) else {}
    sourcing = rj.get("sourcing") if isinstance(rj.get("sourcing"), dict) else {}
    compliance = rj.get("procurement_compliance") if isinstance(rj.get("procurement_compliance"), dict) else {}
    delivery = rj.get("delivery_execution") if isinstance(rj.get("delivery_execution"), dict) else {}
    risks = rj.get("risk_register") if isinstance(rj.get("risk_register"), list) else []

    title = opp.get("title") or meta.get("report_title") or title_fallback or f"Offre #{portal_id}"
    buyer = opp.get("buyer") or "Acheteur public non précisé"
    ref = opp.get("reference") or f"#{portal_id}"
    city = opp.get("delivery_location") or "Lieu à confirmer"
    raw_deadline = opp.get("submission_deadline")
    deadline = "À vérifier"
    if raw_deadline:
        try:
            from datetime import datetime, timezone
            from zoneinfo import ZoneInfo

            dt_val = datetime.fromisoformat(str(raw_deadline).replace("Z", "+00:00"))
            if dt_val.tzinfo is None:
                dt_val = dt_val.replace(tzinfo=timezone.utc)
            deadline = dt_val.astimezone(ZoneInfo("Africa/Casablanca")).strftime("%d/%m/%Y à %H:%M (heure du Maroc)")
        except Exception:
            deadline = str(raw_deadline)
    payment_days = opp.get("payment_terms_days")
    proc_label = "AO" if (source_type or "bdc").lower() == "ao" else "BDC"

    line_descs: List[str] = []
    for row in (comm.get("line_costs") or []):
        if isinstance(row, dict) and row.get("description"):
            line_descs.append(str(row["description"]))
    scope = classify_offer_scope(
        main_category=main_category or opp.get("category"),
        title=title,
        line_designations=line_descs,
    )

    verdict_raw = str(dec.get("verdict") or rj.get("verdict") or "STUDY").upper()
    verdict_txt = _VERDICT_FR.get(verdict_raw, verdict_raw)
    tier = dec.get("priority_tier") or "—"
    conf = dec.get("confidence") or "—"
    rec_one = dec.get("one_sentence_recommendation") or summary.get("headline") or ""
    completeness = meta.get("data_completeness") or "—"

    lines: List[str] = [
        f"### Synthèse de l'analyse — {proc_label} {ref} ({scope['label']})",
        "",
        f"**Verdict :** **{verdict_txt}** · Priorité {tier} · Confiance {conf} · Complétude {completeness}",
    ]
    if rec_one:
        lines.append(f"\n**En bref :** {rec_one}")

    # 1. What the company must prepare
    lines.extend([
        "",
        "**1. Ce que votre entreprise doit préparer**",
        f"- **Type de besoin :** {scope['label']}",
        f"- **Objet :** {str(title)[:220]}",
        f"- **Acheteur :** {buyer} · **Lieu :** {city}",
        f"- **Clôture :** {deadline}" + (f" · **Paiement estimé :** {payment_days} j" if payment_days else ""),
    ])
    if delivery.get("working_days_remaining") is not None:
        lines.append(f"- **Marge de temps estimée :** {float(delivery['working_days_remaining']):.1f} jour(s) ouvré(s) avant dépôt")

    # 2. Financial overview (indicatif)
    p_ht = _fmt_mad(rec_p.get("selling_price_ht"))
    p_ttc = _fmt_mad(rec_p.get("selling_price_ttc"))
    c_ht = _fmt_mad(rec_p.get("full_cost_ht"))
    m_pct = rec_p.get("margin_pct")
    ev = _fmt_mad(comm.get("expected_value"))
    bidders = comp.get("historical_bidder_count")
    if p_ht or c_ht or ev:
        lines.extend(["", "**2. Repères financiers (indicatif)**"])
        if p_ht:
            lines.append(f"- **Prix recommandé :** {p_ht} HT" + (f" ({p_ttc} TTC)" if p_ttc else ""))
        if c_ht:
            lines.append(f"- **Coût complet estimé :** {c_ht} HT" + (f" · **Marge cible :** {float(m_pct):.1f} %" if m_pct is not None else ""))
        if ev or bidders is not None:
            parts = []
            if ev:
                parts.append(f"EV : {ev}")
            if bidders is not None:
                parts.append(f"Concurrence observée : {bidders} devis ({comp.get('competition_level') or '—'})")
            lines.append(f"- {' · '.join(parts)}")

    # 3. Challenges, hard blockers & points to verify
    hard_blockers = [
        str(b.get("detail") or b.get("title") if isinstance(b, dict) else b)[:180]
        for b in (dec.get("critical_blockers") or [])[:4]
        if b
    ]
    conds = [str(c)[:180] for c in (dec.get("conditions_to_go") or [])[:4] if c]
    top_risks = [
        f"[{str(r.get('severity') or 'INFO')}] {str(r.get('title') or r.get('description') or '')[:160]}"
        for r in risks[:4]
        if isinstance(r, dict) and (r.get("title") or r.get("description"))
    ]
    sec_checks = [
        f"{c.get('framework')}: {c.get('note')}"
        for c in (compliance.get("sector_regulatory_checks") or [])[:2]
        if isinstance(c, dict)
    ]

    if hard_blockers or conds or top_risks or sec_checks:
        lines.extend(["", "**3. Défis, blocages & points à vérifier**"])
        for hb in hard_blockers:
            lines.append(f"- **Blocage dur :** {hb}")
        for cd in conds:
            lines.append(f"- **À vérifier :** {cd}")
        for rk in top_risks:
            lines.append(f"- **Risque :** {rk}")
        for sc in sec_checks:
            lines.append(f"- **Conformité sectorielle (à vérifier) :** {str(sc)[:200]}")

    # 4. Documents & sourcing to prepare next
    sub_docs = [d for d in (docs.get("submission_documents") or []) if isinstance(d, dict)]
    cond_docs = [d for d in (docs.get("conditional_eligibility_documents") or []) if isinstance(d, dict)]
    pending_sub = [
        d.get("document_name") or d.get("document_id")
        for d in sub_docs
        if str(d.get("evidence_status") or "").upper() not in ("PROVIDED_AND_VALID", "NOT_APPLICABLE")
    ]
    pending_cond = [
        d.get("document_name") or d.get("document_id")
        for d in cond_docs
        if str(d.get("evidence_status") or "").upper() not in ("PROVIDED_AND_VALID", "NOT_APPLICABLE")
    ]
    crit_quotes = [
        str(q.get("description") or "")[:90]
        for q in (sourcing.get("critical_quotes") or [])[:4]
        if isinstance(q, dict) and q.get("description")
    ]

    lines.extend(["", "**4. Documents & sourcing à préparer ensuite**"])
    if pending_sub:
        lines.append(f"- **Obligatoires au dépôt ({len(pending_sub)}) :** " + ", ".join(str(x) for x in pending_sub[:5]))
    elif sub_docs:
        lines.append("- **Obligatoires au dépôt :** toutes les pièces listées sont marquées valides.")
    else:
        lines.append("- **Obligatoires au dépôt :** liste détaillée non confirmée — vérifier le RC / avis.")
    if pending_cond:
        lines.append(f"- **Éligibilité / conditionnelles ({len(pending_cond)}) :** " + ", ".join(str(x) for x in pending_cond[:4]))
    if crit_quotes:
        lines.append("- **Devis fournisseurs prioritaires (RFQ) :** " + ", ".join(crit_quotes))

    # 5. Next concrete actions
    next_actions = [str(a)[:160] for a in (summary.get("next_three_actions") or [])[:3] if a]
    if next_actions:
        lines.extend(["", "**5. Prochaines étapes recommandées**"])
        for idx, act in enumerate(next_actions, start=1):
            lines.append(f"{idx}. {act}")

    lines.extend([
        "",
        f"*Rapport complet :* [{urls['results_url']}]({urls['results_url']}) — *Synthèse indicative, ne constitue pas un avis juridique.*",
        "",
        "Posez-moi vos questions en **français**, **darija** (arabe ou latin) ou **arabe** sur les risques, les prix, les documents ou la stratégie.",
    ])
    return "\n".join(lines)


async def ensure_analysis_opening_message(
    session: AsyncSession,
    *,
    thread: AgentThread,
    tenant_id: Any,
) -> Optional[AgentMessage]:
    """Idempotently seed the latest completed analysis summary as the opening assistant turn.

    Zero LLM cost — deterministic synthesis from `AiAnalysisRun.result_json`.
    Keyed by `idempotency_key = f"analysis_brief:{run_id}"` so each new analysis adds
    exactly one brief without ever duplicating on reload.
    """
    if thread.portal_id is None:
        return None

    t_row = (
        await session.execute(select(Tender).where(Tender.portal_id == thread.portal_id))
    ).scalar_one_or_none()
    eff_source = str(getattr(t_row, "source_type", "bdc") or "bdc")
    main_cat = getattr(t_row, "main_category", None)
    t_title = getattr(t_row, "title", None)

    run_row = (
        await session.execute(
            select(AiAnalysisRun)
            .where(
                AiAnalysisRun.tenant_id == tenant_id,
                AiAnalysisRun.portal_id == thread.portal_id,
                AiAnalysisRun.status == "ok",
                AiAnalysisRun.result_json.is_not(None),
            )
            .order_by(desc(AiAnalysisRun.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    if run_row is None:
        return None

    idem_key = f"analysis_brief:{run_row.id}"
    existing = (
        await session.execute(
            select(AgentMessage).where(
                AgentMessage.thread_id == thread.id,
                AgentMessage.idempotency_key == idem_key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    try:
        brief_md = build_analysis_opening_brief(
            run_row,
            portal_id=thread.portal_id,
            source_type=eff_source,
            main_category=main_cat,
            title_fallback=t_title,
        )
    except Exception:
        logging.getLogger(__name__).exception(
            "opening brief build failed portal_id=%s run_id=%s — using fallback", thread.portal_id, run_row.id
        )
        _u = build_analysis_urls(thread.portal_id, eff_source)
        brief_md = (
            f"### Synthèse de l'analyse — {'AO' if eff_source.lower() == 'ao' else 'BDC'} #{thread.portal_id}\n\n"
            "L'analyse est terminée. Le résumé détaillé n'a pas pu être généré automatiquement ; "
            f"consultez le [rapport complet]({_u['results_url']}) ou posez-moi vos questions "
            "sur les risques, les prix et les documents à préparer."
        )
    urls = build_analysis_urls(thread.portal_id, eff_source)

    msg = AgentMessage(
        thread_id=thread.id,
        tenant_id=tenant_id,
        idempotency_key=idem_key,
        role="assistant",
        content=brief_md,
        language="fr",
        script="latin",
        status="done",
        model="deterministic_brief",
        prompt_version="brief_v1",
        input_tokens=0,
        output_tokens=0,
        cost_usd=0.0,
        completed_at=datetime.now(timezone.utc),
    )
    session.add(msg)
    await session.flush()

    session.add(
        AgentCitation(
            message_id=msg.id,
            tenant_id=tenant_id,
            source_type="v3_section",
            source_ref=f"v3:{thread.portal_id}:opening_brief:{run_row.id}",
            page_or_article="Analyse · Synthèse",
            excerpt_preview=f"Brief initial généré depuis l'analyse enregistrée ({urls['results_url']}).",
            verification_status="INDICATIF",
            verified=False,
        )
    )
    thread.message_count = int(thread.message_count or 0) + 1
    await session.flush()
    return msg


def build_analysis_urls(portal_id: int, source_type: str = "bdc") -> Dict[str, str]:
    prefix = "ao" if (source_type or "bdc").lower() == "ao" else "avis"
    results_url = f"/{prefix}/{int(portal_id)}/analyse"
    return {
        "results_url": results_url,
        "autorun_url": f"{results_url}?autorun=1",
        "run_endpoint": f"/api/tenders/{int(portal_id)}/ai-auto/run",
    }


def extract_compact_analysis_digest(
    run_row: AiAnalysisRun,
    *,
    portal_id: int,
    source_type: str,
) -> Dict[str, Any]:
    """Extract a token-frugal (~250-350 tok) executive digest from `AiAnalysisRun.result_json`."""
    urls = build_analysis_urls(portal_id, source_type)
    rj = run_row.result_json if isinstance(run_row.result_json, dict) else {}
    dec = rj.get("decision") if isinstance(rj.get("decision"), dict) else {}
    meta = rj.get("meta") if isinstance(rj.get("meta"), dict) else {}
    comm = rj.get("commercial_analysis") if isinstance(rj.get("commercial_analysis"), dict) else {}
    rec_p = comm.get("recommended_price") if isinstance(comm.get("recommended_price"), dict) else {}
    comp = rj.get("competition") if isinstance(rj.get("competition"), dict) else {}
    docs = rj.get("documentation") if isinstance(rj.get("documentation"), dict) else {}

    def _compact_blockers(raw: Any) -> List[str]:
        if not isinstance(raw, list):
            return []
        out: List[str] = []
        for b in raw[:5]:
            txt = b.get("detail") or b.get("title") if isinstance(b, dict) else str(b)
            if txt:
                out.append(str(txt)[:180])
        return out

    sub_docs = docs.get("submission_documents") or []
    missing_sub = sum(
        1 for d in sub_docs
        if isinstance(d, dict) and str(d.get("evidence_status") or "").upper() not in ("PROVIDED_AND_VALID", "NOT_APPLICABLE")
    )

    return {
        "run_id": str(run_row.id),
        "schema_version": run_row.schema_version,
        "model": run_row.model,
        "created_at": run_row.created_at.isoformat() if run_row.created_at else None,
        "verdict": dec.get("verdict") or rj.get("verdict"),
        "priority_tier": dec.get("priority_tier"),
        "confidence": dec.get("confidence"),
        "submission_readiness": dec.get("submission_readiness"),
        "data_completeness": meta.get("data_completeness"),
        "one_sentence_recommendation": str(dec.get("one_sentence_recommendation") or "")[:300] or None,
        "recommended_price": {
            "selling_price_ht": rec_p.get("selling_price_ht"),
            "selling_price_ttc": rec_p.get("selling_price_ttc"),
            "full_cost_ht": rec_p.get("full_cost_ht"),
            "purchase_cost_ht": rec_p.get("purchase_cost_ht"),
            "margin_pct": rec_p.get("margin_pct"),
            "margin_amount": rec_p.get("margin_amount"),
        },
        "expected_value": comm.get("expected_value"),
        "win_probability": comm.get("win_probability"),
        "competition_level": comp.get("competition_level"),
        "historical_bidder_count": comp.get("historical_bidder_count"),
        "critical_blockers": _compact_blockers(dec.get("critical_blockers")),
        "conditions_to_go": [str(c)[:180] for c in (dec.get("conditions_to_go") or [])[:5]],
        "missing_submission_docs": missing_sub,
        "results_url": urls["results_url"],
    }


async def load_latest_analysis_digest(
    session: AsyncSession,
    *,
    tenant_id: Any,
    portal_id: int,
    source_type: Optional[str] = None,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Return `(analysis_cta, compact_digest_or_none)` for `(tenant_id, portal_id)`."""
    eff_source = source_type
    if not eff_source:
        t_st = (await session.execute(select(Tender.source_type).where(Tender.portal_id == portal_id))).scalar_one_or_none()
        eff_source = str(t_st or "bdc")

    urls = build_analysis_urls(portal_id, eff_source)
    stmt = (
        select(AiAnalysisRun)
        .where(
            AiAnalysisRun.tenant_id == tenant_id,
            AiAnalysisRun.portal_id == portal_id,
            AiAnalysisRun.status == "ok",
            AiAnalysisRun.result_json.is_not(None),
        )
        .order_by(desc(AiAnalysisRun.created_at))
        .limit(1)
    )
    run_row = (await session.execute(stmt)).scalar_one_or_none()
    if run_row is None:
        return (
            {
                "status": "missing",
                "portal_id": int(portal_id),
                "source_type": eff_source.lower(),
                **urls,
            },
            None,
        )

    digest = extract_compact_analysis_digest(run_row, portal_id=portal_id, source_type=eff_source)
    cta = {
        "status": "ready",
        "portal_id": int(portal_id),
        "source_type": eff_source.lower(),
        "run_id": digest["run_id"],
        "schema_version": digest["schema_version"],
        "verdict": digest["verdict"],
        "confidence": digest["confidence"],
        "created_at": digest["created_at"],
        **urls,
    }
    return cta, digest
