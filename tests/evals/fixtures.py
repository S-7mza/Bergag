"""Fixture loader, real tool-shape builders, and in-memory AsyncSession for Mostachar evals."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
import uuid

import yaml

from src.models.agent import AgentCitation, AgentMessage, AgentThread

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
YAML_PATH = REPO_ROOT / "mostachar_eval_cases.yaml"

CTA_BY_LANG = {
    ("en", "latin"): "Deepen this answer",
    ("ar", "arabic"): "تعمق أكثر في هذه الإجابة",
    ("darija", "arabic"): "تعمق أكثر فهاد الجواب",
    ("darija", "latin"): "Zid f tefsil f had jawab",
    ("fr", "latin"): "Approfondir cette réponse",
}


def load_eval_spec(path: Optional[Path] = None) -> Dict[str, Any]:
    return yaml.safe_load((path or YAML_PATH).read_text(encoding="utf-8"))


def resolve_fixture(raw_ref: Any, catalog: Dict[str, Any]) -> Dict[str, Any]:
    if isinstance(raw_ref, str):
        base = deepcopy(catalog.get(raw_ref) or {})
        name = raw_ref
    elif isinstance(raw_ref, dict):
        base = deepcopy(raw_ref)
        name = base.get("extends") or "inline"
    else:
        return {}

    parent_name = base.pop("extends", None)
    if parent_name:
        merged = resolve_fixture(parent_name, catalog)
        docs = deepcopy(merged.get("documents") or {})
        remove_pages = base.pop("remove_pages", None) or []
        add_pages = base.pop("add_pages", None) or {}
        if "documents" in base:
            docs = deepcopy(base.pop("documents") or {})
        else:
            if remove_pages and isinstance(docs.get("CPS"), dict):
                for p in remove_pages:
                    docs["CPS"].pop(p, None)
            if add_pages:
                docs.setdefault("CPS", {})
                if isinstance(docs["CPS"], dict):
                    docs["CPS"].update(add_pages)
        merged.update(base)
        merged["documents"] = docs
        merged["_name"] = name
        return merged

    base["_name"] = name
    return base


def fixture_portal_id(fx: Dict[str, Any]) -> Optional[int]:
    if not fx or not fx.get("procedure"):
        return None
    proc = str(fx.get("procedure")).upper()
    if proc == "BDC":
        return 900201
    return 900101


def _flatten_doc_chunks(fx: Dict[str, Any], portal_id: int) -> List[Dict[str, Any]]:
    docs = fx.get("documents") or {}
    chunks: List[Dict[str, Any]] = []
    for doc_name, body in docs.items():
        if isinstance(body, dict):
            for p_key, text in body.items():
                page_num = int(str(p_key).lstrip("pP") or 1)
                chunks.append({
                    "file_name": f"{doc_name}.pdf",
                    "page": page_num,
                    "content": str(text),
                    "score": 1.0,
                    "source_trust": "tenant_browser_upload",
                    "language": "fr",
                    "ocr_confidence": 1.0,
                    "needs_vision_fallback": False,
                })
        else:
            chunks.append({
                "file_name": f"{doc_name}.pdf",
                "page": 1,
                "content": str(body),
                "score": 1.0,
                "source_trust": "tenant_browser_upload",
                "language": "fr",
                "ocr_confidence": 1.0,
                "needs_vision_fallback": False,
            })
    return chunks


def build_mock_tool_response(
    tool_name: str,
    args: Dict[str, Any],
    fx: Dict[str, Any],
    ctx: Any,
    *,
    repeat_already_cited: bool = False,
) -> Dict[str, Any]:
    """Return realistic tool payloads matching `src/engine/agent/tools.py` shapes."""
    pid = fixture_portal_id(fx)
    if pid is None:
        return {"found": False, "matches": [], "results": [], "closed_similar_awards": [], "active_similar_offers": []}

    proc = str(fx.get("procedure") or "AO").upper()
    title = str(fx.get("title") or "")
    lines = list(fx.get("lines") or [])
    chunks = _flatten_doc_chunks(fx, pid)

    if tool_name == "get_offer_summary":
        ref = f"offer:{pid}"
        ctx.retrieved_source_refs.add(ref)
        ctx.collected_citations.append({
            "source_type": "v3_section",
            "source_ref": ref,
            "page_or_article": f"Fiche #{pid}",
            "excerpt_preview": title[:140],
            "verification_status": "VERIFIED",
            "verified": True,
        })
        return {
            "portal_id": pid,
            "source_type": "ao" if proc == "AO" else "bdc",
            "reference": f"EVAL-{pid}/2026",
            "title": title,
            "buyer_name": "Acheteur Eval Synthétique",
            "estimation_ttc": fx.get("estimate_ttc"),
            "line_items_count": len(lines),
            "document_inventory": {
                "avis_achat": "AVAILABLE" if proc == "BDC" else "NOT_IDENTIFIED",
                "cps_separe": "FOUND" if "CPS" in (fx.get("documents") or {}) else "NOT_IDENTIFIED_IN_FILENAME",
                "bpde_boq": f"AVAILABLE ({len(lines)} lignes extraites)" if lines else "NOT_IDENTIFIED",
            },
        }

    if tool_name == "get_available_deliverables":
        return {"portal_id": pid, "downloads": [], "missing_company_fields": []}

    if tool_name == "get_line_items":
        items = []
        for ln in lines:
            no = str(ln.get("n", 1)).zfill(2)
            ref = f"bpde:{pid}:l{no}"
            ctx.retrieved_source_refs.add(ref)
            ctx.collected_citations.append({
                "source_type": "dce",
                "source_ref": ref,
                "page_or_article": f"BPDE · ligne {no}",
                "excerpt_preview": f"{ln.get('label', '')} — {ln.get('qty', '')}",
                "verification_status": "VERIFIED",
                "verified": True,
            })
            items.append({
                "line_no": no,
                "lot": 1,
                "designation": str(ln.get("label") or ""),
                "spec_excerpt": "",
                "unit": "forfait" if str(ln.get("qty")).lower() == "forfait" else "U",
                "quantity": 1 if str(ln.get("qty")).lower() == "forfait" else ln.get("qty"),
            })
        return {"portal_id": pid, "total_rows": len(items), "items": items}

    if tool_name == "search_offer_documents":
        if fx.get("ocr_pending"):
            return {
                "portal_id": pid,
                "found": False,
                "ocr_pending": True,
                "matches": [],
                "files": [],
                "message": "OCR en cours de traitement en arrière-plan.",
            }
        if repeat_already_cited and chunks:
            selected = chunks[:1]
        else:
            import re as _re
            _FR_STOP = {
                "les", "des", "une", "sur", "dans", "avec", "pour", "est", "que",
                "qui", "pas", "plus", "par", "pendant", "nous", "vous", "cette",
                "sont", "quels", "quelles", "quel", "quelle", "chacune", "chacun",
                "chez", "etre", "avoir", "tout", "tous", "apres", "après", "elle",
                "mais", "aux", "son", "ses", "leur", "leurs", "notre", "votre",
            }
            q = str(args.get("query") or "").lower()
            q_terms = [
                t for t in _re.findall(r"[^\W\d_]{3,}|\d{2,}", q)
                if t not in _FR_STOP
            ]
            if q_terms:
                scored = []
                for c in chunks:
                    hay = c["content"].lower()
                    score = sum(1 for t in q_terms if t in hay)
                    if score > 0:
                        scored.append((score, c))
                scored.sort(key=lambda x: -x[0])
                top_k = int(args.get("top_k") or 5)
                selected = [c for _, c in scored[:top_k]] or chunks[: max(top_k, 8)]
            else:
                selected = chunks[: int(args.get("top_k") or 5)]
        for c in selected:
            ref = f"dce:{pid}:{c['file_name']}:p{c['page']}"
            ctx.retrieved_source_refs.add(ref)
            ctx.collected_citations.append({
                "source_type": "dce",
                "source_ref": ref,
                "page_or_article": f"{c['file_name']} · p.{c['page']}",
                "excerpt_preview": c["content"][:220],
                "verification_status": "VERIFIED",
                "verified": True,
            })
        return {
            "portal_id": pid,
            "found": bool(selected),
            "ocr_pending": False,
            "matches": selected,
            "files": [
                {"file_name": f"{k}.pdf", "chars_extracted": len(str(v))}
                for k, v in (fx.get("documents") or {}).items()
            ],
        }

    if tool_name == "get_evidence_register":
        return {"portal_id": pid, "status": "ok", "documents": [], "warnings": []}

    if tool_name == "find_similar_offers_and_awards":
        return {
            "found": False,
            "matching_mode": "mock",
            "active_similar_offers": [],
            "closed_similar_awards": [],
            "repeat_predecessor": None,
            "price_corridor": None,
        }

    if tool_name == "compute_pricing_scenarios":
        return {
            "portal_id": pid,
            "status": "no_analysis",
            "scenarios": [],
            "estimate_ttc": fx.get("estimate_ttc"),
        }

    if tool_name == "run_validator_review":
        return {"portal_id": pid, "status": "ok", "verdict": "STUDY", "issues": []}

    if tool_name == "detect_dce_conflicts":
        return {"portal_id": pid, "conflicts": [], "checked_docs": list((fx.get("documents") or {}).keys())}

    if tool_name == "query_radar_data":
        return {"found": False, "rows": []}

    if tool_name == "compute_reference_price":
        from src.engine.agent.reference_price import evaluate_reference_price

        res = evaluate_reference_price(
            estimate_ttc=float(args["estimate_ttc"]),
            other_offers_ttc=[float(x) for x in (args.get("other_offers_ttc") or [])],
            our_offer_ttc=float(args["our_offer_ttc"]) if args.get("our_offer_ttc") is not None else None,
            category=str(args.get("category") or "fournitures"),
        )
        ref = f"calc:ref_price:{int(float(args['estimate_ttc']))}"
        ctx.retrieved_source_refs.add(ref)
        ctx.collected_citations.append({
            "source_type": "calc",
            "source_ref": ref,
            "page_or_article": "Calcul Prix de Référence (Décret 2-22-431)",
            "excerpt_preview": f"P_ref={res.get('reference_price_ttc')} DH TTC | Gagnant={(res.get('winner') or {}).get('amount_ttc')}",
            "verification_status": "VERIFIED",
            "verified": True,
        })
        return res

    if tool_name == "calc":
        expr = str(args.get("expression") or "")
        try:
            allowed = set("0123456789.+-*/() ")
            if not expr or not set(expr).issubset(allowed):
                return {"error": "invalid_expression"}
            return {"expression": expr, "result": eval(expr, {"__builtins__": {}}, {})}
        except Exception as exc:
            return {"error": str(exc)}

    return {"ok": True, "tool": tool_name}


class _FakeResult:
    def __init__(self, rows: List[Any]):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _NoopCtx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeEvalSession:
    """Minimal in-memory AsyncSession supporting `run_agent_turn()` across multi-turn & Deepen evals."""

    def __init__(self, thread: AgentThread):
        self.thread = thread
        self.messages: List[AgentMessage] = []
        self.citations: List[AgentCitation] = []
        self.added: List[Any] = []
        self._seq = 0

    def add(self, obj: Any) -> None:
        self._seq += 1
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = datetime.now(timezone.utc) + timedelta(milliseconds=self._seq)
        if isinstance(obj, AgentMessage) and obj not in self.messages:
            self.messages.append(obj)
        elif isinstance(obj, AgentCitation) and obj not in self.citations:
            self.citations.append(obj)
        self.added.append(obj)

    def begin_nested(self):
        return _NoopCtx()

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def execute(self, stmt: Any) -> _FakeResult:
        s = str(stmt)
        if "FROM agent_messages" in s:
            rows = [m for m in self.messages if m.thread_id == self.thread.id]
            # Handle explicit message ID lookup if compiled params present
            try:
                params = stmt.compile().params
            except Exception:
                params = {}
            for k, v in params.items():
                if k.startswith("id_") and isinstance(v, uuid.UUID):
                    if "!= " in s or "id !=" in s:
                        rows = [m for m in rows if m.id != v]
                    else:
                        rows = [m for m in rows if m.id == v]
                elif k.startswith("role_"):
                    rows = [m for m in rows if m.role == v]
            if "DESC" in s.upper():
                rows = sorted(rows, key=lambda m: m.created_at, reverse=True)
            else:
                rows = sorted(rows, key=lambda m: m.created_at)
            if "LIMIT" in s.upper():
                for k, v in params.items():
                    if k.startswith("param_") and isinstance(v, int):
                        rows = rows[:v]
                        break
            return _FakeResult(rows)

        if "FROM agent_citations" in s:
            try:
                params = stmt.compile().params
            except Exception:
                params = {}
            msg_ids = [v for k, v in params.items() if k.startswith("message_id_") and isinstance(v, uuid.UUID)]
            if msg_ids:
                rows = [c for c in self.citations if c.message_id in msg_ids]
            else:
                rows = list(self.citations)
            return _FakeResult(rows)

        return _FakeResult([])


def make_eval_context(fx: Dict[str, Any], defaults: Dict[str, Any]) -> Tuple[AgentThread, Any, FakeEvalSession, Dict[str, Any]]:
    tid = uuid.UUID("00000000-0000-0000-0000-000000000001")
    pid = fixture_portal_id(fx)
    thread = AgentThread(
        id=uuid.uuid4(),
        tenant_id=tid,
        user_id=tid,
        portal_id=pid,
        lot_num=None,
        active_profile_slug="eval_security",
        profile_snapshot_hash="eval-hash",
        scope_mode="offer" if pid else "general",
        title="Eval thread",
        active_language="fr",
        message_count=0,
    )
    user = SimpleNamespace(
        id=tid,
        tenant_id=tid,
        email="eval@test.local",
        role="admin",
        display_name="Eval User",
        default_profile="eval_security",
        is_platform_admin=False,
    )
    comp = defaults.get("company") or {}
    profile_card = {
        "user": {"role": "admin", "display_name": "Eval User"},
        "sector_profile": {"slug": "eval_security", "name": comp.get("activity") or "Sécurité"},
        "company": comp,
        "profile_snapshot_hash": "eval-hash",
    }
    return thread, user, FakeEvalSession(thread), profile_card
