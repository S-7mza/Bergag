from datetime import datetime, timedelta, timezone
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from src.api.auth import create_session_token
from src.api.main import app
from src.database.session import get_db_session
from src.models.share import TenderShareLink
from src.models.tender import Buyer, LineItem, Tender


def _make_sample_tender(portal_id: int = 991001) -> Tender:
    now = datetime.now(timezone.utc)
    t = Tender(
        portal_id=portal_id,
        source_type="bdc",
        reference="99/2026/SHARE",
        compound_natural_key=f"buyer-share:99/2026/SHARE:2026",
        buyer_id=uuid.uuid4(),
        title="Fourniture et déploiement solution Cloud & Sécurité",
        main_category="Services",
        prestation_type="Logiciels et Services IT",
        execution_location="Rabat",
        published_at=now - timedelta(days=1),
        deadline_at=now + timedelta(days=5),
        status="active",
    )
    t.buyer = Buyer(slug="buyer-share", official_name="Agence Numérique Test", buyer_type="etablissement")
    t.line_items = [
        LineItem(
            id=uuid.uuid4(),
            tender_id=portal_id,
            item_order=1,
            designation="Licence Pare-feu & VPN",
            technical_specs="Haute disponibilité",
            unit="U",
            quantity=2.0,
            tva_rate=20.0,
        )
    ]
    return t


def test_share_link_lifecycle_pin_and_revocation():
    tender = _make_sample_tender()
    store = {}

    class FakeResult:
        def __init__(self, obj=None, items=None):
            self._obj = obj
            self._items = items or []

        def scalar_one_or_none(self):
            return self._obj

        def scalars(self):
            m = MagicMock()
            m.all.return_value = self._items
            return m

    async def fake_execute(stmt):
        sql = str(stmt)
        if "FROM tenders" in sql:
            return FakeResult(obj=tender)
        if "FROM tender_share_links" in sql:
            if "ORDER BY" in sql:
                return FakeResult(items=list(store.values()))
            # Match by token if present in compiled params
            params = stmt.compile().params
            tok = next(iter(params.values()), None) if params else None
            return FakeResult(obj=store.get(tok))
        return FakeResult()

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(side_effect=fake_execute)
    mock_session.add = MagicMock(side_effect=lambda obj: store.__setitem__(obj.token, obj))
    mock_session.commit = AsyncMock()
    mock_session.refresh = AsyncMock()

    app.dependency_overrides[get_db_session] = lambda: mock_session
    client = TestClient(app)
    admin_headers = {"Authorization": f"Bearer {create_session_token('admin@bergag.ma', 'admin')}"}
    viewer_headers = {"Authorization": f"Bearer {create_session_token('viewer@bergag.ma', 'viewer')}"}

    try:
        # Viewer cannot create share links
        r_forbid = client.post("/api/tenders/991001/shares", json={}, headers=viewer_headers)
        assert r_forbid.status_code == 403

        # Admin creates PIN-protected share link
        r_create = client.post(
            "/api/tenders/991001/shares",
            json={
                "profile_name": "software_data",
                "label": "Partenaire Test",
                "expires_hours": 48,
                "include_analysis": True,
                "include_documents": True,
                "include_zip_download": False,
                "pin": "4580",
            },
            headers=admin_headers,
        )
        assert r_create.status_code == 201
        created = r_create.json()
        tok = created["token"]
        assert created["has_pin"] is True
        assert created["share_path"] == f"/share/{tok}"

        # Public HTML page renders PIN gate
        page_res = client.get(f"/share/{tok}")
        assert page_res.status_code == 200
        assert "Lecture Seule" in page_res.text

        # Data endpoint requires PIN before unlock
        locked_res = client.get(f"/api/share/{tok}/data")
        assert locked_res.status_code == 401

        # Wrong PIN rejected
        bad_pin = client.post(f"/api/share/{tok}/unlock", json={"pin": "0000"})
        assert bad_pin.status_code == 403

        # Correct PIN sets cookie and grants read-only access (with analysis + prompt + docs)
        good_pin = client.post(f"/api/share/{tok}/unlock", json={"pin": "4580"})
        assert good_pin.status_code == 200

        with patch("src.api.routes.ao_brief.extract_dce_texts_for_prompt", return_value=[{"filename": "CPS.pdf", "category": "CPS", "text": "Spécifications VPN"}]), \
             patch("src.api.routes.ao_brief.build_bdc_ai_prompt", return_value="PROMPT EXPERT TEST"):
            data_res = client.get(f"/api/share/{tok}/data")
            assert data_res.status_code == 200
            body = data_res.json()
            assert body["tender"]["portal_id"] == 991001
            assert body["analysis"]["expert_prompt"] == "PROMPT EXPERT TEST"
            assert len(body["documents"]) == 1
            assert body["documents"][0]["filename"] == "CPS.pdf"
            assert body["zip_download_url"] is None

        # Revocation immediately blocks access
        rev_res = client.delete(f"/api/shares/{tok}", headers=admin_headers)
        assert rev_res.status_code == 200
        after_rev = client.get(f"/api/share/{tok}/data")
        assert after_rev.status_code == 404
    finally:
        app.dependency_overrides.pop(get_db_session, None)
