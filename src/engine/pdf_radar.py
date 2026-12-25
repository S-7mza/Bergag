"""Executive-grade 2-page A4 Competitor & Buyer Intelligence Brief PDF generator (ReportLab)."""
from __future__ import annotations

import io
from datetime import datetime, timezone
from html import escape
from typing import Any, Dict, List, Optional, Tuple

from reportlab.graphics.shapes import Drawing, Line, Rect, String
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    PageBreak,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)

from src.engine import pdf_dossier as _pd

_FR_MONTHS = ["Jan", "Fév", "Mar", "Avr", "Mai", "Jun", "Jul", "Aoû", "Sep", "Oct", "Nov", "Déc"]

_SLATE_DARK = colors.HexColor("#1e293b")
_SLATE_MID = colors.HexColor("#475569")
_SLATE_MUTED = colors.HexColor("#64748b")
_SLATE_BG = colors.HexColor("#f8fafc")
_TEAL_MAIN = colors.HexColor("#0d9488")
_TEAL_BG = colors.HexColor("#f0fdfa")
_AMBER_MAIN = colors.HexColor("#d97706")
_AMBER_BG = colors.HexColor("#fffbeb")
_ROSE_MAIN = colors.HexColor("#e11d48")
_BLUE_MAIN = colors.HexColor("#0284c7")
_BLUE_BG = colors.HexColor("#f0f9ff")


def _fmt_mad(val: Any) -> str:
    try:
        num = float(val or 0.0)
    except (TypeError, ValueError):
        return "0 DH"
    if num <= 0:
        return "0 DH"
    return f"{round(num):,}".replace(",", " ") + " DH"


def _fmt_compact_mad(val: Any) -> str:
    try:
        num = float(val or 0.0)
    except (TypeError, ValueError):
        return "0 DH"
    if num <= 0:
        return "0 DH"
    if num >= 1_000_000:
        return f"{num / 1_000_000:.1f} M DH".replace(".", ",")
    if num >= 10_000:
        return f"{round(num / 1_000)} k DH"
    if num >= 1_000:
        return f"{num / 1_000:.1f} k DH".replace(".", ",")
    return f"{round(num):,}".replace(",", " ") + " DH"


def _fmt_contract_amt(amount_ttc: Any, estimation_mad: Any = None) -> str:
    try:
        amt = float(amount_ttc or 0.0)
    except (TypeError, ValueError):
        amt = 0.0
    if amt > 0:
        return _fmt_mad(amt)
    try:
        est = float(estimation_mad or 0.0)
    except (TypeError, ValueError):
        est = 0.0
    if est > 0:
        return f"Est. {_fmt_mad(est)}"
    return "N/P"


def _p(text: Any, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(str(text or "")).replace("\n", "<br/>"), style)


def _section_heading(title: str, style: ParagraphStyle, subtitle: Optional[str] = None) -> Paragraph:
    if subtitle:
        return Paragraph(
            f"<b>{escape(title)}</b> <font size='7.5' color='#64748b'>— {escape(subtitle)}</font>",
            style,
        )
    return Paragraph(f"<b>{escape(title)}</b>", style)


def _parse_dt_sort_key(awarded_at: str) -> float:
    raw = (awarded_at or "").strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw[:10], fmt).timestamp()
        except ValueError:
            continue
    return 0.0


