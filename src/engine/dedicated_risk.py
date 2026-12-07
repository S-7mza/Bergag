"""
5-Pillar Forensic Rigging & Pre-Assigned Tender Engine ("Marché Orienté").

Combines five independent forensic pillars into a 0-100 risk score:
1. Buyer Capture & Binomial Surprise (0-35 pts): Real BDC winner dominance
   from `awards` (excluding AO placeholders) & 1-devis frequency.
2. Effective Moroccan Business-Hours Window (0-30 pts): Mon-Fri 08:30-16:30
   actual working hours between publication and deadline, plus after-hours
   and evening-deadline anomalies.
3. Spec Opacity & Cross-Domain "Poison-Pill" Bundling (0-25 pts): Opaque
   specs without attachments or unrelated multi-trade bundles.
4. Same-Day Split-Tender Burst / Saucissonnage (0-15 pts): Same buyer
   publishing >= 4 tenders on the same day.
5. Explicit Regularization & Lock-in Terms (0-35 pts): Retroactive wording,
   already-acquired hardware, exclusivity, or incumbent clauses.
"""

import math
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.tender import Award, Buyer, Tender

_BUYER_STATS_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_BUYER_STATS_TTL_SECONDS = 600.0

_LOCKIN_REGEX = re.compile(
    r"(?:à\s+titre\s+de\s+r[eé]gularisation"
    r"|pour\s+r[eé]gularisation"
    r"|r[eé]gularisation\s+(?:de\s+la\s+situation|des\s+(?:prestations|travaux|frais|factures|d[eé]penses)|d['’]une\s+d[eé]pense)"
    r"|d[eé]j[aà]\s+(?:ex[eé]cut[eé]|effectu[eé]|r[eé]alis[eé]|livr[eé]|fourni|acqui[se]?)\s*(?:et\s+inventori[eé])?"
    r"|fournisseur\s+unique"
    r"|prestataire\s+unique"
    r"|exclusivit[eé]"
    r"|titulaire\s+(?:du\s+march[eé]|actuel))",
    re.IGNORECASE,
)

_SPECIFIC_LOCK_REGEX = re.compile(
    r"(?:immatricul[eé]e?\s+(?:sous)?|matricule\s*[:n°]|n[°o]\s*de\s*s[eé]rie|compatibilit[eé]\s+avec\s+l['’]existant|livraison\s+sous\s+24\s*h)",
    re.IGNORECASE,
)

_DOMAIN_CLUSTERS: List[Tuple[str, re.Pattern]] = [
    ("IT/Print", re.compile(r"\b(?:ordinateur|pc\s+portable|imprimante|toner|serveur|switch|logiciel|photocopieur)\b", re.I)),
    ("BTP/Travaux", re.compile(r"\b(?:peinture|ma[cç]onnerie|carrelage|b[eé]ton|goudron|menuiserie|travaux\s+d['’]am[eé]nagement)\b", re.I)),
    ("Auto/Engins", re.compile(r"\b(?:pneu|vidange|pi[eè]ces\s+de\s+rechange|lubrifiant|batterie\s+auto|v[eé]hicule)\b", re.I)),
    ("Traiteur/Événement", re.compile(r"\b(?:restauration|pause[- ]caf[eé]|traiteur|buffet|sonorisation|banderole)\b", re.I)),
    ("CVC/Plomberie", re.compile(r"\b(?:climatiseur|split\s+system|plomberie|sanitaire|groupe\s+[eé]lectrog[eè]ne)\b", re.I)),
    ("Textile/Habillement", re.compile(r"\b(?:habillement|tenue\s+de\s+travail|uniforme|chaussures\s+de\s+s[eé]curit[eé]|blouse)\b", re.I)),
    ("Médical/Labo", re.compile(r"\b(?:r[eé]actif|[eé]chographe|automate|m[eé]dicament|chirurgi|dispositif\s+m[eé]dical)\b", re.I)),
]


