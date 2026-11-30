import io
import zipfile
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.api.auth import User, get_current_user
from src.api.main import app
from src.api.routes import company_profile as cp
from src.api.routes import dce_ingest as di
from src.database.session import get_db_session


def _make_zip_bytes(entries: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in (entries or {"CPS.pdf": b"%PDF-1.4\nhello"}).items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_zip_slip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../../evil.txt", b"boom")
    return buf.getvalue()


class _FakeResult:
    def __init__(self, scalar_obj):
        self._scalar_obj = scalar_obj

    def scalar_one_or_none(self):
        return self._scalar_obj


class _FakeAsyncSession:
    def __init__(self, tender_obj=None, ao_detail_obj=None):
        self.tender_obj = tender_obj
        self.ao_detail_obj = ao_detail_obj
        self.committed = False

    async def execute(self, stmt):
        sql_text = str(stmt)
        if "ao_details" in sql_text.lower():
            return _FakeResult(self.ao_detail_obj)
        return _FakeResult(self.tender_obj)

    async def commit(self):
        self.committed = True


def test_validate_zip_bytes_checks_magic_size_and_zip_slip():
    good = _make_zip_bytes()
    sha = di.validate_zip_bytes(good, max_bytes=1024 * 1024)
    assert len(sha) == 64

    with pytest.raises(Exception) as exc_empty:
        di.validate_zip_bytes(b"", max_bytes=1024)
    assert exc_empty.value.status_code == 400

    with pytest.raises(Exception) as exc_big:
        di.validate_zip_bytes(good, max_bytes=10)
    assert exc_big.value.status_code == 413

    with pytest.raises(Exception) as exc_magic:
        di.validate_zip_bytes(b"<html>blocked</html>", max_bytes=1024 * 1024)
    assert exc_magic.value.status_code == 400

    with pytest.raises(Exception) as exc_corrupt:
        di.validate_zip_bytes(b"PK\x03\x04corrupted_payload", max_bytes=1024 * 1024)
    assert exc_corrupt.value.status_code == 400

    with pytest.raises(Exception) as exc_slip:
        di.validate_zip_bytes(_make_zip_slip_bytes(), max_bytes=1024 * 1024)
    assert exc_slip.value.status_code == 400


def test_sanitize_zip_filename():
    assert di.sanitize_zip_filename("../../etc/my dce (1).ZIP", 12345) == "my_dce__1_.ZIP"
    assert di.sanitize_zip_filename("archive_sans_ext", 12345) == "archive_sans_ext.zip"
    assert di.sanitize_zip_filename("", 12345) == "DCE_12345.zip"


def test_userscript_includes_download_and_forward_logic():
    script = cp._render_userscript(
        {"nom": "Doe", "prenom": "Jane", "email": "jane@example.com"},
        server_url="https://bergag.nexenflow.com",
    )
    assert "// @version      1.3.0" in script
    assert "window.close()" in script
    assert "ctx.submitted" in script
    assert "// @grant        GM_xmlhttpRequest" in script
    assert "// @connect      bergag.nexenflow.com" in script
    assert "// @updateURL    https://bergag.nexenflow.com/api/admin/company-profile/userscript.user.js" in script
    assert "sessionStorage" in script
    assert "history.replaceState" in script
    assert "PRADO_POSTBACK_TARGET" in script
    assert "/api/dce/ingest" in script
    assert "X-Ingest-Token" in script


def test_dce_ingest_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(di, "ATTACHMENTS_CACHE_DIR", tmp_path / "attachments")
    monkeypatch.setattr(di, "DCE_META_DIR", tmp_path / "meta")
    di._INGEST_TOKENS.clear()
    di._USER_RATE_LOG.clear()
    di._IP_RATE_LOG.clear()

    fake_tender = SimpleNamespace(
        id=1,
        portal_id=10001066463,
        attachment_available=False,
        attachment_url=None,
    )
    fake_ao_detail = SimpleNamespace(dce_url="https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDemandeTelechargementDce&refConsultation=1066463&orgAcronyme=o8p")
    fake_session = _FakeAsyncSession(tender_obj=fake_tender, ao_detail_obj=fake_ao_detail)

    async def _override_user():
        return User(
            id="1",
            email="admin@bergag.local",
            full_name="Admin Test",
            role="admin",
            title="Admin",
            avatar_color="#10b981",
            permissions=["*"],
        )

    async def _override_db():
        yield fake_session

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_db_session] = _override_db

    try:
        client = TestClient(app)

        # 1. Create single-use token bound to 10001066463
        tok_res = client.post("/api/dce/ingest-token", json={"ao_id": 10001066463})
        assert tok_res.status_code == 200
        token = tok_res.json()["token"]
        assert tok_res.json()["expires_in_seconds"] == 900
        # Only hash is stored server-side
        assert token not in di._INGEST_TOKENS
        assert di._hash_token(token) in di._INGEST_TOKENS

        zip_bytes = _make_zip_bytes({"RC.pdf": b"%PDF-1.4\nRC", "CPS.pdf": b"%PDF-1.4\nCPS"})

        # 2. Reject missing token
        r_missing = client.post(
            "/api/dce/ingest",
            data={"ao_id": "10001066463"},
            files={"file": ("dce.zip", zip_bytes, "application/zip")},
        )
        assert r_missing.status_code == 401

        # 3. Reject mismatched ao_id (token must remain unused)
        r_mismatch = client.post(
            "/api/dce/ingest",
            headers={"X-Ingest-Token": token},
            data={"ao_id": "999999"},
            files={"file": ("dce.zip", zip_bytes, "application/zip")},
        )
        assert r_mismatch.status_code == 403
        assert di._INGEST_TOKENS[di._hash_token(token)]["used"] is False

        # 4. Reject invalid ZIP (token must remain unused)
        r_badzip = client.post(
            "/api/dce/ingest",
            headers={"X-Ingest-Token": token},
            data={"ao_id": "10001066463"},
            files={"file": ("bad.zip", b"not a zip", "application/zip")},
        )
        assert r_badzip.status_code == 400
        assert di._INGEST_TOKENS[di._hash_token(token)]["used"] is False

        # 5. Valid ingest succeeds & consumes token
        r_ok = client.post(
            "/api/dce/ingest",
            headers={"X-Ingest-Token": token},
            data={"ao_id": "10001066463", "filename": "DCE_1066463.zip"},
            files={"file": ("DCE_1066463.zip", zip_bytes, "application/zip")},
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["status"] == "ingested"
        assert body["available"] is True
        assert body["file_count"] == 2
        assert di._INGEST_TOKENS[di._hash_token(token)]["used"] is True
        assert fake_tender.attachment_available is True
        assert (tmp_path / "attachments" / "tender_10001066463.zip").exists()

        # 6. Reusing consumed token fails with 409
        r_reuse = client.post(
            "/api/dce/ingest",
            headers={"X-Ingest-Token": token},
            data={"ao_id": "10001066463"},
            files={"file": ("DCE_1066463.zip", zip_bytes, "application/zip")},
        )
        assert r_reuse.status_code == 409

        # 7. New token with identical ZIP is idempotent (status="already_exists")
        tok2 = client.post("/api/dce/ingest-token", json={"ao_id": 10001066463}).json()["token"]
        r_dup = client.post(
            "/api/dce/ingest",
            headers={"X-Ingest-Token": tok2},
            data={"ao_id": "10001066463"},
            files={"file": ("DCE_1066463.zip", zip_bytes, "application/zip")},
        )
        assert r_dup.status_code == 200
        assert r_dup.json()["status"] == "already_exists"

        # 8. Status endpoint reports received / available=True
        r_status = client.get("/api/ao/10001066463/dce-status")
        assert r_status.status_code == 200
        st = r_status.json()
        assert st["status"] == "received"
        assert st["available"] is True
        assert st["source"] == "userscript"
        assert st["sha256"] == body["sha256"]
    finally:
        app.dependency_overrides.clear()