def build_competitor_brief_model(
    *,
    entity_type: str,
    entity_name: str,
    profile_data: Dict[str, Any],
    year: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Normalizes Competitor / Public Buyer data into a coherent 2-page Brief model (`Competitor360Data`):
    separates observed facts (CONSTATÉ), computed interpretations (INFÉRÉ), and missing evidence (NON ÉVALUABLE).
    """
    is_buyer = (entity_type or "").strip().lower() == "buyer"
    scope = (profile_data.get("source_type") or "all").strip().lower()
    scope_label = "AO seuls" if scope == "ao" else ("BDC seuls" if scope == "bdc" else "BDC + AO consolidé")
    years_avail = sorted(int(y) for y in (profile_data.get("years_available") or []) if y)
    year_label = (
        str(year)
        if year and int(year) > 0
        else (f"{years_avail[0]}" if len(years_avail) == 1 else (f"{years_avail[0]}–{years_avail[-1]}" if len(years_avail) > 1 else "Toutes années"))
    )

    pc = profile_data.get("price_corridor") or {}
    cp = profile_data.get("competition_profile") or {}
    yt = profile_data.get("yearly_trend") or {}
    mt = profile_data.get("monthly_trend") or {}
    dt_meta = profile_data.get("data_trust") if isinstance(profile_data.get("data_trust"), dict) else {}
    dt_cov = dt_meta.get("coverage") if isinstance(dt_meta.get("coverage"), dict) else {}

    contracts_raw = (profile_data.get("recent_awards") if is_buyer else profile_data.get("recent_wins")) or []
    contracts = sorted(
        contracts_raw,
        key=lambda c: (-_parse_dt_sort_key(str(c.get("awarded_at") or "")), -float(c.get("amount_ttc") or 0.0), str(c.get("reference") or "")),
    )

    if is_buyer:
        kpis = profile_data.get("summary_kpis") or {}
        tot_cnt = int(kpis.get("total_contracts") or profile_data.get("total_recorded_wins") or len(contracts))
        tot_vol = float(kpis.get("total_volume_mad") or 0.0)
        priced_cnt = int(profile_data.get("priced_count") or kpis.get("priced_count") or dt_cov.get("published_amount_count") or tot_cnt)
        est_tot = float(profile_data.get("estimated_total_mad") or kpis.get("estimated_total_mad") or dt_cov.get("estimated_total_mad") or 0.0)
        conc = profile_data.get("supplier_concentration") or {}
        partners = profile_data.get("top_winners") or []
        partner_count = int(kpis.get("unique_winners_count") or len(partners))
        sectors = profile_data.get("sector_breakdown") or []
        avg_amt = float(kpis.get("avg_ticket_mad") or (tot_vol / priced_cnt if priced_cnt > 0 else 0.0))
        bdc_cnt = int(profile_data.get("total_bdc_count") or 0)
        ao_cnt = int(profile_data.get("total_ao_count") or 0)
    else:
        tot_cnt = int(profile_data.get("total_recorded_wins") or len(contracts))
        tot_vol = float(profile_data.get("total_awarded_mad") or 0.0)
        priced_cnt = int(profile_data.get("priced_wins_count") or profile_data.get("priced_count") or dt_cov.get("published_amount_count") or 0)
        if priced_cnt == 0 and tot_vol > 0 and contracts:
            priced_cnt = sum(1 for c in contracts if float(c.get("amount_ttc") or 0.0) > 0)
        est_tot = float(profile_data.get("estimated_total_mad") or dt_cov.get("estimated_total_mad") or 0.0)
        conc = profile_data.get("buyer_concentration") or {}
        partners = profile_data.get("top_client_buyers_detail") or []
        partner_count = int(profile_data.get("unique_buyers_count") or len(partners))
        sectors = profile_data.get("nature_breakdown") or []
        avg_amt = float(profile_data.get("avg_amount_mad") or (tot_vol / priced_cnt if priced_cnt > 0 else 0.0))
        bdc_cnt = int((profile_data.get("bdc_summary") or {}).get("count") or 0)
        ao_cnt = int((profile_data.get("ao_summary") or {}).get("count") or 0)

    med_amt = float(pc.get("median_mad") or avg_amt or 0.0)
    skew_ratio = round(avg_amt / med_amt, 2) if (med_amt > 0 and avg_amt > 0) else None
    repeat_cnt = int(conc.get("repeat_buyers_count") or 0)

    # Top-2 concentration fallback calculation directly from partners if missing in payload
    top1_pct = float(conc.get("top1_share_pct") or 0.0)
    top2_pct = float(conc.get("top2_share_pct") or 0.0)
    if top2_pct <= 0.0 and partners:
        sorted_p = sorted(partners, key=lambda x: -float(x.get("total_mad") or 0.0))
        if tot_vol > 0:
            top2_pct = round(min(100.0, (sum(float(x.get("total_mad") or 0.0) for x in sorted_p[:2]) / tot_vol) * 100.0), 1)
        else:
            top2_pct = round(min(100.0, sum(float(x.get("share_pct") or 0.0) for x in sorted_p[:2])), 1)
    top3_pct = float(conc.get("top3_share_pct") or 0.0)

    # Sample confidence vs financial coverage (never conflate financial coverage with supplier entity confidence)
    if tot_cnt < 15:
        sample_conf_label = f"Confiance limitée par la taille de l'échantillon ({tot_cnt} attribution(s))"
        sample_conf_short = "Échantillon limité"
    elif tot_cnt < 40:
        sample_conf_label = f"Échantillon intermédiaire ({tot_cnt} attributions observées)"
        sample_conf_short = "Échantillon intermédiaire"
    else:
        sample_conf_label = f"Historique solide ({tot_cnt} attributions observées)"
        sample_conf_short = "Historique solide"

    d_n = int(cp.get("devis_sample_size") or 0)
    avg_devis = cp.get("avg_devis_count")
    high_comp_wins = int(cp.get("high_comp_wins") or 0)
    high_comp_pct = float(cp.get("high_comp_pct") or 0.0)
    single_pct = float(cp.get("single_devis_pct") or 0.0)

    # 90-day concentration check (did 1 large contract drive 90d volume?)
    wins_90d = int(mt.get("wins_90d") or 0)
    mad_90d = float(mt.get("mad_90d") or 0.0)
    q4_cnt_pct = float(mt.get("q4_count_pct") or mt.get("q4_share_pct") or 0.0)
    q4_mad_pct = float(mt.get("q4_mad_pct") or mt.get("q4_share_pct") or 0.0)
    max_contract_mad = max((float(c.get("amount_ttc") or 0.0) for c in contracts), default=0.0)
    dominant_90d_share = round(min(100.0, (max_contract_mad / mad_90d) * 100.0), 1) if (mad_90d > 0 and max_contract_mad <= mad_90d) else None

    # Verdicts (3 high-value crossed blocks)
    verdicts: List[Tuple[str, str, str, str]] = []
    if is_buyer:
        verdicts.append((
            "1 · Concentration",
            f"Top 1 : {top1_pct:.1f}% · Top 3 : {top3_pct:.1f}%",
            f"{partner_count} attributaire(s) observé(s) sur {tot_cnt} marché(s).",
            "CONSTATÉ",
        ))
        verdicts.append((
            "2 · Concurrence",
            f"Moy. {avg_devis} devis" if avg_devis else "Devis N/C",
            f"{high_comp_pct}% ≥5 devis · {single_pct}% mono-devis." if d_n else "Décompte de devis non publié.",
            "CONSTATÉ" if d_n else "NON ÉVALUABLE",
        ))
        verdicts.append((
            "3 · Dynamique & Montants",
            f"Médiane {_fmt_compact_mad(med_amt)}" if med_amt > 0 else f"{tot_cnt} marché(s)",
            f"T4 : {q4_cnt_pct}% des marchés / {q4_mad_pct}% de la valeur.",
            "INFÉRÉ",
        ))
    else:
        conc_headline = (
            f"Forte concentration : Top 2 = {top2_pct:.1f}%"
            if top2_pct >= 60.0
            else f"Portefeuille réparti : Top 1 = {top1_pct:.1f}%"
        )
        rec_txt = "Aucun acheteur récurrent observé sur l'échantillon." if repeat_cnt == 0 else f"{repeat_cnt} acheteur(s) récurrent(s) (≥2 gains)."
        verdicts.append((
            "1 · Concentration",
            conc_headline,
            f"Top 1 : {top1_pct:.1f}% · Top 3 : {top3_pct:.1f}%. {rec_txt}",
            "CONSTATÉ",
        ))
        if d_n > 0 and avg_devis is not None:
            comp_head = f"Concurrence élevée observée ({avg_devis} devis moy.)" if high_comp_pct >= 40.0 or avg_devis >= 5.0 else f"Concurrence modérée ({avg_devis} devis moy.)"
            comp_det = f"{high_comp_wins}/{d_n} BDC gagnés avec ≥5 devis. Ne prouve pas une politique de prix bas (offres concurrentes non publiées)."
            comp_tag = "CONSTATÉ"
        else:
            comp_head = "Intensité concurrentielle N/C"
            comp_det = "Aucun décompte de devis publié ; positionnement prix non évaluable."
            comp_tag = "NON ÉVALUABLE"
        verdicts.append(("2 · Concurrence", comp_head, comp_det, comp_tag))

        if wins_90d > 0:
            act_head = f"{wins_90d} gain(s) / 90j ({_fmt_compact_mad(mad_90d)})"
            dom_note = f" Un seul marché pèse {dominant_90d_share}% de cette valeur." if (dominant_90d_share and dominant_90d_share >= 50.0) else ""
            act_det = f"T4 : {q4_cnt_pct}% en nombre vs {q4_mad_pct}% en valeur.{dom_note}"
        else:
            act_head = "Aucune attribution sur 90j"
            act_det = f"T4 : {q4_cnt_pct}% en nombre vs {q4_mad_pct}% en valeur sur la période observée."
        verdicts.append(("3 · Activité récente", act_head, act_det, "CONSTATÉ"))

    # Product families
    families = profile_data.get("product_families") or []
    rivals = profile_data.get("rivals_summary") or []
    ao_an = profile_data.get("ao_analytics") or {}
    ao_disc = (ao_an.get("discount_stats") or {}) or (profile_data.get("ao_discount_stats") or {})
    price_pos_text = (
        f"Décote AO médiane : {ao_disc.get('median_discount_pct')}% ({ao_disc.get('sample_size')} AO estimés)"
        if ao_disc.get("sample_size") and ao_disc.get("median_discount_pct") is not None
        else "Non évaluable — prix des soumissions concurrentes non publiés"
    )
    price_pos_tag = "CONSTATÉ" if (ao_disc.get("sample_size") and ao_disc.get("median_discount_pct") is not None) else "NON ÉVALUABLE"

    trend_text = (
        f"{yt.get('momentum_label') or yt.get('momentum')} ({yt.get('yoy_delta_pct')}%)"
        if len(years_avail) >= 2 and yt.get("yoy_delta_pct") is not None
        else f"Non évaluable — {'1 seule année observée' if len(years_avail) == 1 else 'historique insuffisant'}"
    )
    trend_tag = "INFÉRÉ" if len(years_avail) >= 2 else "NON ÉVALUABLE"

    top_partner_names = [str((p.get("winner_name") if is_buyer else p.get("buyer_name")) or "")[:28] for p in partners[:2] if p]
    top_partners_hint = " et ".join(x for x in top_partner_names if x) or "les principaux acheteurs"
    fam_names = [f.get("family") for f in families[:3] if f.get("family")]
    fam_hint = ", ".join(fam_names) if fam_names else ((sectors[0].get("label") if is_buyer else sectors[0].get("nature")) if sectors else "les secteurs classifiés")

    if is_buyer:
        actions = [
            f"1. Auditer les dossiers dominants : examiner les spécifications techniques et quantités des marchés attribués à {top_partners_hint}.",
            "2. Construire un chiffrage par article : le montant médian TTC ne reflète pas les prix unitaires ; vérifier les BPU / devis comparables.",
            f"3. Surveiller les consultations ouvertes et les lignes Art. 91 sur {fam_hint}.",
        ]
    else:
        actions = [
            f"1. Auditer les 2 opérations majeures : analyser les BDC/CPS de {top_partners_hint} (spécifications, quantités, marques et délais).",
            "2. Ne pas baisser les prix à l'aveugle : le nombre de devis montre l'intensité concurrentielle, pas le niveau tarifaire du concurrent.",
            f"3. Veille ciblée : segmenter la prospection sur les familles détectées ({fam_hint}) et sur les mêmes acheteurs publics.",
        ]

    posture_rows = [
        ("Secteur classifié", (sectors[0].get("label") if is_buyer else sectors[0].get("nature")) if sectors else "Non renseigné", "CONSTATÉ" if sectors else "NON ÉVALUABLE"),
        ("Familles observées", fam_hint if fam_names else "Extraction depuis objets de marchés", "CONSTATÉ" if fam_names else "INFÉRÉ"),
        ("Récurrence acheteurs", "Aucun acheteur récurrent observé" if repeat_cnt == 0 else f"{repeat_cnt} acheteur(s) récurrent(s) (≥2 gains)", "CONSTATÉ"),
        ("Intensité concurrentielle", cp.get("style_label") or (f"Moy. {avg_devis} devis" if avg_devis else "Devis N/C"), "CONSTATÉ" if d_n else "NON ÉVALUABLE"),
        ("Positionnement prix réel", price_pos_text, price_pos_tag),
        ("Tendance pluriannuelle", trend_text, trend_tag),
    ]

    return {
        "is_buyer": is_buyer,
        "entity_name": entity_name,
        "scope": scope,
        "scope_label": scope_label,
        "year_label": year_label,
        "years_avail": years_avail,
        "sample_conf_label": sample_conf_label,
        "sample_conf_short": sample_conf_short,
        "tot_cnt": tot_cnt,
        "bdc_cnt": bdc_cnt,
        "ao_cnt": ao_cnt,
        "priced_cnt": priced_cnt,
        "tot_vol": tot_vol,
        "est_tot": est_tot,
        "avg_amt": avg_amt,
        "med_amt": med_amt,
        "skew_ratio": skew_ratio,
        "p25_amt": float(pc.get("p25_mad") or 0.0),
        "p75_amt": float(pc.get("p75_mad") or 0.0),
        "pc_sample": int(pc.get("sample_size") or 0),
        "avg_devis": avg_devis,
        "d_n": d_n,
        "single_pct": single_pct,
        "high_comp_pct": high_comp_pct,
        "top1_pct": top1_pct,
        "top2_pct": top2_pct,
        "top3_pct": top3_pct,
        "partner_count": partner_count,
        "repeat_cnt": repeat_cnt,
        "wins_90d": wins_90d,
        "mad_90d": mad_90d,
        "q4_cnt_pct": q4_cnt_pct,
        "q4_mad_pct": q4_mad_pct,
        "last_win_at": mt.get("last_win_at") or (contracts[0].get("awarded_at") if contracts else None),
        "verdicts": verdicts,
        "posture_rows": posture_rows,
        "actions": actions,
        "partners": partners,
        "sectors": sectors,
        "families": families,
        "rivals": rivals,
        "contracts": contracts,
        "ticket_distribution": profile_data.get("ticket_distribution") or [],
        "months": mt.get("months") or [],
        "peak_month": mt.get("peak_month"),
        "dt_basis": "Publication AO" if dt_meta.get("date_basis") == "publication" else "Attribution",
        "dt_as_of": dt_meta.get("data_as_of") or dt_meta.get("last_ingested_at"),
    }


def _chart_ticket_distribution(buckets: List[Dict[str, Any]], avg_amt: float, med_amt: float, width_pt: float, height_pt: float) -> Drawing:
    """Compact horizontal bar chart of contract value brackets + Mean/Median callout."""
    d = Drawing(width_pt, height_pt)
    d.add(Rect(0, 0, width_pt, height_pt, fillColor=_SLATE_BG, strokeColor=_pd.BORDER_SOFT, strokeWidth=0.5, rx=4, ry=4))
    d.add(String(8, height_pt - 13, "Distribution des montants TTC", fontName=_pd._FONT_BOLD, fontSize=8, fillColor=_pd.INK))
    ratio_s = f"Moy. {_fmt_compact_mad(avg_amt)} vs Méd. {_fmt_compact_mad(med_amt)}" if med_amt > 0 else "Effectifs par tranche"
    d.add(String(8, height_pt - 23, ratio_s, fontName=_pd._FONT_REGULAR, fontSize=6.7, fillColor=_SLATE_MUTED))

    rows = [b for b in (buckets or []) if not b.get("is_unpriced")][:5]
    if not rows:
        d.add(String(8, height_pt / 2, "Aucune tranche chiffrée", fontName=_pd._FONT_REGULAR, fontSize=7, fillColor=_SLATE_MUTED))
        return d

    max_cnt = max([int(b.get("count") or 0) for b in rows] + [1])
    tot_cnt = max(1, sum(int(b.get("count") or 0) for b in rows))
    y_top = height_pt - 37
    step = min(15.0, (height_pt - 45) / max(1, len(rows)))
    bar_x = 68.0
    bar_max_w = max(30.0, width_pt - bar_x - 38.0)

    for idx, b in enumerate(rows):
        y = y_top - idx * step
        cnt = int(b.get("count") or 0)
        pct = round((cnt / tot_cnt) * 100) if cnt > 0 else 0
        lbl = str(b.get("label") or "")[:15]
        d.add(String(6, y + 2, lbl, fontName=_pd._FONT_REGULAR, fontSize=6.3, fillColor=_SLATE_MID))
        d.add(Rect(bar_x, y + 1, bar_max_w, 7, fillColor=colors.HexColor("#e2e8f0"), strokeWidth=0))
        if cnt > 0:
            bw = max(4.0, (cnt / max_cnt) * bar_max_w)
            d.add(Rect(bar_x, y + 1, bw, 7, fillColor=_pd.INDIGO_MAIN, strokeWidth=0))
        d.add(String(bar_x + bar_max_w + 4, y + 2, f"{cnt} ({pct}%)", fontName=_pd._FONT_BOLD, fontSize=6.3, fillColor=_pd.INK))
    return d


def _fmt_bar_mad(val: Any) -> str:
    """Ultra-compact MAD string without unit for tight bar annotations (e.g. 464k, 1,2M)."""
    try:
        num = float(val or 0.0)
    except (TypeError, ValueError):
        return ""
    if num <= 0:
        return ""
    if num >= 1_000_000:
        return f"{num / 1_000_000:.1f}M".replace(".", ",")
    if num >= 10_000:
        return f"{round(num / 1_000)}k"
    if num >= 1_000:
        return f"{num / 1_000:.1f}k".replace(".", ",")
    return f"{round(num)}"


def _wrap_chart_label(text: str, max_chars: int = 56, max_lines: int = 2) -> List[str]:
    """Wraps long buyer/company names cleanly onto max_lines without dropping the distinctive suffix."""
    import textwrap

    clean = " ".join(str(text or "—").split())
    lines = textwrap.wrap(clean, width=max_chars, break_long_words=True, break_on_hyphens=False)
    if not lines:
        return ["—"]
    if len(lines) <= max_lines:
        return lines
    kept = lines[:max_lines]
    tail = kept[-1]
    if len(tail) >= max_chars:
        kept[-1] = tail[: max(4, max_chars - 1)] + "…"
    else:
        kept[-1] = tail + "…"
    return kept


def _chart_pareto(partners: List[Dict[str, Any]], is_buyer: bool, tot_vol: float, width_pt: float, height_pt: float) -> Drawing:
    """Full-width descending Pareto chart displaying full Top 1-5 names, value, share, and cumulative %."""
    d = Drawing(width_pt, height_pt)
    d.add(Rect(0, 0, width_pt, height_pt, fillColor=_SLATE_BG, strokeColor=_pd.BORDER_SOFT, strokeWidth=0.5, rx=4, ry=4))
    title = "Concentration titulaires (Pareto)" if is_buyer else "Concentration acheteurs (Pareto)"
    d.add(String(8, height_pt - 13, title, fontName=_pd._FONT_BOLD, fontSize=8.2, fillColor=_pd.INK))
    d.add(
        String(
            width_pt - 8,
            height_pt - 13,
            "Top 5 en DH TTC · part individuelle & % cumulé",
            fontName=_pd._FONT_REGULAR,
            fontSize=6.7,
            fillColor=_SLATE_MUTED,
            textAnchor="end",
        )
    )

    rows = sorted(partners or [], key=lambda x: (-float(x.get("total_mad") or 0.0), -int(x.get("wins_count") or 0)))[:5]
    if not rows:
        d.add(String(8, height_pt / 2, "Aucun partenaire observé", fontName=_pd._FONT_REGULAR, fontSize=7, fillColor=_SLATE_MUTED))
        return d

    max_v = max([float(r.get("total_mad") or 0.0) for r in rows] + [1.0])
    use_wide = width_pt >= 340.0
    if use_wide:
        d.add(Line(8, height_pt - 18.5, width_pt - 8, height_pt - 18.5, strokeColor=_pd.BORDER_SOFT, strokeWidth=0.4))
        bar_x = 278.0
        right_col_w = 112.0
        bar_max_w = max(55.0, width_pt - bar_x - right_col_w - 10.0)
        y_top = height_pt - 34.0
        step = min(20.5, (height_pt - 38.0) / max(1, len(rows)))
    else:
        bar_x = 84.0
        right_col_w = 46.0
        bar_max_w = max(25.0, width_pt - bar_x - right_col_w)
        y_top = height_pt - 37.0
        step = min(15.0, (height_pt - 45.0) / max(1, len(rows)))

    cum_pct = 0.0
    for idx, r in enumerate(rows):
        y = y_top - idx * step
        raw_name = str((r.get("winner_name") if is_buyer else r.get("buyer_name")) or "—")
        val = float(r.get("total_mad") or 0.0)
        cnt_w = int(r.get("wins_count") or 0)
        sh = float(r.get("share_pct") or ((val / tot_vol) * 100.0 if tot_vol > 0 else 0.0))
        cum_pct = min(100.0, cum_pct + sh)
        fill = _AMBER_MAIN if idx < 2 else _BLUE_MAIN

        if use_wide:
            if idx > 0:
                d.add(Line(8, y + step - 4.0, width_pt - 8, y + step - 4.0, strokeColor=_pd.BORDER_SUBTLE, strokeWidth=0.35))
            suffix = f" ({cnt_w})" if cnt_w > 0 else ""
            label_lines = _wrap_chart_label(f"#{idx + 1} {raw_name}{suffix}", max_chars=58, max_lines=2)
            font_nm = _pd._FONT_BOLD if idx < 2 else _pd._FONT_REGULAR
            if len(label_lines) == 1:
                d.add(String(8, y + 4.0, label_lines[0], fontName=font_nm, fontSize=6.8, fillColor=_pd.INK if idx < 2 else _SLATE_MID))
            else:
                d.add(String(8, y + 8.0, label_lines[0], fontName=font_nm, fontSize=6.5, fillColor=_pd.INK if idx < 2 else _SLATE_MID))
                d.add(String(18, y + 0.5, label_lines[1], fontName=font_nm, fontSize=6.5, fillColor=_pd.INK if idx < 2 else _SLATE_MID))

            d.add(Rect(bar_x, y + 2.5, bar_max_w, 8.0, fillColor=colors.HexColor("#e2e8f0"), strokeWidth=0))
            if val > 0:
                bw = max(4.0, (val / max_v) * bar_max_w)
                d.add(Rect(bar_x, y + 2.5, bw, 8.0, fillColor=fill, strokeWidth=0))

            amt_str = _fmt_compact_mad(val) if val > 0 else "N/P"
            metric_txt = f"{amt_str} · {round(sh)}% (cum {round(cum_pct)}%)"
            d.add(String(bar_x + bar_max_w + 6, y + 4.0, metric_txt, fontName=_pd._FONT_BOLD, fontSize=6.6, fillColor=_pd.INK))
        else:
            short_n = (raw_name[:15] + "…") if len(raw_name) > 16 else raw_name
            d.add(String(6, y + 2, short_n, fontName=_pd._FONT_REGULAR, fontSize=6.3, fillColor=_SLATE_MID))
            d.add(Rect(bar_x, y + 1, bar_max_w, 7, fillColor=colors.HexColor("#e2e8f0"), strokeWidth=0))
            if val > 0:
                bw = max(4.0, (val / max_v) * bar_max_w)
                d.add(Rect(bar_x, y + 1, bw, 7, fillColor=fill, strokeWidth=0))
            d.add(String(bar_x + bar_max_w + 4, y + 2, f"{round(cum_pct)}% cum", fontName=_pd._FONT_BOLD, fontSize=6.2, fillColor=_pd.INK))
    return d


def _chart_monthly(months: List[Dict[str, Any]], peak_month: Optional[int], q4_cnt_pct: float, q4_mad_pct: float, width_pt: float, height_pt: float) -> Drawing:
    """12-month column chart showing awarded count on top and BDC/AO MAD value at the start of each bar."""
    d = Drawing(width_pt, height_pt)
    d.add(Rect(0, 0, width_pt, height_pt, fillColor=_SLATE_BG, strokeColor=_pd.BORDER_SOFT, strokeWidth=0.5, rx=4, ry=4))
    d.add(String(8, height_pt - 13, "Activité mensuelle (12 mois)", fontName=_pd._FONT_BOLD, fontSize=8, fillColor=_pd.INK))

    m_list = months if len(months) == 12 else [{"month": m, "count": 0, "total_mad": 0.0} for m in range(1, 13)]
    max_mad = max([float(x.get("total_mad") or 0.0) for x in m_list] + [0.0])
    use_cnt = max_mad <= 0
    max_val = max([int(x.get("count") or 0) for x in m_list] + [1]) if use_cnt else max_mad

    sub_txt = f"T4 : {q4_cnt_pct:.1f}% nb vs {q4_mad_pct:.1f}% val."
    if not use_cnt and width_pt >= 240.0:
        sub_txt += " · Haut: nb · Base: montant DH"
    d.add(String(8, height_pt - 23, sub_txt, fontName=_pd._FONT_REGULAR, fontSize=6.7, fillColor=_SLATE_MUTED))

    chart_x0 = 10.0
    chart_w = width_pt - 20.0
    slot_w = chart_w / 12.0
    show_base_val = not use_cnt and slot_w >= 17.0
    base_y = 26.5 if show_base_val else 20.0
    max_bar_h = height_pt - (base_y + 34.0)
    d.add(Line(chart_x0, base_y, width_pt - 10.0, base_y, strokeColor=_pd.BORDER_SUBTLE, strokeWidth=0.6))

    for i, entry in enumerate(m_list):
        m_num = int(entry.get("month") or (i + 1))
        mad_v = float(entry.get("total_mad") or 0.0)
        val = float(entry.get("count") or 0) if use_cnt else mad_v
        bx = chart_x0 + i * slot_w + 2.0
        bw = max(4.0, slot_w - 4.0)
        cx = bx + bw / 2.0
        is_peak = peak_month is not None and int(peak_month) == m_num and val > 0
        bar_col = _AMBER_MAIN if is_peak else _TEAL_MAIN
        if val > 0 and max_val > 0:
            bh = max(4.0, (val / max_val) * max_bar_h)
            d.add(Rect(bx, base_y, bw, bh, fillColor=bar_col, strokeWidth=0))
            cnt_n = int(entry.get("count") or 0)
            if cnt_n > 0:
                d.add(String(cx, base_y + bh + 2.2, str(cnt_n), fontName=_pd._FONT_BOLD, fontSize=6.0, fillColor=_pd.INK, textAnchor="middle"))
            if show_base_val and mad_v > 0:
                v_txt = _fmt_bar_mad(mad_v)
                d.add(String(cx, 17.0, v_txt, fontName=_pd._FONT_BOLD, fontSize=5.2, fillColor=_AMBER_MAIN if is_peak else _TEAL_MAIN, textAnchor="middle"))
        elif show_base_val:
            d.add(String(cx, 17.0, "—", fontName=_pd._FONT_REGULAR, fontSize=5.0, fillColor=_pd.BORDER_SOFT, textAnchor="middle"))

        lbl = _FR_MONTHS[(m_num - 1) % 12]
        d.add(String(cx, 8.0, lbl, fontName=_pd._FONT_REGULAR, fontSize=5.6, fillColor=_SLATE_MUTED, textAnchor="middle"))
    return d


def build_radar_entity_pdf_bytes(
    *,
    entity_type: str,
    entity_name: str,
    profile_data: Dict[str, Any],
    year: Optional[int] = None,
) -> bytes:
    """Renders a structured 2-page A4 Intelligence Brief for a Competitor ('company') or Buyer ('buyer')."""
    _pd._init_fonts()
    font_reg = _pd._FONT_REGULAR
    font_bold = _pd._FONT_BOLD

    m = build_competitor_brief_model(
        entity_type=entity_type,
        entity_name=entity_name,
        profile_data=profile_data,
        year=year,
    )
    is_buyer = m["is_buyer"]
    accent_dark = _pd.EMERALD_DARK if is_buyer else _pd.INDIGO_DARK
    accent_bg = _pd.EMERALD_BG if is_buyer else _pd.INDIGO_BG
    badge_label = "BRIEF ACHETEUR PUBLIC 360°" if is_buyer else "BRIEF CONCURRENTIEL 360°"

    buf = io.BytesIO()
    page_w, page_h = A4
    margin_x = 12 * mm
    usable_w = page_w - 2 * margin_x

    s_title = ParagraphStyle("rd_title", fontName=font_bold, fontSize=13, leading=16, textColor=_pd.INK)
    s_sub = ParagraphStyle("rd_sub", fontName=font_reg, fontSize=7.5, leading=10, textColor=_SLATE_MID)
    s_h2 = ParagraphStyle("rd_h2", fontName=font_bold, fontSize=9.5, leading=12, textColor=accent_dark, spaceBefore=3, spaceAfter=2)
    s_cell = ParagraphStyle("rd_cell", fontName=font_reg, fontSize=7.5, leading=10, textColor=_pd.INK)
    s_cell_bold = ParagraphStyle("rd_cell_b", fontName=font_bold, fontSize=7.5, leading=10, textColor=_pd.INK)
    s_cell_muted = ParagraphStyle("rd_cell_m", fontName=font_reg, fontSize=7.0, leading=9.5, textColor=_SLATE_MID)
    s_cell_right = ParagraphStyle("rd_cell_r", fontName=font_bold, fontSize=7.5, leading=10, textColor=_pd.INK, alignment=TA_RIGHT)
    s_th = ParagraphStyle("rd_th", fontName=font_bold, fontSize=7.0, leading=9.5, textColor=_SLATE_MID)
    s_th_r = ParagraphStyle("rd_th_r", fontName=font_bold, fontSize=7.0, leading=9.5, textColor=_SLATE_MID, alignment=TA_RIGHT)

    generated_str = datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M UTC")

    def _on_page(canvas_obj, doc_obj):
        canvas_obj.saveState()
        canvas_obj.setFont(font_reg, 7.0)
        canvas_obj.setFillColor(_SLATE_MUTED)
        canvas_obj.drawString(margin_x, 8 * mm, f"Mostachar · {badge_label} · {entity_name[:48]} · Périmètre : {m['scope_label']} ({m['year_label']})")
        canvas_obj.drawRightString(page_w - margin_x, 8 * mm, f"Source : marchespublics.gov.ma · Généré le {generated_str} · Page {doc_obj.page}")
        canvas_obj.restoreState()

    doc = BaseDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=margin_x,
        rightMargin=margin_x,
        topMargin=11 * mm,
        bottomMargin=13 * mm,
        title=f"{badge_label} - {entity_name}",
    )
    frame = Frame(margin_x, 13 * mm, usable_w, page_h - 24 * mm, id="main")
    doc.addPageTemplates([PageTemplate(id="radar_a4", frames=[frame], onPage=_on_page)])

    story: List[Any] = []

    # =========================================================================
    # PAGE 1: EXECUTIVE BRIEF (30-60s BEFORE-SALES DECISION)
    # =========================================================================
    banner = Table(
        [[
            Paragraph(
                f"<font size='7.5' color='#475569'><b>{escape(badge_label)} · {escape(m['scope_label'])} · Période : {escape(m['year_label'])}</b></font><br/>"
                f"<b>{escape(entity_name)}</b><br/>"
                f"<font size='7.5' color='#334155'>{escape(m['sample_conf_label'])} · Base : {escape(m['dt_basis'])} · Données : {escape(str(m['dt_as_of'] or generated_str)[:16])}</font>",
                s_title,
            )
        ]],
        colWidths=[usable_w],
    )
    banner.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), accent_bg),
        ("BOX", (0, 0), (-1, -1), 0.75, accent_dark),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.append(banner)
    story.append(Spacer(1, 2.5 * mm))

    # 5 Executive KPI Cards (corrected metric names, strictly observed amounts vs counts)
    vol_lbl = "Budget TTC cumulé" if is_buyer else "Montant TTC cumulé"
    vol_val = _fmt_mad(m["tot_vol"]) if m["tot_vol"] > 0 else f"{m['tot_cnt']} marché(s)"
    med_lbl = "Montant médian TTC"
    med_val = _fmt_mad(m["med_amt"]) if m["med_amt"] > 0 else "N/P"
    med_sub = (
        f"IQR : {_fmt_compact_mad(m['p25_amt'])} – {_fmt_compact_mad(m['p75_amt'])}"
        + (f" · Moy. {m['skew_ratio']}× méd." if (m["skew_ratio"] and m["skew_ratio"] >= 1.5) else "")
        if m["pc_sample"] > 0 else "Montants non publiés"
    )
    comp_lbl = "Moy. devis / marché"
    comp_val = f"{m['avg_devis']} devis" if m["avg_devis"] else "N/C"
    comp_sub = f"{m['high_comp_pct']}% ≥5 devis · {m['single_pct']}% mono" if m["d_n"] > 0 else "Devis non publiés"
    conc_lbl = "Concentration valeur"
    conc_val = f"Top 1 : {m['top1_pct']:.1f}%"
    conc_sub = f"Top 2 : {m['top2_pct']:.1f}% · Top 3 : {m['top3_pct']:.1f}%"
    port_lbl = "Portefeuille & Récurrence"
    port_val = f"{m['partner_count']} {'titulaire(s)' if is_buyer else 'acheteur(s)'}"
    port_sub = f"{'0 récurrent observé' if m['repeat_cnt'] == 0 else f'{m['repeat_cnt']} récurrent(s)'} · {m['wins_90d']} / 90j"

    kpi_cells = [
        (vol_lbl, vol_val, f"{m['bdc_cnt']} BDC · {m['ao_cnt']} AO · {m['priced_cnt']}/{m['tot_cnt']} chiffrés"),
        (med_lbl, med_val, med_sub),
        (comp_lbl, comp_val, comp_sub),
        (conc_lbl, conc_val, conc_sub),
        (port_lbl, port_val, port_sub),
    ]
    kpi_tbl = Table(
        [[
            Paragraph(
                f"<font size='6.3' color='#64748b'><b>{escape(lbl.upper())}</b></font><br/>"
                f"<font size='9.0' color='#0f172a'><b>{escape(val)}</b></font><br/>"
                f"<font size='6.3' color='#475569'>{escape(sub)}</font>",
                s_cell,
            )
            for lbl, val, sub in kpi_cells
        ]],
        colWidths=[usable_w / 5.0] * 5,
    )
    kpi_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), _SLATE_BG),
        ("GRID", (0, 0), (-1, -1), 0.45, _pd.BORDER_SOFT),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 4.5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4.5),
    ]))
    story.append(kpi_tbl)
    story.append(Spacer(1, 2.5 * mm))

    # 3 Crossed Executive Verdicts
    story.append(_section_heading("Verdicts exécutifs", s_h2, "synthèse croisée des signaux observés"))
    v_tbl = Table(
        [[
            Paragraph(
                f"<font size='6.6' color='#3730a3'><b>{escape(v_k)}</b></font> "
                f"<font size='6.0' color='#64748b'>[{escape(v_tag)}]</font><br/>"
                f"<font size='8.0' color='#0f172a'><b>{escape(v_head)}</b></font><br/>"
                f"<font size='6.8' color='#475569'>{escape(v_det)}</font>",
                s_cell,
            )
            for v_k, v_head, v_det, v_tag in m["verdicts"]
        ]],
        colWidths=[usable_w / 3.0] * 3,
    )
    v_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.45, _pd.BORDER_SUBTLE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 4.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(v_tbl)
    story.append(Spacer(1, 2.5 * mm))

    # 3 Vector Charts over 2 balanced rows on Page 1:
    # Row 1: Ticket Distribution (38%) | Monthly Cadence (62%, wide enough for count + DH values)
    # Row 2: Full-width Pareto Concentration (full entity names without clipping)
    story.append(_section_heading("Empreinte commerciale", s_h2, f"{m['tot_cnt']} attribution(s) · {m['year_label']}"))
    gap_w = 2.5 * mm
    cw_ticket = (usable_w - gap_w) * 0.38
    cw_month = (usable_w - gap_w) * 0.62
    ch_row1 = 122.0
    row1_tbl = Table(
        [[
            _chart_ticket_distribution(m["ticket_distribution"], m["avg_amt"], m["med_amt"], cw_ticket, ch_row1),
            _chart_monthly(m["months"], m["peak_month"], m["q4_cnt_pct"], m["q4_mad_pct"], cw_month, ch_row1),
        ]],
        colWidths=[cw_ticket, cw_month],
        spaceBefore=1,
    )
    row1_tbl.setStyle(TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 1),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(row1_tbl)
    story.append(Spacer(1, 2.0 * mm))
    pareto_cnt = min(5, max(1, len(m["partners"])))
    ch_pareto = 136.0 if pareto_cnt >= 4 else (96.0 + pareto_cnt * 10.0)
    story.append(_chart_pareto(m["partners"], is_buyer, m["tot_vol"], usable_w, ch_pareto))
    story.append(Spacer(1, 2.5 * mm))

    # Competitive Posture Matrix + Strategy Actions side-by-side / stacked compactly
    story.append(_section_heading("Posture concurrentielle & Actions avant-vente", s_h2))
    post_rows = [[_p("Dimension", s_th), _p("Évaluation factuelle", s_th), _p("Preuve", s_th)]]
    for dim_lbl, val_txt, ev_tag in m["posture_rows"]:
        tag_col = "#065f46" if ev_tag == "CONSTATÉ" else ("#b45309" if ev_tag == "INFÉRÉ" else "#64748b")
        post_rows.append([
            _p(dim_lbl, s_cell_bold),
            _p(val_txt, s_cell),
            Paragraph(f"<font size='6.5' color='{tag_col}'><b>{escape(ev_tag)}</b></font>", s_cell),
        ])
    post_tbl = Table(post_rows, colWidths=[usable_w * 0.25, usable_w * 0.59, usable_w * 0.16])
    post_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), _pd.FILL_HEADER),
        ("GRID", (0, 0), (-1, -1), 0.35, _pd.BORDER_SOFT),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(post_tbl)
    story.append(Spacer(1, 2.0 * mm))

    act_tbl = Table(
        [[Paragraph(
            f"<font size='7.2' color='#0f172a'><b>Implications stratégiques recommandées :</b></font><br/>"
            + "<br/>".join(f"<font size='7.1' color='#334155'>{escape(a)}</font>" for a in m["actions"]),
            s_cell,
        )]],
        colWidths=[usable_w],
    )
    act_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), _BLUE_BG),
        ("BOX", (0, 0), (-1, -1), 0.5, _BLUE_MAIN),
        ("TOPPADDING", (0, 0), (-1, -1), 4.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(act_tbl)

    # =========================================================================
    # PAGE 2: EVIDENCE REGISTER, PRODUCT FAMILIES, RIVALS & METHODOLOGY
    # =========================================================================
    story.append(PageBreak())

    # 1. Chronological Contract Register
    story.append(_section_heading(
        f"Registre chronologique des attributions ({len(m['contracts'])} observée(s))",
        s_h2,
        "du plus récent au plus ancien",
    ))
    if m["contracts"]:
        c_rows = [[
            _p("Date / Réf.", s_th),
            _p("Titulaire" if is_buyer else "Acheteur public", s_th),
            _p("Objet & Famille observée", s_th),
            _p("Devis", s_th_r),
            _p("Montant TTC", s_th_r),
        ]]
        for c in m["contracts"][:35]:
            other_party = (c.get("winner_name") if is_buyer else c.get("buyer")) or "—"
            fam_tag = c.get("product_family") or c.get("nature") or ""
            obj_txt = (c.get("title") or "—")[:88]
            if fam_tag:
                obj_txt = f"{obj_txt} [{fam_tag}]"
            dev_v = c.get("devis_count")
            c_rows.append([
                _p(f"{c.get('awarded_at') or '—'} · {c.get('reference') or ''}", s_cell_muted),
                _p(other_party[:38], s_cell),
                _p(obj_txt, s_cell),
                _p(str(dev_v) if dev_v else "—", s_cell_right),
                _p(_fmt_contract_amt(c.get("amount_ttc"), c.get("estimation_mad")), s_cell_right),
            ])
        c_tbl = Table(c_rows, colWidths=[usable_w * 0.16, usable_w * 0.21, usable_w * 0.42, usable_w * 0.06, usable_w * 0.15], repeatRows=1)
        c_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), _pd.FILL_HEADER),
            ("GRID", (0, 0), (-1, -1), 0.35, _pd.BORDER_SOFT),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 2.0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.0),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(c_tbl)
    else:
        story.append(_p("Aucune attribution enregistrée sur ce périmètre.", s_sub))
    story.append(Spacer(1, 2.0 * mm))

    # 2. Product-Family Breakdown (evidence extracted from titles)
    if m["families"]:
        story.append(_section_heading("Spécialisation par famille d'objets", s_h2, "extraction déterministe depuis les libellés"))
        f_rows = [[_p("Famille observée", s_th), _p("Marchés", s_th_r), _p("Volume TTC", s_th_r), _p("Ticket moy.", s_th_r), _p("Preuve", s_th)]]
        for fam in m["families"][:6]:
            f_rows.append([
                _p(fam.get("family") or "—", s_cell_bold),
                _p(str(fam.get("count") or 0), s_cell_right),
                _p(_fmt_mad(fam.get("total_mad")), s_cell_right),
                _p(_fmt_mad(fam.get("avg_mad")) if float(fam.get("avg_mad") or 0) > 0 else "N/P", s_cell_right),
                _p(fam.get("evidence_status") or "CONSTATÉ", s_cell_muted),
            ])
        f_tbl = Table(f_rows, colWidths=[usable_w * 0.36, usable_w * 0.12, usable_w * 0.18, usable_w * 0.17, usable_w * 0.17], repeatRows=1)
        f_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), _pd.FILL_HEADER),
            ("GRID", (0, 0), (-1, -1), 0.35, _pd.BORDER_SOFT),
            ("TOPPADDING", (0, 0), (-1, -1), 2.0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.0),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ]))
        story.append(f_tbl)
        story.append(Spacer(1, 2.0 * mm))

    # 3. Competitors Observed on Shared Buyers (Company) or Top Winners / Art. 91 (Buyer)
    if not is_buyer:
        story.append(_section_heading(
            "Concurrents observés sur les mêmes acheteurs",
            s_h2,
            "co-lauréats chez les mêmes acheteurs (soumissions perdantes non publiées sur le portail)",
        ))
        if m["rivals"]:
            r_rows = [[_p("Entreprise", s_th), _p("Gains chez ces acheteurs", s_th_r), _p("Même secteur", s_th_r), _p("Volume TTC", s_th_r), _p("Prix face-à-face", s_th)]]
            for rv in m["rivals"][:6]:
                r_rows.append([
                    _p((rv.get("winner_name") or "—")[:45], s_cell_bold),
                    _p(str(rv.get("wins_count") or 0), s_cell_right),
                    _p(str(rv.get("same_sector_wins") or 0), s_cell_right),
                    _p(_fmt_mad(rv.get("total_mad")), s_cell_right),
                    _p("NON PUBLIÉ", s_cell_muted),
                ])
            r_tbl = Table(r_rows, colWidths=[usable_w * 0.36, usable_w * 0.16, usable_w * 0.13, usable_w * 0.18, usable_w * 0.17], repeatRows=1)
            r_tbl.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), _pd.FILL_HEADER),
                ("GRID", (0, 0), (-1, -1), 0.35, _pd.BORDER_SOFT),
                ("TOPPADDING", (0, 0), (-1, -1), 2.0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2.0),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ]))
            story.append(r_tbl)
        else:
            story.append(_p("Aucun autre attributaire observé chez ces acheteurs sur le périmètre filtré.", s_sub))
        story.append(Spacer(1, 2.0 * mm))

    # 4. Methodology, Limitations & Traceability
    story.append(_section_heading("Méthodologie, limites et traçabilité", s_h2))
    meth_rows = [
        [_p("Élément", s_th), _p("Source & règle de calcul", s_th), _p("Statut", s_th)],
        [_p("Montants & médiane", s_cell_bold), _p(f"Sommes en DH TTC sur {m['priced_cnt']}/{m['tot_cnt']} attributions chiffrées ; médiane et quartiles P25–P75 hors estimations MO (ne représente pas un CA comptable ni un prix unitaire).", s_cell_muted), _p("CONSTATÉ", s_cell)],
        [_p("Devis reçus", s_cell_bold), _p("Champ portail devis_received_count sur les marchés attribués au titulaire. Ne mesure ni les offres non retenues ni le niveau de prix soumis.", s_cell_muted), _p("CONSTATÉ" if m["d_n"] else "NON ÉVALUABLE", s_cell)],
        [_p("Concentration & récurrence", s_cell_bold), _p("Part des 1, 2 et 3 premiers acheteurs/titulaires en DH TTC sur la fenêtre. Récurrence = ≥2 attributions sur le même acheteur.", s_cell_muted), _p("CONSTATÉ", s_cell)],
        [_p("Légende des preuves", s_cell_bold), _p("CONSTATÉ : issu directement d'un avis publié · INFÉRÉ : calculé/classifié depuis les objets · NON ÉVALUABLE : donnée absente ou échantillon insuffisant.", s_cell_muted), _p("NORME", s_cell)],
    ]
    meth_tbl = Table(meth_rows, colWidths=[usable_w * 0.22, usable_w * 0.64, usable_w * 0.14])
    meth_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), _pd.FILL_HEADER),
        ("GRID", (0, 0), (-1, -1), 0.35, _pd.BORDER_SOFT),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 2.0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.0),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(meth_tbl)

    doc.build(story)
    return buf.getvalue()