def parse_dt_flexible(val: Any) -> Optional[datetime]:
    if isinstance(val, datetime):
        return val
    if not val or not isinstance(val, str):
        return None
    s = val.strip()
    for fmt in ("%d/%m/%Y %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def compute_business_hours(pub_dt: datetime, dl_dt: datetime) -> float:
    """
    Computes actual Moroccan administrative working hours (Mon-Fri 08:30-16:30)
    between `pub_dt` and `dl_dt`.
    """
    if (pub_dt.tzinfo is None) != (dl_dt.tzinfo is None):
        start = pub_dt.replace(tzinfo=None)
        end = dl_dt.replace(tzinfo=None)
    else:
        start, end = pub_dt, dl_dt

    if end <= start:
        return 0.0

    # Cap loop to avoid unnecessary work on multi-year AO deadlines
    if (end - start).days > 45:
        return float((end - start).days * 6)

    total_sec = 0.0
    cur_date = start.date()
    end_date = end.date()
    while cur_date <= end_date:
        if cur_date.weekday() < 5:  # Mon..Fri
            work_start = datetime(cur_date.year, cur_date.month, cur_date.day, 8, 30, tzinfo=start.tzinfo)
            work_end = datetime(cur_date.year, cur_date.month, cur_date.day, 16, 30, tzinfo=start.tzinfo)
            overlap_start = max(start, work_start)
            overlap_end = min(end, work_end)
            if overlap_end > overlap_start:
                total_sec += (overlap_end - overlap_start).total_seconds()
        cur_date += timedelta(days=1)

    return round(total_sec / 3600.0, 1)


def evaluate_dedicated_risk(
    *,
    source_type: str,
    published_at: Any,
    deadline_at: Any,
    title: str = "",
    items_text: str = "",
    line_item_count: Optional[int] = None,
    attachment_available: Optional[bool] = None,
    same_day_count: int = 0,
    buyer_stats: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Computes the 5-pillar forensic score (0-100).
    Returns None when score < 25 so clean tenders stay uncluttered.
    """
    p_capture = 0
    p_timing = 0
    p_spec = 0
    p_burst = 0
    p_lockin = 0
    reasons: List[str] = []
    short_tag: Optional[str] = None
    dominant_winner: Optional[Dict[str, Any]] = None
    biz_hours_val: Optional[float] = None

    # --- Pillar 1: Buyer Capture & Binomial Surprise (0-35) ---
    if buyer_stats:
        tot_aw = int(buyer_stats.get("total_awards") or 0)
        top_w = str(buyer_stats.get("top_winner_name") or "")
        top_wins = int(buyer_stats.get("top_winner_wins") or 0)
        avg_dev = float(buyer_stats.get("avg_devis") or 0.0)
        share = float(buyer_stats.get("top_winner_share") or 0.0)
        z_score = float(buyer_stats.get("z_score") or 0.0)

        if tot_aw >= 5 and top_w and share >= 0.40:
            dominant_winner = {
                "name": top_w,
                "wins": top_wins,
                "total": tot_aw,
                "share_pct": round(share * 100, 1),
                "avg_devis": round(avg_dev, 1),
                "z_score": round(z_score, 1),
            }
            if share >= 0.70 or (share >= 0.55 and z_score >= 6.0):
                p_capture = 40
            elif share >= 0.50 or (share >= 0.40 and z_score >= 4.0):
                p_capture = 32
            elif tot_aw >= 8:
                p_capture = 22

            if p_capture > 0:
                dev_note = f" (moy. {avg_dev:.1f} devis)" if avg_dev > 0 else ""
                reasons.append(f"Acheteur captif : {top_w} gagne {round(share*100)}% ({top_wins}/{tot_aw}){dev_note}")
                short_tag = f"Captif {round(share*100)}%"

        # Historical 1-devis signal
        tot_dev = int(buyer_stats.get("total_with_devis") or 0)
        single_dev = int(buyer_stats.get("single_devis_count") or 0)
        if tot_dev >= 3:
            rate_1 = single_dev / tot_dev
            pct_1 = int(round(rate_1 * 100))
            if rate_1 >= 0.60:
                p_capture = max(p_capture, 36)
                reasons.append(f"{pct_1}% des BDC à 1 devis ({single_dev}/{tot_dev})")
                short_tag = short_tag or "1-devis fréquent"
            elif tot_dev >= 5 and rate_1 >= 0.45:
                p_capture = max(p_capture, 18)
                reasons.append(f"{pct_1}% à 1 devis ({single_dev}/{tot_dev})")

    # --- Pillar 2: Effective Working Hours & Timing Trap (0-30) ---
    pub_dt = parse_dt_flexible(published_at)
    dl_dt = parse_dt_flexible(deadline_at)
    stype = (source_type or "bdc").lower()

    if pub_dt and dl_dt:
        if (pub_dt.tzinfo is None) != (dl_dt.tzinfo is None):
            pub_cmp = pub_dt.replace(tzinfo=None)
            dl_cmp = dl_dt.replace(tzinfo=None)
        else:
            pub_cmp, dl_cmp = pub_dt, dl_dt

        window_hours = (dl_cmp - pub_cmp).total_seconds() / 3600.0
        biz_hours_val = compute_business_hours(pub_cmp, dl_cmp)

        if stype == "bdc" and window_hours > 0:
            if window_hours <= 24.5:
                p_timing += 30
                reasons.append(f"Fenêtre critique ≤ 24h ({window_hours:.0f}h)")
                short_tag = short_tag or "Fenêtre ≤24h"
            elif window_hours <= 48.5:
                p_timing += 22
                reasons.append(f"Fenêtre légale min. 48h ({window_hours:.0f}h)")
                short_tag = short_tag or "Fenêtre 48h"

            if pub_cmp.hour >= 18 or pub_cmp.hour < 7 or pub_cmp.weekday() >= 5:
                if p_timing > 0 or window_hours <= 72:
                    p_timing += 6
                    reasons.append(f"Publié hors horaires ({pub_cmp.strftime('%H:%M')})")
            if dl_cmp.hour >= 18 and p_timing > 0:
                p_timing += 4
                reasons.append(f"Clôture tardive ({dl_cmp.strftime('%H:%M')})")

        elif stype == "ao" and 0 < window_hours <= 168.0:
            p_timing += 20
            reasons.append(f"AO fenêtre courte ({int(round(window_hours / 24.0))}j)")
            short_tag = short_tag or f"AO {int(round(window_hours / 24.0))}j"
            if pub_cmp.hour >= 18 or pub_cmp.weekday() >= 5:
                p_timing += 6
                reasons.append(f"Publié hors horaires ({pub_cmp.strftime('%H:%M')})")

        p_timing = min(30, p_timing)

    # --- Pillar 3: Spec Opacity & Cross-Domain Poison-Pill Bundling (0-25) ---
    blob = f"{title or ''} {items_text or ''}".strip()
    if items_text:
        matched_domains = [name for name, pat in _DOMAIN_CLUSTERS if pat.search(items_text)]
        if len(matched_domains) >= 3:
            p_spec += 18
            reasons.append(f"Lot hétérogène multi-métiers ({', '.join(matched_domains[:3])})")
            short_tag = short_tag or "Lot multi-métiers"

        if attachment_available is False and (line_item_count or 0) in (1, 2):
            avg_chars = len(items_text.strip()) / max(1, int(line_item_count or 1))
            if avg_chars < 28:
                p_spec += 12
                reasons.append("Libellé minimaliste sans PJ technique")

    if blob and _SPECIFIC_LOCK_REGEX.search(blob):
        p_spec += 12
        reasons.append("Référence matériel / matricule spécifique")

    p_spec = min(25, p_spec)

    # --- Pillar 4: Same-Day Split-Tender Burst (0-15) ---
    if same_day_count >= 6:
        p_burst = 15
        reasons.append(f"Rafale acheteur : {same_day_count} BDC publiés le même jour")
    elif same_day_count >= 4:
        p_burst = 10
        reasons.append(f"Fractionnement possible ({same_day_count} BDC/jour)")

    # --- Pillar 5: Explicit Regularization / Retroactive Lock-in (0-60) ---
    if blob and _LOCKIN_REGEX.search(blob):
        p_lockin = 60
        reasons.append("Mention régularisation / équipement ou prestataire imposé")
        short_tag = short_tag or "Clause verrouillée"

    total_score = min(100, p_capture + p_timing + p_spec + p_burst + p_lockin)

    if total_score < 30 or not reasons:
        return None

    level = "high" if total_score >= 60 else "watch"
    label = f"Orienté probable ({total_score}%)" if level == "high" else (short_tag or f"Vigilance ({total_score}%)")

    return {
        "level": level,
        "score": total_score,
        "label": label,
        "reasons": reasons,
        "business_hours": biz_hours_val,
        "dominant_winner": dominant_winner,
        "pillars": {
            "buyer_capture": p_capture,
            "business_hours": p_timing,
            "spec_structure": p_spec,
            "burst_split": p_burst,
            "lockin_terms": p_lockin,
        },
    }


async def fetch_buyer_integrity_map(
    session: AsyncSession,
    buyer_names: Sequence[str],
) -> Dict[str, Dict[str, Any]]:
    """
    Batch-loads historical buyer integrity metrics (winner concentration, Binomial Z-score,
    1-devis frequency) from `awards`, excluding AO placeholder records. Cached per buyer.
    """
    now_mono = time.monotonic()
    unique_names = sorted({n.strip() for n in buyer_names if n and n.strip()})
    if not unique_names:
        return {}

    result: Dict[str, Dict[str, Any]] = {}
    missing: List[str] = []

    for name in unique_names:
        cached = _BUYER_STATS_CACHE.get(name)
        if cached and (now_mono - cached[0]) < _BUYER_STATS_TTL_SECONDS:
            result[name] = cached[1]
        else:
            missing.append(name)

    if not missing:
        return result

    try:
        # 1. Per-buyer overall + 1-devis counts on real BDC awards
        tot_stmt = (
            select(
                Award.buyer_name_raw,
                func.count(Award.id).label("total_awards"),
                func.avg(Award.devis_received_count).label("avg_devis"),
                func.count(Award.devis_received_count).label("total_with_devis"),
                func.sum(
                    case((Award.devis_received_count <= 1, 1), else_=0)
                ).label("single_devis_count"),
            )
            .where(
                Award.buyer_name_raw.in_(missing),
                Award.amount_ttc > 0,
                Award.status == "Attribué",
                Award.winner_name.is_not(None),
                Award.winner_name != "",
                ~Award.winner_name.ilike("%Voir Avis AO%"),
            )
            .group_by(Award.buyer_name_raw)
        )
        tot_res = await session.execute(tot_stmt)
        per_buyer: Dict[str, Dict[str, Any]] = {}
        for row in tot_res.all():
            per_buyer[row[0]] = {
                "total_awards": int(row[1] or 0),
                "avg_devis": float(row[2] or 0.0),
                "total_with_devis": int(row[3] or 0),
                "single_devis_count": int(row[4] or 0),
            }

        # 2. Top winner per buyer among missing
        win_stmt = (
            select(
                Award.buyer_name_raw,
                Award.winner_name,
                func.count(Award.id).label("wins"),
            )
            .where(
                Award.buyer_name_raw.in_(missing),
                Award.amount_ttc > 0,
                Award.status == "Attribué",
                Award.winner_name.is_not(None),
                Award.winner_name != "",
                ~Award.winner_name.ilike("%Voir Avis AO%"),
            )
            .group_by(Award.buyer_name_raw, Award.winner_name)
        )
        win_res = await session.execute(win_stmt)
        top_map: Dict[str, Tuple[str, int]] = {}
        for bname, wname, wins in win_res.all():
            w_cnt = int(wins or 0)
            prev = top_map.get(bname)
            if prev is None or w_cnt > prev[1]:
                top_map[bname] = (wname, w_cnt)

        for name in missing:
            base = per_buyer.get(name, {
                "total_awards": 0,
                "avg_devis": 0.0,
                "total_with_devis": 0,
                "single_devis_count": 0,
            })
            top_w, top_cnt = top_map.get(name, ("", 0))
            tot_aw = base["total_awards"]
            avg_dev = base["avg_devis"]
            share = (top_cnt / tot_aw) if tot_aw > 0 else 0.0

            # Binomial Z-score against random win rate 1 / avg_devis
            z_score = 0.0
            if tot_aw >= 5 and top_cnt > 0:
                p_exp = 1.0 / max(avg_dev if avg_dev > 1.5 else 3.0, 2.0)
                std = math.sqrt(tot_aw * p_exp * (1.0 - p_exp))
                if std > 0:
                    z_score = (top_cnt - tot_aw * p_exp) / std

            entry = {
                **base,
                "top_winner_name": top_w,
                "top_winner_wins": top_cnt,
                "top_winner_share": share,
                "z_score": z_score,
            }
            _BUYER_STATS_CACHE[name] = (now_mono, entry)
            result[name] = entry
    except Exception:
        pass

    return result


# Backward-compatible alias
fetch_buyer_single_devis_stats = fetch_buyer_integrity_map


async def fetch_same_day_burst_counts(
    session: AsyncSession,
    portal_ids: Sequence[int],
) -> Dict[int, int]:
    """
    Returns {portal_id: same_buyer_same_day_count} for active BDCs,
    scoped strictly to the buyers & publication dates of `portal_ids`.
    """
    if not portal_ids:
        return {}
    try:
        target_rows = (
            await session.execute(
                select(
                    Tender.portal_id,
                    Tender.buyer_id,
                    func.date(Tender.published_at).label("pub_day"),
                ).where(
                    Tender.portal_id.in_(list(portal_ids)),
                    Tender.source_type == "bdc",
                )
            )
        ).all()
        if not target_rows:
            return {}

        buyer_ids = list({r[1] for r in target_rows if r[1] is not None})
        pub_days = [r[2] for r in target_rows if r[2] is not None]
        if not buyer_ids or not pub_days:
            return {}

        min_day = min(pub_days)
        max_day = max(pub_days)
        counts_stmt = (
            select(
                Tender.buyer_id,
                func.date(Tender.published_at).label("pub_day"),
                func.count(Tender.portal_id).label("cnt"),
            )
            .where(
                Tender.source_type == "bdc",
                Tender.buyer_id.in_(buyer_ids),
                func.date(Tender.published_at) >= min_day,
                func.date(Tender.published_at) <= max_day,
            )
            .group_by(Tender.buyer_id, func.date(Tender.published_at))
        )
        counts_res = await session.execute(counts_stmt)
        pair_counts = {(r[0], str(r[1])): int(r[2] or 0) for r in counts_res.all()}
        return {
            int(pid): pair_counts.get((bid, str(pday)), 0)
            for pid, bid, pday in target_rows
        }
    except Exception:
        return {}


async def attach_dedicated_risk_to_items(
    session: AsyncSession,
    items: Sequence[Any],
) -> None:
    """Enriches a sequence of TenderFeedItem objects in-place with all 5 forensic pillars."""
    if not items:
        return
    buyer_names = [getattr(it, "buyer_name", "") for it in items]
    portal_ids = [int(getattr(it, "portal_id", 0)) for it in items if getattr(it, "portal_id", None)]

    stats_map = await fetch_buyer_integrity_map(session, buyer_names)
    burst_map = await fetch_same_day_burst_counts(session, portal_ids)

    for it in items:
        bname = getattr(it, "buyer_name", "")
        pid = int(getattr(it, "portal_id", 0) or 0)
        it.dedicated_risk = evaluate_dedicated_risk(
            source_type=getattr(it, "source_type", "bdc"),
            published_at=getattr(it, "published_at", None),
            deadline_at=getattr(it, "deadline_at", None),
            title=getattr(it, "title", ""),
            line_item_count=getattr(it, "line_item_count", None),
            same_day_count=burst_map.get(pid, 0),
            buyer_stats=stats_map.get(bname),
        )
