"""Tests for Documents Hub zero-miss notifications, J-30 expiry alerts, weekly digest, and RFC 5321 hygiene."""

from datetime import date, datetime, timedelta
import uuid
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import select

from src.alerts.email_dispatcher import EmailDispatcher, is_valid_email
from src.engine.compliance.bootstrap import seed_compliance_rules
from src.engine.compliance.notification_service import (
    evaluate_tenant_document_notifications,
    resolve_document_recipients,
)
from src.models.documents_hub import CompanyDocument, CompanyEntity
from src.models.notification import Notification, NotificationDelivery
from src.models.tenant import Tenant
from src.models.user import User
from tests.test_agent_runtime_api import _make_session

_CASA = ZoneInfo("Africa/Casablanca")


class _FakeDispatcher:
    def __init__(self):
        self.sent = []

    async def send_document_email(self, *, to_email, subject, text_body, html_body, email_type="doc_weekly_digest", tenant_id=None, items_count=0):
        self.sent.append({"to": to_email, "subject": subject, "email_type": email_type, "html": html_body, "text": text_body})
        return True, "sent", None


@pytest_asyncio.fixture
async def notif_session():
    engine, session = _make_session()
    await seed_compliance_rules(session)
    try:
        yield session
    finally:
        engine.dispose()


def test_rfc5321_email_guard_blocks_invalid_addresses():
    assert is_valid_email("admin@bergag.ma") is True
    assert is_valid_email("kinesuite@gmail.com") is True
    assert is_valid_email("cactus") is False
    assert is_valid_email("") is False
    assert is_valid_email("no-domain@") is False

    d = EmailDispatcher()
    ok, status, err = d._send_sync_with_status("Test", "body", "<p>body</p>", recipient_override="cactus")
    assert ok is False
    assert status == "skipped_invalid_email"
    assert "cactus" in (err or "")


@pytest.mark.asyncio
async def test_j30_catchup_idempotency_max_age_and_renewal_reset(notif_session):
    t = Tenant(id=uuid.uuid4(), slug="doc-notif-co", company_name="DocNotif SARL", billing_email="boss@docnotif.ma")
    notif_session.add(t)
    await notif_session.flush()
    e = CompanyEntity(
        tenant_id=t.id, entity_role="primary", legal_name="DocNotif SARL",
        legal_form="sarl", bidder_type="standard", sectors=["healthcare_medical"], is_primary=True,
    )
    notif_session.add(e)
    u_admin = User(tenant_id=t.id, email="boss@docnotif.ma", username="boss", password_hash="x", full_name="Boss", role="admin", is_active=True)
    u_viewer = User(tenant_id=t.id, email="view@docnotif.ma", username="view", password_hash="x", full_name="View", role="viewer", is_active=True)
    notif_session.add_all([u_admin, u_viewer])
    await notif_session.flush()

    today = date(2026, 12, 23)  # Wednesday (not Monday)
    # 1. Medical device expiring in 29 days -> missed J-30 must still trigger d30 catch-up + instant email!
    d_med = CompanyDocument(
        tenant_id=t.id, entity_id=e.id, document_type_code="medical_device_reg",
        title="Certificat DM Echographe", expiry_date=today + timedelta(days=29),
        validity_rule_type="fixed_expiry", verification_status="confirmed",
    )
    # 2. DGI attestation with NO expiry_date, only issue_date 336 days ago (365-day rule -> J-29!)
    d_dgi = CompanyDocument(
        tenant_id=t.id, entity_id=e.id, document_type_code="attestation_fiscale",
        title="Attestation Fiscale 2026", issue_date=today - timedelta(days=336),
        validity_rule_type="max_age_from_event", verification_status="confirmed",
    )
    # 3. Document expiring in 55 days -> J-60 in-app only (no instant email)
    d_60 = CompanyDocument(
        tenant_id=t.id, entity_id=e.id, document_type_code="esign_certificate_meta",
        title="Certificat eSign", expiry_date=today + timedelta(days=55),
        validity_rule_type="fixed_expiry", verification_status="confirmed",
    )
    notif_session.add_all([d_med, d_dgi, d_60])
    await notif_session.flush()

    fake = _FakeDispatcher()
    now_wed = datetime(2026, 12, 23, 8, 0, tzinfo=_CASA)
    stats1 = await evaluate_tenant_document_notifications(notif_session, t, today=today, now_local=now_wed, dispatcher=fake)
    assert stats1["reminders_created"] == 3  # d30 med + d30 dgi + d60 esign
    assert stats1["expiry_emails_sent"] == 2  # d30 med + d30 dgi ONLY (not d60)
    assert stats1["weekly_digest_sent"] is False  # Not Monday and no prior watermark yet

    notifs = (await notif_session.execute(select(Notification).where(Notification.tenant_id == t.id))).scalars().all()
    assert all(n.category == "compliance" for n in notifs)
    assert all(n.event_type for n in notifs)
    assert all(n.user_email == "boss@docnotif.ma" for n in notifs)  # Viewer excluded!

    # Re-running the same day is strictly idempotent
    stats2 = await evaluate_tenant_document_notifications(notif_session, t, today=today, now_local=now_wed, dispatcher=fake)
    assert stats2["reminders_created"] == 0
    assert stats2["expiry_emails_sent"] == 0

    # Delivery rows accurately flipped to 'sent'
    inst_delivs = (
        await notif_session.execute(
            select(NotificationDelivery).where(
                NotificationDelivery.tenant_id == t.id,
                NotificationDelivery.channel == "email_instant",
            )
        )
    ).scalars().all()
    assert len(inst_delivs) == 2
    assert all(dr.status == "sent" for dr in inst_delivs)


@pytest.mark.asyncio
async def test_weekly_digest_monday_and_catchup_and_invalid_email_skip(notif_session):
    t = Tenant(id=uuid.uuid4(), slug="cactus-test", company_name="Cactus Test", billing_email="cactus")
    notif_session.add(t)
    await notif_session.flush()
    e = CompanyEntity(
        tenant_id=t.id, entity_role="primary", legal_name="Cactus Test",
        legal_form="sarl", bidder_type="standard", sectors=["it_telecom"], is_primary=True,
    )
    notif_session.add(e)
    await notif_session.flush()

    rec = await resolve_document_recipients(notif_session, t)
    assert rec["email_recipients"] == []
    assert "cactus" in rec["skipped_invalid"]

    # Add valid admin email and test Monday 08:30 digest + ISO-week dedupe + next-week catch-up
    t.billing_email = "ops@cactus.ma"
    fake = _FakeDispatcher()
    mon = datetime(2026, 12, 28, 8, 35, tzinfo=_CASA)  # Monday 2026-W53
    s1 = await evaluate_tenant_document_notifications(notif_session, t, today=mon.date(), now_local=mon, dispatcher=fake)
    assert s1["weekly_digest_sent"] is True
    assert len(fake.sent) == 1
    assert "2026-W53" in fake.sent[0]["subject"]

    # Second run same Monday does NOT resend
    s2 = await evaluate_tenant_document_notifications(notif_session, t, today=mon.date(), now_local=mon, dispatcher=fake)
    assert s2["weekly_digest_sent"] is False
    assert len(fake.sent) == 1

    # Simulated missed next Monday -> Wednesday 2027-W01 catches up automatically!
    wed_next = datetime(2027, 1, 6, 7, 35, tzinfo=_CASA)
    s3 = await evaluate_tenant_document_notifications(notif_session, t, today=wed_next.date(), now_local=wed_next, dispatcher=fake)
    assert s3["weekly_digest_sent"] is True
    assert len(fake.sent) == 2
