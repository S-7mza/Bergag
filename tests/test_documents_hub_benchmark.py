"""Wave 3 Benchmark & Pack Administratif AO Exporter tests (enforces 0% false-compliant)."""

from datetime import date, timedelta
import io
import json
from pathlib import Path
import uuid
import zipfile

import pytest

from src.engine.compliance.bootstrap import seed_compliance_rules
from src.engine.compliance.pack_exporter import PreFlightBlockedError, build_ao_admin_pack_zip
from src.engine.compliance.tender_matcher import match_tender_against_hub
from src.models.documents_hub import (
    CompanyAsset,
    CompanyDocument,
    CompanyDocumentVersion,
    CompanyEntity,
    CompanyPersonnel,
)
from src.models.tenant import Tenant
from src.services.vault_storage import VaultStorageService
from tests.test_agent_runtime_api import _make_session

BENCHMARK_PATH = Path("tests/fixtures/compliance_benchmark/cases.json")


@pytest.mark.asyncio
async def test_moroccan_compliance_benchmark_zero_false_compliant():
    data = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
    cases = data["cases"]
    assert len(cases) >= 10
    today = date(2026, 12, 25)
    false_compliant = []

    for idx, case in enumerate(cases, 1):
        engine, session = _make_session()
        try:
            await seed_compliance_rules(session)
            t = Tenant(id=uuid.uuid4(), slug=f"bench-{idx}", company_name=f"Bench {case['case_id']}")
            session.add(t)
            await session.flush()

            lead = CompanyEntity(
                tenant_id=t.id, entity_role="primary", legal_name="Bench Lead SARL",
                legal_form="sarl", bidder_type=case["bidder_type"], sectors=case["sectors"], is_primary=True,
            )
            session.add(lead)
            await session.flush()

            partner = None
            if case.get("partner_entity"):
                partner = CompanyEntity(
                    tenant_id=t.id, entity_role="consortium_member", legal_name="Bench Partner SA",
                    legal_form="sa", bidder_type="standard", sectors=case["sectors"], is_primary=False,
                )
                session.add(partner)
                await session.flush()

            people = []
            for p in case.get("personnel", []):
                po = CompanyPersonnel(tenant_id=t.id, entity_id=lead.id, full_name=p["name"], person_category=p["category"])
                session.add(po)
                people.append(po)
            assets = []
            for a in case.get("assets", []):
                ao = CompanyAsset(tenant_id=t.id, entity_id=lead.id, name=a["name"], asset_type=a["type"])
                session.add(ao)
                assets.append(ao)
            await session.flush()

            for d in case.get("docs", []):
                meta = {"amount_mad": d["amount_mad"]} if d.get("amount_mad") is not None else {}
                session.add(CompanyDocument(
                    tenant_id=t.id,
                    entity_id=lead.id,
                    document_type_code=d["document_type_code"],
                    title=d["document_type_code"],
                    scope_type=d.get("scope_type", "company"),
                    person_id=people[d["person_idx"]].id if "person_idx" in d else None,
                    asset_id=assets[d["asset_idx"]].id if "asset_idx" in d else None,
                    activity_covered=d.get("activity_covered", ""),
                    validity_rule_type="periodic_review" if "next_review_offset_days" in d else "max_age_from_event",
                    issue_date=today + timedelta(days=d["issue_offset_days"]) if "issue_offset_days" in d else None,
                    expiry_date=today + timedelta(days=d["expiry_offset_days"]) if "expiry_offset_days" in d else None,
                    next_review_date=today + timedelta(days=d["next_review_offset_days"]) if "next_review_offset_days" in d else None,
                    verification_status=d.get("verification_status", "pending_review"),
                    is_tender_specific=bool(d.get("is_tender_specific", False)),
                    source_portal_id=d.get("source_portal_id"),
                    metadata_json=meta,
                ))
            await session.flush()

            res = await match_tender_against_hub(
                session,
                tenant_id=t.id,
                portal_id=case.get("portal_id", 40000 + idx),
                source_type=case["source_type"],
                title=case["title"],
                deadline_at=today + timedelta(days=case["deadline_offset_days"]),
                dce_text=case.get("dce_text", ""),
                caution_required_mad=case.get("caution_required_mad"),
                award_delivery_offset_days=case.get("award_delivery_offset_days", 30),
                today=today,
            )
            by_key = {r["match_key"]: r for r in res["rows"]}
            exp = case["expected"]

            for code in exp.get("must_not_be_compliant", []):
                row = by_key.get(f"rule:{code}")
                if row and row["compliance_status"] == "compliant":
                    false_compliant.append((case["case_id"], code))

            for code in exp.get("present_rules", []):
                assert f"rule:{code}" in by_key, f"{case['case_id']}: missing expected rule {code}"
            for code in exp.get("absent_rules", []):
                assert f"rule:{code}" not in by_key, f"{case['case_id']}: unexpected rule {code}"
            if "min_conflicts" in exp:
                assert res["summary"]["conflicts"] >= exp["min_conflicts"], case["case_id"]

            for k, expected_status in exp.items():
                if k in ("must_not_be_compliant", "present_rules", "absent_rules", "min_conflicts", "partner_rule_status"):
                    continue
                assert by_key[f"rule:{k}"]["compliance_status"] == expected_status, (
                    f"{case['case_id']} {k}: got {by_key[f'rule:{k}']['compliance_status']}, expected {expected_status}"
                )
            if partner and "partner_rule_status" in exp:
                for k, expected_status in exp["partner_rule_status"].items():
                    assert by_key[f"rule:{k}:{partner.id}"]["compliance_status"] == expected_status
        finally:
            engine.dispose()

    assert false_compliant == [], f"False compliant detected: {false_compliant}"


