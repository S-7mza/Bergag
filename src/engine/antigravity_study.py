import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

ANTIGRAVITY_LEDGER_PATH = Path("data/expert_studies_ledger.json")
LEGACY_ANTIGRAVITY_LEDGER_PATH = Path("data/antigravity_studies_ledger.json")


class AntigravityStudyRecord(BaseModel):
    """
    Manual/Local AI Study & Decision record produced via Studio Expert
    for a specific procurement avis, at zero external LLM API cost.
    """
    portal_id: int
    verdict: str = Field(..., pattern="^(GO|CONSIDER|NO-GO)$")
    priority_tier: str = Field(default="P2", pattern="^(P1|P2|P3|ARCHIVE)$")
    opportunity_score: float = Field(..., ge=0.0, le=100.0)
    technical_fit_x: float = Field(default=0.0, ge=0.0, le=100.0)
    commercial_value_y: float = Field(default=0.0, ge=0.0, le=100.0)
    win_probability_z: float = Field(default=0.0, ge=0.0, le=100.0)
    why_reasons: List[str] = Field(default_factory=list, description="Explicit X, Y, Z reasons why this offer deserves attention or not")
    cps_findings: Dict[str, Any] = Field(default_factory=dict)
    bid_strategy: str = Field(default="")
    custom_prompt_used: Optional[str] = None
    studied_by: str = Field(default="expert_study")
    studied_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class AntigravityStudyManager:
    """
    Manages zero-cost local AI studies executed via Studio Expert, strictly isolated per tenant.
    Persists atomically to data/tenants/<tid>/expert_studies_ledger.json (or default ledger path).
    """

    def __init__(self, ledger_path: Optional[Path] = None):
        self._base_ledger_path = ledger_path or ANTIGRAVITY_LEDGER_PATH
        self._tenant_studies: Dict[str, Dict[int, AntigravityStudyRecord]] = {}
        self._loaded_tenants: set[str] = set()

    @property
    def ledger_path(self) -> Path:
        from src.core.tenant_context import tenant_scoped_path
        return tenant_scoped_path(self._base_ledger_path)

    @ledger_path.setter
    def ledger_path(self, value: Path) -> None:
        self._base_ledger_path = value
        self._tenant_studies.clear()
        self._loaded_tenants.clear()

    def _resolve_tid_str(self, tenant_id: Optional[object] = None) -> str:
        from src.core.tenant_context import get_current_tenant_id, parse_tenant_uuid
        tid = parse_tenant_uuid(tenant_id) if tenant_id is not None else get_current_tenant_id()
        return str(tid)

    @property
    def _studies(self) -> Dict[int, AntigravityStudyRecord]:
        tid_str = self._resolve_tid_str()
        if tid_str not in self._loaded_tenants:
            self._load(tid_str)
        return self._tenant_studies.setdefault(tid_str, {})

    @_studies.setter
    def _studies(self, value: Dict[int, AntigravityStudyRecord]) -> None:
        tid_str = self._resolve_tid_str()
        self._tenant_studies[tid_str] = value
        self._loaded_tenants.add(tid_str)

    def _load(self, tid_str: Optional[str] = None):
        from src.core.tenant_context import tenant_scoped_path
        from src.models.tenant import DEFAULT_TENANT_ID

        target_tid = tid_str or self._resolve_tid_str()
        path_to_read = tenant_scoped_path(self._base_ledger_path, target_tid)
        if (
            not path_to_read.exists()
            and target_tid == str(DEFAULT_TENANT_ID)
            and self._base_ledger_path == ANTIGRAVITY_LEDGER_PATH
            and LEGACY_ANTIGRAVITY_LEDGER_PATH.exists()
        ):
            path_to_read = LEGACY_ANTIGRAVITY_LEDGER_PATH

        studies: Dict[int, AntigravityStudyRecord] = {}
        if path_to_read.exists():
            try:
                raw = json.loads(path_to_read.read_text(encoding="utf-8"))
                studies = {int(k): AntigravityStudyRecord(**v) for k, v in raw.items()}
            except Exception as e:
                logger.warning(f"Could not load expert studies ledger: {e}")
        self._tenant_studies[target_tid] = studies
        self._loaded_tenants.add(target_tid)

    def _persist(self, tid_str: Optional[str] = None):
        from src.core.tenant_context import tenant_scoped_path

        target_tid = tid_str or self._resolve_tid_str()
        target_path = tenant_scoped_path(self._base_ledger_path, target_tid)
        studies = self._tenant_studies.get(target_tid, {})
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = target_path.with_suffix(".tmp")
            payload = {str(k): v.model_dump() for k, v in studies.items()}
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(target_path)
        except Exception as e:
            logger.error(f"Failed to persist Antigravity studies ledger: {e}")

    def get_study(self, portal_id: int) -> Optional[AntigravityStudyRecord]:
        return self._studies.get(int(portal_id))

    def list_studied_ids(self) -> set[int]:
        return set(self._studies.keys())

    def save_study(self, record: AntigravityStudyRecord) -> AntigravityStudyRecord:
        record.studied_at = datetime.now(timezone.utc).isoformat()
        self._studies[int(record.portal_id)] = record
        self._persist()
        return record

    def save_batch(self, records: List[AntigravityStudyRecord]) -> int:
        now_iso = datetime.now(timezone.utc).isoformat()
        for rec in records:
            rec.studied_at = now_iso
            self._studies[int(rec.portal_id)] = rec
        self._persist()
        return len(records)

    def delete_study(self, portal_id: int) -> bool:
        pid = int(portal_id)
        if pid in self._studies:
            del self._studies[pid]
            self._persist()
            return True
        return False


antigravity_study_manager = AntigravityStudyManager()
