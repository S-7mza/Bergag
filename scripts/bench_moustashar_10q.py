"""Reusable 10-question Before-Sales & After-Sales benchmark for Moustashar AI.

Runs all 10 standardized Moroccan procurement questions LIVE through `run_agent_turn`
against a real tender in PostgreSQL and writes a JSON report with full answers, citations,
tools executed, latency, token counts, cost, and automated hygiene checks so you can
compare models apples-to-apples after switching `agent_answer_model` in `ai_runtime_config`.

Usage inside production `web` container:
    PYTHONPATH=. python scripts/bench_moustashar_10q.py --portal-id 433843 --out /tmp/bench_baseline.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from types import SimpleNamespace
import time
import uuid
from typing import Any, Dict, List

from sqlalchemy import delete, select

from src.database.session import tenant_db_session
from src.engine.agent.orchestrator import run_agent_turn
from src.engine.ai_runner import load_ai_runtime_config
from src.models.agent import AgentMessage, AgentThread

BENCH_QUESTIONS: List[Dict[str, str]] = [
    {
        "id": "Q1",
        "phase": "before_sales_verdict",
        "lang": "fr",
        "question": (
            "En 30 secondes : est-ce que ça vaut le coup de participer à ce BDC ? "
            "Donne-moi le verdict, les blocages réels, la date limite heure du Maroc "
            "et si le dossier est encore ouvert."
        ),
    },
    {
        "id": "Q2",
        "phase": "before_sales_bpde",
        "lang": "fr",
        "question": (
            "Liste exactement toutes les lignes du BPDE avec quantités, unités et TVA, "
            "puis vérifie si les marques citées imposent l'original ou acceptent l'équivalence."
        ),
    },
    {
        "id": "Q3",
        "phase": "before_sales_docs_darija",
        "lang": "darija_latin",
        "question": (
            "chnou homa les documents obligatoires li khassni ndfa3 bach maytraflach "
            "l-dossier dyali ? w wach kayn chi piège éliminatoire ?"
        ),
    },
    {
        "id": "Q4",
        "phase": "before_sales_pricing",
        "lang": "fr",
        "question": (
            "Quel prix d'achat HT et prix de vente TTC dois-je viser pour gagner tout en "
            "gardant 20% de marge ? Précise ce qui est vérifié vs estimation."
        ),
    },
    {
        "id": "Q5",
        "phase": "before_sales_similarity_rag",
        "lang": "fr",
        "question": (
            "Y a-t-il des offres actives similaires en ce moment et quel est le prix médian "
            "des BDC similaires attribués ?"
        ),
    },
    {
        "id": "Q6",
        "phase": "before_sales_rfq",
        "lang": "fr",
        "question": (
            "Rédige un court message WhatsApp / email RFQ prêt à envoyer aux fournisseurs "
            "pour ces 4 articles avec les questions clés à poser (délai, validité prix, "
            "livraison à Agadir, échantillons)."
        ),
    },
    {
        "id": "Q7",
        "phase": "legal_art91",
        "lang": "fr",
        "question": (
            "Quel est le cadre légal exact de ce BDC (Décret 2-22-431, plafond Art. 91, "
            "TVA, critère d'attribution) et ai-je encore le droit d'y soumissionner selon le plafond annuel ?"
        ),
    },
    {
        "id": "Q8",
        "phase": "after_sales_delivery_risks",
        "lang": "fr",
        "question": (
            "Si je gagne ce BDC, quels sont mes risques après-vente (livraison, conformité "
            "marques équivalentes, réception provisoire/définitive, pénalités de retard, refus "
            "de marchandise) et que dois-je vérifier avant de livrer ?"
        ),
    },
    {
        "id": "Q9",
        "phase": "after_sales_invoicing_payment",
        "lang": "fr",
        "question": (
            "Explique-moi le circuit de facturation, paiement, retenues éventuelles et pièces "
            "à préparer après livraison pour être payé sans retard dans un BDC public au Maroc."
        ),
    },
    {
        "id": "Q10",
        "phase": "action_plan_darija",
        "lang": "darija_latin",
        "question": (
            "bghit plan d'action clair men daba 7ta dépôt : chno ndir l-youm, chno les "
            "fichiers Excel/PDF li n9der ntelecharger daba men Bergag, w wach tns7ni nparticiper ola la ?"
        ),
    },
]

_INTERNAL_LEAK_RE = re.compile(
    r"\b(?:NO_GO|GO_WITH_CONDITIONS|REVIEW_REQUIRED|v3\s*stage|stage\s*[0-9]|prompt_version|tool_call|SPEC_MISSING|NOT_VERIFIED)\b",
    re.IGNORECASE,
)


def _auto_hygiene_checks(answer: str, citations: List[Dict[str, Any]], expected_lang: str) -> Dict[str, Any]:
    txt = answer or ""
    leaks = _INTERNAL_LEAK_RE.findall(txt)
    has_arabic_chars = bool(re.search(r"[\u0600-\u06FF]", txt))
    return {
        "chars": len(txt),
        "citations_count": len(citations),
        "internal_jargon_leaks": list(dict.fromkeys(leaks)),
        "arabic_script_in_latin_turn": (expected_lang == "darija_latin" and has_arabic_chars),
        "mentions_indicatif_or_verify": bool(
            re.search(r"indicatif|estimer|estim[ée]|à vérifier|à confirmer|non vérifi|mazal|nt2ekkd", txt, re.IGNORECASE)
        ),
        "mentions_missing_or_unconfirmed": bool(
            re.search(r"absent|manquant|non fourni|non disponible|à confirmer|introuvable|mazal ma", txt, re.IGNORECASE)
        ),
        "error_fallback": bool(re.search(r"n'a pas pu répondre|temporairement indisponible|erreur interne", txt, re.IGNORECASE)),
    }


async def run_benchmark(portal_id: int, tenant_id_str: str, user_id_str: str, out_path: str, keep_thread: bool) -> None:
    tid = uuid.UUID(tenant_id_str)
    uid = uuid.UUID(user_id_str)

    async with tenant_db_session(tenant_id=tid) as session:
        cfg = await load_ai_runtime_config(session)
        models = {
            "default_model": cfg.get("default_model"),
            "agent_answer_model": cfg.get("agent_answer_model"),
            "agent_fallback_model": cfg.get("agent_fallback_model"),
            "agent_gate_model": cfg.get("agent_gate_model"),
        }
        thread = AgentThread(
            tenant_id=tid,
            user_id=uid,
            portal_id=int(portal_id),
            scope_mode="offer",
            title=f"[BENCH-10Q] {models.get('agent_answer_model')} #{portal_id}",
            active_language="fr",
            active_profile_slug=None,
            message_count=0,
        )
        session.add(thread)
        await session.flush()
        thread_id = thread.id
        await session.commit()

    print(f"Benchmark started: portal_id={portal_id} model={models.get('agent_answer_model')} thread={thread_id}", flush=True)
    results: List[Dict[str, Any]] = []
    total_in = total_out = 0
    total_cost = 0.0
    total_ms = 0

    for item in BENCH_QUESTIONS:
        t0 = time.monotonic()
        bench_user = SimpleNamespace(
            id=uid,
            tenant_id=tid,
            email="admin@bergag.ma",
            role="admin",
            allowed_profiles=[],
            default_profile=None,
            is_platform_admin=True,
        )
        try:
            async with tenant_db_session(tenant_id=tid) as session:
                th = (await session.execute(select(AgentThread).where(AgentThread.id == thread_id))).scalar_one()
                turn = await run_agent_turn(
                    session=session,
                    thread=th,
                    user=bench_user,
                    tenant_id=tid,
                    user_message=item["question"],
                    idempotency_key=f"bench-{thread_id}-{item['id']}",
                    viewport_hint="desktop",
                )
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            asst = turn.get("assistant_message") or {}
            answer = str(asst.get("content") or "")
            citations = list(turn.get("citations") or [])
            usage = turn.get("usage") or {}
            gate = turn.get("gate") or {}
            in_tok = int(usage.get("input_tokens") or 0)
            out_tok = int(usage.get("output_tokens") or 0)
            cost = float(usage.get("cost_usd") or 0.0)
            total_in += in_tok
            total_out += out_tok
            total_cost += cost
            total_ms += elapsed_ms
            hygiene = _auto_hygiene_checks(answer, citations, item["lang"])
            row = {
                **item,
                "status": "ok",
                "model_used": usage.get("model") or models.get("agent_answer_model"),
                "gate_intent": gate.get("intent"),
                "gate_scope": gate.get("scope"),
                "gate_lang": gate.get("language"),
                "gate_script": gate.get("script"),
                "latency_ms": elapsed_ms,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "cost_usd": round(cost, 6),
                "citations": [
                    {
                        "source_type": c.get("source_type"),
                        "source_ref": c.get("source_ref"),
                        "page_or_article": c.get("page_or_article"),
                        "verification_status": c.get("verification_status"),
                    }
                    for c in citations
                ],
                "hygiene": hygiene,
                "answer": answer,
            }
            print(
                f"  [{item['id']}] {elapsed_ms}ms | tok={in_tok}/{out_tok} | cit={len(citations)} "
                f"| intent={gate.get('intent')} | leaks={hygiene['internal_jargon_leaks']}",
                flush=True,
            )
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            row = {
                **item,
                "status": "error",
                "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                "latency_ms": elapsed_ms,
                "answer": "",
                "citations": [],
                "hygiene": {},
            }
            print(f"  [{item['id']}] ERROR: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
        results.append(row)

    if not keep_thread:
        try:
            async with tenant_db_session(tenant_id=tid) as session:
                await session.execute(delete(AgentMessage).where(AgentMessage.thread_id == thread_id))
                await session.execute(delete(AgentThread).where(AgentThread.id == thread_id))
                await session.commit()
        except Exception:
            pass

    report = {
        "portal_id": portal_id,
        "models": models,
        "totals": {
            "questions": len(results),
            "succeeded": sum(1 for r in results if r["status"] == "ok"),
            "total_latency_ms": total_ms,
            "avg_latency_ms": round(total_ms / max(1, len(results))),
            "total_input_tokens": total_in,
            "total_output_tokens": total_out,
            "total_cost_usd": round(total_cost, 6),
        },
        "results": results,
    }
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print(f"DONE saved={out_path} totals={report['totals']}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--portal-id", type=int, default=433843)
    parser.add_argument("--tenant-id", default="00000000-0000-0000-0000-000000000001")
    parser.add_argument("--user-id", default="00000000-0000-0000-0000-000000000001")
    parser.add_argument("--out", default="/tmp/bench_moustashar_10q.json")
    parser.add_argument("--keep-thread", action="store_true")
    args = parser.parse_args()
    asyncio.run(run_benchmark(args.portal_id, args.tenant_id, args.user_id, args.out, args.keep_thread))


if __name__ == "__main__":
    main()