@pytest.mark.asyncio
async def test_pack_administratif_ao_exporter_gate_and_zip(tmp_path):
    engine, session = _make_session()
    try:
        await seed_compliance_rules(session)
        storage = VaultStorageService(base_dir=tmp_path)
        t = Tenant(id=uuid.uuid4(), slug="pack-test", company_name="Pack Test SARL")
        session.add(t)
        await session.flush()
        e = CompanyEntity(
            tenant_id=t.id, entity_role="primary", legal_name="Pack Test SARL",
            legal_form="sarl", bidder_type="standard", sectors=["it_telecom"], is_primary=True,
        )
        session.add(e)
        await session.flush()

        # Store one valid confirmed RIB + one EXPIRED esign cert (submission blocker!)
        stored_rib = storage.store(t.id, "rib.pdf", b"%PDF-1.4 RIB")
        rib_doc = CompanyDocument(
            tenant_id=t.id, entity_id=e.id, document_type_code="rib",
            title="RIB Attijari", validity_rule_type="event_driven", verification_status="confirmed",
        )
        session.add(rib_doc)
        await session.flush()
        rib_ver = CompanyDocumentVersion(
            tenant_id=t.id, document_id=rib_doc.id, version_number=1,
            file_name="rib.pdf", mime_type="application/pdf", byte_size=stored_rib["byte_size"],
            sha256=stored_rib["sha256"], storage_rel_path=stored_rib["storage_rel_path"], is_current=True,
        )
        session.add(rib_ver)
        await session.flush()
        rib_doc.current_version_id = rib_ver.id

        session.add(CompanyDocument(
            tenant_id=t.id, entity_id=e.id, document_type_code="esign_certificate_meta",
            title="Certificat eSign expiré", validity_rule_type="fixed_expiry",
            expiry_date=date.today() - timedelta(days=2), verification_status="confirmed",
        ))
        await session.flush()

        # Strict mode MUST block because esign cert is expired!
        with pytest.raises(PreFlightBlockedError):
            await build_ao_admin_pack_zip(
                session, tenant_id=t.id, portal_id=99001, source_type="ao",
                title="Développement logiciel", allow_incomplete=False, storage=storage,
            )

        # Draft/incomplete mode exports stamped ZIP with manifest + Declaration sur l'honneur draft + valid RIB
        pack = await build_ao_admin_pack_zip(
            session, tenant_id=t.id, portal_id=99001, source_type="ao",
            title="Développement logiciel", allow_incomplete=True, storage=storage,
        )
        assert pack["incomplete"] is True
        assert pack["filename"].startswith("INCOMPLET_BROUILLON_")
        assert pack["included_count"] == 1
        assert pack["drafts_count"] == 1
        with zipfile.ZipFile(io.BytesIO(pack["zip_bytes"]), "r") as zf:
            names = zf.namelist()
            assert "00_manifeste.json" in names
            assert "00_MANIFESTE_CONFORMITE.md" in names
            assert any("Declaration_Honneur" in n for n in names)
    finally:
        engine.dispose()
