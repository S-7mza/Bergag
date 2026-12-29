import os
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
from sqlalchemy import select, or_
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from src.engine.ai_diagnostician import AIAvisDiagnostician, AIMatchingDiagnosis
from src.models.tender import Tender

logger = logging.getLogger(__name__)

LEDGER_PATH = Path("data/ai_diagnoses_ledger.json")

class AIAvisMatchingAgent:
    """
    Autonomous AI Agent that iterates notice-after-notice ('avis après avis'),
    inspects the full tender text, specifications, and line items without external APIs,
    performs deep technical diagnostics, and directly updates matching rates in the
    database (tables 'company_profiles' and 'profile_matches') with JSON dual-persistence.
    """

    def __init__(self, ledger_file: Optional[Path] = None):
        self.ledger_file = ledger_file or LEDGER_PATH
        self._tenant_caches: Dict[str, Dict[str, Any]] = {}
        self._tenant_parsed_caches: Dict[str, Dict[str, AIMatchingDiagnosis]] = {}
        self._loaded_tenants: set[str] = set()

    def _resolve_tid_str(self, tenant_id: Optional[object] = None) -> str:
        from src.core.tenant_context import get_current_tenant_id, parse_tenant_uuid
        tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()
        return str(tid)

    def _ledger_path(self, tid_str: str) -> Path:
        from src.core.tenant_context import tenant_scoped_path
        return tenant_scoped_path(self.ledger_file, tid_str)

    @property
    def _diagnoses_cache(self) -> Dict[str, Any]:
        tid_str = self._resolve_tid_str()
        if tid_str not in self._loaded_tenants:
            self._load_ledger(tid_str)
        return self._tenant_caches.setdefault(tid_str, {})

    @_diagnoses_cache.setter
    def _diagnoses_cache(self, value: Dict[str, Any]) -> None:
        tid_str = self._resolve_tid_str()
        self._tenant_caches[tid_str] = value
        self._loaded_tenants.add(tid_str)

    @property
    def _parsed_models_cache(self) -> Dict[str, AIMatchingDiagnosis]:
        tid_str = self._resolve_tid_str()
        return self._tenant_parsed_caches.setdefault(tid_str, {})

    @_parsed_models_cache.setter
    def _parsed_models_cache(self, value: Dict[str, AIMatchingDiagnosis]) -> None:
        tid_str = self._resolve_tid_str()
        self._tenant_parsed_caches[tid_str] = value

    def _load_ledger(self, tid_str: Optional[str] = None):
        """Loads persistent JSON ledger of AI matching diagnoses per tenant."""
        target_tid = tid_str or self._resolve_tid_str()
        path = self._ledger_path(target_tid)
        if path.exists():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self._tenant_caches[target_tid] = {str(k): v for k, v in data.items()}
                logger.info(f"Loaded {len(self._tenant_caches[target_tid])} cached AI diagnoses for tenant {target_tid}")
            except Exception as e:
                logger.warning(f"Could not load AI diagnoses ledger: {e}")
                self._tenant_caches[target_tid] = {}
        else:
            self._tenant_caches[target_tid] = {}
        self._loaded_tenants.add(target_tid)

    def _persist_ledger(self, tid_str: Optional[str] = None):
        """Dual-persistence: writes AI matching diagnoses ledger to disk atomically per tenant."""
        import os
        import uuid

        target_tid = tid_str or self._resolve_tid_str()
        path = self._ledger_path(target_tid)
        cache = self._tenant_caches.get(target_tid, {})
        temp_file = None
        try:
            snapshot = dict(cache)
            path.parent.mkdir(parents=True, exist_ok=True)
            temp_file = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False, separators=(",", ":"))
            temp_file.replace(path)
        except Exception as e:
            if temp_file is not None:
                try:
                    temp_file.unlink(missing_ok=True)
                except Exception:
                    pass
            logger.error(f"Failed to persist AI diagnoses ledger: {e}")

    @staticmethod
    def _cache_key(portal_id: int, profile_id: Optional[str] = None) -> str:
        prof = (profile_id or "special_ai_hybrid").strip()
        return f"{prof}:{int(portal_id)}"

    def invalidate_diagnosis(self, portal_id: Optional[int] = None, profile_id: Optional[str] = None) -> None:
        """Invalidates cached AI diagnosis for a specific (profile_id, portal_id) or whole profile."""
        if not hasattr(self, "_parsed_models_cache"):
            self._parsed_models_cache = {}
        if portal_id is not None and profile_id is not None:
            key = self._cache_key(portal_id, profile_id)
            self._diagnoses_cache.pop(key, None)
            self._parsed_models_cache.pop(key, None)
            if profile_id in ("special_ai_hybrid", "software_data"):
                self._diagnoses_cache.pop(str(int(portal_id)), None)
                self._parsed_models_cache.pop(str(int(portal_id)), None)
        elif profile_id is not None:
            prefix = f"{profile_id}:"
            for k in [k for k in list(self._diagnoses_cache.keys()) if str(k).startswith(prefix)]:
                self._diagnoses_cache.pop(k, None)
                self._parsed_models_cache.pop(k, None)
        elif portal_id is not None:
            suffix = f":{int(portal_id)}"
            for k in [k for k in list(self._diagnoses_cache.keys()) if str(k).endswith(suffix) or str(k) == str(int(portal_id))]:
                self._diagnoses_cache.pop(k, None)
                self._parsed_models_cache.pop(k, None)

    def get_cached_diagnosis(
        self,
        portal_id: int,
        profile_id: Optional[str] = None,
        load_ledger: bool = True,
    ) -> Optional[AIMatchingDiagnosis]:
        """Returns cached diagnosis for (profile_id, portal_id) if available.

        When load_ledger=False, inspects only already-loaded in-memory caches so
        latency-sensitive fast-path reads never block on the large JSON ledger.
        """
        tid_str = self._resolve_tid_str()
        parsed_cache = self._tenant_parsed_caches.setdefault(tid_str, {})
        key = self._cache_key(portal_id, profile_id)
        if key in parsed_cache:
            return parsed_cache[key]

        if not load_ledger and tid_str not in self._loaded_tenants:
            raw_cache = self._tenant_caches.get(tid_str) or {}
        else:
            raw_cache = self._diagnoses_cache
        cached = raw_cache.get(key)
        # Backward compatibility: legacy integer-keyed diagnoses apply only to Web/Data/AI profiles
        if cached is None and (profile_id is None or profile_id in ("special_ai_hybrid", "software_data")):
            legacy_key = str(int(portal_id))
            cached = raw_cache.get(legacy_key)
        if cached:
            try:
                model = AIMatchingDiagnosis(**cached)
                parsed_cache[key] = model
                return model
            except Exception:
                return None
        return None

    def diagnose_tender_dict(
        self,
        tender_dict: Dict[str, Any],
        persist: bool = True,
        profile: Optional[Any] = None,
        profile_id: Optional[str] = None,
    ) -> AIMatchingDiagnosis:
        """Diagnoses a raw tender dictionary against the given profile + feedback and records the result."""
        portal_id = tender_dict.get("portal_id")
        eff_prof_id = profile_id or getattr(profile, "profile_id", None) or "special_ai_hybrid"
        diagnosis = AIAvisDiagnostician.diagnose_tender(tender_dict, profile=profile)
        if portal_id:
            key = self._cache_key(int(portal_id), eff_prof_id)
            self._diagnoses_cache[key] = diagnosis.model_dump()
            if hasattr(self, "_parsed_models_cache"):
                self._parsed_models_cache[key] = diagnosis
            if persist:
                self._persist_ledger()
        return diagnosis

    async def diagnose_single_avis(
        self,
        portal_id: int,
        session: AsyncSession,
        force_refresh: bool = False
    ) -> AIMatchingDiagnosis:
        """
        Deeply inspects a single avis from DB by portal_id.
        """
        if not force_refresh:
            cached = self.get_cached_diagnosis(portal_id)
            if cached:
                return cached

        stmt = (
            select(Tender)
            .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
            .where(Tender.portal_id == portal_id)
        )
        res = await session.execute(stmt)
        tender = res.scalar_one_or_none()

        if not tender:
            raise ValueError(f"Avis / Tender #{portal_id} introuvable dans la base de données")

        tender_dict = self._serialize_tender(tender)
        diagnosis = AIAvisDiagnostician.diagnose_tender(tender_dict)
        self._diagnoses_cache[portal_id] = diagnosis.model_dump()
        self._persist_ledger()
        return diagnosis

    async def diagnose_batch(
        self,
        session: AsyncSession,
        limit: int = 500,
        open_only: bool = False,
        force_refresh: bool = False
    ) -> Dict[str, Any]:
        """
        Iterates notice after notice ('avis après avis') across the procurement database,
        diagnosing each offer deeply and compiling a comprehensive diagnostic report.
        """
        stmt = (
            select(Tender)
            .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
        )
        if open_only:
            now = datetime.now(timezone.utc)
            stmt = stmt.where(
                Tender.deadline_at > now,
                Tender.status != "annule",
                Tender.status != "cancelled"
            )

        stmt = stmt.order_by(Tender.deadline_at.asc()).limit(limit)
        res = await session.execute(stmt)
        tenders = res.scalars().all()

        total_scanned = len(tenders)
        diagnosed_list: List[Dict[str, Any]] = []

        rating_counts = {
            "EXCELLENT_MATCH": 0,
            "STRONG_MATCH": 0,
            "MODERATE_MATCH": 0,
            "LOW_MATCH": 0,
            "MISMATCH": 0
        }
        domain_distribution: Dict[str, int] = {}
        tech_counter: Dict[str, int] = {}

        for t in tenders:
            portal_id = t.portal_id
            if not force_refresh and portal_id in self._diagnoses_cache:
                diag_data = self._diagnoses_cache[portal_id]
                diag = AIMatchingDiagnosis(**diag_data)
            else:
                tender_dict = self._serialize_tender(t)
                diag = AIAvisDiagnostician.diagnose_tender(tender_dict)
                self._diagnoses_cache[portal_id] = diag.model_dump()

            rating_counts[diag.rating_label] = rating_counts.get(diag.rating_label, 0) + 1
            domain_distribution[diag.primary_domain] = domain_distribution.get(diag.primary_domain, 0) + 1

            for tech in diag.detected_technologies:
                tech_counter[tech] = tech_counter.get(tech, 0) + 1

            diagnosed_list.append({
                "portal_id": t.portal_id,
                "reference": t.reference,
                "title": t.title,
                "buyer_name": t.buyer.official_name if t.buyer else "Inconnu",
                "deadline_at": t.deadline_at.strftime("%d/%m/%Y %H:%M") if t.deadline_at else "Non spécifiée",
                "matching_rate": diag.matching_rate,
                "rating_label": diag.rating_label,
                "verdict": diag.verdict,
                "primary_domain": diag.primary_domain,
                "detected_technologies": diag.detected_technologies,
                "strategic_recommendation": diag.strategic_recommendation,
                "summary": diag.diagnostic_summary
            })

        self._persist_ledger()

        # Sort opportunities by matching rate descending
        diagnosed_list.sort(key=lambda x: x["matching_rate"], reverse=True)

        # Top in-demand technologies in the public sector
        top_techs = sorted(tech_counter.items(), key=lambda x: x[1], reverse=True)[:15]

        return {
            "total_scanned": total_scanned,
            "rating_distribution": rating_counts,
            "domain_distribution": domain_distribution,
            "top_technologies": dict(top_techs),
            "top_opportunities": diagnosed_list[:20],
            "all_opportunities": diagnosed_list
        }

    async def sync_avis_diagnoses_to_db(
        self,
        session: AsyncSession,
        profile_name: str = "software_data",
        limit: int = 5000,
        force_refresh: bool = False,
        progress_callback: Optional[Any] = None,
        tenant_id: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Loops on the avis in the database notice after notice ('avis après avis'),
        deeply inspects the details and line-item specs without external APIs,
        and directly updates the matching rates and diagnostics in the PostgreSQL
        database (tables 'company_profiles' and 'profile_matches') with dual-persistence
        fallback in data/ai_diagnoses_ledger.json.
        """
        from decimal import Decimal
        import uuid
        from src.models.profile import CompanyProfile, ProfileMatch
        from src.models.tenant import DEFAULT_TENANT_ID
        from src.profiles.loader import load_profile
        from src.engine.scoring_cascade import ScoringCascadeEngine

        # 1. Resolve or create the CompanyProfile database entity scoped by tenant_id
        resolved_tenant_id = (
            tenant_id
            if isinstance(tenant_id, uuid.UUID)
            else (uuid.UUID(str(tenant_id)) if tenant_id else DEFAULT_TENANT_ID)
        )
        try:
            profile_obj = load_profile(profile_name)
            profile_yaml = Path(f"src/profiles/configs/{profile_name}.yaml").read_text(encoding="utf-8")
        except Exception:
            profile_yaml = ""
            profile_obj = None

        target_name = profile_obj.profile_name if profile_obj else "Software, Web & Data Solutions"

        prof_stmt = select(CompanyProfile).where(
            CompanyProfile.tenant_id == resolved_tenant_id,
            or_(
                CompanyProfile.profile_slug == profile_name,
                CompanyProfile.profile_name == target_name,
                CompanyProfile.profile_name.ilike(profile_name),
            ),
        )
        prof_res = await session.execute(prof_stmt)
        company_profile = prof_res.scalars().first()

        if not company_profile:
            company_profile = CompanyProfile(
                id=uuid.uuid4(),
                tenant_id=resolved_tenant_id,
                profile_slug=profile_name,
                profile_name=target_name,
                config_yaml=profile_yaml,
                is_active=True,
            )
            session.add(company_profile)
            await session.flush()
        else:
            if not company_profile.profile_slug:
                company_profile.profile_slug = profile_name
            if profile_yaml and company_profile.config_yaml != profile_yaml:
                company_profile.config_yaml = profile_yaml
                company_profile.profile_name = target_name
                await session.flush()

        # 2. Fetch active/open tenders first (ordered by newest/closest open deadline), then recent
        now_utc = datetime.now(timezone.utc)
        tenders_stmt = (
            select(Tender)
            .options(selectinload(Tender.buyer), selectinload(Tender.line_items))
            .where(Tender.status == "active", Tender.deadline_at > now_utc)
            .order_by(Tender.deadline_at.asc())
            .limit(limit)
        )
        tenders_res = await session.execute(tenders_stmt)
        tenders = tenders_res.scalars().all()

        # 3. Pre-fetch ONLY existing matches for this tender window (avoids pulling entire profile TOAST history)
        tender_ids = [t.portal_id for t in tenders]
        existing_matches: Dict[int, ProfileMatch] = {}
        if tender_ids:
            matches_stmt = select(ProfileMatch).where(
                ProfileMatch.profile_id == company_profile.id,
                ProfileMatch.tender_id.in_(tender_ids),
            )
            matches_res = await session.execute(matches_stmt)
            existing_matches = {
                getattr(m, "tender_id", getattr(m, "portal_id", None)): m
                for m in matches_res.scalars().all()
                if getattr(m, "tender_id", getattr(m, "portal_id", None)) is not None
            }

        total_scanned = len(tenders)
        matches_created = 0
        matches_updated = 0
        matches_unchanged = 0
        rating_distribution: Dict[str, int] = {}
        top_matches: List[Dict[str, Any]] = []

        now_utc = datetime.now(timezone.utc)

        # 4. Loop on the avis notice after notice
        import asyncio as _asyncio
        cascade_engine = ScoringCascadeEngine()
        for idx, t in enumerate(tenders, start=1):
            portal_id = t.portal_id
            tender_dict = self._serialize_tender(t)
            diag = AIAvisDiagnostician.diagnose_tender(tender_dict, profile=profile_obj)

            cascade_res = None
            if profile_obj is not None:
                try:
                    cascade_res = await cascade_engine.evaluate_tender(tender_dict, profile_obj)
                except Exception:
                    cascade_res = None

            # Dual-persistence cache scoped per profile_name
            diag_dump = diag.model_dump()
            self._diagnoses_cache[self._cache_key(portal_id, profile_name)] = diag_dump

            rating_distribution[diag.rating_label] = rating_distribution.get(diag.rating_label, 0) + 1

            # Store authoritative ScoringCascade results (same as Feed & /avis/{id} match_score)
            if cascade_res is not None:
                avis_score = round(float(cascade_res.overall_score or 0.0), 2)
                cov_score = round(float(cascade_res.coverage_score or 0.0), 2)
                verdict_val = cascade_res.decision_recommendation
                red_flags_val = cascade_res.red_flags or diag.red_flags_and_gaps
            else:
                avis_score = round(float(diag.matching_rate), 2)
                cov_score = avis_score
                verdict_val = diag.verdict
                red_flags_val = diag.red_flags_and_gaps
            overall_val = Decimal(str(avis_score))
            cov_val = Decimal(str(cov_score))
            ai_rate_val = overall_val
            sem_val = Decimal(str(diag.sub_scores.get("software_programming", 0.0)))
            feas_val = Decimal("100.00" if diag.deliverability_feasibility == "HIGH" else ("60.00" if diag.deliverability_feasibility == "MEDIUM" else "30.00"))
            comm_val = Decimal("100.00" if diag.hardware_dependency == "NONE" else ("60.00" if diag.hardware_dependency == "LOW" else "25.00"))

            line_item_data = {
                "matching_rate": diag.matching_rate,
                "rating_label": diag.rating_label,
                "verdict": diag.verdict,
                "primary_domain": diag.primary_domain,
                "pillar_scores": diag.sub_scores,
                "detected_technologies": diag.detected_technologies,
                "hardware_dependency": diag.hardware_dependency,
                "deliverability_feasibility": diag.deliverability_feasibility
            }
            llm_text = f"{diag.strategic_recommendation}\n\n{diag.diagnostic_summary}"

            match_row = existing_matches.get(portal_id)
            if match_row is None:
                match_row = ProfileMatch(
                    id=uuid.uuid4(),
                    tenant_id=resolved_tenant_id,
                    profile_id=company_profile.id,
                    tender_id=portal_id,
                    overall_score=overall_val,
                    coverage_score=cov_val,
                    semantic_score=sem_val,
                    feasibility_score=feas_val,
                    commercial_score=comm_val,
                    decision_recommendation=verdict_val,
                    ai_matching_rate=ai_rate_val,
                    line_item_matches=line_item_data,
                    red_flags=red_flags_val,
                    ai_diagnosis=diag_dump,
                    llm_reasoning=llm_text,
                    evaluated_at=now_utc
                )
                session.add(match_row)
                matches_created += 1
            else:
                def _norm_diag(d: Any) -> Any:
                    if not isinstance(d, dict):
                        return d
                    return {k: v for k, v in d.items() if k not in ("evaluated_at", "diagnosed_at")}

                def _dec_eq(a: Any, b: Any) -> bool:
                    if a is None or b is None:
                        return a is b
                    return Decimal(str(a)).quantize(Decimal("0.01")) == Decimal(str(b)).quantize(Decimal("0.01"))

                changed = (
                    force_refresh
                    or not _dec_eq(match_row.overall_score, overall_val)
                    or not _dec_eq(match_row.coverage_score, cov_val)
                    or not _dec_eq(match_row.semantic_score, sem_val)
                    or not _dec_eq(match_row.feasibility_score, feas_val)
                    or not _dec_eq(match_row.commercial_score, comm_val)
                    or match_row.decision_recommendation != verdict_val
                    or not _dec_eq(match_row.ai_matching_rate, ai_rate_val)
                    or match_row.line_item_matches != line_item_data
                    or match_row.red_flags != red_flags_val
                    or _norm_diag(match_row.ai_diagnosis) != _norm_diag(diag_dump)
                    or match_row.llm_reasoning != llm_text
                )
                if changed:
                    match_row.overall_score = overall_val
                    match_row.coverage_score = cov_val
                    match_row.semantic_score = sem_val
                    match_row.feasibility_score = feas_val
                    match_row.commercial_score = comm_val
                    match_row.decision_recommendation = verdict_val
                    match_row.ai_matching_rate = ai_rate_val
                    match_row.line_item_matches = line_item_data
                    match_row.red_flags = red_flags_val
                    match_row.ai_diagnosis = diag_dump
                    match_row.llm_reasoning = llm_text
                    match_row.evaluated_at = now_utc
                    matches_updated += 1
                else:
                    matches_unchanged += 1

            top_matches.append({
                "portal_id": t.portal_id,
                "reference": t.reference,
                "title": t.title,
                "buyer_name": t.buyer.official_name if t.buyer else "Inconnu",
                "matching_rate": diag.matching_rate,
                "rating_label": diag.rating_label,
                "verdict": diag.verdict,
                "primary_domain": diag.primary_domain,
                "detected_technologies": diag.detected_technologies
            })

            if idx % 50 == 0 or idx == total_scanned:
                await _asyncio.sleep(0)
                if progress_callback is not None:
                    await progress_callback(idx, total_scanned, matches_created, matches_updated)

        if matches_created or matches_updated or force_refresh:
            await session.commit()
            if os.getenv("DISABLE_AI_LEDGER_FILE", "").strip().lower() not in ("1", "true", "yes"):
                self._persist_ledger()

        top_matches.sort(key=lambda x: x["matching_rate"], reverse=True)

        logger.info(
            f"AI Matching DB Sync complete: {total_scanned} avis scanned, "
            f"{matches_created} matches created, {matches_updated} updated, {matches_unchanged} unchanged."
        )

        return {
            "total_scanned": total_scanned,
            "matches_created": matches_created,
            "matches_updated": matches_updated,
            "matches_unchanged": matches_unchanged,
            "profile_id": str(company_profile.id),
            "profile_name": company_profile.profile_name,
            "rating_distribution": rating_distribution,
            "top_opportunities": top_matches[:20]
        }

    def _serialize_tender(self, t: Tender) -> Dict[str, Any]:
        """Serializes ORM Tender into standard dictionary for deep diagnosis"""
        return {
            "portal_id": t.portal_id,
            "reference": t.reference,
            "title": t.title,
            "buyer_name": t.buyer.official_name if t.buyer else "Inconnu",
            "execution_location": t.execution_location,
            "main_category": t.main_category,
            "prestation_type": t.prestation_type,
            "published_at": t.published_at.isoformat() if t.published_at else "",
            "deadline_at": t.deadline_at.isoformat() if t.deadline_at else "",
            "status": t.status,
            "line_items": [
                {
                    "item_order": item.item_order,
                    "designation": item.designation,
                    "technical_specs": item.technical_specs,
                    "unit": item.unit,
                    "quantity": float(item.quantity) if item.quantity is not None else 1.0,
                    "tva_rate": float(item.tva_rate or 20.0),
                    "warranty_required": item.warranty_required
                }
                for item in t.line_items
            ]
        }

# Global singleton instance
ai_matching_agent = AIAvisMatchingAgent()
