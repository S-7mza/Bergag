"""Tests for Agent `dossier_reminders` offset computation, prorogation shift, and dual-channel dispatch."""

from datetime import datetime, timedelta, timezone
import uuid
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import select

from src.engine.agent.submission_audit import apply_set_reminder, compute_reminder_time_from_offset
from src.engine.compliance.bootstrap import seed_compliance_rules
from src.engine.compliance.reminder_dispatcher import dispatch_due_dossier_reminders
from src.models.agent import DossierReminder
from src.models.documents_hub import CompanyDocument, CompanyEntity
from src.models.notification import Notification, NotificationDelivery
from src.models.tenant import Tenant
from src.models.tender import Tender
from src.models.user import User
from tests.test_agent_runtime_api import _make_session

_CASA = ZoneInfo("Africa/Casablanca")


class _FakeDispatcher:
    def __init__(self):
        self.sent = []

    async def send_document_email(self, *, to_email, subject, text_body, html_body, email_type="agent_reminder", tenant_id=None, items_count=0):
        self.sent.append({"to": to_email, "subject": subject, "email_type": email_type, "html": html_body, "text": text_body})
        return True, "sent", None


@pytest_asyncio.fixture
async def rem_session():
    engine, session = _make_session()
    await seed_compliance_rules(session)
    try:
        yield session
    finally:
        engine.dispose()


def test_compute_offset_reminder_and_past_clamp():
    now = datetime(2026, 12, 25, 10, 0, tzinfo=_CASA)
    dl_future = datetime(2027, 1, 20, 14, 0, tzinfo=_CASA)
    dt_ok, clamped = compute_reminder_time_from_offset(dl_future, 14, now=now)
    assert clamped is False
    assert dt_ok.astimezone(_CASA).date().isoformat() == "2027-01-06"
    assert (dt_ok.astimezone(_CASA).hour, dt_ok.astimezone(_CASA).minute) == (8, 30)

    dl_soon = datetime(2027, 1, 2, 10, 0, tzinfo=_CASA)
    dt_clamped, clamped2 = compute_reminder_time_from_offset(dl_soon, 14, now=now)
    assert clamped2 is True
    assert dt_clamped > now


@pytest.mark.asyncio
async def test_prorogation_shift_and_due_dispatch_with_doc_check(rem_session):
    t = Tenant(id=uuid.uuid4(), slug="rem-co", company_name="RemCo SARL", billing_email="bid@remco.ma")
    rem_session.add(t)
    await rem_session.flush()
    e = CompanyEntity(
        tenant_id=t.id, entity_role="primary", legal_name="RemCo SARL",
        legal_form="sarl", bidder_type="standard", sectors=["it_telecom"], is_primary=True,
    )
    rem_session.add(e)
    u = User(tenant_id=t.id, email="bid@remco.ma", username="bid", password_hash="x", full_name="Bid Mgr", role="admin", is_active=True)
    rem_session.add(u)
    await rem_session.flush()

    from src.models.tender import Buyer

    b = Buyer(id=uuid.uuid4(), official_name="MINISTERE TEST", slug="ministere-test")
    rem_session.add(b)
    await rem_session.flush()
    dl_initial = datetime(2027, 1, 15, 11, 0, tzinfo=timezone.utc)
    tender = Tender(
        portal_id=990001, source_type="ao", title="Fourniture serveurs",
        reference="01/2027/TEST", compound_natural_key="test:012027test:2027",
        buyer_id=b.id, published_at=datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc), deadline_at=dl_initial,
    )
    rem_session.add(tender)
    await rem_session.flush()

    # Schedule reminder 14 days before deadline -> 2027-01-01 08:30 Casablanca
    _, meta = await apply_set_reminder(
        rem_session,
        tenant_id=t.id,
        portal_id=990001,
        user_id=u.id,
        when=None,
        text="Préparer l'attestation fiscale",
        deadline_at=dl_initial,
        offset_days=14,
        document_type_code="attestation_fiscale",
    )
    assert meta["offset_days"] == 14
    assert meta["document_type_code"] == "attestation_fiscale"

    # Simulate buyer prorogation (+7 days -> 2027-01-22)
    tender.deadline_at = dl_initial + timedelta(days=7)
    await rem_session.flush()

    fake = _FakeDispatcher()
    # On original remind date (2027-01-01 09:00), prorogation shifts it to 2027-01-08 -> NOT sent yet!
    s1 = await dispatch_due_dossier_reminders(rem_session, now_utc=datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc), dispatcher=fake)
    assert s1["rescheduled_prorogation"] == 1
    assert s1["due_found"] == 0
    assert s1["delivered"] == 0

    # Add a valid confirmed attestation_fiscale before 2027-01-08
    rem_session.add(CompanyDocument(
        tenant_id=t.id, entity_id=e.id, document_type_code="attestation_fiscale",
        title="Attestation Fiscale 2027", issue_date=datetime(2026, 12, 20).date(),
        validity_rule_type="max_age_from_event", verification_status="confirmed",
    ))
    await rem_session.flush()

    # On new remind date (2027-01-08 09:00), dispatches in-app + email flagging piece already ready!
    s2 = await dispatch_due_dossier_reminders(rem_session, now_utc=datetime(2027, 1, 8, 9, 0, tzinfo=timezone.utc), dispatcher=fake)
    assert s2["delivered"] == 1
    assert s2["emails_sent"] == 1
    assert len(fake.sent) == 1
    assert "déjà conforme" in fake.sent[0]["html"].lower()

    notif = (await rem_session.execute(select(Notification).where(Notification.tenant_id == t.id))).scalar_one()
    assert notif.event_type == "AGENT_DOSSIER_REMINDER"
    assert notif.category == "compliance"
    assert notif.payload["doc_already_ready"] is True

    delivs = (await rem_session.execute(select(NotificationDelivery).where(NotificationDelivery.notification_id == notif.id))).scalars().all()
    assert {d.channel: d.status for d in delivs} == {"in_app": "sent", "email_instant": "sent"}

    # Re-run is strictly idempotent
    s3 = await dispatch_due_dossier_reminders(rem_session, now_utc=datetime(2027, 1, 8, 9, 15, tzinfo=timezone.utc), dispatcher=fake)
    assert s3["delivered"] == 0
    assert len(fake.sent) == 1
